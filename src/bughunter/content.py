"""Page text helpers that need no AI.

* Leaked placeholders: "NaN", "undefined", "{{price}}", "[object Object]", "₹∞" in
  visible text are almost always a bug in the code that fills the page.
* Site-wide text: menus, footers and banners repeat on every page. Separating them
  lets the AI review that text once and keeps it out of each page's own review.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from .crawler import CrawlResult, Page
from .models import CheckOutcome, Demo, Finding, Severity
from .visibility import HIDDEN, HIDDEN_DETAIL, OPENABLE, OPENABLE_LABEL

# Each pattern must match text a visitor sees, so false alarms stay rare.
NUMBERISH = r"[₹$€£%\d]"
PLACEHOLDER_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("NaN", re.compile(rf"(?:{NUMBERISH}\s*NaN\b|\bNaN\s*{NUMBERISH}|^\s*NaN\s*$|[:=]\s*NaN\b)", re.M)),
    ("undefined", re.compile(rf"(?:{NUMBERISH}\s*undefined\b|\bundefined\s*{NUMBERISH}|^\s*undefined\s*$|[:=]\s*undefined\b)", re.M)),
    ("null", re.compile(rf"(?:{NUMBERISH}\s*null\b|\bnull\s*{NUMBERISH}|^\s*null\s*$|[:=]\s*null\b)", re.M)),
    ("[object Object]", re.compile(r"\[object Object\]")),
    ("template tag", re.compile(r"\{\{\s*[\w.$-]+\s*\}\}|\$\{\s*[\w.]+\s*\}|%%\w+%%")),
    ("lorem ipsum", re.compile(r"\blorem ipsum\b", re.I)),
    ("infinity", re.compile(r"[₹$€£]\s*(?:∞|Infinity)|(?:∞|Infinity)\s*%")),
]


VALUE_LINE = re.compile(r"^\s*(?:[₹$€£]|rs\.?|inr)?\s*[\d.,]+\s*(?:%|cr|lakh|l\b|k\b|days?|hours?|years?)?", re.I)


@dataclass
class TextSplit:
    site_wide: str  # text repeated across most pages, in reading order
    own_text: dict[str, str]  # page URL -> text that belongs to that page


def text_pages(result: CrawlResult) -> list[Page]:
    """Pages with readable text, one per final address."""
    seen: set[str] = set()
    pages = []
    for page in result.pages.values():
        if not page.text or page.broken:
            continue
        key = page.final_url or page.url
        if key not in seen:
            seen.add(key)
            pages.append(page)
    return pages


def split_site_wide(pages: list[Page], min_share: float = 0.4, min_run: int = 3) -> TextSplit:
    """Find lines that repeat on at least `min_share` of pages.

    Only runs of `min_run`+ repeated lines in a row are removed from a page (menus,
    footers, banners); a lone repeated line such as "Interest Rate" stays, because it
    labels the number next to it.
    """
    if len(pages) < 3:
        return TextSplit("", {p.url: p.text for p in pages})

    counts: Counter[str] = Counter()
    for page in pages:
        counts.update(set(page.text.splitlines()))
    threshold = max(3, min_share * len(pages))
    repeated = {line for line, n in counts.items() if n >= threshold}

    own_text: dict[str, str] = {}
    best_order: list[str] = []
    for page in pages:
        lines = page.text.splitlines()
        keep: list[str] = []
        run: list[str] = []
        site_lines: list[str] = []
        for line in lines + [None]:  # sentinel flushes the last run
            if line is not None and line in repeated:
                run.append(line)
                continue
            label = None
            if run and line is not None and VALUE_LINE.match(line):
                label = run.pop()  # "Interest Rate" right before "8.00%" labels this page's value
            if len(run) >= min_run:
                site_lines += run
            else:
                keep += run
            run = []
            if label is not None:
                keep.append(label)
            if line is not None:
                keep.append(line)
        own_text[page.url] = "\n".join(keep)
        if len(site_lines) > len(best_order):
            best_order = site_lines

    # Reading order from the page that shows the most site-wide text, then any extras.
    ordered = list(dict.fromkeys(best_order))
    extras = sorted(repeated - set(ordered), key=lambda line: -counts[line])
    site_wide = "\n".join(ordered + [line for line in extras if len(line) > 3])
    return TextSplit(site_wide, own_text)


def _context(text: str, start: int, end: int, width: int = 50) -> str:
    snippet = text[max(0, start - width): end + width].replace("\n", " | ")
    return " ".join(snippet.split())


CODE_MARKERS = [
    re.compile(r"\bfunction\s+\w+\s*\([^)]*\)\s*\{"),
    re.compile(r"\b(?:var|let|const)\s+\w+\s*=\s*[^=]"),
    re.compile(r"\bdocument\.(?:getElementById|querySelector|createElement|addEventListener)\s*\("),
    re.compile(r"\bwindow\.\w+(?:\.\w+)*\s*="),
    re.compile(r"\)\s*=>\s*\{"),
    re.compile(r"\.(?:classList|innerHTML|textContent|style)\b"),
    re.compile(r"<\?php|\$_(?:GET|POST|SERVER)\["),
]
MIN_CODE_MARKERS = 3  # distinct markers needed, so one "var" in a sentence is never enough


def find_visible_code(text: str) -> re.Match | None:
    """First code marker if the text shows source code, else None."""
    matches = [m for m in (p.search(text) for p in CODE_MARKERS) if m]
    if len(matches) < MIN_CODE_MARKERS:
        return None
    return min(matches, key=lambda m: m.start())


def check_visible_code(result: CrawlResult) -> CheckOutcome:
    evidence, urls, demos = [], [], []
    for page in text_pages(result):
        match = find_visible_code(page.text)
        if match:
            urls.append(page.url)
            demos.append(Demo(page.url, "Program code is printed on the page as text, for every visitor to see.",
                              highlight=match.group().strip()))
            evidence.append(f'{page.url}: "…{_context(page.text, match.start(), match.end(), 80)}…"')
    if not urls:
        return CheckOutcome("visible-code", [], "No page shows raw source code to visitors.")
    return CheckOutcome("visible-code", [Finding(
        "visible-code", Severity.HIGH,
        f"Raw source code is shown to visitors ({len(urls)} page{'s' if len(urls) != 1 else ''})",
        "Program code meant to run in the browser is printed on the page as text. It looks broken to "
        "visitors and exposes how the site's internals work. This often happens when a CMS strips the "
        "<script> tags from an embedded widget (for example in post excerpts) but keeps the code inside.",
        urls=urls, evidence=evidence, demos=demos[:2],
    )])


def placeholders(text: str) -> list[tuple[str, re.Match]]:
    """The first placeholder of each kind in a page's text."""
    if find_visible_code(text):
        return []  # "null" inside leaked code is reported by check_visible_code instead
    return [(kind, match) for kind, pattern in PLACEHOLDER_PATTERNS if (match := pattern.search(text))]


