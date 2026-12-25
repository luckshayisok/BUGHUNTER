"""Can visitors actually see the text or link a crawl check is about to report?

The crawl reads a page's HTML, which also holds leftovers that CSS hides at every screen size. So the
pages where the crawl found placeholder text or a broken link are opened in Chromium at desktop and
phone width, and each piece of text and each link is sorted into:

* visible: on screen at either width.
* openable: hidden, but inside something people open (a menu, tab, dialog, accordion, carousel).
* hidden: hidden with display:none or visibility:hidden at both widths, with no sign it can be opened.

Anything less certain (opacity, off-screen or clipped elements, a page that didn't load, text the
browser doesn't have) counts as visible or unknown, so it is reported as usual. Pages are scrolled,
because some sites reveal content that way, but nothing is clicked and only GET requests are sent.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from .limits import is_limit_reply

if TYPE_CHECKING:
    from .crawler import CrawlResult, Page

VISIBLE, OPENABLE, HIDDEN = "visible", "openable", "hidden"
OPENABLE_LABEL = " (hidden until a menu, tab or similar is opened)"
HIDDEN_DETAIL = ("CSS hides this on both a desktop and a phone screen when the page loads, so visitors "
                 "don't see it unless something on the page opens it.")

MAX_PAGES = 8  # each one is opened twice
PAGES_PER_LINK = 3  # a link in every page's footer needn't be looked at on every page
SETTLE_MS = 1_000
LOOK_LIMIT_S = 60  # for one page at one width, loading included

VISIBILITY_JS = r"""
async () => {
  // Scroll through the page first: many sites reveal sections as they come into view.
  const step = Math.max(200, window.innerHeight * 0.8);
  for (let y = 0, n = 0; y < document.documentElement.scrollHeight && n < 40; y += step, n++) {
    window.scrollTo({ top: y, behavior: 'instant' });
    await new Promise((done) => setTimeout(done, 60));
  }
  window.scrollTo({ top: 0, behavior: 'instant' });
  await new Promise((done) => setTimeout(done, 300));

  // Things people open. Names are only a hint, but a wrong one just means the bug is reported as usual.
  const names = ['dropdown', 'submenu', 'sub-menu', 'megamenu', 'mega-menu', 'accordion', 'collaps', 'modal',
                 'popup', 'popover', 'drawer', 'tooltip', 'carousel', 'slide', 'swiper', 'tab-', 'tabs'];
  const opens = ['dialog', 'details', '[popover]', '[role=dialog]', '[role=alertdialog]', '[role=menu]',
                 '[role=tabpanel]', '[role=tooltip]', '[aria-modal]', '[aria-roledescription]',
                 ...names.map((name) => `[class*="${name}" i]`)].join(',');
  const controlled = new Set();
  for (const attr of ['aria-controls', 'aria-owns', 'data-target', 'data-bs-target', 'popovertarget']) {
    for (const el of document.querySelectorAll(`[${attr}]`)) {
      for (const id of el.getAttribute(attr).split(/\s+/)) controlled.add(id.replace(/^#/, ''));
    }
  }

  const style = new Map();
  const cssHides = (el) => {
    if (!style.has(el)) {
      const s = getComputedStyle(el);
      style.set(el, [s.display === 'none', s.visibility !== 'visible']);
    }
    return style.get(el);
  };
  const known = new Map();
  const stateOf = (el) => {
    if (known.has(el)) return known.get(el);
    const invisible = cssHides(el)[1];  // inherited, and a child can undo it, so only the element's own counts
    let root = null;  // the outermost element that hides this one
    for (let a = el; a; a = a.parentElement) {
      const [none, vis] = cssHides(a);
      if (none || (invisible && vis)) root = a;
    }
    let state = 'visible';
    if (root) {
      state = 'hidden';
      for (let a = el; a; a = a.parentElement) {
        if (a.matches(opens) || (a.id && controlled.has(a.id))) state = 'openable';
        if (a === root) break;
      }
      // A hidden part of a menu that is itself on screen is a dropdown.
      if (root.parentElement && root.parentElement.closest('nav, header, [role=navigation], [role=menubar]')) {
        state = 'openable';
      }
    }
    known.set(el, state);
    return state;
  };

  const skip = 'script, style, noscript, template, svg, iframe, head';
  const lines = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = node.parentElement;
    if (!node.data.trim() || !el || el.closest(skip)) continue;
    lines.push([node.data, stateOf(el)]);
  }
  const links = Array.from(document.querySelectorAll('a[href]'), (a) => [a.getAttribute('href'), stateOf(a)]);
  return { base: document.baseURI, lines, links };
}
"""


def _most_visible(states) -> str | None:
    states = set(states)
    return next((state for state in (VISIBLE, OPENABLE, HIDDEN) if state in states), None)


@dataclass
class PageView:
    """What VISIBILITY_JS found on one page, at each width."""

    snapshots: list[dict]

    def text_state(self, pattern: re.Pattern) -> str | None:
        """How visible the most visible match of a pattern is, or None if the browser's page has none."""
        return _most_visible(self._text_state(snapshot["lines"], pattern) for snapshot in self.snapshots)

    @staticmethod
    def _text_state(lines: list, pattern: re.Pattern) -> str | None:
        shown: set[str] = set()
        for state in (VISIBLE, OPENABLE, HIDDEN):
            shown.add(state)
            # One line per text node, as crawler.visible_text() writes them, so the same patterns match.
            if pattern.search("\n".join(" ".join(text.split()) for text, s in lines if s in shown)):
                return state
        return None

    def link_state(self, url: str) -> str | None:
        """How visible the most visible link to an address is, or None if the browser's page has none."""
        from .crawler import normalize_url

        return _most_visible(state for snapshot in self.snapshots for href, state in snapshot["links"]
                             if normalize_url(href, snapshot["base"]) == url)


def linking_pages(page: Page, result: CrawlResult) -> list[str]:
    """The pages that link to a page, the homepage first."""
    return sorted(page.linked_from, key=lambda url: (url != result.root_url, url))


def link_state(page: Page, result: CrawlResult) -> str | None:
    """How visible the links to a page are on the linking pages that were opened, or None if unknown."""
    states = [result.views[url].link_state(page.url) for url in page.linked_from if url in result.views]
    if VISIBLE not in states and None in states:
        return None  # hidden on one page, not found on another: can't tell
    return _most_visible(states)


def suspect_pages(result: CrawlResult) -> list[str]:
    """Pages to look at: those with placeholder text, and up to PAGES_PER_LINK linking to each broken page."""
    from .content import placeholders, text_pages

    wanted = [page.url for page in text_pages(result) if placeholders(page.text)]
    broken = [page for page in result.pages.values() if page.linked_from and not page.unverified
              and page.status is not None and 400 <= page.status < 500]
    sources = [linking_pages(page, result)[:PAGES_PER_LINK] for page in broken]
    for n in range(PAGES_PER_LINK):  # one page for every broken link before a second page for any
        wanted += [urls[n] for urls in sources if n < len(urls)]
    return list(dict.fromkeys(wanted))[:MAX_PAGES]


async def look_at_suspects(result: CrawlResult, progress: Callable[[str], None] | None = None) -> None:
    """Fill result.views. Whatever goes wrong here only leaves visibility unknown."""
    urls = suspect_pages(result)
    if not urls:
        return
    if progress:
        progress(f"Checking whether visitors can see the suspicious text and links on {len(urls)} pages")
    try:
        result.views = await _look(urls, result)
    except Exception as exc:  # e.g. Chromium not installed
        if progress:
            progress(f"Could not check what visitors can see: {(str(exc).strip().splitlines() or [type(exc).__name__])[0]}")


async def _look(urls: list[str], result: CrawlResult) -> dict[str, PageView]:
    from playwright.async_api import async_playwright

    from .browser_checks import DESKTOP, MOBILE
    from .render import Renderer

    views: dict[str, PageView] = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            contexts = [await browser.new_context(**DESKTOP), await browser.new_context(**MOBILE)]
            for context in contexts:
                await context.route("**/*", Renderer._guard)
            for url in urls:
                page = result.pages[url]
                looks = await asyncio.gather(*(_snapshot(context, page.final_url or url) for context in contexts))
                if any(limited for _, limited in looks):
                    return views  # the site asked the audit to back off
                snapshots = [snapshot for snapshot, _ in looks if snapshot is not None]
                if len(snapshots) == len(contexts):
                    views[url] = PageView(snapshots)
        finally:
            await browser.close()
    return views


async def _snapshot(context, url: str) -> tuple[dict | None, bool]:
    """(What is visible at this width, or None if that can't be told; whether the site limited the audit)."""
    from playwright.async_api import Error as PlaywrightError

    from .browser_checks import PageStuck, _load, with_time_limit
    from .crawler import site_key

    page = await context.new_page()
    limited: list[str] = []
    failed: list[str] = []  # without its styles or scripts a page can hide or show the wrong things

    def on_response(resp) -> None:
        if site_key(resp.url) != site_key(url):
            return
        if is_limit_reply(resp.status, resp.headers):
            limited.append(resp.url)
        elif resp.status >= 500 and resp.request.resource_type in ("document", "stylesheet", "script"):
            failed.append(resp.url)

    page.on("response", on_response)

    async def look() -> dict | None:
        if await _load(page, url, SETTLE_MS):
            return None
        return await page.evaluate(VISIBILITY_JS)

    try:
        snapshot = await with_time_limit(page, look(), LOOK_LIMIT_S)
    except (PlaywrightError, PageStuck, asyncio.TimeoutError):
        snapshot = None
    finally:
        with suppress(Exception):
            await page.close()
    if limited or failed or snapshot is None or not any(state == VISIBLE for _, state in snapshot["lines"]):
        return None, bool(limited)
    return snapshot, False
