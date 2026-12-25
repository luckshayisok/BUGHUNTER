"""A site that limits the audit (429, Cloudflare challenges and decoys) must not be reported as broken."""

import asyncio
import functools
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from bughunter import crawler as crawler_module
from bughunter.audit import run_audit
from bughunter.browser_checks import browser_findings, run_browser_checks
from bughunter.checks import run_crawl_checks
from bughunter.crawler import CrawlError, Crawler, RateLimiter, extract_page_info
from bughunter.limits import is_limit_reply, retry_after_seconds
from bughunter.report import to_json, to_markdown
from bughunter.widgets import run_widget_tests

SITE = "https://busy.test"
VIEWPORT = '<meta name="viewport" content="width=device-width">'


@pytest.fixture(autouse=True)
def no_slowdown(monkeypatch):
    monkeypatch.setattr(crawler_module, "SLOWED_DELAY", 0)


def page(title: str, body: str = "") -> httpx.Response:
    return httpx.Response(200, html=f"<html><head><title>{title}</title></head><body>{body}</body></html>")


def links(n: int) -> str:
    return "".join(f'<a href="/p{i}">Page {i}</a>' for i in range(n))


class Site:
    """Serves / with links to /p0.../pN; `reply(path, nth load)` can answer a request differently."""

    def __init__(self, reply, n=20):
        self.reply, self.n = reply, n
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.asked.append(path)
        special = self.reply(path, self.asked.count(path))
        if special is not None:
            return special
        if path == "/":
            return page("Home", links(self.n))
        if path.startswith("/p"):
            return page(f"Title {path}")
        return httpx.Response(404, html="<title>Not found</title>")


def crawl(site, **options):
    options = {"delay": 0, "recheck_waits": (0, 0), "render": "never", "max_external": 0, **options}
    return asyncio.run(Crawler(SITE, transport=httpx.MockTransport(site), **options).run())


def found(result):
    return {f.check: f for outcome in run_crawl_checks(result) for f in outcome.findings}


def test_crawl_stops_when_429s_continue_and_reports_none_of_them():
    site = Site(lambda path, nth: httpx.Response(429) if path.startswith("/p") else None, n=119)
    result = crawl(site)

    assert not {"broken-links", "server-errors", "unreachable-pages"} & found(result).keys()
    assert result.limit_stopped
    assert len(site.asked) < 30  # not 119: a few parallel requests per round, then it gives up
    assert len(result.unverified) == 119
    assert "119 of the 120 pages" in result.limit_note and "partial" in result.limit_note
    assert result.missing_page_probe.status is None  # not asked after stopping, so "missing pages return 429" can't appear


def test_429s_that_clear_up_are_asked_for_again_and_the_real_404_is_kept():
    def reply(path, nth):
        if path in ("/p1", "/p2") and nth == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(404) if path == "/p3" else None

    result = crawl(Site(reply), concurrency=1)
    assert not result.limit_stopped and not result.unverified
    assert result.pages[f"{SITE}/p1"].title == "Title /p1"
    assert found(result)["broken-links"].urls == [f"{SITE}/p3"]
    assert "every page it had found was then checked" in result.limit_note


def test_retry_after_is_honoured():
    loop_times: list[tuple[float, str]] = []

    def reply(path, nth):
        loop_times.append((asyncio.get_running_loop().time(), path))
        return httpx.Response(429, headers={"retry-after": "1"}) if path == "/p0" and nth == 1 else None

    result = crawl(Site(reply), concurrency=1)
    limited_at = next(t for t, path in loop_times if path == "/p0")
    after = [t for t, _ in loop_times if t > limited_at]
    assert min(after) - limited_at >= 0.9  # nothing at all was requested during the pause
    assert not result.unverified


def test_a_very_long_retry_after_stops_the_crawl_at_once():
    site = Site(lambda path, nth: httpx.Response(429, headers={"retry-after": "3600"}) if path == "/p0" else None)
    result = crawl(site, concurrency=1)
    assert result.limit_stopped and site.asked.count("/p0") == 1 and "/p1" not in site.asked


