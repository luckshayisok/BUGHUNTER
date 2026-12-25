"""Polite async crawler.

Reads robots.txt and every sitemap, fetches internal pages (GET only, never
submits anything), records where each link was found, then checks links to
other websites and probes how the site handles missing pages and plain http. Sites that
build their pages with JavaScript are read through a browser (see render.py).
"""

from __future__ import annotations

import asyncio
import gzip
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Mapping
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET

from .limits import LIMIT_ERROR, MAX_RETRY_AFTER_S, SiteLimited, is_limit_reply, is_protection_url, retry_after_seconds

if TYPE_CHECKING:
    from .visibility import PageView

USER_AGENT = "AIBugHunter/0.1 (website audit tool)"
MAX_SITEMAP_FILES = 60
MAX_CRAWL_DELAY = 5.0
RECHECK_WAITS = (10.0, 30.0)  # seconds before each new try of a page that failed
RECHECK_LIMIT_S = 240.0
SLOWED_DELAY = 1.0  # seconds between requests after a site's first 429; doubled each time it says so again
LIMIT_ROUNDS = 4  # the crawl waits and slows down each time the site limits it, and stops at this one

# Paths with these endings are checked for status only, never downloaded and parsed.
FILE_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".svg", ".ico",
    ".zip", ".rar", ".gz", ".mp4", ".mov", ".webm", ".mp3", ".wav",
    ".css", ".js", ".json", ".xml", ".txt",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".apk", ".exe", ".dmg",
)
RESOURCE_TAGS = (
    ("img", "src"), ("script", "src"), ("iframe", "src"), ("source", "src"),
    ("video", "src"), ("audio", "src"), ("embed", "src"),
)
RESOURCE_LINK_RELS = {"stylesheet", "icon", "preload", "modulepreload", "manifest", "apple-touch-icon"}

ProgressFn = Callable[[str], None]


# InvalidURL (a malformed link such as "https:// https://x.com") is not an HTTPError in httpx.
REQUEST_ERRORS = (httpx.HTTPError, httpx.InvalidURL)


class CrawlError(Exception):
    """The start URL could not be opened at all."""


