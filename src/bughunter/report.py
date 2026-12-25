"""Render an audit as a Markdown report (for people) and JSON (for tools)."""

from __future__ import annotations

import json

from .audit import AuditReport
from .models import Severity

MAX_LIST_ITEMS = 10


def _duration(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def _capped(items: list[str], render) -> list[str]:
    lines = [f"- {render(item)}" for item in items[:MAX_LIST_ITEMS]]
    if len(items) > MAX_LIST_ITEMS:
        lines.append(f"- …and {len(items) - MAX_LIST_ITEMS} more (see the JSON report)")
    return lines


def coverage(report: AuditReport) -> dict:
    crawl = report.crawl
    external = list(crawl.external.values())
    return {
        "pages_checked": len(crawl.pages) - len(crawl.unverified),
        "pages_not_verified": len(crawl.unverified),
        "limited_by_site": crawl.limit_replies > 0 or report.browser_limited,
        "stopped_early_by_site": crawl.limit_stopped,
        "pages_not_checked_due_to_limit": crawl.not_crawled,
        "pages_rendered": crawl.rendered_pages,
        "sitemap_files": len(crawl.sitemaps_read),
        "sitemap_urls": len(crawl.sitemap_urls),
        "blocked_by_robots_txt": len(crawl.robots_blocked),
        "external_links_found": len(external),
        "external_links_checked": sum(1 for link in external if link.checked),
        "visibility_pages": len(crawl.views),
        "browser_pages": len(report.browser_urls),
        "widget_pages": len(report.widget_urls),
        "widget_fields_tested": report.widget_fields_tested,
        "widget_requests_blocked": report.widget_requests_blocked,
        "ai_model": report.ai_model,
        "ai_pages_reviewed": len(report.ai_pages),
        "ai_calls": report.ai_calls,
        "ai_tokens": report.ai_tokens,
        "ai_unverified_quotes_dropped": report.ai_dropped_quotes,
        "duration_s": round(report.duration_s, 1),
    }


def to_markdown(report: AuditReport) -> str:
    cov = coverage(report)
    findings = report.findings
    out: list[str] = [
        f"# Website bug report: {report.site}",
        "",
        f"Audited {report.started_at:%d %b %Y, %H:%M} · {cov['pages_checked']} URLs checked · "
        f"{cov['browser_pages']} pages tested in a real browser · {cov['ai_pages_reviewed']} read by AI · "
        f"took {_duration(report.duration_s)}",
        "",
    ]
    limits = [report.crawl.limit_note, report.browser_note if report.browser_limited else None]
    if any(limits):
        out += [f"> **Note:** {' '.join(filter(None, limits))}", ""]
    out += ["## Summary", ""]

    if findings:
        counts = {s: sum(1 for f in findings if f.severity == s) for s in Severity}
        out += ["| Severity | Issues |", "|---|---|"]
        out += [f"| {s.label} | {counts[s]} |" for s in sorted(Severity, reverse=True)]
        out += ["", f"**{len(findings)} issues found.** Most important first:", ""]
        out += [f"{i}. **[{f.severity.label}]** {f.title}" for i, f in enumerate(findings, 1)]
    else:
        out.append("No issues found by the automated checks.")
    out.append("")

    if findings:
        out += ["## Issues", ""]
        for i, f in enumerate(findings, 1):
            out += [f"### {i}. [{f.severity.label}] {f.title}", "", f.detail, ""]
            if f.evidence:
                out += ["**Evidence:**", ""] + _capped(f.evidence, _code) + [""]
            elif f.urls:
                out += [f"**Affected pages ({len(f.urls)}):**", ""] + _capped(f.urls, str) + [""]

    if report.passed:
        out += ["## What checked out", ""] + [f"- {note}" for note in report.passed] + [""]

    out += ["## Coverage and limits", ""]
    out.append(f"- Checked {cov['pages_checked']} internal URLs from {cov['sitemap_files']} sitemap file(s) "
               f"({cov['sitemap_urls']} URLs listed) and links found on the pages.")
    if cov["pages_rendered"]:
        out.append(f"- The site builds its pages with JavaScript, so {cov['pages_rendered']} pages were read in "
                   "Chromium after their scripts ran (links, titles and text as visitors see them).")
    if cov["pages_not_verified"]:
        out.append(f"- {cov['pages_not_verified']} more URLs were found but couldn't be checked, because the site "
                   "(or the one they redirect to) limits automated visits.")
    if crawl_note := report.crawl.render_note:
        out.append(f"- {crawl_note}")
    if cov["pages_not_checked_due_to_limit"]:
        out.append(f"- {cov['pages_not_checked_due_to_limit']} more URLs were found but not checked because of "
                   "the page limit (raise it with --max-pages).")
    if cov["blocked_by_robots_txt"]:
        out.append(f"- {cov['blocked_by_robots_txt']} URLs were skipped because robots.txt asks crawlers not to visit them.")
    if cov["external_links_found"]:
        out.append(f"- Checked {cov['external_links_checked']} of {cov['external_links_found']} links to other websites.")
    if cov["visibility_pages"]:
        out.append(f"- Opened {cov['visibility_pages']} pages with broken links or placeholder text at desktop and "
                   "phone width, to see whether visitors can see them.")
    if report.browser_urls:
        out.append(f"- Opened {len(report.browser_urls)} pages in Chromium, on desktop (1366px) and a phone (375px):")
        out += [f"  - {url}" for url in report.browser_urls]
    if report.browser_note:
        out.append(f"- {report.browser_note}")
    if report.widget_urls:
        out.append(f"- Tested calculators and forms on {len(report.widget_urls)} pages: "
                   f"{report.widget_fields_tested} number fields got edge-case values (0, negative, empty, letters, "
                   "huge). Nothing was clicked or submitted, personal fields were never touched, and "
                   f"{report.widget_requests_blocked} non-GET requests the pages tried to send were blocked.")
        out += [f"  - {url}" for url in report.widget_urls]
    for note in report.widget_notes:
        out.append(f"- {note}")
    if report.ai_model:
        out.append(f"- AI review ({report.ai_model}) read {len(report.ai_pages)} pages in {report.ai_calls} calls "
                   f"using {report.ai_tokens:,} tokens.")
        if report.ai_dropped_quotes:
            out.append(f"  - {report.ai_dropped_quotes} AI claims were thrown away because their quote "
                       "wasn't actually on the page.")
        for failure in report.ai_failed[:5]:
            out.append(f"  - Could not review {failure}")
    if report.ai_note:
        out.append(f"- {report.ai_note}")
    out.append("- Not tested: submitting forms, logins, checkout and anything behind a sign-in. "
               "This tool never clicks, presses keys or submits anything.")
    out.append("")
    return "\n".join(out)


def to_json(report: AuditReport) -> str:
    return json.dumps(
        {
            "site": report.site,
            "root_url": report.root_url,
            "audited_at": report.started_at.isoformat(timespec="seconds"),
            "coverage": coverage(report),
            "limit_note": report.crawl.limit_note,
            "findings": [f.to_dict() for f in report.findings],
            "passed": report.passed,
            "browser_pages": report.browser_urls,
            "browser_note": report.browser_note,
            "widget_pages": report.widget_urls,
            "widget_notes": report.widget_notes,
            "ai_pages": report.ai_pages,
            "ai_note": report.ai_note,
        },
        indent=2,
        ensure_ascii=False,
    )
