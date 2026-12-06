"""MCP server: lets Claude (or any MCP client) audit a site and read the saved reports.

Run with `bughunter mcp`. It talks over stdin/stdout, so nothing here may print.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .crawler import CrawlError
from .service import (
    AI_CHOICES,
    ReportNotFound,
    audit_and_save,
    list_reports,
    load_report,
    record_video as record_report_video,
    report_files,
    report_path,
    summary_text,
)

DEFAULT_REPORTS_DIR = Path.home() / "bughunter-reports"

INSTRUCTIONS = """\
Bug Hunter audits a public website for real, visible bugs: broken links and pages, server errors,
JavaScript errors, raw code or placeholders shown to visitors, calculators that break on unusual
input, and (with an AI key) typos, wrong numbers and contradictions in the text.

It only reads: it never submits forms, clicks, logs in or buys anything. An audit takes a few
minutes. Every audit is saved as a report you can list and read again later. When you explain a
report, lead with the highest-severity issues and quote the evidence it gives; don't add bugs
the report doesn't contain."""


class _ProgressForwarder:
    """run_audit calls progress(message) synchronously; send each message on to the client in order."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.count = 0
        self.task: asyncio.Task | None = None

    def __call__(self, message: str) -> None:
        self.queue.put_nowait(message)

    async def _pump(self) -> None:
        while (message := await self.queue.get()) is not None:
            self.count += 1
            with contextlib.suppress(Exception):  # fails if the client didn't ask for progress; fine
                await self.ctx.report_progress(self.count, None, message)

    async def __aenter__(self) -> "_ProgressForwarder":
        self.task = asyncio.create_task(self._pump())
        return self

    async def __aexit__(self, *exc) -> None:
        self.queue.put_nowait(None)
        if self.task:
            await self.task


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def build_server(reports_dir: Path) -> MCPServer:
    reports_dir = reports_dir.expanduser().resolve()
    server = MCPServer("bughunter", title="AI Bug Hunter", instructions=INSTRUCTIONS)

    @server.tool(annotations=ToolAnnotations(title="Audit a website", read_only_hint=False,
                                             destructive_hint=False, open_world_hint=True))
    async def audit_site(url: str, ctx: Context, max_pages: int = 100, browser_pages: int = 6,
                         widget_pages: int = 4, ai: str = "auto", video: bool = False) -> str:
        """Audit a website for real bugs and return a ranked report.

        Crawls up to max_pages pages, opens browser_pages of them in a real browser, tries edge-case
        values in the calculators on widget_pages pages, and (if ai is set up) has an AI read the
        text for typos, wrong numbers and contradictions. Never submits forms or clicks anything.
        Takes a few minutes. Set video=true to also record a short captioned video of the bugs.

        Args:
            url: The site to audit, e.g. https://example.com
            max_pages: Most pages to check (1-1000).
            browser_pages: Pages to open in a real browser; 0 skips browser checks (0-30).
            widget_pages: Pages whose calculators get edge-case tests; 0 skips them (0-20).
            ai: "auto" (use Groq if GROQ_API_KEY is set), "none", or a provider name.
            video: Also record a bug video next to the report.
        """
        if ai not in AI_CHOICES:
            raise ToolError(f"ai must be one of: {', '.join(AI_CHOICES)}")
        async with _ProgressForwarder(ctx) as progress:
            try:
                saved = await audit_and_save(
                    url, reports_dir, ai=ai, progress=progress,
                    max_pages=_clamp(max_pages, 1, 1000),
                    browser_pages=_clamp(browser_pages, 0, 30),
                    widget_pages=_clamp(widget_pages, 0, 20),
                )
            except CrawlError as exc:
                raise ToolError(f"Audit failed: {exc}") from exc
            video_line = ""
            if video:
                video_line = await _record(saved.name, 8, None, progress)
        data, _ = load_report(reports_dir, saved.name)
        text = summary_text(data, report_files(reports_dir, saved.name), reports_dir)
        return f"{text}\n{video_line}".strip() + f"\nReport name: {saved.name}"

    @server.tool(annotations=ToolAnnotations(title="List saved reports", read_only_hint=True))
    def list_saved_reports(limit: int = 20) -> str:
        """List the saved bug reports, newest first, with how many issues each found."""
        reports = list_reports(reports_dir, limit=_clamp(limit, 1, 200))
        if not reports:
            return f"No reports yet in {reports_dir}. Run audit_site first."
        lines = [f"Reports in {reports_dir}:"]
        for r in reports:
            sev = r["by_severity"]
            video = " · has video" if "webm" in r["files"] or "mp4" in r["files"] else ""
            lines.append(f"- {r['name']}: {r['issues']} issues "
                         f"({sev['High']} high, {sev['Medium']} medium, {sev['Low']} low){video}")
        return "\n".join(lines)

    @server.tool(annotations=ToolAnnotations(title="Read a saved report", read_only_hint=True))
    def get_report(name: str, full: bool = False) -> str:
        """Read a saved report by name (as list_saved_reports shows it).

        Args:
            name: The report name, e.g. example.com-20261206-1847
            full: Return the complete Markdown report instead of the summary.
        """
        try:
            if full:
                return report_path(reports_dir, name, ".md").read_text(encoding="utf-8")
            data, _ = load_report(reports_dir, name)
        except ReportNotFound as exc:
            raise ToolError(str(exc)) from exc
        stem = report_path(reports_dir, name).stem
        return summary_text(data, report_files(reports_dir, stem), reports_dir)

    @server.tool(annotations=ToolAnnotations(title="Record a bug video", read_only_hint=False,
                                             destructive_hint=False, open_world_hint=True))
    async def record_video(name: str, ctx: Context, max_scenes: int = 8, signature: str | None = None) -> str:
        """Record a short captioned video that shows each bug from a saved report on the live site.

        Args:
            name: The report name, e.g. example.com-20261206-1847
            max_scenes: Most bugs to show (1-15).
            signature: A line for the closing card, e.g. "Found by Asha · asha@example.com".
        """
        async with _ProgressForwarder(ctx) as progress:
            return await _record(name, _clamp(max_scenes, 1, 15), signature, progress)

    async def _record(name: str, max_scenes: int, signature: str | None, progress) -> str:
        try:
            video = await record_report_video(reports_dir, name, max_scenes=max_scenes,
                                              signature=signature, progress=progress)
        except ReportNotFound as exc:
            raise ToolError(str(exc)) from exc
        except ValueError as exc:
            return f"No video: {exc}"
        except Exception as exc:  # e.g. Chromium not installed
            first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            raise ToolError(f"Video recording failed: {first}") from exc
        lines = [f"Video: {video.mp4_path or video.path} ({len(video.shown)} scenes)",
                 f"Subtitles: {video.srt_path}"]
        lines += [f"Not shown: {line}" for line in video.skipped]
        return "\n".join(lines)

    return server


def run(reports_dir: Path | None = None) -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is noise in the client's log
    build_server(reports_dir or DEFAULT_REPORTS_DIR).run("stdio")