def check_placeholder_text(result: CrawlResult) -> CheckOutcome:
    hits: dict[str, list[str]] = defaultdict(list)  # kind -> evidence
    pages_hit: set[str] = set()
    demos: list[Demo] = []
    hidden: dict[str, list[str]] = {}  # page URL -> evidence, for text no visitor sees when the page loads
    for page in text_pages(result):
        for kind, match in placeholders(page.text):
            quote = f'{page.url}: "…{_context(page.text, match.start(), match.end())}…"'
            view = result.views.get(page.url)
            state = view.text_state(dict(PLACEHOLDER_PATTERNS)[kind]) if view else None
            if state == HIDDEN:
                hidden.setdefault(page.url, []).append(quote)
            else:
                hits[kind].append(quote + (OPENABLE_LABEL if state == OPENABLE else ""))
                pages_hit.add(page.url)
                if state == OPENABLE:
                    continue  # not on screen, so there is nothing to show in a video
                shown = match.group().strip(" :=")
                demos.append(Demo(page.url, f'The page shows "{shown}" where a real value should be.', highlight=shown))

    findings: list[Finding] = []
    if hidden:
        findings.append(Finding(
            "hidden-placeholder-text", Severity.LOW,
            f"Placeholder text in hidden parts of pages ({len(hidden)} page{'s' if len(hidden) != 1 else ''})",
            f"{HIDDEN_DETAIL} It is still in the page's code, where search engines can read it. Delete the "
            "leftover section.",
            urls=list(hidden), evidence=[line for lines in hidden.values() for line in lines],
        ))
    if not hits:
        if findings:
            return CheckOutcome("placeholder-text", findings)
        return CheckOutcome("placeholder-text", [], "No page shows leaked placeholders like NaN, undefined or {{template}} tags.")
    kinds = ", ".join(sorted(hits))
    evidence = [line for kind in sorted(hits) for line in hits[kind]]
    findings.insert(0, Finding(
        "placeholder-text", Severity.MEDIUM,
        f"Broken placeholder text visible on pages ({kinds})",
        "Visitors see raw programming values where real content should be, which usually means the data "
        "behind that part of the page failed to load or was calculated wrongly.",
        urls=sorted(pages_hit), evidence=evidence, demos=demos[:2],
    ))
    return CheckOutcome("placeholder-text", findings)
