"""AI review of page text: typos, broken text, and claims that contradict each other.

Pipeline
1. Review the site-wide text (menus, banners, tickers) and the homepage.
2. Pick more pages: first pages about the entities those claims mention (e.g. a bank
   named in a rate ticker), then one page per section of the site.
3. Each review returns issues (each with an exact quote) and checkable facts.
   Quotes are verified against the real page text; anything the model invented is dropped.
4. Facts about the same entity are grouped across pages, and groups whose values
   differ go to a judge call that decides which are genuine contradictions.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable

from .content import split_site_wide, text_pages
from .crawler import CrawlResult, normalize_url, site_key
from .llm import LLMClient, LLMError, QuotaExhausted
from .models import CheckOutcome, Demo, Finding, Severity
from .sampling import pick_pages_about, round_robin

MAX_PAGE_CHARS = 12_000
MIN_PAGE_CHARS = 80
MIN_SITE_WIDE_CHARS = 40
MAX_FACTS_PER_JUDGE_CALL = 60
MAX_JUDGE_GROUPS = 25
SITE_WIDE = "site-wide text"

ISSUE_KINDS = ["typo", "grammar", "contradiction", "wrong_number", "broken_text", "outdated", "misleading"]

REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["issues", "facts"],
    "properties": {
        "issues": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind", "quote", "problem", "fix", "confidence"],
            "properties": {
                "kind": {"type": "string", "enum": ISSUE_KINDS},
                "quote": {"type": "string"},
                "problem": {"type": "string"},
                "fix": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            },
        }},
        "facts": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["entity", "aliases", "claim", "value", "unit", "quote"],
            "properties": {
                "entity": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "claim": {"type": "string"},
                "value": {"type": "string"},
                "unit": {"type": "string"},
                "quote": {"type": "string"},
            },
        }},
    },
}

JUDGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["contradictions"],
    "properties": {
        "contradictions": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["fact_ids", "summary", "impact", "severity"],
            "properties": {
                "fact_ids": {"type": "array", "items": {"type": "integer"}},
                "summary": {"type": "string"},
                "impact": {"type": "string"},
                "severity": {"type": "string", "enum": ["high", "medium", "low"]},
            },
        }},
    },
}

REVIEW_PROMPT = """You are a meticulous QA reviewer. You check the visible text of one page of {site} for real bugs that the company's founders would want fixed. Today is {today}.

The text has one line per block of the page. Layout is lost, so labels, numbers and buttons may sit on separate lines; that alone is never a bug.

Report only real, specific problems, using these kinds:
- typo: a misspelled word, including names of brands, banks and places (e.g. "Induslnd" for "IndusInd"). Capitalisation alone is never a typo.
- grammar: missing or wrong words that leave a sentence broken (e.g. "While CIBIL is , the bank also checks").
- contradiction: two statements on this page that cannot both be true (e.g. "rates from 8.00%" and "the lowest rate of 7.20%" for the same loan).
- wrong_number: a number that is impossible on its face (a share over 100%, a range whose start is above its end), or a total shown on the page that doesn't match the parts shown next to it. Never judge a number by your own calculation (EMIs, interest totals, conversions between units): your arithmetic is not reliable enough to accuse a site of an error.
- broken_text: placeholder or template text, unfinished or duplicated sentences.
- outdated: a date, year or offer deadline that is long past (more than 6 months before today) but presented as current or upcoming, e.g. "Offer valid till March 2025". A date within the last 6 months is not outdated.
- misleading: a headline claim that the same page clearly contradicts in a way that costs visitors money (e.g. "zero processing fee" next to a table of processing fees). Not wording that merely could be misread.

Do not report style preferences, heading capitalisation, marketing tone, missing information, SEO advice, or anything you are not sure about. When in doubt, leave it out: an empty list is a good answer for a clean page.

