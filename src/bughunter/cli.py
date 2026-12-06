"""Command line: bughunter audit https://example.com"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .audit import run_audit
from .crawler import CrawlError
from .llm import PRESETS, LLMConfig, LLMError
from .models import Finding
from .report import to_json, to_markdown


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bughunter", description="Find real bugs on a website.")
    commands = parser.add_subparsers(dest="command", required=True)

    audit = commands.add_parser("audit", help="Audit a website and write a ranked bug report")
    audit.add_argument("url", help="Website to audit, e.g. https://example.com")
    audit.add_argument("--max-pages", type=int, default=300, help="most internal URLs to check (default 300)")
    audit.add_argument("--browser-pages", type=int, default=6,
                       help="pages to open in a real browser; 0 skips browser checks (default 6)")
    audit.add_argument("--widget-pages", type=int, default=4,
                       help="pages whose calculators and forms get edge-case tests; 0 skips them (default 4)")
    audit.add_argument("--no-external", action="store_true", help="don't check links to other websites")
    audit.add_argument("--concurrency", type=int, default=4, help="parallel requests (default 4)")
    audit.add_argument("--delay", type=float, default=0.25,
                       help="minimum seconds between requests, to stay polite (default 0.25)")
    audit.add_argument("--out", default="reports", help="folder for the reports (default ./reports)")
    audit.add_argument("--ai", default="auto", choices=["auto", "none", *PRESETS],
                       help="AI provider for content review. auto = groq if GROQ_API_KEY is set, else none")
    audit.add_argument("--ai-model", help="model name (default depends on the provider)")
    audit.add_argument("--ai-base-url", help="custom OpenAI-compatible endpoint, e.g. http://my-spark:8000/v1")
    audit.add_argument("--ai-pages", type=int, default=20, help="most pages the AI reads (default 20)")
    _video_args(audit, flag=True)

    video = commands.add_parser("video", help="Record a bug video from a saved JSON report")
    video.add_argument("report", help="a JSON report written by 'bughunter audit'")
    _video_args(video, flag=False)
    return parser


def _video_args(parser: argparse.ArgumentParser, flag: bool) -> None:
    if flag:
        parser.add_argument("--video", action="store_true",
                            help="also record a short video showing each bug, with captions")
    parser.add_argument("--video-scenes", type=int, default=8, help="most bug scenes in the video (default 8)")
    parser.add_argument("--signature", help="a line for the last card, e.g. 'Found by Asha · asha@example.com'")


def _record(findings: list[Finding], site: str, out_path: Path, total: int, args, progress) -> int:
    from .recorder import record_bug_video

    try:
        video = asyncio.run(record_bug_video(findings, site, out_path, total_issues=total,
                                             max_scenes=args.video_scenes, signature=args.signature,
                                             progress=progress))
    except ValueError as exc:
        print(f"No video: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # e.g. Chromium not installed
        first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        print(f"Video recording failed: {first}", file=sys.stderr)
        return 1
    print(f"Video:  {video.mp4_path or video.path}  ({len(video.shown)} scenes)")
    print(f"Subs:   {video.srt_path}")
    for line in video.skipped:
        print(f"  Not shown: {line}")
    return 0


def _video_main(args, progress) -> int:
    path = Path(args.report)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        findings = [Finding.from_dict(f) for f in data["findings"]]
    except (OSError, ValueError, KeyError) as exc:
        print(f"Can't read {path}: {exc}", file=sys.stderr)
        return 2
    return _record(findings, data["site"], path.with_suffix(".webm"), len(findings), args, progress)


def _ai_config(args) -> tuple[LLMConfig | None, str | None]:
    """Returns (config, note explaining why AI review is off)."""
    provider = args.ai
    if provider == "auto":
        if os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        else:
            return None, "AI review was skipped: set GROQ_API_KEY (or pass --ai ollama) to turn it on."
    if provider == "none":
        return None, "AI review was turned off (--ai none)."
    try:
        return LLMConfig.from_preset(provider, model=args.ai_model, base_url=args.ai_base_url), None
    except LLMError as exc:
        return None, f"AI review was skipped: {exc}"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # ₹, →, emoji in page text

    args = _build_parser().parse_args(argv)

    def progress(message: str) -> None:
        print(f"  {message}", file=sys.stderr, flush=True)

    if args.command == "video":
        return _video_main(args, progress)

    ai_config, ai_skip_note = _ai_config(args)
    if ai_skip_note:
        progress(ai_skip_note)

    try:
        report = asyncio.run(run_audit(
            args.url,
            max_pages=args.max_pages,
            browser_pages=args.browser_pages,
            widget_pages=args.widget_pages,
            check_external=not args.no_external,
            concurrency=args.concurrency,
            delay=args.delay,
            ai=ai_config,
            ai_pages=args.ai_pages,
            progress=progress,
        ))
        if ai_skip_note and not report.ai_note:
            report.ai_note = ai_skip_note
    except CrawlError as exc:
        print(f"Audit failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Audit cancelled.", file=sys.stderr)
        return 130

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{report.site}-{report.started_at:%Y%m%d-%H%M}"
    md_path = out_dir / f"{stem}.md"
    json_path = out_dir / f"{stem}.json"
    md_path.write_text(to_markdown(report), encoding="utf-8")
    json_path.write_text(to_json(report), encoding="utf-8")

    findings = report.findings
    print(f"\n{report.site}: {len(findings)} issues found")
    for i, finding in enumerate(findings[:8], 1):
        print(f"  {i}. [{finding.severity.label}] {finding.title}")
    if len(findings) > 8:
        print(f"  …and {len(findings) - 8} more")
    if report.browser_note:
        print(f"  Note: {report.browser_note}")
    if report.ai_note:
        print(f"  Note: {report.ai_note}")
    if report.ai_model:
        print(f"  AI: {report.ai_model}, {len(report.ai_pages)} pages, {report.ai_tokens:,} tokens")
    print(f"\nReport: {md_path}\nJSON:   {json_path}")
    if args.video:
        return _record(findings, report.site, out_dir / f"{stem}.webm", len(findings), args, progress)
    return 0
