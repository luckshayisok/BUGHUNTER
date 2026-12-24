"""Crawl a fake site with known bugs (no network) and make sure each one is reported."""

import asyncio

import httpx

from bughunter.checks import run_crawl_checks
from bughunter.crawler import Crawler
from bughunter.models import Severity

HOME_TITLE = "Example | Home"
APP_SHELL = ('<!doctype html><html><head><title>Example App</title><script nonce="{n}" src="/app.js"></script>'
             '</head><body><div id="root"></div></body></html>')


def page(title: str, body: str = "") -> httpx.Response:
    html = f"<html><head><title>{title}</title></head><body>{body}</body></html>"
    return httpx.Response(200, html=html)


def fake_site(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    host, path = request.url.host, request.url.path

    if host == "ext.test":
        return httpx.Response(404)
    if host == "app.test":  # a single-page app: every route gets the same page, unknown ones with a 404
        nonce = "a1" if path == "/" else "b2"
        return httpx.Response(200 if path == "/" else 404, html=APP_SHELL.format(n=nonce))
    if host == "blocked.test":
        return httpx.Response(403)
    if host == "linkedin.test":
        return httpx.Response(999)  # how LinkedIn answers bots
    if url == "http://example.test/":
        return page(HOME_TITLE)  # plain http does NOT redirect to https: a bug
    if path == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nDisallow: /private\nSitemap: https://example.test/sitemap.xml\n")
    if path == "/sitemap.xml":
        xml = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://example.test/a</loc></url>
          <url><loc>https://example.test/Old</loc></url>
          <url><loc>https://example.test/gone</loc></url>
          <url><loc>https://example.test/private/secret</loc></url>
        </urlset>"""
        return httpx.Response(200, text=xml, headers={"content-type": "application/xml"})
    if path == "/":
        return page(HOME_TITLE, '<a href="/a">A</a><a href="/missing">broken</a>'
                                '<a href="https://ext.test/x">ext</a><a href="https://blocked.test/">blocked</a>'
                                '<a href="https://linkedin.test/in/founder">founder</a>'
                                '<a href="https://app.test/login">log in</a>'
                                '<img src="http://cdn.test/pic.png">')
    if path == "/a":
        return page("Page A", '<a href="/">home</a><a href="/crash">crash</a>')
    if path == "/Old":
        return httpx.Response(301, headers={"location": "https://example.test/old"})
    if path == "/old":
        return page("Old page")
    if path == "/crash":
        return httpx.Response(500)
    if path.startswith("/private"):
        raise AssertionError("robots.txt disallows /private; the crawler must not fetch it")
    if path.startswith("/bughunter-missing-"):
        return page(HOME_TITLE)  # unknown paths answer 200: a soft 404
    return httpx.Response(404, html="<title>Not found</title>")


def crawl():
    crawler = Crawler("https://example.test", delay=0, recheck_waits=(0, 0), transport=httpx.MockTransport(fake_site))
    return asyncio.run(crawler.run())


def findings_by_check(result):
    return {f.check: f for outcome in run_crawl_checks(result) for f in outcome.findings}


def test_crawl_respects_robots_and_reads_sitemap():
    result = crawl()
    assert result.root_url == "https://example.test/"
    assert "https://example.test/private/secret" in result.robots_blocked
    assert "https://example.test/private/secret" not in result.pages
    assert result.sitemaps_read == ["https://example.test/sitemap.xml"]
    assert result.pages["https://example.test/a"].in_sitemap
    assert "https://example.test/" in result.pages["https://example.test/missing"].linked_from


def test_each_planted_bug_is_found():
    found = findings_by_check(crawl())

    assert found["broken-links"].severity == Severity.HIGH  # linked from the homepage
    assert found["broken-links"].urls == ["https://example.test/missing"]
    assert found["sitemap-dead-urls"].urls == ["https://example.test/gone"]
    assert found["server-errors"].urls == ["https://example.test/crash"]
    assert found["sitemap-redirects"].urls == ["https://example.test/Old"]
    assert found["soft-404"].severity == Severity.HIGH
    assert found["no-https-redirect"].severity == Severity.MEDIUM
    assert found["mixed-content"].urls == ["https://example.test/"]
    assert "ext.test" in found["broken-external-links"].evidence[0]
    # A 403, LinkedIn's 999, or a web app's own 404 is "couldn't verify", not "broken".
    evidence = found["broken-external-links"].evidence
    assert len(evidence) == 1
    assert not any(host in line for line in evidence for host in ("blocked.test", "linkedin.test", "app.test"))


def test_app_shell_is_told_apart_from_a_real_404():
    from bughunter.crawler import is_app_shell

    shell = APP_SHELL.format(n="x")
    assert is_app_shell(APP_SHELL.format(n="y"), shell)  # same page, different nonce
    assert is_app_shell('<html><body><div id="app"></div><script src="/m.js"></script></body></html>',
                        '<html><body><div id="app"> </div><script src="/other.js"></script></body></html>')
    not_found = "<html><head><title>404</title></head><body><h1>Page not found</h1>" + "<p>Sorry.</p>" * 3 + "</body></html>"
    assert not is_app_shell(not_found, shell)
    assert not is_app_shell("<html><body><main>" + "Real article text. " * 40 + "</main></body></html>", shell)


def test_generic_404_title_is_reported():
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/bughunter-missing-"):
            return httpx.Response(404, html="<title>Explore Example | Simplifying Things</title>")
        if request.url.path == "/":
            return page(HOME_TITLE)
        return httpx.Response(404)

    result = asyncio.run(Crawler("https://example.test", delay=0, transport=httpx.MockTransport(site)).run())
    finding = findings_by_check(result)["404-title"]
    assert finding.title == "The 404 page's title doesn't say the page is missing"


def test_page_limit_is_respected():
    crawler = Crawler("https://example.test", delay=0, max_pages=2, transport=httpx.MockTransport(fake_site))
    result = asyncio.run(crawler.run())
    assert len(result.pages) == 2
    assert result.not_crawled > 0


def streamed_title_page(title: str) -> str:
    """A Next.js-style page: an empty <head>, ~60 KB of body, then the <title> streamed in at the end."""
    filler = "".join(f'<div class="row"><a href="/">Item {i}</a><p>{"lorem ipsum " * 8}</p></div>' for i in range(500))
    assert len(filler) > 56_000
    return (f'<!doctype html><html><head><meta charset="utf-8"></head><body><main>{filler}</main>'
            f'<div hidden><title>{title}</title><meta name="description" content="x"></div></body></html>')


def test_title_streamed_late_in_body_is_found():
    from bughunter.crawler import extract_page_info

    html = streamed_title_page("1Password employees | Kello")
    assert html.index("<title>") > 56_000
    assert extract_page_info(html, "https://late.test/").title == "1Password employees | Kello"


def test_title_missing_only_on_first_load_is_not_reported():
    # kello.ai, 22 Dec 2026: pages sent once without their streamed <title> had it on the next load.
    loads: dict[str, int] = {}

    def site(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        loads[path] = loads.get(path, 0) + 1
        if path in ("/robots.txt", "/sitemap.xml") or path.startswith("/bughunter-missing-"):
            return httpx.Response(404)
        if path == "/":
            return httpx.Response(200, html=streamed_title_page("Home").replace(
                "<main>", '<main><a href="/companies/1password">1P</a><a href="/untitled">U</a>'))
        if path == "/companies/1password":
            if loads[path] == 1:  # the busy first answer: the page without its streamed metadata
                return httpx.Response(200, html=streamed_title_page("x").replace("<title>x</title>", ""))
            return httpx.Response(200, html=streamed_title_page("1Password employees | Kello"))
        if path == "/untitled":
            return httpx.Response(200, html="<html><head></head><body><p>No title, ever.</p></body></html>")
        return httpx.Response(404)

    crawler = Crawler("https://late.test", delay=0, max_external=0, render="never",
                      transport=httpx.MockTransport(site))
    result = asyncio.run(crawler.run())

    assert result.pages["https://late.test/companies/1password"].title == "1Password employees | Kello"
    assert findings_by_check(result)["missing-titles"].urls == ["https://late.test/untitled"]


def test_malformed_link_is_reported_instead_of_crashing_the_audit():
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return page("Home", '<a href="https://ext.test: https://other.test/x">typo</a>')
        return httpx.Response(404)

    crawler = Crawler("https://typo.test", delay=0, render="never", transport=httpx.MockTransport(site))
    found = findings_by_check(asyncio.run(crawler.run()))
    assert "malformed address" in found["broken-external-links"].evidence[0]


def test_error_that_clears_on_a_later_try_is_not_reported():
    # Seen on a real site: nine pages answered 503 during the audit and 200 soon after.
    loads: dict[str, int] = {}

    def site(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        loads[path] = loads.get(path, 0) + 1
        if path == "/":
            return page("Home", "".join(f'<a href="/{p}">x</a>' for p in ("busy", "slow", "down", "dropped", "gone")))
        if path == "/busy":  # fine on the second try, and only then does it show its own links
            return httpx.Response(503) if loads[path] == 1 else page("Busy", '<a href="/behind">b</a>')
        if path == "/behind":  # found by a retry, so it needs retries of its own
            return httpx.Response(503) if loads[path] == 1 else page("Behind")
        if path == "/slow":  # fine only on the third try
            return httpx.Response(502) if loads[path] < 3 else page("Slow")
        if path == "/dropped":
            if loads[path] == 1:
                raise httpx.ReadTimeout("slow", request=request)
            return page("Dropped")
        if path == "/down":
            return httpx.Response(500)
        return httpx.Response(404)

    crawler = Crawler("https://busy.test", delay=0, recheck_waits=(0, 0), render="never",
                      transport=httpx.MockTransport(site))
    result = asyncio.run(crawler.run())
    found = findings_by_check(result)

    assert found["server-errors"].urls == ["https://busy.test/down"]
    assert "500 on 3 tries" in found["server-errors"].evidence[0]
    assert "unreachable-pages" not in found
    for name in ("busy", "behind", "slow", "dropped"):
        assert result.pages[f"https://busy.test/{name}"].title == name.title()
    assert loads["/down"] == 3
    assert loads["/gone"] == 1  # a 404 is a clear answer, so it isn't asked for again


def test_rechecking_stops_when_the_time_for_it_is_up():
    loads: dict[str, int] = {}

    def site(request: httpx.Request) -> httpx.Response:
        loads[request.url.path] = loads.get(request.url.path, 0) + 1
        if request.url.path == "/":
            return page("Home", '<a href="/down">x</a>')
        return httpx.Response(500 if request.url.path == "/down" else 404)

    crawler = Crawler("https://down.test", delay=0, recheck_waits=(0, 0), recheck_limit=0, render="never",
                      transport=httpx.MockTransport(site))
    found = findings_by_check(asyncio.run(crawler.run()))
    assert loads["/down"] == 1
    assert "500 on 1 try" in found["server-errors"].evidence[0]