def test_requests_get_slower_each_time_the_site_objects(monkeypatch):
    monkeypatch.setattr(crawler_module, "SLOWED_DELAY", 0.01)
    crawler = Crawler(SITE, delay=0, recheck_waits=(0,))
    crawler.limiter = RateLimiter(0)
    intervals = []
    for started in (1e12, 1e12, 1e12, 1e12):  # each sent after the previous pause
        crawler._slow_down({}, started)
        intervals.append(crawler.limiter.interval)
    assert intervals == [0.01, 0.02, 0.04, 0.04]
    assert crawler.limit_stopped


def test_parallel_replies_count_as_one_objection():
    crawler = Crawler(SITE, delay=0, recheck_waits=(5,))
    crawler.limiter = RateLimiter(0)
    for _ in range(6):
        crawler._slow_down({}, 0.0)
    assert crawler.limit_rounds == 1 and crawler.limit_replies == 6 and not crawler.limit_stopped


def test_a_limited_sitemap_and_probe_are_not_bugs():
    def reply(path, nth):
        if path == "/sitemap.xml" or path.startswith("/bughunter-missing-"):
            return httpx.Response(429)
        return None

    checks = found(crawl(Site(reply)))
    assert not {"no-sitemap", "sitemap-errors", "missing-page-status", "404-title"} & checks.keys()


def test_unreadable_robots_rules_stop_the_crawl():
    site = Site(lambda path, nth: httpx.Response(429) if path == "/robots.txt" else None)
    assert crawl(site).limit_stopped
    assert not any(path.startswith("/p") for path in site.asked)


def test_a_failure_seen_once_before_stopping_is_not_reported():
    def reply(path, nth):
        if path == "/p0":
            return httpx.Response(503)
        return httpx.Response(429) if path.startswith("/p") else None

    result = crawl(Site(reply), concurrency=1)
    assert result.limit_stopped
    assert "server-errors" not in found(result)


def test_bot_protection_challenge_is_not_a_broken_page():
    def reply(path, nth):
        if path == "/p0":
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, html="<title>Just a moment...</title>")
        return httpx.Response(403) if path == "/p1" else None

    result = crawl(Site(reply))
    assert found(result)["broken-links"].urls == [f"{SITE}/p1"]  # an ordinary 403 is still reported
    assert [p.url for p in result.unverified] == [f"{SITE}/p0"]


def test_file_links_answering_429_are_not_broken():
    def reply(path, nth):
        if path == "/":
            return page("Home", '<a href="/brochure.pdf">PDF</a>')
        return httpx.Response(429) if path == "/brochure.pdf" else None

    assert "broken-links" not in found(crawl(Site(reply)))


def test_site_that_limits_the_very_first_page_says_so():
    with pytest.raises(CrawlError, match="limiting automated visits"):
        crawl(Site(lambda path, nth: httpx.Response(429)))


def test_cloudflare_addresses_are_never_crawled():
    def reply(path, nth):
        assert "/cdn-cgi/" not in path
        if path == "/":
            return page("Home", '<a href="/cdn-cgi/content?id=decoy">x</a><a href="/CDN-CGI/l/email-protection#1">mail</a>'
                                '<a href="https://other.test/cdn-cgi/trace">y</a><a href="/p1">real</a>')
        if path == "/sitemap.xml":
            return httpx.Response(200, text='<urlset><url><loc>https://busy.test/cdn-cgi/content?id=2</loc></url></urlset>')
        return None

    result = crawl(Site(reply), max_external=10)
    assert set(result.pages) == {f"{SITE}/", f"{SITE}/p1"}
    assert not result.external and result.limit_note is None


def test_ordinary_addresses_mentioning_cdn_cgi_are_kept():
    info = extract_page_info('<a href="/blog/what-is-cdn-cgi">a</a><a href="/p?ref=/cdn-cgi/x">b</a>', SITE)
    assert len(info.links) == 2


def test_reading_the_headers():
    assert retry_after_seconds({"retry-after": "30"}) == 30
    assert retry_after_seconds({}) is None and retry_after_seconds({"retry-after": "soon"}) is None
    soon = datetime.now(timezone.utc) + timedelta(seconds=60)
    assert 50 < retry_after_seconds({"retry-after": format_datetime(soon, usegmt=True)}) <= 60
    assert is_limit_reply(429, {}) and is_limit_reply(403, {"cf-mitigated": "challenge"})
    assert not is_limit_reply(403, {}) and not is_limit_reply(503, {})


