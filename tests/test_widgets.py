"""Calculator edge-case tests against local pages in real Chromium.

The server records every request, so the tests also prove nothing is ever submitted.
"""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bughunter.widgets import emi, parse_number, run_widget_tests, widget_findings

CALC = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head><body>
<h1>{title}</h1>
<div class="calc">
  <label for="amt">Loan amount</label><input id="amt" type="text" value="₹10,00,000">
  <label for="rate">Interest rate (% p.a.)</label><input id="rate" type="text" value="9 %">
  <label for="yrs">Tenure (years)</label><input id="yrs" type="text" value="10 years">
  <div class="out"><span>Monthly EMI</span><span id="emi"></span></div>
  <div class="out"><span>Total interest</span><span id="interest"></span></div>
</div>
<p>Other content: our team, our story.</p>
<script>
const $ = (id) => document.getElementById(id);
const num = (s) => parseFloat(String(s).replace(/[^0-9.\\-]/g, ''));
const money = (x) => '₹' + Math.round(x).toLocaleString('en-IN');
function calc() {{
  const p = num($('amt').value), annual = num($('rate').value), years = num($('yrs').value);
  {body}
}}
for (const id of ['amt', 'rate', 'yrs']) $(id).addEventListener('input', calc);
calc();
</script></body></html>"""

# Rate 0 -> NaN, tenure 0 -> Infinity, negatives accepted, letters crash.
BUGGY = """
  if (isNaN(p)) logBadInput(p);
  const r = annual / 1200, n = years * 12, g = Math.pow(1 + r, n);
  const e = p * r * g / (g - 1);
  $('emi').textContent = '₹' + (isFinite(e) || isNaN(e) ? Math.round(e) : e);
  $('interest').textContent = money(e * n - p);"""

# Flat interest instead of reducing balance: a wrong EMI.
WRONG = """
  if (!(p > 0 && years > 0 && annual >= 0)) { $('emi').textContent = 'Enter valid values'; return; }
  const n = years * 12, e = (p + p * annual / 100 * years) / n;
  $('emi').textContent = money(e);
  $('interest').textContent = money(e * n - p);"""

GOOD = """
  if (!(p > 0 && years > 0 && annual >= 0 && annual < 50 && p < 1e9 && years <= 40)) {
    $('emi').textContent = 'Enter valid values'; $('interest').textContent = '-'; return; }
  const r = annual / 1200, n = years * 12;
  const e = r === 0 ? p / n : p * r * Math.pow(1 + r, n) / (Math.pow(1 + r, n) - 1);
  $('emi').textContent = money(e);
  $('interest').textContent = money(e * n - p);"""

# Asks the server to compute: the tester blocks the POST, so it must not judge the result.
SERVER = """
  fetch('/api/emi', {method: 'POST', body: JSON.stringify({p, annual, years})})
    .then((r) => r.json()).then((d) => { $('emi').textContent = money(d.emi); })
    .catch(() => { $('emi').textContent = '₹NaN'; });"""

LEAD = """<!doctype html><html><head><meta charset="utf-8"><title>Apply</title></head><body>
<form action="/lead" method="post">
  <label for="nm">Your name</label><input id="nm" name="full_name" type="text">
  <input name="mobile" type="text" placeholder="Mobile number">
  <input name="email" type="text" placeholder="Email address">
  <label for="la">Loan amount</label><input id="la" name="loan_amount" type="number" value="2500000"
    onchange="this.form.requestSubmit()">
  <input name="ref_code" type="text">
  <button type="submit">Get a call back</button>
