"""AI review against a fake model: checks the pipeline, not the model's intelligence."""

import asyncio
import json
import re

import httpx

from bughunter.ai_review import SITE_WIDE, Fact, conflicting_groups, group_facts, quote_in_text, run_ai_review
from bughunter.content import check_placeholder_text, check_visible_code, split_site_wide
from bughunter.crawler import CrawlResult, Page
from bughunter.llm import LLMClient, LLMConfig
from bughunter.models import Severity

ROOT = "https://example.test/"
TICKER = "Live rates\nState Bank of India\n7.25% p.a.\nHDFC Bank\n7.50% p.a."
FILLER = "We help families compare home loans from many lenders with honest advice. " * 4


def make_page(path: str, own: str) -> Page:
    url = ROOT.rstrip("/") + path
    filler = f"About {path}: {FILLER}"  # unique per page, so it counts as the page's own text
    return Page(url, status=200, final_url=url, content_type="text/html", title=f"Title {path}",
                fetched=True, text=f"Home\nLoans\nBlog\n{own}\n{filler}\n{TICKER}")


def make_result(pages: list[Page]) -> CrawlResult:
    return CrawlResult(ROOT, ROOT, {p.url: p for p in pages}, [], [], [], [], 0, {}, 0, None, None, 1.0)


PAGES = [
    make_page("/", "Best rate 7.25% p.a. on home loans"),
    make_page("/home-loans/sbi-home-loans", "SBI home loans start from 7.50% p.a. Compare with Induslnd Bank."),
    make_page("/home-loans/sbi-home-loans/eligibility", "SBI eligibility rules for salaried people."),
    make_page("/blog/first-post", "How EMIs work, explained simply."),
    make_page("/blog/second-post", "What a CIBIL score means for you."),
    make_page("/about", "Our story and our team."),
]


def fake_llm(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    user = body["messages"][-1]["content"]
    name = body["response_format"]["json_schema"]["name"]
    result: dict = {"issues": [], "facts": []}

    if name == "contradiction_judgement":
        ids = [int(i) for i in re.findall(r"^\[(\d+)\]", user, re.M)]
        result = {"contradictions": [{"fact_ids": ids, "summary": "SBI is 7.25% in the ticker but 7.50% on its page",
                                      "impact": "Visitors can't trust the rates.", "severity": "high"}]}
    elif "Text repeated on most pages" in user:
        result["facts"] = [{"entity": "State Bank of India", "aliases": ["SBI"], "claim": "home loan rate",
                            "value": "7.25", "unit": "%", "quote": "State Bank of India"}]
        # Invented quote: must be dropped by quote verification.
        result["issues"] = [{"kind": "typo", "quote": "Stat Bank of Indai", "problem": "typo", "fix": "x",
                             "confidence": "high"}]
    elif "sbi-home-loans\n" in user or user.splitlines()[0].endswith("/home-loans/sbi-home-loans"):
        result["facts"] = [{"entity": "State Bank of India", "aliases": ["SBI"], "claim": "home loan starting rate",
                            "value": "7.50", "unit": "% p.a.", "quote": "SBI home loans start from 7.50%"}]
        result["issues"] = [{"kind": "typo", "quote": "Induslnd Bank", "problem": "Misspelled bank name.",
                             "fix": "IndusInd Bank", "confidence": "high"}]
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}],
                                     "usage": {"prompt_tokens": 100, "completion_tokens": 50}})


def run_review(max_pages: int):
    config = LLMConfig("test", "https://llm.test/v1", "test-model", api_key="k", min_interval=0)

    async def go():
        async with LLMClient(config, transport=httpx.MockTransport(fake_llm)) as client:
            return await run_ai_review(make_result(PAGES), client, max_pages=max_pages)

    return asyncio.run(go())


def test_pipeline_finds_cross_page_contradiction_and_typo():
    review = run_review(max_pages=3)
    findings = {f.check: f for o in review.outcomes for f in o.findings}

    # The SBI page was chosen because the site-wide ticker mentions SBI.
    assert ROOT + "home-loans/sbi-home-loans" in review.pages_reviewed
    assert SITE_WIDE in review.pages_reviewed
    contradiction = findings["ai-cross-page-contradiction"]
    assert contradiction.severity == Severity.HIGH
    assert any("site-wide text" in line for line in contradiction.evidence)
    assert "Induslnd Bank" in findings["ai-typos"].evidence[0]
    assert review.dropped_quotes == 1  # the invented "Stat Bank of Indai"


