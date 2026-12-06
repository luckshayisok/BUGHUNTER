import asyncio
import json

import httpx
import pytest

from bughunter.llm import LLMClient, LLMConfig, LLMError, QuotaExhausted

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def reply(content: str, tokens: int = 10) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": tokens, "completion_tokens": tokens},
    })


def ask(handler) -> tuple[dict, LLMClient]:
    config = LLMConfig("test", "https://llm.test/v1", "openai/gpt-oss-120b", api_key="test-key", min_interval=0)

    async def go():
        async with LLMClient(config, transport=httpx.MockTransport(handler)) as client:
            return await client.json("system", "user", SCHEMA, "check"), client

    return asyncio.run(go())


def test_retries_short_rate_limit_then_succeeds():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "slow down"}})
        return reply('{"ok": true}')

    result, client = ask(handler)
    assert result == {"ok": True}
    assert len(calls) == 2
    assert client.usage.total == 20
    assert calls[0]["response_format"]["type"] == "json_schema"
    assert calls[0]["reasoning_effort"] == "low"  # gpt-oss models get a reasoning effort


def test_falls_back_to_json_mode_when_schema_unsupported():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": {"message": "response_format json_schema is not supported"}})
        return reply('```json\n{"ok": false}\n```')

    result, _ = ask(handler)
    assert result == {"ok": False}
    assert bodies[1]["response_format"] == {"type": "json_object"}
    assert "JSON schema" in bodies[1]["messages"][0]["content"]


def test_long_wait_means_quota_exhausted():
    with pytest.raises(QuotaExhausted):
        ask(lambda request: httpx.Response(429, headers={"retry-after": "3600"}, json={"error": {"message": "daily limit"}}))


def test_bad_key_is_a_clear_error():
    with pytest.raises(LLMError, match="rejected the API key"):
        ask(lambda request: httpx.Response(401, json={"error": {"message": "Invalid API Key"}}))


def test_api_key_never_appears_in_repr():
    config = LLMConfig("groq", "https://x/v1", "m", api_key="secret-value")
    assert "secret-value" not in repr(config)