# ------------------------------------------------- in a real browser, against a local server


@pytest.fixture
def limited_server():
    """Pages load, except /limited (429) and /style-limited, whose stylesheet is limited."""
    asked: list[str] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            asked.append(self.path)
            bodies = {
                "/": f'<title>Home</title>{VIEWPORT}<a href="/limited">a</a>',
                "/ok": f"<title>Fine</title>{VIEWPORT}<p>ok</p>",
                "/style-limited": f'<title>Styled</title>{VIEWPORT}<link rel="stylesheet" href="/limited.css"><p>x</p>',
            }
            body = bodies.get(self.path)
            status = 429 if "limited" in self.path and body is None else 200 if body else 404
            data = (body or "<title>Error</title><p>Too many requests</p>").encode()
            self.send_response(status)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(data)))
            if status == 429:
                self.send_header("retry-after", "0")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", asked
    server.shutdown()


def test_browser_checks_ignore_a_limited_page_and_stop_at_the_second(limited_server):
    base, asked = limited_server
    urls = [base + path for path in ("/limited", "/ok", "/style-limited", "/")]
    reports = asyncio.run(run_browser_checks(urls, limit_wait=0))
    assert [r.url for r in reports] == urls[:3]
    assert [r.limited is not None for r in reports] == [True, False, True]
    # The 429 page has no viewport tag and "fails" to load; neither says anything about the site.
    findings = {f.check for o in browser_findings(reports, "127.0.0.1") for f in o.findings}
    assert not {"no-viewport-meta", "browser-load-failures", "broken-files"} & findings


@pytest.mark.parametrize("limited_path", ["/api", "/menu"])  # data of an inner page, then of the homepage
def test_javascript_page_is_read_again_if_the_site_limits_its_data(limited_path):
    asked: list[str] = []
    shell = """<title>App</title><div id="root"></div><script>
      const root = document.getElementById('root'), text = 'Clear loan terms. '.repeat(20);
      if (location.pathname === '/') fetch('/menu').then((r) => r.ok ? r.text() : 'Something went wrong. ')
        .then((t) => { root.innerHTML = t + '<p>' + text + '</p>'; });
      else fetch('/api').then((r) => r.ok ? r.text() : 'Something went wrong. '.repeat(20))
        .then((t) => { document.title = 'Rates'; root.innerHTML = '<p>' + t + '</p>'; });
    </script>"""

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            body = {"/": shell, "/rates": shell, "/api": "Rates start at 8%. " * 20,
                    "/menu": '<a href="/rates">Rates</a>'}.get(self.path)
            limited = self.path == limited_path and asked.count(limited_path) == 1
            self.send_response(429 if limited else 200 if body else 404)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "").encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        result = asyncio.run(Crawler(base, delay=0, max_external=0, recheck_waits=(0, 0)).run())
    finally:
        server.shutdown()
    rates = result.pages[base + "rates"]
    assert "Rates start at 8%" in rates.text and "went wrong" not in rates.text
    assert result.limit_replies == 1 and not result.unverified


def test_calculator_checks_stop_at_a_limited_page(limited_server):
    base, asked = limited_server
    reports = asyncio.run(run_widget_tests([base + "/style-limited", base + "/ok"]))
    assert [r.error for r in reports] == ["the site limited the audit"]
    assert "/ok" not in asked


def test_report_says_plainly_that_coverage_is_partial(limited_server, monkeypatch):
    base, asked = limited_server
    monkeypatch.setattr("bughunter.audit.Crawler", functools.partial(Crawler, recheck_waits=(0, 0)))
    monkeypatch.setattr(crawler_module, "LIMIT_ROUNDS", 2)
    report = asyncio.run(run_audit(base, delay=0, check_external=False))

    text = to_markdown(report)
    assert text.index("The site limited this audit") < text.index("## Summary")
    assert "coverage is partial" in text and "429" not in text
    assert "Browser checks were skipped because the site was limiting the audit" in text
    assert report.browser_urls == [] and report.widget_urls == []
    assert '"stopped_early_by_site": true' in to_json(report)
