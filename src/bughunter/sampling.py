"""Choose which pages get the expensive checks (real browser, AI review)."""

from __future__ import annotations

import re
from collections import OrderedDict
from typing import Iterable
from urllib.parse import urlsplit

from .crawler import CrawlResult, normalize_url, site_key


def _final(url: str | None, fallback: str) -> str:
    return normalize_url(url or fallback) or fallback


def _round_robin_by_section(urls: Iterable[str], count: int, chosen: list[str]) -> list[str]:
    """Fill `chosen` up to `count`, one page per URL section at a time, biggest sections first."""
    sections: "OrderedDict[str, list[str]]" = OrderedDict()
    for url in urls:
        if url not in chosen:
            segment = urlsplit(url).path.strip("/").split("/")[0]
            sections.setdefault(segment, []).append(url)
    ordered = sorted(sections.values(), key=len, reverse=True)
    depth = 0
    while len(chosen) < count and any(depth < len(urls) for urls in ordered):
        for urls in ordered:
            if depth < len(urls) and len(chosen) < count:
                chosen.append(urls[depth])
        depth += 1
    return chosen


def pick_browser_pages(result: CrawlResult, count: int) -> list[str]:
    """The homepage, then one page from each section of the site, biggest sections first."""
    if count <= 0:
        return []
    candidates: "OrderedDict[str, None]" = OrderedDict()
    for page in result.pages.values():
        if not page.fetched or page.broken or not page.is_html:
            continue
        final = _final(page.final_url, page.url)
        if site_key(final) == site_key(result.root_url):
            candidates.setdefault(final, None)
    chosen = [result.root_url] if result.root_url in candidates else []
    return _round_robin_by_section(candidates, count, chosen)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def pick_pages_about(urls_and_titles: dict[str, str], terms: Iterable[str], limit: int, exclude: set[str]) -> list[str]:
    """For each term (e.g. a bank name), the shortest URL whose path or title mentions it.

    Used to put pages about the things site-wide claims mention (e.g. "SBI" in a rate
    ticker) next to those claims, so contradictions between them can be found.
    """
    picked: list[str] = []
    for term in terms:
        if len(picked) >= limit:
            break
        term_slug = slug(term)
        if len(term_slug) < 3:
            continue
        pattern = re.compile(rf"(?:^|-){re.escape(term_slug)}(?:-|$)")
        matches = [
            url for url, title in urls_and_titles.items()
            if url not in exclude and url not in picked
            and (pattern.search(slug(urlsplit(url).path)) or pattern.search(slug(title)))
        ]
        if matches:
            picked.append(min(matches, key=lambda u: (len(urlsplit(u).path), u)))
    return picked


def round_robin(urls: Iterable[str], count: int, already: list[str]) -> list[str]:
    return _round_robin_by_section(urls, count, list(already))
