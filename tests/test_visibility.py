"""Placeholder text and broken links that no visitor can see are reported as hidden, not as visible bugs."""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bughunter import visibility
from bughunter.checks import run_crawl_checks
from bughunter.crawler import CrawlResult, Crawler, Page
from bughunter.models import Severity
from bughunter.visibility import HIDDEN, OPENABLE, VISIBLE, PageView, look_at_suspects, suspect_pages

STYLE = """<style>
.off { display: none } .ghost { visibility: hidden }
.phone { display: none } @media (max-width: 600px) { .phone { display: block } .desktop { display: none } }
nav ul ul { display: none } nav li:hover ul { display: block }
.faded { opacity: 0 }
</style>"""
LOREM = "<p>Lorem ipsum dolor sit amet</p>"
PAGES = {
    "index.html": f"""<h1>Home</h1>
      <a href="/off.html">1</a><a href="/ghost.html">2</a><a href="/phone.html">3</a><a href="/scroll.html">4</a>
      <a href="/tab.html">5</a><a href="/both.html">6</a><a href="/faded.html">7</a>
      <nav><ul><li>More<ul><li><a href="/dead-in-menu.html">Careers</a></li></ul></li></ul></nav>
      <div class="off"><a href="/dead-hidden.html">Old</a><a href="/dead-twice.html">Twice</a></div>
      <footer><a href="/dead-visible.html">Terms</a><a href="/dead-twice.html">Twice</a>
      <a class="phone" href="/dead-on-phone.html">App</a></footer>""",
    "off.html": f'<h1>Off</h1><div class="off"><section>{LOREM}</section></div>',
    "ghost.html": f'<h1>Ghost</h1><div class="ghost">{LOREM}</div>',
    "phone.html": f'<h1>Phone</h1><div class="phone">{LOREM}</div>',
    # Hidden until it is scrolled into view.
    "scroll.html": f"""<h1>Scroll</h1><div style="height:3000px"></div><div id="late" class="ghost">{LOREM}</div>
      <script>new IntersectionObserver((seen) => seen.forEach((e) => {{ if (e.isIntersecting)
        e.target.style.visibility = 'visible'; }})).observe(document.getElementById('late'));</script>""",
    "tab.html": f'<h1>Tabs</h1><button aria-controls="t2">Two</button><div id="t2" class="off">{LOREM}</div>',
    "both.html": f'<h1>Both</h1><div class="off">{LOREM}</div><div>{LOREM}</div>',
    "faded.html": f'<h1>Faded</h1><div class="faded">{LOREM}</div>',  # may fade in, so not called hidden
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("hidden")
    for name, html in PAGES.items():
        (root / name).write_text('<!doctype html><meta charset="utf-8">'
                                 f'<meta name="viewport" content="width=device-width"><title>{name}</title>{STYLE}{html}',
                                 encoding="utf-8")

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def crawl(site):
    return asyncio.run(Crawler(site, delay=0, max_external=0, render="never").run())


def names(finding, site):
    return {url.removeprefix(site).removesuffix(".html") for url in finding.urls}


def findings(result):
    return {f.check: f for outcome in run_crawl_checks(result) for f in outcome.findings}


@pytest.fixture(scope="module")
def seen(site):
    result = crawl(site)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(visibility, "SETTLE_MS", 100)  # these pages have nothing slow to wait for
        asyncio.run(look_at_suspects(result))
    return result


def test_hidden_placeholder_text_is_labelled_and_low(seen, site):
    found = findings(seen)
    assert names(found["hidden-placeholder-text"], site) == {"off", "ghost"}
    assert found["hidden-placeholder-text"].severity == Severity.LOW
    assert "visitors don't see it" in found["hidden-placeholder-text"].detail


def test_placeholder_text_a_visitor_can_reach_is_reported_as_usual(seen, site):
    shown = findings(seen)["placeholder-text"]
    assert shown.severity == Severity.MEDIUM
    assert names(shown, site) == {"phone", "scroll", "tab", "both", "faded"}
    assert [line for line in shown.evidence if "until a menu" in line] == [
        line for line in shown.evidence if "/tab.html" in line]


def test_hidden_broken_links_are_labelled_and_low(seen, site):
    found = findings(seen)
    assert names(found["hidden-broken-links"], site) == {"dead-hidden"}
    assert found["hidden-broken-links"].severity == Severity.LOW
    assert not found["hidden-broken-links"].demos  # nothing on screen to film

    shown = found["broken-links"]
    assert shown.severity == Severity.HIGH
    assert names(shown, site) == {"dead-in-menu", "dead-twice", "dead-visible", "dead-on-phone"}
    assert "until a menu" in next(line for line in shown.evidence if "dead-in-menu" in line)
    assert shown.demos and "dead-in-menu" not in shown.demos[0].link


def test_everything_is_reported_as_usual_when_visibility_is_unknown(site, monkeypatch):
    async def no_browser(urls, result):
        raise RuntimeError("Executable doesn't exist")

    monkeypatch.setattr(visibility, "_look", no_browser)
    result, messages = crawl(site), []
    asyncio.run(look_at_suspects(result, messages.append))
    found = findings(result)
    assert "Executable doesn't exist" in messages[-1]
    assert not {"hidden-broken-links", "hidden-placeholder-text"} & found.keys()
    assert "dead-hidden" in names(found["broken-links"], site) and "off" in names(found["placeholder-text"], site)


# ------------------------------------------------- without a browser

ROOT = "https://x.test/"


def result_of(*pages):
    return CrawlResult(ROOT, ROOT, {p.url: p for p in pages}, [], [], [], [], 0, {}, 0, None, None, 1.0)


def ok(path, text=""):
    return Page(ROOT + path, status=200, content_type="text/html", fetched=True, title=path, text=text)


def dead(path, *sources):
    return Page(ROOT + path, status=404, fetched=True, linked_from={ROOT + s for s in sources})


def view(href, *states):
    return PageView([{"base": ROOT, "lines": [], "links": [[href, state]] if state else []} for state in states])


@pytest.mark.parametrize("views, check", [
    ({"a": (HIDDEN, HIDDEN), "b": (HIDDEN, HIDDEN)}, "hidden-broken-links"),
    ({"a": (HIDDEN, HIDDEN)}, "hidden-broken-links"),  # the other linking page wasn't looked at
    ({"a": (HIDDEN, VISIBLE)}, "broken-links"),
    ({"a": (HIDDEN, HIDDEN), "b": (VISIBLE, HIDDEN)}, "broken-links"),
    ({"a": (HIDDEN, OPENABLE)}, "broken-links"),
    ({"a": (HIDDEN, HIDDEN), "b": (None, None)}, "broken-links"),  # not found on b: can't tell
    ({}, "broken-links"),
])
def test_one_place_a_visitor_can_see_the_link_is_enough(views, check):
    result = result_of(ok("a"), ok("b"), dead("gone", "a", "b"))
    result.views = {ROOT + path: view("/gone", *states) for path, states in views.items()}
    found = findings(result)
    assert check in found and len({"broken-links", "hidden-broken-links"} & found.keys()) == 1
    if check == "hidden-broken-links":
        assert f"opened ({len(views)} of 2)" in found[check].evidence[0]


def test_only_suspicious_pages_are_opened_and_not_too_many():
    many = [ok(f"n{i}") for i in range(30)]
    result = result_of(ok(""), *many, ok("lorem", "Lorem ipsum"), dead("gone", "", *[f"n{i}" for i in range(30)]),
                       dead("other", "n7"))
    assert suspect_pages(result) == [ROOT + p for p in ("lorem", "", "n7", "n0", "n1")]
    result = result_of(*many, *[dead(f"gone{i}", f"n{i}") for i in range(30)])
    assert len(suspect_pages(result)) == visibility.MAX_PAGES
    assert suspect_pages(result_of(*many)) == []
