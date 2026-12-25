"""Run an audit and save its reports. Shared by the command line, the MCP server and the web page."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .audit import AuditReport, run_audit
from .llm import PRESETS, LLMConfig, LLMError
from .models import Finding
from .report import to_json, to_markdown

AI_CHOICES = ("auto", "none", *PRESETS)
REPORT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*-\d{8}-\d{4}(?:-\d+)?$")  # site-YYYYmmdd-HHMM[-n]
REPORT_FILES = (".md", ".json", ".webm", ".mp4", ".srt")

Progress = Callable[[str], None]


class ReportNotFound(ValueError):
    pass


@dataclass
class SavedAudit:
    report: AuditReport
    name: str  # file name without extension
    md_path: Path
    json_path: Path


def ai_config(provider: str = "auto", model: str | None = None,
              base_url: str | None = None) -> tuple[LLMConfig | None, str | None]:
    """Returns (config, note explaining why AI review is off)."""
    if provider == "auto":
        if os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        else:
            return None, "AI review was skipped: set GROQ_API_KEY (or choose another AI provider) to turn it on."
    if provider == "none":
        return None, "AI review was turned off."
    try:
        return LLMConfig.from_preset(provider, model=model, base_url=base_url), None
    except LLMError as exc:
        return None, f"AI review was skipped: {exc}"


def _free_name(out_dir: Path, stem: str) -> str:
    """Two audits of one site in the same minute must not overwrite each other."""
    name, n = stem, 1
    while (out_dir / f"{name}.json").exists() or (out_dir / f"{name}.md").exists():
        n += 1
        name = f"{stem}-{n}"
    return name


async def audit_and_save(url: str, out_dir: Path, *, ai: str = "auto", ai_model: str | None = None,
                         ai_base_url: str | None = None, progress: Progress | None = None,
                         **audit_options) -> SavedAudit:
    """Audit a site and write <site>-<time>.md and .json into out_dir. Raises CrawlError."""
    config, skip_note = ai_config(ai, ai_model, ai_base_url)
    if skip_note and progress:
        progress(skip_note)
    report = await run_audit(url, ai=config, progress=progress, **audit_options)
    if skip_note and not report.ai_note:
        report.ai_note = skip_note

    out_dir.mkdir(parents=True, exist_ok=True)
    name = _free_name(out_dir, f"{report.site}-{report.started_at:%Y%m%d-%H%M}")
    md_path, json_path = out_dir / f"{name}.md", out_dir / f"{name}.json"
    md_path.write_text(to_markdown(report), encoding="utf-8")
    json_path.write_text(to_json(report), encoding="utf-8")
    return SavedAudit(report, name, md_path, json_path)


def report_path(out_dir: Path, name: str, suffix: str = ".json") -> Path:
    """The file of a saved report. Only plain report names are accepted, never paths."""
    name = name.strip()
    for known in REPORT_FILES:  # accept "site-20261206-1847.json" as well as the bare name
        if name.endswith(known):
            name = name[: -len(known)]
            break
    if not REPORT_NAME.match(name) or suffix not in REPORT_FILES:
        raise ReportNotFound(f"{name!r} is not a report name (expected something like example.com-20261206-1847)")
    path = out_dir / f"{name}{suffix}"
    if not path.is_file():
        raise ReportNotFound(f"No report called {name} in {out_dir}")
    return path


def load_report(out_dir: Path, name: str) -> tuple[dict, list[Finding]]:
    data = json.loads(report_path(out_dir, name).read_text(encoding="utf-8"))
    return data, [Finding.from_dict(f) for f in data.get("findings", [])]


def report_files(out_dir: Path, name: str) -> dict[str, str]:
    """Which files exist for a report, by kind: {"md": "x.md", "webm": "x.webm", ...}."""
    return {suffix[1:]: f"{name}{suffix}" for suffix in REPORT_FILES if (out_dir / f"{name}{suffix}").is_file()}


def list_reports(out_dir: Path, limit: int = 50) -> list[dict]:
    """Saved reports, newest first, with their issue counts."""
    if not out_dir.is_dir():
        return []
    paths = [p for p in out_dir.glob("*.json") if REPORT_NAME.match(p.stem)]
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    reports = []
    for path in paths[:limit]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            findings = data["findings"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        counts = {"High": 0, "Medium": 0, "Low": 0}
        for finding in findings:
            counts[finding.get("severity", "Low")] = counts.get(finding.get("severity", "Low"), 0) + 1
        reports.append({
            "name": path.stem,
            "site": data.get("site", ""),
            "audited_at": data.get("audited_at", ""),
            "issues": len(findings),
            "by_severity": counts,
            "files": report_files(out_dir, path.stem),
        })
    return reports


async def record_video(out_dir: Path, name: str, *, max_scenes: int = 8, signature: str | None = None,
                       progress: Progress | None = None):
    """Record the bug video for a saved report, next to it. Raises ValueError if nothing can be shown."""
    from .recorder import record_bug_video  # imports Playwright only when needed

    data, findings = load_report(out_dir, name)
    json_path = report_path(out_dir, name)
    return await record_bug_video(findings, data["site"], json_path.with_suffix(".webm"),
                                  total_issues=len(findings), max_scenes=max_scenes,
                                  signature=signature, progress=progress)


def summary_text(data: dict, files: dict[str, str] | None = None, out_dir: Path | None = None,
                 max_findings: int = 25) -> str:
    """A plain-text version of a report, for an AI assistant to read and explain."""
    cov = data.get("coverage", {})
    findings = data.get("findings", [])
    lines = [
        f"Bug report for {data.get('site')} ({data.get('audited_at', '')})",
        f"Checked {cov.get('pages_checked', 0)} URLs, {cov.get('browser_pages', 0)} pages in a real browser, "
        f"{cov.get('widget_pages', 0)} pages with calculators/forms, {cov.get('ai_pages_reviewed', 0)} read by AI.",
        f"{len(findings)} issues found." if findings else "No issues found.",
        "",
    ]
    for i, finding in enumerate(findings[:max_findings], 1):
        lines.append(f"{i}. [{finding['severity']}] {finding['title']}")
        lines.append(f"   {finding['detail']}")
        for url in finding.get("urls", [])[:3]:
            lines.append(f"   Page: {url}")
        if len(finding.get("urls", [])) > 3:
            lines.append(f"   …and {len(finding['urls']) - 3} more pages")
        for item in finding.get("evidence", [])[:3]:
            lines.append(f"   Evidence: {item}")
        lines.append("")
    if len(findings) > max_findings:
        lines.append(f"…and {len(findings) - max_findings} more issues in the full report.")
    for key in ("limit_note", "browser_note", "ai_note"):
        if data.get(key):
            lines.append(f"Note: {data[key]}")
    for note in data.get("widget_notes", []):
        lines.append(f"Note: {note}")
    if files:
        folder = f" in {out_dir}" if out_dir else ""
        lines.append(f"Files{folder}: " + ", ".join(files.values()))
    return "\n".join(lines).strip()