</form>
<script>document.querySelector('form').addEventListener('input', () => fetch('/track', {method: 'POST'}));</script>
</body></html>"""

PAGES = {
    "buggy.html": CALC.format(title="Buggy EMI calculator", body=BUGGY),
    "wrong.html": CALC.format(title="Wrong EMI calculator", body=WRONG),
    "good.html": CALC.format(title="Good EMI calculator", body=GOOD),
    "server.html": CALC.format(title="Server EMI calculator", body=SERVER),
    "lead.html": LEAD,
    # Works, but its blur handler throws on every value, like a number formatter given a number.
    "blur.html": CALC.format(title="Blur-crash EMI calculator", body=GOOD).replace(
        "calc();\n</script>",
        "calc();\nfor (const id of ['amt', 'rate', 'yrs']) $(id).addEventListener('blur', () => "
        "{ const v = num($(id).value); v.replace(',', ''); });\n</script>", 1),
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    for name, html in PAGES.items():
        (root / name).write_text(html, encoding="utf-8")
    requests: list[tuple[str, str]] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(("GET", self.path))
            super().do_GET()

        def do_POST(self):  # must never happen
            requests.append(("POST", self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"emi": 1}')

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    urls = [base + name for name in PAGES]
    reports = {r.url.rsplit("/", 1)[-1]: r for r in asyncio.run(run_widget_tests(urls))}
    yield reports, requests
    server.shutdown()


def kinds(report):
    return {p.kind for p in report.problems}


def test_nothing_is_ever_submitted(site):
    reports, requests = site
    assert [r for r in requests if r[0] != "GET"] == []
    assert not any(path.split("?")[0] == "/lead" for _, path in requests)  # the form target, never reached
    assert reports["lead.html"].submits_blocked >= 1  # the page tried; the harness stopped it


def test_buggy_calculator_edge_cases_are_found(site):
    report = site[0]["buggy.html"]
    assert {"bad-output", "negative", "crash"} <= kinds(report)
    assert "crash-any" not in kinds(report)  # ordinary values work; only letters crash it
    evidence = " ".join(p.field + " " + p.value + " " + p.detail for p in report.problems)
    assert "NaN" in evidence or "Infinity" in evidence
    assert "logBadInput" in evidence


def test_wrong_emi_formula_is_found(site):
    problem = next(p for p in site[0]["wrong.html"].problems if p.kind == "emi-wrong")
    # Flat interest: (₹10L + ₹10L x 9% x 10 years) / 120 months = ₹15,833; the real EMI is ₹12,668.
    assert "shows ₹15,833" in problem.detail
    assert "standard EMI formula gives ₹12,668" in problem.detail


def test_correct_calculator_has_no_findings(site):
    report = site[0]["good.html"]
    assert report.fields_tested and report.problems == []
    assert report.emi_checked and report.totals_checked  # the maths really was compared, not skipped


def test_pass_notes_only_claim_checks_that_ran(site):
    lead_only = widget_findings([site[0]["lead.html"]])
    notes = " ".join(o.passed_note for o in lead_only if not o.findings)
    assert "EMI" not in notes  # no EMI calculator there, so no "EMI calculators match" claim


def test_error_on_every_value_is_reported_as_such(site):
    report = site[0]["blur.html"]
    assert kinds(report) == {"crash-any"}  # one finding, not a "crash on unusual input" per field
    assert "replace is not a function" in report.problems[0].detail
    outcomes = widget_findings([report])
    titles = [f.title for o in outcomes for f in o.findings]
    assert titles == ["Calculator throws a JavaScript error whenever a field is changed (1)"]
    notes = " ".join(o.passed_note or "" for o in outcomes)
    assert "No calculator threw a JavaScript error on edge-case input" not in notes


def test_server_side_calculator_is_not_judged(site):
    report = site[0]["server.html"]
    assert report.problems == []
    assert any("sends data to the site's server" in note for note in report.notes)


def test_personal_fields_are_never_touched_and_form_checks_run(site):
    reports, _ = site
    lead = reports["lead.html"]
    assert all("name" not in f.lower() and "mobile" not in f.lower() for f in lead.fields_tested)
    findings = {f.check: f for o in widget_findings(list(reports.values())) for f in o.findings}
    assert "mobile" in findings["form-phone-keyboard"].evidence[0]
    assert "email" in findings["form-email-keyboard"].evidence[0]
    assert "ref_code" in findings["form-unlabeled"].evidence[0]
    assert findings["calculator-math"].severity.label == "High"


def test_number_parsing_and_emi():
    assert parse_number("₹80,00,000") == 8_000_000
    assert parse_number("7.1 %") == 7.1
    assert parse_number("50L") == 5_000_000
    assert parse_number("1.5 Cr") == 15_000_000
    assert round(emi(8_000_000, 7.1, 240)) == 62_505  # matches Ambak's calculator to the rupee
    assert emi(120_000, 0, 12) == 10_000
