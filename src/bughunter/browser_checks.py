"""Open pages in a real Chromium browser.

Desktop visit: uncaught JavaScript errors, console errors and warnings, files
that fail to load. Mobile visit (375px phone): sideways scrolling, a missing
viewport tag, and fixed bars that cover the screen. Pages are only loaded and
measured; nothing is clicked, typed or submitted.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Callable

from .crawler import RECHECK_WAITS, site_key
from .limits import LIMIT_ERROR, MAX_RETRY_AFTER_S, is_limit_reply, retry_after_seconds
from .models import CheckOutcome, Finding, Severity

DESKTOP = {"viewport": {"width": 1366, "height": 768}}
MOBILE = {"viewport": {"width": 375, "height": 812}, "is_mobile": True, "has_touch": True, "device_scale_factor": 2}
NAV_TIMEOUT_MS = 30_000
IDLE_TIMEOUT_MS = 8_000
# Chrome reports unused preloads about 3 seconds after the load event, so the
# desktop visit (which listens to the console) waits longer than the mobile one.
DESKTOP_SETTLE_MS = 3_500
MOBILE_SETTLE_MS = 1_500
LAYOUT_LIMIT_S = 20
# Third-party failures caused by our headless browser itself, not by the site.
HEADLESS_NOISE = ("ERR_BLOCKED_BY_ORB", "ERR_BLOCKED_BY_CLIENT")
PRELOAD_RE = re.compile(r"The resource (\S+) was preloaded using link preload but not used")
OVERLAY_LOW = 0.18
OVERLAY_MEDIUM = 0.30

# Runs inside the page on the mobile visit.
LAYOUT_JS = r"""
() => {
  const doc = document.documentElement;
  const W = doc.clientWidth, H = window.innerHeight;
  const visible = (s) => s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05;
  const describe = (el) => {
    let d = el.tagName.toLowerCase();
    if (el.id) d += '#' + el.id;
    const cls = typeof el.className === 'string' ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 2) : [];
    if (cls.length) d += '.' + cls.join('.');
    return d;
  };
  const all = Array.from(document.body ? document.body.querySelectorAll('*') : []);

  // Sideways scrolling: only real if the document itself is wider than the screen.
  const offenders = [];
  if (doc.scrollWidth > W + 1) {
    for (const el of all) {
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.right <= W + 1) continue;
      const s = getComputedStyle(el);
      if (s.position === 'fixed' || !visible(s)) continue;
      offenders.push({ element: describe(el), right: Math.round(r.right), width: Math.round(r.width) });
    }
    offenders.sort((a, b) => b.right - a.right);
  }

  // Fixed or sticky bars at least half the screen wide, excluding full-screen menus and modals.
  const overlays = [], spans = [];
  for (const el of all) {
    const s = getComputedStyle(el);
    if ((s.position !== 'fixed' && s.position !== 'sticky') || !visible(s)) continue;
    const r = el.getBoundingClientRect();
    const top = Math.max(0, r.top), bottom = Math.min(H, r.bottom), h = bottom - top;
    if (h < 8 || h > H * 0.9 || r.width < W * 0.5 || r.right <= 0 || r.left >= W) continue;
    spans.push([top, bottom]);
    overlays.push({ element: describe(el), top: Math.round(top), height: Math.round(h) });
  }
  spans.sort((a, b) => a[0] - b[0]);
  let covered = 0, start = null, end = null;
  for (const [s, e] of spans) {
    if (end === null || s > end) { if (end !== null) covered += end - start; start = s; end = e; }
    else end = Math.max(end, e);
  }
  if (end !== null) covered += end - start;

  return {
    width: W, height: H, scrollWidth: doc.scrollWidth,
    hasViewportMeta: !!document.querySelector('meta[name="viewport"]'),
    offenders: offenders.slice(0, 5), overlays,
    coveredFraction: H ? covered / H : 0,
  };
}
"""


@dataclass
class BrowserPageReport:
    url: str
    nav_error: str | None = None
    console: list[tuple[str, str]] = field(default_factory=list)  # (type, text)
    page_errors: list[str] = field(default_factory=list)
    bad_responses: list[tuple[int, str]] = field(default_factory=list)  # (status, file URL)
    failed_requests: list[tuple[str, str]] = field(default_factory=list)  # (file URL, reason)
    layout: dict | None = None
    layout_error: str | None = None
    limited: dict | None = None  # headers of a reply that limited the audit; the page may be incomplete, so ignore it


async def run_browser_checks(urls: list[str], progress: Callable[[str], None] | None = None,
                             limit_wait: float = RECHECK_WAITS[0]) -> list[BrowserPageReport]:
    """Open each page twice. If the site limits the audit, wait once; if it happens again, stop."""
    from playwright.async_api import async_playwright

    reports: list[BrowserPageReport] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            desktop = await browser.new_context(**DESKTOP)
            mobile = await browser.new_context(**MOBILE)
            for i, url in enumerate(urls, 1):
                if progress:
                    progress(f"Browser check {i}/{len(urls)}: {url}")
                report = BrowserPageReport(url)
                await _desktop_visit(desktop, report)
                if report.limited is None:
                    await _mobile_visit(mobile, report)
                reports.append(report)
                if report.limited is not None and i < len(urls):
                    asked = retry_after_seconds(report.limited)
                    wait = limit_wait if asked is None else asked
                    if wait > MAX_RETRY_AFTER_S or sum(r.limited is not None for r in reports) > 1:
                        break
                    if progress:
                        progress(f"The site is limiting the audit; waiting {wait:g}s")
                    await asyncio.sleep(wait)
        finally:
            await browser.close()
    return reports


async def _load(page, url: str, settle_ms: int) -> str | None:
    """Navigate and let the page settle. Returns an error message, or None on success."""
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    try:
        response = await page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
    except PlaywrightError as exc:
        return str(exc).strip().splitlines()[0][:200]
    if response is not None and is_limit_reply(response.status, response.headers):
        return LIMIT_ERROR  # what loaded is the "too many requests" or challenge page, not this one
    with suppress(PlaywrightTimeout):
        await page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
    await page.wait_for_timeout(settle_ms)
    return None


class PageStuck(Exception):
    """Work on a page ran past its time limit."""


async def with_time_limit(page, work, limit_s: float):
    """Await work on a page, but close the page and raise PageStuck if it takes too long.

    Playwright has no timeout for evaluate() or content(), so a page whose JavaScript never stops
    running would hang the audit. Closing the page is what frees those calls; cancelling alone isn't
    enough, because cleanup code that talks to the page would hang again.
    """
    task = asyncio.ensure_future(work)
    try:
        await asyncio.wait({task}, timeout=limit_s)
        if task.done():
            return task.result()
    finally:
        if not task.done():
            with suppress(Exception):
                await page.close()
            task.cancel()
            await asyncio.wait({task}, timeout=5)
            if task.done() and not task.cancelled():
                task.exception()  # already explained by the time limit
    raise PageStuck(f"not finished after {limit_s:g} seconds, so it was stopped; the page may have frozen")


def watch_for_limits(page, report) -> None:
    """Set report.limited if the site limits the page, or any file of its own that the page needs."""

    def on_response(resp) -> None:
        if is_limit_reply(resp.status, resp.headers) and site_key(resp.url) == site_key(report.url):
            report.limited = report.limited or resp.headers

    page.on("response", on_response)


async def _desktop_visit(context, report: BrowserPageReport) -> None:
    page = await context.new_page()

    def on_console(msg) -> None:
        if msg.type in ("error", "warning"):
            report.console.append((msg.type, msg.text))

    def on_response(resp) -> None:
        if resp.status >= 400 and not is_limit_reply(resp.status, resp.headers):
            req = resp.request
            if req.is_navigation_request() and req.frame == page.main_frame:
                return  # the page itself; the crawl already reports its status
            report.bad_responses.append((resp.status, resp.url))

    def on_request_failed(req) -> None:
        report.failed_requests.append((req.url, req.failure or "failed"))

    page.on("console", on_console)
    page.on("pageerror", lambda exc: report.page_errors.append(getattr(exc, "message", None) or str(exc)))
    page.on("response", on_response)
    watch_for_limits(page, report)
    page.on("requestfailed", on_request_failed)
    try:
        report.nav_error = await _load(page, report.url, DESKTOP_SETTLE_MS)
    finally:
        await page.close()


async def _mobile_visit(context, report: BrowserPageReport) -> None:
    from playwright.async_api import Error as PlaywrightError

    page = await context.new_page()
    watch_for_limits(page, report)
    try:
        error = await _load(page, report.url, MOBILE_SETTLE_MS)
        if error:
            report.layout_error = error
            return
        report.layout = await with_time_limit(page, page.evaluate(LAYOUT_JS), LAYOUT_LIMIT_S)
    except (PlaywrightError, PageStuck) as exc:
        report.layout_error = str(exc).strip().splitlines()[0][:200]
    finally:
        await page.close()


# ------------------------------------------------------------------ findings


def _short(text: str, limit: int = 220) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _grouped_evidence(groups: dict[str, set[str]], total_pages: int) -> list[str]:
    ordered = sorted(groups.items(), key=lambda item: -len(item[1]))
    return [f"{msg} (on {len(pages)} of {total_pages} pages)" for msg, pages in ordered]


def _pages_in(groups: dict[str, set[str]]) -> list[str]:
    return sorted({url for pages in groups.values() for url in pages})


def browser_findings(reports: list[BrowserPageReport], site: str) -> list[CheckOutcome]:
    reports = [r for r in reports if r.limited is None]
    n = len(reports)
    if n == 0:
        return []

    js_errors: dict[str, set[str]] = defaultdict(set)
    console_errors: dict[str, set[str]] = defaultdict(set)
    preload_warnings: dict[str, set[str]] = defaultdict(set)
    other_warnings: dict[str, set[str]] = defaultdict(set)
    own_files: dict[str, set[str]] = defaultdict(set)  # "status url" -> pages
    other_files: dict[str, set[str]] = defaultdict(set)
    load_failures: list[str] = []
    overflow: list[str] = []
    no_viewport: list[str] = []
    overlays: list[tuple[float, str, str]] = []

    for r in reports:
        if r.nav_error:
            load_failures.append(f"{r.url} -> {r.nav_error}")
        for err in r.page_errors:
            js_errors[_short(err)].add(r.url)
        for kind, text in r.console:
            if text.startswith("Failed to load resource"):
                continue  # the network listeners report these with the file URL
            key = _short(text)
            preloaded = PRELOAD_RE.search(text)
            if kind == "error":
                console_errors[key].add(r.url)
            elif preloaded:
                preload_warnings[preloaded.group(1)].add(r.url)  # just the file; the message is boilerplate
            else:
                other_warnings[key].add(r.url)
        for status, url in r.bad_responses:
            bucket = own_files if site_key(url) == site else other_files
            bucket[f"{url} -> {status}"].add(r.url)
        for url, reason in r.failed_requests:
            if "ERR_ABORTED" in reason:
                continue  # cancelled by the page itself (navigation, lazy loading), not a bug
            own = site_key(url) == site
            if not own and any(noise in reason for noise in HEADLESS_NOISE):
                continue  # e.g. a tracking pixel refusing a headless browser
            bucket = own_files if own else other_files
            bucket[f"{url} -> {reason}"].add(r.url)

        layout = r.layout
        if layout:
            if layout["scrollWidth"] > layout["width"] + 1:
                widest = layout["offenders"][0] if layout["offenders"] else None
                culprit = f"; widest element: {widest['element']} reaches {widest['right']}px" if widest else ""
                overflow.append(f"{r.url} is {layout['scrollWidth']}px wide on a {layout['width']}px screen{culprit}")
            if not layout["hasViewportMeta"]:
                no_viewport.append(r.url)
            fraction = layout["coveredFraction"]
            if fraction >= OVERLAY_LOW:
                bars = ", ".join(f"{o['element']} ({o['height']}px)" for o in layout["overlays"][:4])
                overlays.append((fraction, r.url, f"{r.url}: {fraction:.0%} covered by {bars}"))

    outcomes: list[CheckOutcome] = []

    def outcome(name: str, findings: list[Finding], note: str) -> None:
        outcomes.append(CheckOutcome(name, findings, None if findings else note))

    outcome("browser-load", [Finding(
        "browser-load-failures", Severity.MEDIUM,
        f"Pages that failed to load in a real browser ({len(load_failures)})",
        "A real browser could not finish loading these pages within 30 seconds.",
        urls=[line.split(" -> ")[0] for line in load_failures], evidence=load_failures,
    )] if load_failures else [], f"All {n} pages opened in a real browser loaded fully.")

    outcome("js-errors", [Finding(
        "js-errors", Severity.HIGH,
        f"Uncaught JavaScript errors ({len(js_errors)})",
        "Code on the page crashes while it runs. Whatever that code was meant to do (menus, forms, "
        "calculators, tracking) may silently not work for visitors.",
        urls=_pages_in(js_errors), evidence=_grouped_evidence(js_errors, n),
    )] if js_errors else [], f"No uncaught JavaScript errors on the {n} pages opened in a real browser.")

    outcome("console-errors", [Finding(
        "console-errors", Severity.MEDIUM,
        f"Errors in the browser console ({len(console_errors)})",
        "The page reports these errors itself. Each one is something the developers' code noticed going wrong.",
        urls=_pages_in(console_errors), evidence=_grouped_evidence(console_errors, n),
    )] if console_errors else [], "No errors in the browser console.")

    file_findings: list[Finding] = []
    if own_files:
        file_findings.append(Finding(
            "broken-files", Severity.MEDIUM,
            f"Images, scripts or styles on this site that fail to load ({len(own_files)})",
            "Pages request these files from the site's own server and get an error, so something on the page "
            "is missing or broken.",
            urls=_pages_in(own_files), evidence=_grouped_evidence(own_files, n),
        ))
    if other_files:
        file_findings.append(Finding(
            "broken-third-party-files", Severity.LOW,
            f"Files from other services that fail to load ({len(other_files)})",
            "Third-party files (analytics, fonts, widgets) that return errors or are blocked. Usually minor, "
            "but each failed request slows the page down.",
            urls=_pages_in(other_files), evidence=_grouped_evidence(other_files, n),
        ))
    outcome("broken-files", file_findings, "Every image, script and style the pages requested loaded successfully.")

    warning_findings: list[Finding] = []
    if preload_warnings:
        warning_findings.append(Finding(
            "unused-preloads", Severity.LOW,
            f"Files preloaded but never used ({len(preload_warnings)})",
            "The page tells the browser to download these files early, then never uses them: wasted "
            "bandwidth on every visit, which hurts most on mobile data.",
            urls=_pages_in(preload_warnings), evidence=_grouped_evidence(preload_warnings, n),
        ))
    if other_warnings:
        warning_findings.append(Finding(
            "console-warnings", Severity.LOW,
            f"Warnings in the browser console ({len(other_warnings)})",
            "Not failures yet, but often deprecated code or misconfiguration that turns into a bug later.",
            urls=_pages_in(other_warnings), evidence=_grouped_evidence(other_warnings, n),
        ))
    outcome("console-warnings", warning_findings, "No warnings in the browser console.")

    outcome("mobile-overflow", [Finding(
        "mobile-overflow", Severity.MEDIUM,
        f"Pages that scroll sideways on a phone ({len(overflow)})",
        "Something on these pages is wider than a 375px phone screen, so the whole page wobbles sideways "
        "when people scroll. Find the element below and constrain its width.",
        urls=[line.split(" is ")[0] for line in overflow], evidence=overflow,
    )] if overflow else [], "No page scrolls sideways on a 375px phone screen.")

    outcome("mobile-viewport", [Finding(
        "no-viewport-meta", Severity.MEDIUM,
        f"Pages missing the mobile viewport tag ({len(no_viewport)})",
        "Without <meta name=\"viewport\">, phones render the page as a shrunken desktop site.",
        urls=no_viewport,
    )] if no_viewport else [], "Every page has a mobile viewport tag.")

    overlays.sort(reverse=True)
    if overlays:
        worst = overlays[0][0]
        outcome("mobile-overlays", [Finding(
            "mobile-overlays", Severity.MEDIUM if worst >= OVERLAY_MEDIUM else Severity.LOW,
            f"Fixed bars cover up to {worst:.0%} of the phone screen",
            "Headers, banners and sticky bars that stay on screen leave less room for content. On a phone, "
            "consider hiding some of them on scroll or letting people dismiss them.",
            urls=[url for _, url, _ in overlays], evidence=[line for _, _, line in overlays],
        )], "")
    else:
        outcome("mobile-overlays", [], f"Fixed bars cover less than {OVERLAY_LOW:.0%} of the phone screen.")

    return outcomes