# ---------------------------------------------------------------- URL helpers


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Absolute http(s) URL without fragment or default port, or None if not crawlable."""
    try:
        url = url.strip()
        if base is not None:
            url = urljoin(base, url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:
        return None
    netloc = parts.netloc.lower()
    default_port = ":80" if parts.scheme == "http" else ":443"
    if netloc.endswith(default_port):
        netloc = netloc[: -len(default_port)]
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


def site_key(url_or_host: str) -> str:
    """Host without a leading www., so example.com and www.example.com count as one site."""
    host = urlsplit(url_or_host).hostname if "://" in url_or_host else url_or_host
    host = (host or "").lower()
    return host[4:] if host.startswith("www.") else host


def looks_like_file(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(FILE_EXTENSIONS)


def _dedupe(items) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ------------------------------------------------------------------- parsing


def parse_sitemap(content: bytes) -> tuple[list[str], list[str]]:
    """Return (page URLs, child sitemap URLs). Handles gzip and sitemap indexes."""
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    root = ET.fromstring(content)

    def local(tag) -> str:
        return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""

    locs: list[str] = []
    for entry in root:
        if local(entry.tag) not in ("url", "sitemap"):
            continue
        # Only the entry's own <loc>, not <image:loc> and friends nested deeper.
        for child in entry:
            if local(child.tag) == "loc" and child.text and child.text.strip():
                locs.append(child.text.strip())
    if local(root.tag) == "sitemapindex":
        return [], locs
    return locs, []


@dataclass
class PageInfo:
    title: str | None
    links: list[str]
    resources: list[str]
    text: str = ""


MAX_TEXT_CHARS = 40_000
INVISIBLE_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "head")


def visible_text(soup: BeautifulSoup) -> str:
    """The text a visitor can read, one line per block, capped in size. Mutates soup."""
    for tag in soup(INVISIBLE_TAGS):
        tag.decompose()
    lines = (" ".join(line.split()) for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)[:MAX_TEXT_CHARS]


def extract_page_info(html: str, page_url: str) -> PageInfo:
    soup = BeautifulSoup(html, "html.parser")
    base = page_url
    base_tag = soup.find("base", href=True)
    if base_tag is not None:
        base = urljoin(page_url, base_tag["href"])

    # Browsers use the first <title> anywhere in the document (frameworks that stream
    # metadata put it in <body>), but an inline <svg> can carry its own <title>.
    title_tag = next((t for t in soup.find_all("title") if t.find_parent("svg") is None), None)
    title = title_tag.get_text(" ", strip=True) if title_tag else None

    links = _dedupe(normalize_url(a["href"], base) for a in soup.find_all("a", href=True))
    links = [link for link in links if not is_protection_url(link)]

    resources: list[str | None] = []
    for tag, attr in RESOURCE_TAGS:
        for el in soup.find_all(tag):
            value = el.get(attr)
            if value:
                resources.append(normalize_url(value, base))
    for el in soup.find_all("link", href=True):
        rels = {r.lower() for r in (el.get("rel") or [])}
        if rels & RESOURCE_LINK_RELS:
            resources.append(normalize_url(el["href"], base))

    return PageInfo(title or None, links, _dedupe(resources), visible_text(soup))


# --------------------------------------------------------------- crawl state


@dataclass
class Page:
    url: str
    status: int | None = None
    final_url: str | None = None
    redirects: list[str] = field(default_factory=list)
    content_type: str = ""
    title: str | None = None
    elapsed_ms: int = 0
    error: str | None = None
    in_sitemap: bool = False
    is_home: bool = False
    fetched: bool = False
    unverified: bool = False  # the site limited the audit, so what came back says nothing about the page
    tries: int = 0  # times it was asked for; a page that failed is tried again before it is reported
    linked_from: set[str] = field(default_factory=set)
    links: list[str] = field(default_factory=list)
    insecure_resources: list[str] = field(default_factory=list)
    text: str = ""  # visible text, one line per block

    @property
    def is_html(self) -> bool:
        return "html" in self.content_type.lower()

    @property
    def may_be_temporary(self) -> bool:
        """A server error or no answer at all, which an overloaded or restarting site gives for a while,
        or a reply that only limits the audit."""
        return self.unverified or self.error is not None or (self.status is not None and self.status >= 500)

    @property
    def broken(self) -> bool:
        return self.error is not None or (self.status is not None and self.status >= 400)


@dataclass
class LinkStatus:
    """A link to another website and what happened when we checked it."""

    url: str
    status: int | None = None
    error: str | None = None
    checked: bool = False
    linked_from: set[str] = field(default_factory=set)
    # Answered 404 but served the same web-app page as the site's root: the app draws its own page in a
    # browser, so whether the link works can't be told without running it.
    app_shell: bool = False


APP_MOUNT = re.compile(r"""<(?:div|main)[^>]+id=["'](?:root|app|__next|__nuxt|main)["']|<app-root""", re.I)


def _shell_fingerprint(html: str) -> tuple[str, int, bool]:
    """(page minus whitespace and per-request nonces, length of its visible text, has an app mount point)."""
    normal = re.sub(r"\s+", " ", re.sub(r"""\snonce=["'][^"']*["']""", "", html)).strip()
    text = re.sub(r"<(script|style|noscript)\b.*?</\1>|<[^>]+>", " ", html, flags=re.S | re.I)
    return normal, len(" ".join(text.split())), bool(APP_MOUNT.search(html))


def is_app_shell(page_html: str, root_html: str) -> bool:
    """A 404 page that is really the site's single-page app, which shows its own route in a browser."""
    page, page_text, page_mount = _shell_fingerprint(page_html)
    root, root_text, root_mount = _shell_fingerprint(root_html)
    if page == root:
        return True
    return page_mount and root_mount and page_text < 300 and root_text < 300


@dataclass
class Probe:
    url: str
    status: int | None = None
    final_url: str | None = None
    title: str | None = None
    error: str | None = None


@dataclass
class CrawlResult:
    start_url: str
    root_url: str
    pages: dict[str, Page]
    sitemaps_read: list[str]
    sitemap_errors: list[str]
    sitemap_urls: list[str]
    robots_blocked: list[str]
    not_crawled: int
    external: dict[str, LinkStatus]
    external_not_checked: int
    missing_page_probe: Probe | None
    http_probe: Probe | None
    duration_s: float
    rendered_pages: int = 0  # pages read in a browser because the site builds them with JavaScript
    render_note: str | None = None  # why they couldn't be, when the site needed it
    limit_replies: int = 0  # times the site answered 429 or with a bot-protection challenge
    limit_stopped: bool = False  # the crawl gave up early because those replies went on
    sitemap_unverified: bool = False  # a sitemap couldn't be read for the same reason
    # Page URL -> which of its text and links are on screen; only for the pages visibility.py opened.
    views: dict[str, PageView] = field(default_factory=dict)

    @property
    def unverified(self) -> list[Page]:
        """Pages that were found but that the site didn't let the audit check."""
        return [p for p in self.pages.values() if p.unverified or not p.fetched]

    @property
    def limit_note(self) -> str | None:
        """What to tell the reader when the site limited the audit."""
        if not self.limit_replies:
            return None
        times = "once" if self.limit_replies == 1 else f"{self.limit_replies} times"
        note = f"The site limited this audit: it answered {times} with \"too many requests\" or a bot-protection check. "
        missed = len(self.unverified)
        if not missed and not self.limit_stopped and not self.sitemap_unverified:
            return note + "The audit slowed down, and every page it had found was then checked."
        note += "The audit slowed down" + (" and then stopped crawling" if self.limit_stopped else "") + ", so "
        if missed:
            note += f"{missed} of the {len(self.pages)} pages it found could not be checked and "
        return note + "coverage is partial. Those replies are not bugs and are not reported as broken pages."

    @property
    def home(self) -> Page | None:
        return self.pages.get(self.root_url)


class RateLimiter:
    """Spaces out request start times so the site never sees a burst."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.paused_until = 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    def pause(self, seconds: float) -> None:
        """Start no request for this long. Requests already waiting their turn wait too."""
        self.paused_until = max(self.paused_until, time.monotonic() + seconds)

    async def wait(self) -> None:
        async with self._lock:
            while (left := max(self._next, self.paused_until) - time.monotonic()) > 0:
                await asyncio.sleep(left)
            self._next = time.monotonic() + self.interval


def describe_error(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.TooManyRedirects):
        return "too many redirects (redirect loop)"
    if isinstance(exc, httpx.ConnectError):
        return f"could not connect ({exc})"[:200]
    if isinstance(exc, httpx.InvalidURL):
        return f"malformed address ({exc})"[:200]
    return f"{type(exc).__name__}: {exc}"[:200]


def _redirect_chain(resp: httpx.Response) -> list[str]:
    hops = [*resp.history, resp]
    return [f"{hops[i].status_code}: {hops[i].url} -> {hops[i + 1].url}" for i in range(len(hops) - 1)]


# ------------------------------------------------------------------- crawler


class Crawler:
    def __init__(
        self,
        start_url: str,
        *,
        max_pages: int = 300,
        max_external: int = 150,
        concurrency: int = 4,
        delay: float = 0.25,
        timeout: float = 20.0,
        progress: ProgressFn | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        render: str = "auto",
        recheck_waits: tuple[float, ...] = RECHECK_WAITS,
        recheck_limit: float = RECHECK_LIMIT_S,
    ) -> None:
        if "://" not in start_url:
            start_url = "https://" + start_url
        normalized = normalize_url(start_url)
        if normalized is None:
            raise CrawlError(f"Not a web address: {start_url}")
        self.start_url = normalized
        self.max_pages = max_pages
        self.max_external = max_external
        self.concurrency = concurrency
        self.delay = delay
        self.timeout = timeout
        self.progress = progress
        self.transport = transport

        self.root_url = self.start_url
        self.site = site_key(self.start_url)
        self.pages: dict[str, Page] = {}
        self.external: dict[str, LinkStatus] = {}
        self.robots: RobotFileParser | None = None
        self.robots_blocked: set[str] = set()
        self.skipped: set[str] = set()
        self.sitemaps_read: list[str] = []
        self.sitemap_errors: list[str] = []
        self.sitemap_urls: list[str] = []
        self.external_not_checked = 0
        self._done = 0
        # "auto": read pages in a browser when the homepage's HTML is an empty app shell; "never": don't.
        self.render = render
        self.renderer = None
        self.rendered = 0
        self.render_note: str | None = None
        self.recheck_waits = recheck_waits
        self.recheck_limit = recheck_limit
        self.limit_replies = 0
        self.limit_rounds = 0
        self.limit_stopped = False
        self.sitemap_unverified = False

    def _log(self, message: str) -> None:
        if self.progress:
            self.progress(message)

    # ---- networking

    def _is_own(self, url: str) -> bool:
        return site_key(url) == self.site

    def _limiter_for(self, url: str) -> RateLimiter:
        """Slowing down for the audited site mustn't slow down the checks of links to other websites."""
        return self.limiter if self._is_own(url) else self.other_limiter

    async def _request(self, url: str, method: str = "GET") -> tuple[httpx.Response | None, str | None, int]:
        async with self.sem:
            await self._limiter_for(url).wait()
            if self.limit_stopped and self._is_own(url):
                return None, LIMIT_ERROR, 0
            started = time.monotonic()
            try:
                resp = await self.client.request(method, url)
            except REQUEST_ERRORS as exc:
                return None, describe_error(exc), int((time.monotonic() - started) * 1000)
            self._heed_limit(resp, started)
            return resp, None, int((time.monotonic() - started) * 1000)

    async def _request_patiently(self, url: str) -> tuple[httpx.Response | None, str | None, int]:
        """Like _request, but asks once more, after the pause, if the site limited the first try.

        For the one-off requests; pages get their new tries from _recheck_failures. If the site limits
        the second try too, there is no response.
        """
        for _ in range(2):
            resp, err, ms = await self._request(url)
            if resp is None or not is_limit_reply(resp.status_code, resp.headers):
                return resp, err, ms
        return None, LIMIT_ERROR, ms

    async def _status_only(self, url: str) -> tuple[int | None, str | None, bool]:
        """(status, error, whether the site limited the audit) without downloading the body: HEAD, then a
        streamed GET if HEAD is refused."""
        resp, err, _ = await self._request(url, "HEAD")
        if resp is not None and resp.status_code < 400:
            return resp.status_code, None, is_limit_reply(resp.status_code, resp.headers)
        if self._is_own(url) and (self.limit_stopped or (
                resp is not None and is_limit_reply(resp.status_code, resp.headers))):
            return resp.status_code if resp is not None else None, err, True
        async with self.sem:
            await self._limiter_for(url).wait()
            started = time.monotonic()
            try:
                async with self.client.stream("GET", url) as streamed:
                    self._heed_limit(streamed, started)
                    return streamed.status_code, None, is_limit_reply(streamed.status_code, streamed.headers)
            except REQUEST_ERRORS as exc:
                if resp is not None:
                    return resp.status_code, None, False
                return None, describe_error(exc), False

    def _heed_limit(self, resp: httpx.Response, started: float) -> None:
        if self._is_own(str(resp.url)) and is_limit_reply(resp.status_code, resp.headers):
            self._slow_down(resp.headers, started)

    def _slow_down(self, headers: Mapping[str, str], started: float) -> None:
        """The site told the audit to back off: pause, then go slower, and stop if it keeps saying so."""
        self.limit_replies += 1
        asked = retry_after_seconds(headers)
        if self.limit_stopped:
            return
        if self.limit_rounds and started < self.limiter.paused_until:
            # Sent before the last pause began, so it doesn't show that slowing down failed.
            if asked is not None and asked <= MAX_RETRY_AFTER_S:
                self.limiter.pause(asked)
            return
        self.limit_rounds += 1
        waits = self.recheck_waits or (0.0,)
        wait = asked if asked is not None else waits[min(self.limit_rounds, len(waits)) - 1]
        if self.limit_rounds >= LIMIT_ROUNDS or wait > MAX_RETRY_AFTER_S:
            self.limit_stopped = True
            self._log("The site keeps limiting the audit, so the crawl stops here")
            return
        slower = min(max(self.limiter.interval * 2, SLOWED_DELAY), MAX_CRAWL_DELAY)
        self.limiter.interval = max(self.limiter.interval, slower)
        self.limiter.pause(wait)
        self._log(f"The site is limiting the audit; waiting {wait:g}s, then leaving "
                  f"{self.limiter.interval:g}s between requests")

    # ---- main entry point

    async def run(self) -> CrawlResult:
        started = time.monotonic()
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        async with httpx.AsyncClient(
            headers=headers,
            follow_redirects=True,
            timeout=self.timeout,
            transport=self.transport,
            limits=httpx.Limits(max_connections=self.concurrency * 2),
        ) as client:
            self.client = client
            self.limiter = RateLimiter(self.delay)
            self.other_limiter = RateLimiter(self.delay)  # for other websites
            self.sem = asyncio.Semaphore(self.concurrency)
            self.queue: asyncio.Queue[str] = asyncio.Queue()

            self._log(f"Opening {self.start_url}")
            resp, err, ms = await self._request_patiently(self.start_url)
            if resp is None and err == LIMIT_ERROR:
                raise CrawlError(f"{self.start_url} is limiting automated visits, so it could not be audited; "
                                 "try again later")
            if resp is None:
                raise CrawlError(f"Could not open {self.start_url}: {err}")
            if resp.status_code >= 400:
                raise CrawlError(f"{self.start_url} returned HTTP {resp.status_code}; the site may block automated visits")

            self.root_url = normalize_url(str(resp.url)) or self.start_url
            self.site = site_key(self.root_url)
            parts = urlsplit(self.root_url)
            origin = f"{parts.scheme}://{parts.netloc}"

            await self._load_robots(origin)
            home = Page(self.root_url, is_home=True)
            self.pages[self.root_url] = home
            try:
                await self._start_renderer_if_needed(resp)
                html = await self._html_of(resp)
                self._process(home, resp, ms, parse=True, html=html if html is not None else resp.text)  # its links go first
                home.unverified = html is None  # the site limited the browser, so read it again later

                await self._load_sitemaps(origin)

                self._log(f"Crawling up to {self.max_pages} pages")
                workers = [asyncio.create_task(self._worker()) for _ in range(self.concurrency)]
                await self.queue.join()
                await self._recheck_failures()  # before the workers stop: a page that recovers can link to new ones
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await self._recheck_missing_titles()
                self._doubt_unconfirmed_failures()
            finally:
                if self.renderer is not None:
                    await self.renderer.close()

            await self._check_external()
            missing_probe = await self._probe_missing_page(origin)
            http_probe = await self._probe_plain_http()

        return CrawlResult(
            start_url=self.start_url,
            root_url=self.root_url,
            pages=self.pages,
            sitemaps_read=self.sitemaps_read,
            sitemap_errors=self.sitemap_errors,
            sitemap_urls=self.sitemap_urls,
            robots_blocked=sorted(self.robots_blocked),
            not_crawled=len(self.skipped),
            external=self.external,
            external_not_checked=self.external_not_checked,
            missing_page_probe=missing_probe,
            http_probe=http_probe,
            duration_s=time.monotonic() - started,
            rendered_pages=self.rendered,
            render_note=self.render_note,
            limit_replies=self.limit_replies,
            limit_stopped=self.limit_stopped,
            sitemap_unverified=self.sitemap_unverified,
        )

    # ---- sites that build their pages with JavaScript

    async def _start_renderer_if_needed(self, resp: httpx.Response) -> None:
        if self.render == "never" or "html" not in resp.headers.get("content-type", ""):
            return
        from .render import Renderer, needs_rendering

        info = extract_page_info(resp.text, str(resp.url))
        internal = sum(1 for link in info.links if site_key(link) == self.site)
        if not needs_rendering(resp.text, internal, info.text):
            return
        renderer = Renderer()
        try:
            await renderer.start()
        except Exception as exc:  # e.g. Chromium not installed: carry on with the raw HTML
            first = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:150]
            self.render_note = (f"The site builds its pages with JavaScript, but they couldn't be read in a browser "
                                f"({first}), so only links in the raw HTML were followed.")
            return
        self.renderer = renderer
        self._log("The site builds its pages with JavaScript; reading them in a browser")

    async def _html_of(self, resp: httpx.Response) -> str | None:
        """The page as a visitor's browser shows it when rendering is on, else the HTML as served.
        None if the site limited the browser, so the page couldn't be read properly."""
        final = normalize_url(str(resp.url))
        if (self.renderer is None or resp.status_code >= 400 or "html" not in resp.headers.get("content-type", "")
                or final is None or site_key(final) != self.site):
            return resp.text
        await self.limiter.wait()
        if self.limit_stopped:
            return None
        started = time.monotonic()
        try:
            html = await self.renderer.html(str(resp.url))
        except SiteLimited as exc:
            self._slow_down(exc.headers, started)
            return None
        if html is None:
            return resp.text
        self.rendered += 1
        return html

    # ---- robots.txt and sitemaps

    async def _load_robots(self, origin: str) -> None:
        robots = RobotFileParser()
        robots.set_url(origin + "/robots.txt")
        resp, err, _ = await self._request_patiently(origin + "/robots.txt")
        if err == LIMIT_ERROR:
            self.limit_stopped = True  # the site's rules for crawlers can't be read, so don't crawl it
        if resp is not None and resp.status_code == 200 and "html" not in resp.headers.get("content-type", ""):
            robots.parse(resp.text.splitlines())
        else:
            robots.allow_all = True  # no usable robots.txt: everything is allowed
        robots.modified()
        self.robots = robots

        crawl_delay = robots.crawl_delay(USER_AGENT)
        if crawl_delay:
            self.limiter.interval = max(self.limiter.interval, min(float(crawl_delay), MAX_CRAWL_DELAY))
            self.other_limiter.interval = max(self.delay, min(float(crawl_delay), MAX_CRAWL_DELAY))
            self._log(f"robots.txt asks for {crawl_delay}s between requests; using {self.limiter.interval}s")

    async def _load_sitemaps(self, origin: str) -> None:
        listed = (self.robots.site_maps() if self.robots else None) or []
        todo: deque[tuple[str, bool]] = deque((url, True) for url in listed)
        if not todo:
            todo.append((origin + "/sitemap.xml", False))  # a guess; missing is not an error

        seen: set[str] = set()
        by_file: dict[str, list[str]] = {}
        while todo and len(seen) < MAX_SITEMAP_FILES:
            raw, required = todo.popleft()
            url = normalize_url(raw)
            if url is None or url in seen:
                continue
            seen.add(url)
            resp, err, _ = await self._request_patiently(url)
            if err == LIMIT_ERROR:
                self.sitemap_unverified = True
                continue
            if resp is None or resp.status_code >= 400:
                if required:
                    self.sitemap_errors.append(f"{url} -> {err or resp.status_code}")
                continue
            try:
                urls, children = parse_sitemap(resp.content)
            except Exception as exc:  # malformed XML, an HTML page, bad gzip
                if required:
                    self.sitemap_errors.append(f"{url} -> not a valid sitemap ({type(exc).__name__})")
                continue
            self.sitemaps_read.append(url)
            todo.extend((child, True) for child in children)
            if urls:
                by_file[url] = [u for u in (normalize_url(x) for x in urls) if u]

        self.sitemap_urls = _dedupe(u for urls in by_file.values() for u in urls)
        if self.sitemaps_read:
            self._log(f"Read {len(self.sitemaps_read)} sitemap file(s) listing {len(self.sitemap_urls)} URLs")

        # Round-robin across sitemap files so a page limit still samples every section.
        queues = [deque(urls) for urls in by_file.values()]
        while any(queues):
            for q in queues:
                if q:
                    url = q.popleft()
                    if site_key(url) == self.site:
                        self._enqueue(url, from_sitemap=True)

    # ---- crawling

    def _enqueue(self, url: str, referrer: str | None = None, from_sitemap: bool = False) -> None:
        if is_protection_url(url):
            return
        page = self.pages.get(url)
        if page is not None:
            if referrer:
                page.linked_from.add(referrer)
            if from_sitemap:
                page.in_sitemap = True
            return
        if len(self.pages) >= self.max_pages:
            self.skipped.add(url)
            return
        if self.robots is not None and not self.robots.can_fetch(USER_AGENT, url):
            self.robots_blocked.add(url)
            return
        page = Page(url, in_sitemap=from_sitemap)
        if referrer:
            page.linked_from.add(referrer)
        self.pages[url] = page
        self.queue.put_nowait(url)

    def _add_external(self, url: str, referrer: str) -> None:
        self.external.setdefault(url, LinkStatus(url)).linked_from.add(referrer)

    async def _worker(self) -> None:
        while True:
            url = await self.queue.get()
            try:
                await self._try_page(url)
            finally:
                self.queue.task_done()
                self._done += 1
                if self._done % 25 == 0:
                    self._log(f"Crawled {self._done}/{len(self.pages)} pages")

    async def _try_page(self, url: str) -> None:
        if self.limit_stopped:
            return
        page = self.pages[url]
        page.tries += 1
        page.status = page.error = None
        page.unverified = False
        try:
            await self._crawl_page(url)
        except Exception as exc:  # one bad page must never stop the crawl
            page.fetched = True
            page.error = f"crawler error: {exc!r}"[:200]

    async def _crawl_page(self, url: str) -> None:
        page = self.pages[url]
        if looks_like_file(url):
            page.status, page.error, page.unverified = await self._status_only(url)
            page.fetched = True
            return
        resp, err, ms = await self._request(url)
        if resp is None:
            page.fetched, page.error, page.elapsed_ms = True, err, ms
            page.unverified = err == LIMIT_ERROR
            return
        html = await self._html_of(resp)
        if html is None:
            page.fetched = page.unverified = True
            return
        self._process(page, resp, ms, parse=True, html=html)

    def _process(self, page: Page, resp: httpx.Response, elapsed_ms: int, parse: bool,
                 html: str | None = None) -> None:
        page.fetched = True
        page.elapsed_ms = elapsed_ms
        page.status = resp.status_code
        page.final_url = str(resp.url)
        page.redirects = _redirect_chain(resp)
        page.content_type = resp.headers.get("content-type", "")
        page.unverified = is_limit_reply(resp.status_code, resp.headers) or is_protection_url(page.final_url)
        if not parse or page.unverified or page.status >= 400 or not page.is_html:
            return
        final = normalize_url(str(resp.url))
        if final is None or site_key(final) != self.site:
            return  # redirected to another website: don't crawl it

        info = extract_page_info(resp.text if html is None else html, str(resp.url))
        page.title = info.title
        page.links = info.links
        page.text = info.text
        if final.startswith("https://"):
            page.insecure_resources = [r for r in info.resources if r.startswith("http://")]
        for link in info.links:
            if site_key(link) == self.site:
                self._enqueue(link, referrer=page.url)
            else:
                self._add_external(link, page.url)

    # ---- after the crawl

    async def _recheck_failures(self) -> None:
        """Ask again, later, for pages that gave a server error or no answer, before reporting them.

        A site that is busy or being deployed answers 503 for a while and then recovers, so one failure
        is not proof. Neither is a reply that only limits the audit (429). Pages are asked for one at a time to avoid adding load. On a site with very many
        failures the time limit ends this early; each page's number of tries is shown in the report.
        """
        deadline = time.monotonic() + self.recheck_limit
        recovered = 0
        for n, wait in enumerate(self.recheck_waits):
            # Pages found through a recovered page join in with fewer tries than the rest.
            while todo := [p for p in self.pages.values() if p.may_be_temporary and p.tries <= n + 1]:
                if self.limit_stopped or time.monotonic() + wait >= deadline:
                    return
                self._log(f"{len(todo)} pages failed to load; trying them again in {wait:g}s to make sure")
                await asyncio.sleep(wait)
                for page in todo:
                    if self.limit_stopped or time.monotonic() >= deadline:
                        return
                    await self._try_page(page.url)
                    recovered += not page.may_be_temporary
                await self.queue.join()
        if recovered:
            self._log(f"{recovered} of them loaded on a later try")

    def _doubt_unconfirmed_failures(self) -> None:
        """If the crawl stopped early, a page that failed on its only try was never asked for again.

        Many sites limit visitors with a 503 or by dropping the connection, so that one failure is more
        likely the site limiting the audit than a page that is down.
        """
        if self.limit_stopped:
            for page in self.pages.values():
                page.unverified = page.unverified or (page.may_be_temporary and page.tries < 2)

    async def _recheck_missing_titles(self) -> None:
        """Load each page that came back without a <title> once more before calling it missing.

        Sites that stream their metadata (Next.js puts <title> late in <body>) sometimes send a page
        without it while busy or mid-deploy, then the title is back on the next load, so a single
        title-less response is not proof. Pages are reloaded one at a time to avoid adding load.
        """
        todo = [p for p in self.pages.values()
                if p.fetched and not p.broken and p.is_html and not p.title
                and site_key(normalize_url(p.final_url or p.url) or p.url) == self.site]
        if not todo:
            return
        self._log(f"{len(todo)} pages had no title; loading them again to make sure")
        found = 0
        for page in todo:
            resp, _, _ = await self._request_patiently(page.final_url or page.url)
            if resp is None or resp.status_code >= 400 or "html" not in resp.headers.get("content-type", ""):
                continue
            html = await self._html_of(resp)
            title = extract_page_info(html, str(resp.url)).title if html is not None else None
            if title:
                page.title = title
                found += 1
        if found:
            self._log(f"{found} of them had a title on the second load")

    async def _check_external(self) -> None:
        ranked = sorted(self.external.values(), key=lambda s: (-len(s.linked_from), s.url))
        todo = ranked[: max(self.max_external, 0)]
        self.external_not_checked = len(ranked) - len(todo)
        if not todo:
            return
        self._log(f"Checking {len(todo)} links to other websites")

        roots: dict[str, asyncio.Task] = {}  # one fetch of each website's homepage, shared

        async def html_of(url: str) -> str | None:
            resp, _, _ = await self._request(url)
            if resp is None or "html" not in resp.headers.get("content-type", ""):
                return None
            return resp.text

        async def check(link: LinkStatus) -> None:
            link.status, link.error, _ = await self._status_only(link.url)
            link.checked = True
            if link.status == 404:
                parts = urlsplit(link.url)
                origin = f"{parts.scheme}://{parts.netloc}/"
                if origin not in roots:
                    roots[origin] = asyncio.ensure_future(self._request(origin))
                root_resp, _, _ = await roots[origin]
                if root_resp is not None and root_resp.status_code == 200 \
                        and "html" in root_resp.headers.get("content-type", ""):
                    page_html = await html_of(link.url)
                    link.app_shell = page_html is not None and is_app_shell(page_html, root_resp.text)

        await asyncio.gather(*(check(link) for link in todo))

    async def _probe_missing_page(self, origin: str) -> Probe:
        """Ask for a page that cannot exist and see whether the site admits it is missing."""
        probe = Probe(f"{origin}/bughunter-missing-{secrets.token_hex(5)}")
        resp, err, _ = await self._request_patiently(probe.url)
        if resp is None:
            probe.error = err
            return probe
        probe.status = resp.status_code
        probe.final_url = str(resp.url)
        if "html" in resp.headers.get("content-type", ""):
            probe.title = extract_page_info(resp.text, str(resp.url)).title
        return probe

    async def _probe_plain_http(self) -> Probe | None:
        """Does http:// send visitors to https://?"""
        if not self.root_url.startswith("https://"):
            return None
        probe = Probe("http://" + urlsplit(self.root_url).netloc + "/")
        resp, err, _ = await self._request_patiently(probe.url)
        if resp is None:
            probe.error = err
            return probe
        probe.status = resp.status_code
        probe.final_url = str(resp.url)
        return probe