These are normal page structure, never bugs:
- initials shown before a person's name (an avatar placeholder: "AP" on one line, "Anish Patil" on the next)
- repeated items in tickers, carousels and marquees (they loop, so their items appear twice in the text)
- a sentence or heading that continues on the next line
- calculator slider and scale labels ("5 10 15 20 25", "50L 75L 1Cr 3Cr"), dropdown options and form field labels
- empty or loading states of interactive widgets ("No cities found.", "Loading…")
- official names, abbreviations and industry jargon that look odd but are correct (e.g. "TU CIBIL" for TransUnion CIBIL, "p.a.", "NBFC", "LTV")
"quote" must be copied exactly from the page text: a short span of 3 to 15 words that contains the problem. "confidence" is "high" only when you are certain it is a bug.

Also list up to 25 checkable facts: claims with a specific number that should be identical everywhere on the site, such as interest rates, fees, prices, durations ("sanctioned in 48 hours"), counts ("80+ lenders") and percentages. For each fact give:
- entity: who or what it is about, e.g. "HDFC Bank", or the company's own name for claims about itself
- aliases: other names this page uses for the same entity, e.g. ["HDFC"]
- claim: what the number measures, including its period or scope when the page states one, e.g. "home loan starting interest rate", "loans disbursed in FY26", "total loans disbursed to date"
- value: the number only, e.g. "8.00" (for a range, the lower end)
- unit: e.g. "%", "₹", "hours", "days", "lenders"
- quote: the exact text the fact comes from"""

JUDGE_PROMPT = """You check whether claims on different parts of the same website contradict each other.

Each line is one claim: [id] (where it appears) entity | what it measures | value | "exact quote".
"site-wide text" means the claim is repeated on every page, so every visitor sees it.

