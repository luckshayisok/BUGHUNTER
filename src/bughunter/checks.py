"""Turn a crawl into findings. Pure functions: no network access here."""

from __future__ import annotations

from collections import defaultdict

from .content import check_placeholder_text, check_visible_code
from .crawler import CrawlResult, Page, normalize_url, site_key
from .models import CheckOutcome, Demo, Finding, Severity
from .visibility import HIDDEN, HIDDEN_DETAIL, OPENABLE, OPENABLE_LABEL, VISIBLE, link_state, linking_pages

SLOW_PAGE_MS = 3000
# Sites often answer automated checks with these even when the link works for people.
UNVERIFIABLE_STATUSES = {401, 403, 405, 406, 429, 999}


def run_crawl_checks(result: CrawlResult) -> list[CheckOutcome]:
    return [
        check_broken_pages(result),
        check_missing_page_handling(result),
        check_sitemap(result),
        check_https_redirect(result),
        check_mixed_content(result),
        check_titles(result),
        check_slow_pages(result),
        check_external_links(result),
        check_visible_code(result),
        check_placeholder_text(result),
    ]


def _fetched(result: CrawlResult) -> list[Page]:
    """Pages whose reply says something about the page. A 429 or a bot-protection challenge doesn't."""
    return [p for p in result.pages.values() if p.fetched and not p.unverified]


def _tries(page: Page) -> str:
    return "1 try" if page.tries == 1 else f"{page.tries} tries"


def _where_linked(page: Page, result: CrawlResult) -> str:
    refs = sorted(page.linked_from)
    if not refs:
        return "listed in the sitemap" if page.in_sitemap else "found during the crawl"
    first = "the homepage" if result.root_url in page.linked_from else refs[0]
    more = f" and {len(refs) - 1} other page(s)" if len(refs) > 1 else ""
    return f"linked from {first}{more}"


def _broken_link_demos(page, result: CrawlResult) -> list[Demo]:
    """Outline the link on the page that has it, then open where it goes."""
    sources = linking_pages(page, result)
    source = next((url for url in sources if url in result.views
                   and result.views[url].link_state(page.url) == VISIBLE), sources[0])
    return [
        Demo(source, "This link is on the page, so visitors click it…", link=page.url),
        Demo(page.url, f"…and it leads to a {page.status} error page."),
    ]


