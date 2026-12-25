"""Read pages that only exist after JavaScript runs.

Some sites send every visitor the same nearly empty HTML (a "shell" with a <div id="root">) and
build the page in the browser. A crawler reading the raw HTML finds no links, no title and no text,
so the audit would stop at the homepage. When the homepage looks like that, the crawler asks this
module for each page's HTML as a browser sees it after the scripts have run.

Safety: as everywhere in this tool, the browser sends GET requests only. Images, fonts and media
are not downloaded, since only the document matters here.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from .limits import SiteLimited, is_limit_reply

NAV_TIMEOUT_MS = 30_000
CONTENT_TIMEOUT_MS = 6_000  # how long to wait for the app to draw something
SETTLE_MS = 500
READ_LIMIT_S = 50  # for the whole read; a frozen page ignores the waits above
MIN_TEXT = 200  # characters of visible text that mean "the app has drawn the page"
SKIPPED_RESOURCES = {"image", "media", "font"}

# A homepage needs rendering when its raw HTML has an app mount point and almost nothing else.
SHELL_MAX_LINKS = 3
SHELL_MAX_TEXT = 500


def needs_rendering(html: str, internal_links: int, text: str) -> bool:
    from .crawler import APP_MOUNT

    return bool(APP_MOUNT.search(html)) and internal_links < SHELL_MAX_LINKS and len(text) < SHELL_MAX_TEXT


class Renderer:
    """One headless Chromium shared by the crawl, a few pages at a time."""

    def __init__(self, concurrency: int = 2) -> None:
        self._sem = asyncio.Semaphore(concurrency)
        self._pw = self._browser = self._context = None

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        from .browser_checks import DESKTOP

        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.launch()
            self._context = await self._browser.new_context(**DESKTOP)
            await self._context.route("**/*", self._guard)
        except Exception:
            await self.close()
            raise

    @staticmethod
    async def _guard(route) -> None:
        request = route.request
        if request.method != "GET" or request.resource_type in SKIPPED_RESOURCES:
            await route.abort()
        else:
            await route.continue_()

    async def html(self, url: str) -> str | None:
        """The page's HTML after its scripts have run, or None if the browser couldn't load it.
        Raises SiteLimited if the site limited the page or a file it needs, so it may be incomplete."""
        from playwright.async_api import Error as PlaywrightError

        from .browser_checks import PageStuck, with_time_limit

        async with self._sem:
            page = await self._context.new_page()
            try:
                return await with_time_limit(page, self._read(page, url), READ_LIMIT_S)
            except (PlaywrightError, PageStuck):
                return None
            finally:
                with suppress(Exception):
                    await page.close()

    @staticmethod
    async def _read(page, url: str) -> str:
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        from .crawler import site_key

        limited: list[dict] = []
        page.on("response", lambda r: limited.append(r.headers)
                if is_limit_reply(r.status, r.headers) and site_key(r.url) == site_key(url) else None)
        await page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        with suppress(PlaywrightTimeout):
            await page.wait_for_function(
                f"() => document.body && document.body.innerText.trim().length > {MIN_TEXT}",
                timeout=CONTENT_TIMEOUT_MS)
        await page.wait_for_timeout(SETTLE_MS)
        if limited:
            raise SiteLimited(limited[0])
        return await page.content()

    async def close(self) -> None:
        for closer in (self._browser and self._browser.close, self._pw and self._pw.stop):
            if closer:
                with suppress(Exception):
                    await closer()
        self._pw = self._browser = self._context = None