Report a contradiction only when two or more claims are about the same thing (same entity, same product, same conditions) yet state different values. These are NOT contradictions:
- different products (a home loan vs a loan against property, a plot loan vs a home loan)
- different customer types, credit-score bands, tenures, loan sizes or time periods
- a general claim about the company's offer whose quote doesn't name the entity ("Attractive interest rates starting from 7.20%") vs one lender's own rate ("HDFC Bank 8.15% onwards"): the general claim may be about another lender
- a range and a value inside it (7.25%–8.5% and "from 7.25%")
- different metrics that only look alike (processing fee vs interest rate)
- a figure for one period and a running total ("₹9,000 Cr disbursed in FY26" vs "₹18,000 Cr+ disbursed"); when a quote doesn't say its period or scope, don't assume it matches another claim
Be strict: report only what a careful human would agree is a real inconsistency a visitor could notice.
For each contradiction give the ids involved, a one-sentence summary for a visitor that names the thing and both values (e.g. "Lowest home loan rate is 8.10% on the homepage but 8.40% on the rates page"; never mention claim ids or numbers in brackets), the impact on visitors, and a severity (high when it concerns money such as rates, fees or prices shown prominently)."""


# --------------------------------------------------------------------- types


@dataclass
class Source:
    label: str  # page URL, or SITE_WIDE
    url: str  # page URL (the homepage for site-wide text)
    title: str
    text: str


@dataclass
class Issue:
    kind: str
    quote: str
    problem: str
    fix: str
    confidence: str
    source: str


@dataclass
class Fact:
    entity: str
    aliases: list[str]
    claim: str
    value: str
    unit: str
    quote: str
    source: str
    url: str


@dataclass
class AIReviewResult:
    outcomes: list[CheckOutcome] = field(default_factory=list)
    pages_reviewed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    note: str | None = None
    dropped_quotes: int = 0  # issues or facts whose quote wasn't on the page


# ----------------------------------------------------------- text matching


def _norm(text: str) -> str:
    text = text.lower().translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "}))
    return " ".join(text.split())


def quote_in_text(quote: str, text: str) -> bool:
    q = _norm(quote).strip(" .,;:…\"'")
    return len(q) >= 3 and q in _norm(text)


def _number(value: str) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
    return float(match.group()) if match else None


def _unit(unit: str) -> str:
    u = unit.lower().strip()
    if "%" in u or "percent" in u:
        return "%"
    if u in ("rs", "rs.", "inr", "₹", "rupees") or "₹" in u:
        return "₹"
    return re.sub(r"[^a-z]", "", u) or u


GENERIC_NAMES = {"home loan", "home loans", "loan", "loans", "bank", "banks", "interest rate", "rate",
                 "emi", "customers", "customer", "lenders", "lender", "we", "us", "company"}


def _name_key(name: str) -> str:
    key = re.sub(r"[^a-z0-9]+", " ", name.lower())
    key = re.sub(r"\b(ltd|limited|pvt|private|inc|the)\b", " ", key)
    return " ".join(key.split())


def group_facts(facts: list[Fact]) -> list[list[int]]:
    """Group fact indexes that are about the same entity (sharing any name or alias)."""
    parent = list(range(len(facts)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}
    for i, fact in enumerate(facts):
        for name in [fact.entity, *fact.aliases]:
            key = _name_key(name)
            if len(key) < 2 or key in GENERIC_NAMES:
                continue
            if key in owner:
                parent[find(i)] = find(owner[key])
            else:
                owner[key] = i
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(facts)):
        groups[find(i)].append(i)
    return list(groups.values())


def conflicting_groups(facts: list[Fact]) -> list[list[int]]:
    """Entity groups (split by unit) where the same unit carries different numbers."""
    out: list[list[int]] = []
    for group in group_facts(facts):
        by_unit: dict[str, list[int]] = defaultdict(list)
        for i in group:
            if _number(facts[i].value) is not None:
                by_unit[_unit(facts[i].unit)].append(i)
        for ids in by_unit.values():
            values = {_number(facts[i].value) for i in ids}
            if len(ids) >= 2 and len(values) >= 2:
                out.append(ids)
    return sorted(out, key=len, reverse=True)[:MAX_JUDGE_GROUPS]


# ------------------------------------------------------------------- review


HIGH_CONFIDENCE_ONLY = {"wrong_number", "misleading"}  # the kinds models most often get wrong
RECENT_DAYS = 183
MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
     "November", "December"], 1)}
DATE_RE = re.compile(r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+)?([A-Za-z]{3,9})\.?,?\s+(\d{4})")


def _has_recent_date(text: str, today: date) -> bool:
    """True when the text names a date ("10 Nov 2026", "November 2026") from the last 6 months, or later."""
    for day, month, year in DATE_RE.findall(text):
        number = next((n for name, n in MONTHS.items() if name.startswith(month.lower()) and len(month) >= 3), None)
        if number is None:
            continue
        try:
            when = date(int(year), number, min(int(day or 1), 28))
        except ValueError:
            continue
        if (today - when).days <= RECENT_DAYS:
            return True
    return False


async def review_source(client: LLMClient, source: Source, site: str, today: str) -> tuple[list[Issue], list[Fact], int]:
    text = source.text[:MAX_PAGE_CHARS]
    where = "Text repeated on most pages of the site (menus, banners, footers)" if source.label == SITE_WIDE else f"Page: {source.url}"
    user = f"{where}\nTitle: {source.title}\n\nPAGE TEXT:\n{text}"
    reply = await client.json(REVIEW_PROMPT.format(site=site, today=today), user, REVIEW_SCHEMA, "page_review")

    today_date = datetime.strptime(today, "%d %B %Y").date()
    dropped = 0
    issues: list[Issue] = []
    for item in reply.get("issues", []):
        kind, confidence = item.get("kind"), item.get("confidence")
        if confidence == "low" or kind not in ISSUE_KINDS:
            continue
        if kind in HIGH_CONFIDENCE_ONLY and confidence != "high":
            continue
        if kind == "outdated" and _has_recent_date(item.get("quote", ""), today_date):
            continue  # a date from the last few months is not stale, whatever the model thinks
        if not quote_in_text(item.get("quote", ""), source.text):
            dropped += 1
            continue
        issues.append(Issue(item["kind"], item["quote"].strip(), item.get("problem", ""), item.get("fix", ""),
                            item["confidence"], source.label))
    facts: list[Fact] = []
    for item in reply.get("facts", []):
        if not quote_in_text(item.get("quote", ""), source.text) or _number(item.get("value", "")) is None:
            dropped += 1
            continue
        facts.append(Fact(item.get("entity", "").strip(), [a.strip() for a in item.get("aliases", []) if a.strip()],
                          item.get("claim", ""), item.get("value", ""), item.get("unit", ""),
                          item["quote"].strip(), source.label, source.url))
    return issues, facts, dropped


async def judge_contradictions(client: LLMClient, facts: list[Fact], groups: list[list[int]]) -> list[dict]:
    """Ask the model which conflicting groups are real contradictions. Returns validated items."""
    batches: list[list[list[int]]] = [[]]
    size = 0
    for group in groups:
        if size + len(group) > MAX_FACTS_PER_JUDGE_CALL and batches[-1]:
            batches.append([])
            size = 0
        batches[-1].append(group)
        size += len(group)

    results: list[dict] = []
    for batch in batches:
        if not batch:
            continue
        lines = []
        allowed: set[int] = set()
        for n, group in enumerate(batch, 1):
            lines.append(f"\nGroup {n}:")
            for i in group:
                f = facts[i]
                allowed.add(i)
                lines.append(f'[{i}] ({f.source}) {f.entity} | {f.claim} | {f.value} {f.unit} | "{f.quote}"')
        reply = await client.json(JUDGE_PROMPT, "\n".join(lines), JUDGE_SCHEMA, "contradiction_judgement", effort="medium")
        for item in reply.get("contradictions", []):
            ids = sorted({i for i in item.get("fact_ids", []) if i in allowed})
            if len(ids) >= 2 and len({_number(facts[i].value) for i in ids}) >= 2:
                results.append({**item, "fact_ids": ids})
    return results


# ------------------------------------------------------------------ findings


ISSUE_GROUPS = [
    # kinds, check name, severity, title, detail
    (("contradiction",), "ai-page-contradictions", Severity.MEDIUM, "Pages that contradict themselves",
     "The same page states different values for the same thing, so visitors can't tell which is true."),
    (("wrong_number",), "ai-wrong-numbers", Severity.MEDIUM, "Numbers that don't add up",
     "These numbers are impossible or inconsistent with each other."),
    (("broken_text",), "ai-broken-text", Severity.MEDIUM, "Broken or unfinished text",
     "Placeholder, duplicated or unfinished text that visitors can see."),
    (("misleading",), "ai-misleading", Severity.LOW, "Possibly misleading claims",
     "Claims that many visitors could misread."),
    (("typo", "grammar"), "ai-typos", Severity.LOW, "Typos and grammar mistakes",
     "Spelling and grammar mistakes on the page. Small, but on a finance site they cost trust."),
    (("outdated",), "ai-outdated", Severity.LOW, "Outdated content",
     "Dates or 'latest' claims that are no longer current."),
]
AI_NOTE = " (Found by AI review; every quote was checked against the page text.)"


def _issue_findings(issues: list[Issue], root_url: str) -> list[Finding]:
    findings: list[Finding] = []
    for kinds, check, severity, title, detail in ISSUE_GROUPS:
        # The same quote can be reported on several pages (shared text): merge them.
        merged: dict[str, tuple[Issue, list[str]]] = {}
        for issue in issues:
            if issue.kind in kinds:
                key = _norm(issue.quote)
                if key in merged:
                    merged[key][1].append(issue.source)
                else:
                    merged[key] = (issue, [issue.source])
        if not merged:
            continue
        evidence = []
        urls: set[str] = set()
        demos: list[Demo] = []
        for issue, sources in merged.values():
            where = sources[0] if len(sources) == 1 else f"{sources[0]} and {len(sources) - 1} other page(s)"
            evidence.append(f'{where}: "{issue.quote}" -> {issue.problem} Fix: {issue.fix}')
            urls.update(root_url if s == SITE_WIDE else s for s in sources)
            page = root_url if sources[0] == SITE_WIDE else sources[0]
            demos.append(Demo(page, _lookalike_caption(issue) or issue.problem, highlight=issue.quote.strip()))
        findings.append(Finding(check, severity, f"{title} ({len(merged)})", detail + AI_NOTE,
                                urls=sorted(urls), evidence=evidence, demos=demos[:2]))
    return findings


CLAIM_REF = re.compile(r"\s*\b(?:in |from |see )?(?:claims?|ids?|facts?)\s*#?\s*\d+(?:\s*(?:and|,|&)\s*\d+)*\b|\s*\[\d+\]", re.I)


def _clean_summary(summary: str) -> str:
    """Remove internal claim numbers ("in claim 17", "[3]") the model sometimes leaves in."""
    cleaned = re.sub(r"\(\s*\)", "", CLAIM_REF.sub("", summary.strip()))
    return re.sub(r"\s+([,.;])", r"\1", " ".join(cleaned.split())).rstrip(".")


def _first_line(quote: str) -> str:
    return next((line.strip() for line in quote.splitlines() if line.strip()), quote.strip())


def _short(quote: str, limit: int = 90) -> str:
    text = " ".join(quote.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


LOOKALIKES = [("l", "I"), ("I", "l"), ("0", "O"), ("O", "0"), ("1", "l"), ("l", "1")]
LOOKALIKE_NAMES = {"l": "a lowercase L", "I": "a capital I", "0": "a zero", "O": "a capital O", "1": "the digit 1"}


def _lookalike_caption(issue: Issue) -> str | None:
    """A typo made of look-alike letters ("Induslnd") is invisible on screen, so say what it is."""
    if issue.kind != "typo":
        return None
    for word in re.findall(r"\w+", issue.quote):
        for wrong, right in LOOKALIKES:
            if wrong in word and word.replace(wrong, right) in issue.fix and word.replace(wrong, right) != word:
                fixed = word.replace(wrong, right)
                return (f'"{word}" is spelled with {LOOKALIKE_NAMES[wrong]} instead of {LOOKALIKE_NAMES[right]}: it '
                        f'looks like "{fixed}" on screen, but search engines and screen readers see a different word.')
    return None


def _distinct_pages(ids: list[int], facts: list[Fact]) -> list[int]:
    """One claim per page, so the video shows both sides of a contradiction."""
    seen, out = set(), []
    for i in ids:
        if facts[i].url not in seen:
            seen.add(facts[i].url)
            out.append(i)
    return out or ids


def _contradiction_findings(items: list[dict], facts: list[Fact]) -> list[Finding]:
    findings = []
    for item in items:
        ids = item["fact_ids"]
        severity = {"high": Severity.HIGH, "medium": Severity.MEDIUM}.get(item.get("severity"), Severity.LOW)
        findings.append(Finding(
            "ai-cross-page-contradiction", severity,
            f"Contradiction: {_clean_summary(item.get('summary', ''))}",
            (item.get("impact", "").strip() or "Visitors see different values for the same thing.") + AI_NOTE,
            urls=sorted({facts[i].url for i in ids}),
            evidence=[f'{facts[i].source}: "{facts[i].quote}"' for i in ids],
            demos=[Demo(facts[i].url, f'{"This page" if n == 0 else "…but this page"} says '
                                      f'"{_short(facts[i].quote)}"', highlight=facts[i].quote.strip())
                   for n, i in enumerate(_distinct_pages(ids, facts)[:2])],
        ))
    return findings


# ---------------------------------------------------------------- pipeline


async def run_ai_review(
    result: CrawlResult,
    client: LLMClient,
    *,
    max_pages: int = 20,
    today: date | None = None,
    progress: Callable[[str], None] | None = None,
) -> AIReviewResult:
    log = progress or (lambda message: None)
    out = AIReviewResult()
    today_text = (today or date.today()).strftime("%d %B %Y")
    site = site_key(result.root_url)
    pages = text_pages(result)
    split = split_site_wide(pages)
    titles = {p.url: p.title or "" for p in pages}
    home_url = next((p.url for p in pages if normalize_url(p.final_url or p.url) == result.root_url), None)

    issues: list[Issue] = []
    facts: list[Fact] = []

    async def review_all(sources: list[Source]) -> bool:
        """Review sources concurrently. Returns False if the provider's quota ran out."""
        replies = await asyncio.gather(*(review_source(client, s, site, today_text) for s in sources),
                                       return_exceptions=True)
        ok = True
        for source, reply in zip(sources, replies):
            if isinstance(reply, QuotaExhausted):
                out.note = f"AI review stopped early: {reply}"
                ok = False
            elif isinstance(reply, Exception):
                out.failed.append(f"{source.label}: {reply}")
            else:
                page_issues, page_facts, dropped = reply
                issues.extend(page_issues)
                facts.extend(page_facts)
                out.dropped_quotes += dropped
                out.pages_reviewed.append(source.label)
        return ok

    # 1. Site-wide text and the homepage.
    first: list[Source] = []
    if len(split.site_wide) >= MIN_SITE_WIDE_CHARS:  # short tickers and banners matter most
        first.append(Source(SITE_WIDE, result.root_url, "(repeated on most pages)", split.site_wide))
    if home_url and len(split.own_text.get(home_url, "")) >= MIN_PAGE_CHARS:
        first.append(Source(home_url, home_url, titles[home_url], split.own_text[home_url]))
    log(f"AI review: reading site-wide text and the homepage with {client.label}")
    if not await review_all(first):
        return _finish(out, issues, facts, [], result.root_url)

    # 2. Pages about the entities those claims mention, then one page per section.
    reviewed = {s.url for s in first if s.label != SITE_WIDE}
    eligible = {url: titles[url] for url, text in split.own_text.items()
                if len(text) >= MIN_PAGE_CHARS and url not in reviewed}
    site_name = site.split(".")[0]
    terms = []
    for fact in facts:
        for name in [*fact.aliases, fact.entity]:  # aliases first: short names like "SBI" match URLs best
            generic = _name_key(name) in GENERIC_NAMES
            if not generic and site_name not in slug_safe(name) and name not in terms:
                terms.append(name)
    budget = max(0, max_pages - len(reviewed))
    about = pick_pages_about(eligible, terms, limit=budget // 2, exclude=reviewed)
    chosen = round_robin(eligible, budget, about) if budget else []
    if chosen:
        log(f"AI review: reading {len(chosen)} more pages")
        await review_all([Source(url, url, titles[url], split.own_text[url]) for url in chosen])

    # 3. Cross-page contradictions.
    contradictions: list[dict] = []
    groups = conflicting_groups(facts)
    if groups and out.note is None:
        log(f"AI review: judging {len(groups)} groups of claims with different values")
        try:
            contradictions = await judge_contradictions(client, facts, groups)
        except QuotaExhausted as exc:
            out.note = f"AI review stopped before comparing pages: {exc}"
        except LLMError as exc:
            out.failed.append(f"contradiction check: {exc}")

    return _finish(out, issues, facts, contradictions, result.root_url)


def slug_safe(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _finish(out: AIReviewResult, issues: list[Issue], facts: list[Fact], contradictions: list[dict], root_url: str) -> AIReviewResult:
    findings = _contradiction_findings(contradictions, facts) + _issue_findings(issues, root_url)
    note = None
    if not findings and out.pages_reviewed:
        note = f"AI review of {len(out.pages_reviewed)} pages found no typos, broken text or contradictions."
    out.outcomes = [CheckOutcome("ai-review", findings, note)]
    return out