def check_broken_pages(result: CrawlResult) -> CheckOutcome:
    fetched = _fetched(result)
    broken = [p for p in fetched if p.broken]
    client_errors = [p for p in broken if p.status is not None and 400 <= p.status < 500]
    states = {p.url: link_state(p, result) for p in client_errors if p.linked_from}
    linked = [p for p in client_errors if p.linked_from and states[p.url] != HIDDEN]
    linked.sort(key=lambda p: states[p.url] == OPENABLE)  # the video shows the first one, so it must be on screen
    hidden = [p for p in client_errors if states.get(p.url) == HIDDEN]
    sitemap_only = [p for p in client_errors if not p.linked_from and p.in_sitemap]
    server_errors = [p for p in broken if p.status is not None and p.status >= 500]
    unreachable = [p for p in broken if p.status is None]

    findings: list[Finding] = []
    if linked:
        prominent = any(result.root_url in p.linked_from or len(p.linked_from) >= 3 for p in linked)
        findings.append(Finding(
            "broken-links",
            Severity.HIGH if prominent else Severity.MEDIUM,
            f"Broken internal links ({len(linked)})",
            "Visitors who click these links land on an error page. Fix the link, or redirect the old address "
            "to the page that replaced it.",
            urls=[p.url for p in linked],
            evidence=[f"{p.url} -> {p.status}, {_where_linked(p, result)}"
                      + (OPENABLE_LABEL if states[p.url] == OPENABLE else "") for p in linked],
            demos=_broken_link_demos(linked[0], result) if states[linked[0].url] != OPENABLE else [],
        ))
    if hidden:
        def seen_on(p: Page) -> str:
            n = sum(url in result.views for url in p.linked_from)
            return f"hidden on every linking page that was opened ({n} of {len(p.linked_from)})"

        findings.append(Finding(
            "hidden-broken-links", Severity.LOW,
            f"Broken internal links hidden from visitors ({len(hidden)})",
            f"{HIDDEN_DETAIL} Search engines still follow these links to error pages. Delete the leftover "
            "section or fix the links.",
            urls=[p.url for p in hidden],
            evidence=[f"{p.url} -> {p.status}, {_where_linked(p, result)}; {seen_on(p)}" for p in hidden],
        ))
    if sitemap_only:
        findings.append(Finding(
            "sitemap-dead-urls",
            Severity.MEDIUM,
            f"The sitemap lists pages that don't exist ({len(sitemap_only)})",
            "Search engines are told to index these addresses, but they return errors. Remove them from the "
            "sitemap or restore the pages.",
            urls=[p.url for p in sitemap_only],
            evidence=[f"{p.url} -> {p.status}" for p in sitemap_only],
        ))
    if server_errors:
        findings.append(Finding(
            "server-errors",
            Severity.HIGH,
            f"Pages that crash with a server error ({len(server_errors)})",
            "These pages return a 5xx error: the server failed while building them. Check the server logs "
            "for these URLs.",
            urls=[p.url for p in server_errors],
            evidence=[f"{p.url} -> {p.status} on {_tries(p)}, {_where_linked(p, result)}" for p in server_errors],
            demos=[Demo(server_errors[0].url, f"This page crashes with a {server_errors[0].status} server error.")],
        ))
    if unreachable:
        findings.append(Finding(
            "unreachable-pages",
            Severity.MEDIUM,
            f"Pages that could not be loaded at all ({len(unreachable)})",
            "The request failed before any response arrived (timeout, dropped connection or redirect loop).",
            urls=[p.url for p in unreachable],
            evidence=[f"{p.url} -> {p.error} ({_tries(p)})" for p in unreachable],
        ))

    note = None if findings else f"All {len(fetched)} internal URLs that were checked load without errors."
    return CheckOutcome("broken-pages", findings, note)


def check_missing_page_handling(result: CrawlResult) -> CheckOutcome:
    probe = result.missing_page_probe
    if probe is None or probe.status is None:
        return CheckOutcome("missing-pages", [], None)

    home = result.home
    home_title = (home.title or "").strip().lower() if home else ""
    finding: Finding | None = None
    redirected_home = probe.final_url is not None and normalize_url(probe.final_url) == result.root_url

    if probe.status < 400 and redirected_home:
        finding = Finding(
            "soft-404", Severity.MEDIUM,
            "Missing pages silently redirect to the homepage",
            "A mistyped or outdated link takes people to the homepage with no explanation, and search engines "
            "treat it as a soft 404. Show a real 404 page with a way back instead.",
            urls=[probe.url], evidence=[f"{probe.url} -> {probe.status} at {probe.final_url}"],
        )
    elif probe.status < 400:
        finding = Finding(
            "soft-404", Severity.HIGH,
            "Missing pages return 200 OK (soft 404)",
            "Any made-up address on this site loads as a normal page. Search engines can index endless junk "
            "URLs, and broken links are invisible in monitoring. Return a 404 status for unknown paths.",
            urls=[probe.url], evidence=[f"{probe.url} -> {probe.status}, title: {probe.title!r}"],
        )
    elif probe.status not in (404, 410):
        finding = Finding(
            "missing-page-status", Severity.LOW,
            f"Missing pages return {probe.status} instead of 404",
            "Unknown addresses should return 404 (or 410) so browsers, crawlers and monitoring understand them.",
            urls=[probe.url], evidence=[f"{probe.url} -> {probe.status}"],
        )
    elif not _says_not_found(probe.title):
        same_as_home = home_title and (probe.title or "").strip().lower() == home_title
        finding = Finding(
            "404-title", Severity.LOW,
            "The 404 page uses the homepage's title" if same_as_home
            else "The 404 page's title doesn't say the page is missing",
            "The status code is right, but the browser tab and search snippets show "
            f"{probe.title!r}, so people don't realise the page is missing. Give the 404 page its own "
            "title, like 'Page not found'.",
            urls=[probe.url], evidence=[f"{probe.url} -> {probe.status}, title: {probe.title!r}"],
        )

    if finding:
        return CheckOutcome("missing-pages", [finding])
    return CheckOutcome("missing-pages", [], "Missing pages correctly return a 404 with their own title.")


