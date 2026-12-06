"""Bug video: plan the scenes, then record a real video of a local buggy site."""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bughunter.models import Demo, Finding, Severity
from bughunter.recorder import plan_scenes, record_bug_video, short_title

HOME = """<!doctype html><html><head><meta charset="utf-8"><title>Home</title></head><body>
<h1>Home loans</h1><p>Compare rates from Induslnd Bank and others.</p>
<p style="margin-top:1200px">Read about <a href="/careers.html">careers</a>.</p>
</body></html>"""

CALC = """<!doctype html><html><head><meta charset="utf-8"><title>EMI</title></head><body>
<label for="yrs">Loan tenure (years)</label><input id="yrs" type="text" value="20">
<div><span>Monthly EMI</span> <span id="emi"></span></div>
<form action="/lead" method="post"><input name="mobile" placeholder="Mobile"></form>
<script>
const yrs = document.getElementById('yrs');
function calc() {
  const n = parseFloat(yrs.value) * 12, r = 0.0075;
  const e = n ? 1000000 * r * Math.pow(1 + r, n) / (Math.pow(1 + r, n) - 1) : Infinity;
  document.getElementById('emi').textContent = isFinite(e) ? '₹' + Math.round(e) : '₹∞';
  if (!isFinite(e)) document.querySelector('form').requestSubmit();
}
yrs.addEventListener('input', calc); calc();
</script></body></html>"""


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("videosite")
    (root / "index.html").write_text(HOME, encoding="utf-8")
    (root / "calc.html").write_text(CALC, encoding="utf-8")
    requests = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(("GET", self.path))
            super().do_GET()

        def do_POST(self):
            requests.append(("POST", self.path))
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/", requests
    server.shutdown()


def findings_for(base: str) -> list[Finding]:
    return [
        Finding("calculator-edge-cases", Severity.MEDIUM, "Calculator breaks on unusual input (1)", "d",
                demos=[Demo(base + "calc.html", 'Typing "0" in "Loan tenure (years)" makes the calculator show "₹∞".',
                            highlight="₹∞", field="Loan tenure (years)", value="0")]),
        Finding("broken-links", Severity.HIGH, "Broken internal links (1)", "d",
                demos=[Demo(base, "This link is on the page, so visitors click it…", link=base + "careers.html"),
                       Demo(base + "careers.html", "…and it leads to a 404 error page.")]),
        Finding("ai-typos", Severity.LOW, "Typos and grammar mistakes (2)", "d",
                demos=[Demo(base, "The bank name is misspelled.", highlight="Induslnd Bank"),
                       Demo(base, "Text the page doesn't have.", highlight="this text is not on the page")]),
        Finding("sitemap-redirects", Severity.LOW, "The sitemap lists URLs that redirect (1)", "d"),  # no demo
    ]


def test_scenes_are_ordered_and_paired():
    scenes = plan_scenes(findings_for("http://x.test/"), max_scenes=4)
    assert [s.finding.check for s in scenes] == ["broken-links", "broken-links", "calculator-edge-cases", "ai-typos"]
    assert short_title("Calculator breaks on unusual input (1)") == "Calculator breaks on unusual input"
    assert short_title("Broken placeholder text visible on pages (NaN)") == "Broken placeholder text visible on pages"


def test_records_a_video_with_captions_and_never_submits(site, tmp_path):
    base, requests = site
    out = tmp_path / "bugs.webm"
    video = asyncio.run(record_bug_video(findings_for(base), "example.test", out, max_scenes=6,
                                         signature="Found by a tester"))
    assert out.exists() and out.stat().st_size > 20_000
    assert len(video.shown) == 4  # link, 404, calculator, typo
    assert len(video.skipped) == 1 and "not on the page" in video.skipped[0]
    srt = video.srt_path.read_text(encoding="utf-8")
    assert "makes the calculator show" in srt and "Found by a tester" in srt
    assert "00:00:00,000 -->" in srt
    assert [r for r in requests if r[0] != "GET"] == []  # the page tried to submit; nothing got out


def test_highlight_tries_whole_quote_then_longest_lines():
    from bughunter.recorder import highlight_candidates

    assert highlight_candidates("full rate band:\n7.25% – 8.65% p.a.") == [
        "full rate band: 7.25% – 8.65% p.a.", "7.25% – 8.65% p.a.", "full rate band:"]


def test_lookalike_typos_get_an_explanation():
    from bughunter.ai_review import Issue, _lookalike_caption

    caption = _lookalike_caption(Issue("typo", "Induslnd Bank", "x", 'Correct it to "IndusInd Bank".', "high", "p"))
    assert "lowercase L instead of a capital I" in caption
    assert _lookalike_caption(Issue("typo", "lower you EMI", "x", "lower your EMI", "high", "p")) is None
