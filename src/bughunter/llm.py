"""One client for any OpenAI-compatible chat API: Groq, Ollama, vLLM, OpenRouter, OpenAI.

Every call asks for JSON that matches a schema. Strict JSON-schema output is used
where the provider supports it; otherwise the client falls back to plain JSON mode
with the schema written into the prompt. Rate limits (HTTP 429) are retried after
the wait the provider asks for; a wait too long to be worth it (a daily quota used
up) raises QuotaExhausted so the audit can stop the AI part and keep everything else.

API keys are read from environment variables and never logged or written anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from dataclasses import dataclass, field

import httpx

PRESETS = {
    # name: (base URL, env var holding the key, default model)
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b"),
    "ollama": ("http://localhost:11434/v1", None, "qwen3:4b"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openai/gpt-oss-120b"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-5-mini"),
}
MAX_WAIT_S = 90  # longer waits than this mean a quota is used up, not a short burst limit


class LLMError(Exception):
    pass


class QuotaExhausted(LLMError):
    pass


@dataclass
class LLMConfig:
    provider: str
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)  # never shown in logs or reprs
    concurrency: int = 2
    min_interval: float = 0.5  # seconds between request starts
    timeout: float = 120.0
    max_retries: int = 5

    @classmethod
    def from_preset(cls, provider: str, model: str | None = None, base_url: str | None = None) -> "LLMConfig":
        if provider not in PRESETS:
            raise LLMError(f"Unknown AI provider {provider!r}; choose one of {', '.join(PRESETS)}")
        default_url, key_var, default_model = PRESETS[provider]
        api_key = os.environ.get(key_var) if key_var else None
        if key_var and not api_key:
            raise LLMError(f"Set the {key_var} environment variable to use {provider}")
        return cls(provider, (base_url or default_url).rstrip("/"), model or default_model, api_key)


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMClient:
    def __init__(self, config: LLMConfig, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self.usage = Usage()
        self._strict_schema = True  # switched off if the provider rejects json_schema
        self._sem = asyncio.Semaphore(config.concurrency)
        self._lock = asyncio.Lock()
        self._next_start = 0.0
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        self._client = httpx.AsyncClient(base_url=config.base_url, headers=headers,
                                         timeout=config.timeout, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    @property
    def label(self) -> str:
        return f"{self.config.model} via {self.config.provider}"

    async def _pace(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next_start > now:
                await asyncio.sleep(self._next_start - now)
                now = self._next_start
            self._next_start = now + self.config.min_interval

    def _body(self, system: str, user: str, schema: dict, name: str, effort: str | None) -> dict:
        body: dict = {
            "model": self.config.model,
            "temperature": 0,
            "max_completion_tokens": 8000,
        }
        if self._strict_schema:
            body["messages"] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": True, "schema": schema},
            }
        else:
            schema_text = json.dumps(schema, separators=(",", ":"))
            body["messages"] = [
                {"role": "system", "content": f"{system}\n\nReply with only a JSON object matching this JSON schema:\n{schema_text}"},
                {"role": "user", "content": user},
            ]
            body["response_format"] = {"type": "json_object"}
        if effort and "gpt-oss" in self.config.model:
            body["reasoning_effort"] = effort
        return body

    async def json(self, system: str, user: str, schema: dict, name: str, effort: str | None = "low") -> dict:
        """Ask for a JSON object that matches `schema`. Retries rate limits and malformed replies."""
        last_error = "no attempts made"
        for attempt in range(self.config.max_retries + 1):
            await self._pace()
            async with self._sem:
                try:
                    resp = await self._client.post("/chat/completions", json=self._body(system, user, schema, name, effort))
                except httpx.HTTPError as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    await asyncio.sleep(min(2 ** attempt, 30))
                    continue

            if resp.status_code in (429, 503):
                wait = _retry_after(resp, attempt)
                if wait > MAX_WAIT_S:
                    raise QuotaExhausted(f"{self.config.provider} rate limit: retry in {wait:.0f}s ({_error_text(resp)})")
                last_error = f"HTTP {resp.status_code}"
                await asyncio.sleep(wait)
                continue
            if resp.status_code == 400 and self._strict_schema and _schema_unsupported(resp):
                self._strict_schema = False  # fall back to JSON mode for the rest of the run
                continue
            if resp.status_code >= 400:
                text = _error_text(resp)
                if resp.status_code in (401, 403):
                    raise LLMError(f"{self.config.provider} rejected the API key ({text})")
                if resp.status_code == 404:
                    raise LLMError(f"Model {self.config.model!r} not found on {self.config.provider} ({text})")
                last_error = f"HTTP {resp.status_code}: {text}"
                if resp.status_code < 500 and "json" not in text.lower():
                    raise LLMError(last_error)
                await asyncio.sleep(min(2 ** attempt, 30))
                continue

            data = resp.json()
            usage = data.get("usage") or {}
            self.usage.calls += 1
            self.usage.prompt_tokens += usage.get("prompt_tokens", 0)
            self.usage.completion_tokens += usage.get("completion_tokens", 0)
            try:
                content = data["choices"][0]["message"]["content"] or ""
                return _parse_json(content)
            except (KeyError, IndexError, ValueError) as exc:
                last_error = f"unreadable reply ({exc})"
                continue
        raise LLMError(f"{self.config.provider} request failed after retries: {last_error}")


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    header = resp.headers.get("retry-after")
    if header:
        try:
            return float(header) + random.uniform(0, 0.5)
        except ValueError:
            pass
    return min(2 ** attempt, 30) + random.uniform(0, 1)


def _error_text(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error", {})
        message = error.get("message") if isinstance(error, dict) else str(error)
    except ValueError:
        message = resp.text
    return " ".join((message or "").split())[:300]


def _schema_unsupported(resp: httpx.Response) -> bool:
    text = _error_text(resp).lower()
    return "json_schema" in text or "response_format" in text or "structured" in text


def _parse_json(content: str) -> dict:
    content = content.strip()
    if content.startswith("```"):
        content = content.strip("`")
        content = content[content.find("{"):] if "{" in content else content
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in reply")
    value = json.loads(content[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("reply is not a JSON object")
    return value