NOT_FOUND_WORDS = ("404", "not found", "doesn't exist", "does not exist", "no longer", "missing", "error", "oops")


def _says_not_found(title: str | None) -> bool:
    text = (title or "").lower()
    return any(word in text for word in NOT_FOUND_WORDS)


def check_sitemap(result: CrawlResult) -> CheckOutcome:
    findings: list[Finding] = []
    if not result.sitemaps_read and not result.sitemap_errors and not result.sitemap_unverified:
        findings.append(Finding(
            "no-sitemap", Severity.LOW,
            "No XML sitemap found",
            "Neither robots.txt nor /sitemap.xml points to a sitemap, so search engines must discover every "
            "page by following links.",
        ))
    if result.sitemap_errors:
        findings.append(Finding(
            "sitemap-errors", Severity.MEDIUM,
            f"Sitemap files that fail to load or parse ({len(result.sitemap_errors)})",
            "robots.txt or a sitemap index points to these files, but search engines can't read them.",
            evidence=result.sitemap_errors,
        ))
    redirecting = [p for p in _fetched(result) if p.in_sitemap and p.redirects and not p.broken]
    if redirecting:
        findings.append(Finding(
            "sitemap-redirects", Severity.LOW,
            f"The sitemap lists URLs that redirect ({len(redirecting)})",
            "A sitemap should list final addresses only. Each redirect wastes crawl budget and can split "
            "search ranking between two URLs. List the destination URL instead.",
            urls=[p.url for p in redirecting],
            evidence=[" ; ".join(p.redirects) for p in redirecting],
        ))

    note = None
    if not findings and result.sitemaps_read and not result.sitemap_unverified:
        note = (f"{len(result.sitemaps_read)} sitemap file(s) list {len(result.sitemap_urls)} URLs, and every "
                "one that was checked loads directly.")
    return CheckOutcome("sitemap", findings, note)


def check_https_redirect(result: CrawlResult) -> CheckOutcome:
    probe = result.http_probe
    if probe is None or probe.status is None or probe.final_url is None:
        return CheckOutcome("https", [], None)
    if probe.final_url.startswith("http://") and probe.status < 400:
        return CheckOutcome("https", [Finding(
            "no-https-redirect", Severity.MEDIUM,
            "The plain http:// address doesn't redirect to https://",
            "People who type or follow an http:// link use an unencrypted connection. Add a permanent "
            "redirect from http:// to https://.",
            urls=[probe.url], evidence=[f"{probe.url} -> {probe.status} at {probe.final_url}"],
        )])
    return CheckOutcome("https", [], "The http:// address redirects to https://.")


def check_mixed_content(result: CrawlResult) -> CheckOutcome:
    pages = [p for p in _fetched(result) if p.insecure_resources]
    if not pages:
        return CheckOutcome("mixed-content", [], "No https page loads files over insecure http://.")
    return CheckOutcome("mixed-content", [Finding(
        "mixed-content", Severity.MEDIUM,
        f"Secure pages load files over insecure http:// ({len(pages)} pages)",
        "Browsers block or warn about http:// images, scripts and styles on https pages, so these files "
        "may be missing for visitors. Switch them to https://.",
        urls=[p.url for p in pages],
        evidence=[f"{p.url} loads {', '.join(p.insecure_resources[:3])}" for p in pages],
    )])