def test_quote_matching_ignores_case_spacing_and_quote_style():
    text = "Rates start from\n8.00%  p.a. — it’s simple"
    assert quote_in_text("rates START from 8.00% p.a.", text)
    assert quote_in_text("it's simple", text)
    assert not quote_in_text("rates start from 7.00%", text)
    assert not quote_in_text("a", text)


def fact(entity, aliases, value, unit="%", source="p"):
    return Fact(entity, aliases, "rate", value, unit, "q", source, source)


def test_facts_group_by_alias_and_skip_generic_names():
    facts = [fact("State Bank of India", ["SBI"], "7.25"), fact("SBI", [], "7.50"),
             fact("HDFC Bank Ltd", ["Home loan"], "8.0"), fact("HDFC Bank", [], "8.0")]
    groups = sorted(sorted(g) for g in group_facts(facts))
    assert groups == [[0, 1], [2, 3]]  # "Home loan" does not glue unrelated entities together
    assert conflicting_groups(facts) == [[0, 1]]  # HDFC values agree, so nothing to judge


def test_units_are_normalized_before_comparing():
    facts = [fact("SBI", [], "7.25", "% p.a."), fact("SBI", [], "7.25", "percent"), fact("SBI", [], "48", "hours")]
    assert conflicting_groups(facts) == []


def test_site_wide_split_keeps_lone_labels():
    # "Interest Rate" repeats on every page, right after the menu, but labels each page's own value.
    pages = [make_page(f"/p{i}", f"Interest Rate\n{8 + i}.00%\nUnique text {i}") for i in range(4)]
    split = split_site_wide(pages)
    assert "State Bank of India" in split.site_wide
    own = split.own_text[pages[0].url]
    assert "State Bank of India" not in own  # the ticker run is removed
    assert "Interest Rate" in own  # a lone repeated label stays next to its number


def test_visible_source_code_is_found_and_not_double_reported():
    leaked = ("/* ---- State ---- */ var _acwLeadId = null;\nfunction acwErr(id, msg) { var el = "
              "document.getElementById(id); el.textContent = msg; }")
    pages = [make_page("/", "Normal text. We use a variable rate."), make_page("/blog/tag/pmay", leaked),
             make_page("/c", "Plain page.")]
    result = make_result(pages)
    code = check_visible_code(result).findings[0]
    assert code.severity == Severity.HIGH and code.urls == [ROOT + "blog/tag/pmay"]
    assert not check_placeholder_text(result).findings  # its "null" belongs to the code finding


def test_placeholder_text_is_found():
    pages = [make_page("/", "Your EMI: ₹NaN per month"), make_page("/a", "Total: ₹∞"),
             make_page("/b", "We define undefined terms in the glossary.")]
    outcome = check_placeholder_text(make_result(pages))
    finding = outcome.findings[0]
    assert finding.urls == [ROOT, ROOT + "a"]  # plain-English "undefined" is not flagged


def test_contradiction_titles_never_show_internal_claim_numbers():
    from bughunter.ai_review import _clean_summary

    assert _clean_summary("Disbursed ₹9,000 Cr in claim 1 versus ₹18,000 Cr+ in claim 17.") == \
        "Disbursed ₹9,000 Cr versus ₹18,000 Cr+"
    assert _clean_summary("SBI is 7.25% [3] but 7.50% [8]") == "SBI is 7.25% but 7.50%"
    assert _clean_summary("Approval in 48 hours vs 7 days") == "Approval in 48 hours vs 7 days"


def test_recent_dates_are_never_outdated():
    from datetime import date

    from bughunter.ai_review import _has_recent_date

    today = date(2026, 12, 6)
    assert _has_recent_date("Last verified: 10 November 2026.", today)
    assert _has_recent_date("Updated on 10 Nov 2026", today)
    assert _has_recent_date("Rates for July 2026", today)
    assert not _has_recent_date("Offer valid till March 2025", today)
    assert not _has_recent_date("Founded in 2019", today)
