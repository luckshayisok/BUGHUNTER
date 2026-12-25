"""Run a full audit: crawl, crawl checks, browser checks, then AI review of page text."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .ai_review import run_ai_review
from .browser_checks import browser_findings, run_browser_checks
from .checks import run_crawl_checks
from .crawler import Crawler, CrawlResult, site_key
from .llm import LLMClient, LLMConfig, LLMError
from .models import CheckOutcome, Finding
from .sampling import pick_browser_pages
from .visibility import look_at_suspects
from .widgets import pick_widget_pages, run_widget_tests, widget_findings


@dataclass
class AuditReport:
    site: str
    root_url: str
    started_at: datetime
    duration_s: float
    crawl: CrawlResult
    browser_urls: list[str] = field(default_factory=list)
    browser_note: str | None = None  # why browser checks were skipped, if they were
    browser_limited: bool = False  # the site limited the audit during the browser checks
    widget_urls: list[str] = field(default_factory=list)
    widget_fields_tested: int = 0
    widget_notes: list[str] = field(default_factory=list)
    widget_requests_blocked: int = 0
    outcomes: list[CheckOutcome] = field(default_factory=list)
    ai_model: str | None = None
    ai_pages: list[str] = field(default_factory=list)
    ai_note: str | None = None
    ai_failed: list[str] = field(default_factory=list)
    ai_tokens: int = 0
    ai_calls: int = 0
    ai_dropped_quotes: int = 0

    @property
    def findings(self) -> list[Finding]:
        found = [f for o in self.outcomes for f in o.findings]
        return sorted(found, key=lambda f: (-f.severity, -f.weight))

    @property
    def passed(self) -> list[str]:
        return [o.passed_note for o in self.outcomes if not o.findings and o.passed_note]


async def run_audit(
    url: str,
    *,
    max_pages: int = 300,
    browser_pages: int = 6,
    widget_pages: int = 4,
    check_external: bool = True,
    concurrency: int = 4,
    delay: float = 0.25,
    render: str = "auto",
    ai: LLMConfig | None = None,
    ai_pages: int = 20,
    progress: Callable[[str], None] | None = None,
) -> AuditReport:
    started_at = datetime.now()
    crawler = Crawler(
        url,
        max_pages=max_pages,
        max_external=150 if check_external else 0,
        concurrency=concurrency,
        delay=delay,
        progress=progress,
        render=render,
    )
    crawl = await crawler.run()
    site_limited = crawl.limit_stopped  # then opening pages in a browser would only add to the load
    if browser_pages > 0 and not site_limited:
        await look_at_suspects(crawl, progress)
    report = AuditReport(
        site=site_key(crawl.root_url),
        root_url=crawl.root_url,
        started_at=started_at,
        duration_s=0.0,
        crawl=crawl,
        outcomes=run_crawl_checks(crawl),
    )

    if site_limited:
        report.browser_note = "Browser checks were skipped because the site was limiting the audit."
    elif browser_pages > 0:
        report.browser_urls = pick_browser_pages(crawl, browser_pages)
        try:
            browser_reports = await run_browser_checks(report.browser_urls, progress)
            report.outcomes += browser_findings(browser_reports, report.site)
            chosen = len(report.browser_urls)
            report.browser_urls = [r.url for r in browser_reports if r.limited is None]
            if len(report.browser_urls) < chosen:
                report.browser_limited = True
                report.browser_note = (f"The site limited the audit while pages were open in the browser, so only "
                                       f"{len(report.browser_urls)} of {chosen} pages were checked there, and "
                                       "calculator and form checks were skipped.")
        except Exception as exc:  # e.g. Chromium not installed; the crawl results are still useful
            first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            report.browser_note = f"Browser checks were skipped: {first_line}"
            report.browser_urls = []
    else:
        report.browser_note = "Browser checks were turned off (--browser-pages 0)."

    if widget_pages > 0 and not (report.browser_note and "skipped" in report.browser_note):
        report.widget_urls = pick_widget_pages(crawl, widget_pages)
        try:
            widget_reports = await run_widget_tests(report.widget_urls, progress)
            report.outcomes += widget_findings(widget_reports)
            report.widget_fields_tested = sum(len(r.fields_tested) for r in widget_reports)
            report.widget_requests_blocked = sum(len(r.blocked_requests) for r in widget_reports)
            for r in widget_reports:
                report.widget_notes += [f"{r.url}: {note}" for note in r.notes]
                if r.error:
                    report.widget_notes.append(f"{r.url}: could not be tested ({r.error})")
        except Exception as exc:
            first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            report.widget_notes.append(f"Calculator and form checks were skipped: {first_line}")
            report.widget_urls = []

    if ai is not None and ai_pages > 0:
        async with LLMClient(ai) as client:
            report.ai_model = client.label
            try:
                review = await run_ai_review(crawl, client, max_pages=ai_pages, progress=progress)
                report.outcomes += review.outcomes
                report.ai_pages = review.pages_reviewed
                report.ai_note = review.note
                report.ai_failed = review.failed
                report.ai_dropped_quotes = review.dropped_quotes
            except LLMError as exc:  # bad key, unknown model: keep the rest of the report
                report.ai_note = f"AI review failed: {exc}"
            report.ai_tokens = client.usage.total
            report.ai_calls = client.usage.calls

    report.duration_s = (datetime.now() - started_at).total_seconds()
    return report
