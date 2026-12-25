"""Command line: bughunter audit https://example.com"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .crawler import CrawlError
from .models import Finding
from .service import AI_CHOICES, audit_and_save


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
    audit.add_argument("--no-render", action="store_true",
                       help="never read pages in a browser, even if the site builds them with JavaScript")
    audit.add_argument("--concurrency", type=int, default=4, help="parallel requests (default 4)")
    audit.add_argument("--delay", type=float, default=0.25,
                       help="minimum seconds between requests, to stay polite (default 0.25)")
    audit.add_argument("--out", default="reports", help="folder for the reports (default ./reports)")
    audit.add_argument("--ai", default="auto", choices=AI_CHOICES,
                       help="AI provider for content review. auto = groq if GROQ_API_KEY is set, else none")
    audit.add_argument("--ai-model", help="model name (default depends on the provider)")
    audit.add_argument("--ai-base-url", help="custom OpenAI-compatible endpoint, e.g. http://my-spark:8000/v1")
    audit.add_argument("--ai-pages", type=int, default=20, help="most pages the AI reads (default 20)")
    _video_args(audit, flag=True)

    video = commands.add_parser("video", help="Record a bug video from a saved JSON report")
    video.add_argument("report", help="a JSON report written by 'bughunter audit'")
    _video_args(video, flag=False)

    mcp = commands.add_parser("mcp", help="Run as an MCP server over stdio, so Claude can audit sites")
    mcp.add_argument("--out", help="folder for the reports (default: bughunter-reports in your home folder)")

    serve = commands.add_parser("serve", help="Open a local web page for running audits")
    serve.add_argument("--port", type=int, default=8787, help="port on 127.0.0.1 (default 8787)")
    serve.add_argument("--out", default="reports", help="folder for the reports (default ./reports)")
    serve.add_argument("--no-open", action="store_true", help="don't open the page in a browser")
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


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # ₹, →, emoji in page text

    args = _build_parser().parse_args(argv)

    def progress(message: str) -> None:
        print(f"  {message}", file=sys.stderr, flush=True)

    if args.command == "video":
        return _video_main(args, progress)
    if args.command == "mcp":
        from .mcp_server import run  # needs the optional "mcp" extra

        run(Path(args.out) if args.out else None)
        return 0
    if args.command == "serve":
        from .webui import serve

        serve(Path(args.out), port=args.port, open_browser=not args.no_open)
        return 0

    try:
        saved = asyncio.run(audit_and_save(
            args.url,
            Path(args.out),
            ai=args.ai,
            ai_model=args.ai_model,
            ai_base_url=args.ai_base_url,
            max_pages=args.max_pages,
            browser_pages=args.browser_pages,
            widget_pages=args.widget_pages,
            check_external=not args.no_external,
            concurrency=args.concurrency,
            delay=args.delay,
            render="never" if args.no_render else "auto",
            ai_pages=args.ai_pages,
            progress=progress,
        ))
    except CrawlError as exc:
        print(f"Audit failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Audit cancelled.", file=sys.stderr)
        return 130

    report, md_path, json_path = saved.report, saved.md_path, saved.json_path
    findings = report.findings
    print(f"\n{report.site}: {len(findings)} issues found")
    for i, finding in enumerate(findings[:8], 1):
        print(f"  {i}. [{finding.severity.label}] {finding.title}")
    if len(findings) > 8:
        print(f"  …and {len(findings) - 8} more")
    if report.crawl.limit_note:
        print(f"  Note: {report.crawl.limit_note}")
    if report.browser_note:
        print(f"  Note: {report.browser_note}")
    if report.ai_note:
        print(f"  Note: {report.ai_note}")
    if report.ai_model:
        print(f"  AI: {report.ai_model}, {len(report.ai_pages)} pages, {report.ai_tokens:,} tokens")
    print(f"\nReport: {md_path}\nJSON:   {json_path}")
    if args.video:
        return _record(findings, report.site, json_path.with_suffix(".webm"), len(findings), args, progress)
    return 0