def check_titles(result: CrawlResult) -> CheckOutcome:
    # One entry per final address, so redirects don't count as duplicates.
    unique: dict[str, Page] = {}
    for p in _fetched(result):
        if p.broken or not p.is_html:
            continue
        final = normalize_url(p.final_url or p.url) or p.url
        if site_key(final) == site_key(result.root_url):
            unique.setdefault(final, p)

    findings: list[Finding] = []
    missing = [url for url, p in unique.items() if not p.title]
    if missing:
        findings.append(Finding(
            "missing-titles", Severity.LOW,
            f"Pages without a title ({len(missing)})",
            "The browser tab and search results show the bare URL for these pages.",
            urls=missing,
        ))

    groups: dict[str, list[str]] = defaultdict(list)
    for url, p in unique.items():
        if p.title:
            groups[" ".join(p.title.split()).lower()].append(url)
    duplicates = sorted((urls for urls in groups.values() if len(urls) >= 2), key=len, reverse=True)
    if duplicates:
        largest = len(duplicates[0])
        widespread = largest >= 5 and largest > len(unique) / 2
        findings.append(Finding(
            "duplicate-titles", Severity.MEDIUM if widespread else Severity.LOW,
            f"Different pages share the same title ({len(duplicates)} group{'s' if len(duplicates) != 1 else ''})",
            "Search results and browser tabs can't tell these pages apart. Give each page a title that "
            "describes its own content.",
            urls=[u for urls in duplicates for u in urls],
            evidence=[f"{unique[urls[0]].title!r} is used by {len(urls)} pages, e.g. {', '.join(urls[:3])}"
                      for urls in duplicates],
        ))

    note = None if findings else f"All {len(unique)} pages have their own title."
    return CheckOutcome("titles", findings, note)


def check_slow_pages(result: CrawlResult) -> CheckOutcome:
    slow = sorted(
        (p for p in _fetched(result) if not p.broken and p.is_html and p.elapsed_ms > SLOW_PAGE_MS),
        key=lambda p: p.elapsed_ms, reverse=True,
    )
    if not slow:
        return CheckOutcome("slow-pages", [], f"Every page's HTML arrived in under {SLOW_PAGE_MS // 1000} seconds.")
    return CheckOutcome("slow-pages", [Finding(
        "slow-pages", Severity.LOW,
        f"Pages whose HTML takes over {SLOW_PAGE_MS // 1000} seconds to arrive ({len(slow)})",
        "The server is slow to respond on these pages, before any images or scripts even load. Look at "
        "caching and slow database queries.",
        urls=[p.url for p in slow],
        evidence=[f"{p.url} -> {p.elapsed_ms / 1000:.1f}s" for p in slow],
    )])


def check_external_links(result: CrawlResult) -> CheckOutcome:
    checked = [s for s in result.external.values() if s.checked]
    if not checked:
        return CheckOutcome("external-links", [], None)

    broken = []
    unverifiable = 0
    app_shells = 0
    for link in checked:
        if link.app_shell:
            app_shells += 1  # 404 from the server, but the web app draws its own page in a browser
        elif link.status in UNVERIFIABLE_STATUSES:
            unverifiable += 1  # e.g. LinkedIn answers bots with 999
        elif link.status in (404, 410) or (link.status is not None and 500 <= link.status < 600):
            broken.append(link)
        elif link.status is None and link.error and "timed out" not in link.error:
            broken.append(link)  # domain gone or refusing connections
        elif link.status is None:
            unverifiable += 1

    blocked_note = f" ({unverifiable} couldn't be verified because the site blocks automated checks)" if unverifiable else ""
    if app_shells:
        blocked_note += (f" ({app_shells} answered 404 but load a web app that shows its own page in a browser, "
                         "so they weren't counted as broken)")
    if not broken:
        return CheckOutcome("external-links", [], f"{len(checked)} links to other websites were checked and none are broken{blocked_note}.")

    def describe(link) -> str:
        outcome = link.status if link.status is not None else link.error
        refs = sorted(link.linked_from)
        where = "the homepage" if result.root_url in link.linked_from else refs[0]
        more = f" and {len(refs) - 1} other page(s)" if len(refs) > 1 else ""
        return f"{link.url} -> {outcome}, linked from {where}{more}"

    return CheckOutcome("external-links", [Finding(
        "broken-external-links", Severity.MEDIUM,
        f"Broken links to other websites ({len(broken)})",
        "These outbound links lead to missing pages or dead sites. Update or remove them.",
        urls=sorted({ref for link in broken for ref in link.linked_from}),
        evidence=[describe(link) for link in broken],
    )])
