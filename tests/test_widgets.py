"""Calculator edge-case tests against local pages in real Chromium.

The server records every request, so the tests also prove nothing is ever submitted.
"""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from bughunter.widgets import (assign_broker_roles, assign_roles, check_brokerage, check_defaults, check_labels, emi,
                               parse_number, pick_widget_pages, run_widget_tests, widget_findings)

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

BROKERAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Brokerage Calculator</title></head><body>
<h1>Brokerage Calculator</h1>
<label for="q">Quantity of shares</label><input id="q" type="number" value="10">
<label for="b">Buy price per share</label><input id="b" type="number" value="25000">
<label for="s">Sell price per share</label><input id="s" type="number" value="25000">
<div class="out">{rows}</div>
<p>Delivery trades are free; you only pay the charges levied by the government and the exchange.</p>
<script>
const $ = (id) => document.getElementById(id);
const rupees = (x) => '₹' + x.toFixed(2);
function calc() {{
  const q = +$('q').value, b = +$('b').value, s = +$('s').value;
  if (!(q > 0 && b > 0 && s > 0)) {{ for (const el of document.querySelectorAll('.v')) el.textContent = '-'; return; }}
  const bought = q * b, sold = q * s, turnover = bought + sold;
  {body}
  $('turnover').textContent = rupees(turnover);
}}
for (const id of ['q', 'b', 's']) $(id).addEventListener('input', calc);
calc();
</script></body></html>"""

ROW = '<div><span>{label}</span> <span class="v" id="{id}"></span></div>'
BROKER_ROWS = "".join(ROW.format(label=l, id=i) for l, i in [
    ("Turnover", "turnover"), ("STT", "stt"), ("Exchange transaction charges", "exch"), ("SEBI charges", "sebi"),
    ("GST", "gst"), ("Stamp duty", "stamp"), ("Total charges", "total")])

# Correct, for a delivery trade: STT 0.1% a side, stamp duty 0.015% of the buy side, SEBI ₹10 a crore.
BROKER_GOOD = """
  const stt = 0.001 * turnover, exch = 0.0000297 * turnover, sebi = turnover / 1e6, gst = 0.18 * (exch + sebi),
        stamp = 0.00015 * bought;
  const parts = {stt, exch, sebi, gst, stamp};
  for (const [id, v] of Object.entries(parts)) $(id).textContent = rupees(v);
  $('total').textContent = rupees(Object.values(parts).reduce((a, c) => a + c, 0));"""

# Mistakes seen on a real calculator: no STT anywhere, stamp duty on both sides, SEBI's fee ten times too small.
BROKER_WRONG = """
  const exch = 0.0000345 * turnover, sebi = turnover / 1e7, gst = 0.18 * (exch + sebi), stamp = 0.00015 * turnover;
  const parts = {exch, sebi, gst, stamp};
  for (const [id, v] of Object.entries(parts)) $(id).textContent = rupees(v);
  $('total').textContent = rupees(Object.values(parts).reduce((a, c) => a + c, 0));"""

# A BMI calculator with empty fields, plain text boxes and numbers only in the placeholders. It reports
# each result to Google Ads, the way a Tag Manager event does: a POST, resent as an image GET when the
# POST fails. {ads} is what it sends. The fake hosts are blocked by the harness, so nothing leaves.
BMI = """<!doctype html><html><head><meta charset="utf-8"><title>BMI Calculator</title></head><body>
<h1>BMI Calculator</h1>
<label>Height</label><input id="ft" type="text" placeholder="ft" aria-label="Feet">
<input id="in" type="text" placeholder="in" aria-label="Inches">
<label for="wt">Weight (lb)</label><input id="wt" type="text" placeholder="e.g. 160">
<label for="age">Age (optional)</label><input id="age" type="text" placeholder="20 – 120">
<div><span>Your BMI</span> <span id="bmi">—</span></div>
<div><span>Category</span> <span id="cat">—</span></div>
<script>
const $ = (id) => document.getElementById(id);
function calc() {
  const ft = parseFloat($('ft').value), inch = parseFloat($('in').value) || 0, wt = parseFloat($('wt').value);
  const age = $('age').value;
  if (!ft || !wt) { $('bmi').textContent = '—'; return; }
  const h = ft * 12 + inch, bmi = (703 * wt / (h * h)).toFixed(1);
  $('bmi').textContent = bmi;
  const cat = bmi < 18.5 ? 'Underweight' : bmi < 25 ? 'Normal' : bmi < 30 ? 'Overweight' : 'Obese';
  $('cat').textContent = cat;
  const q = {ads};
  const url = 'https://www.google.com/rmkt/collect/123456/?random=' + Math.random() + '&data=' + encodeURIComponent(q);
  fetch(url, {method: 'POST', keepalive: true}).catch(() => { new Image().src = url + '&fmt=3'; });
  new Image().src = 'https://www.google-analytics.com/g/collect?en=tool_completed&epn.weight=' + wt;
}
for (const id of ['ft', 'in', 'wt', 'age']) $(id).addEventListener('input', calc);
</script></body></html>"""

PAGES = {
    "bmi-leak.html": BMI.replace("{ads}", "'event=tool_completed;tool=bmi;bmi_bucket=' + cat.toLowerCase() + ';age=' + age"),
    "bmi-clean.html": BMI.replace("{ads}", "'event=tool_completed;tool=bmi'"),
    "brokerage-good.html": BROKERAGE.format(rows=BROKER_ROWS, body=BROKER_GOOD),
    "brokerage-wrong.html": BROKERAGE.format(rows=BROKER_ROWS.replace(ROW.format(label="STT", id="stt"), ""),
                                             body=BROKER_WRONG),
    "buggy.html": CALC.format(title="Buggy EMI calculator", body=BUGGY),
    "wrong.html": CALC.format(title="Wrong EMI calculator", body=WRONG),
    "good.html": CALC.format(title="Good EMI calculator", body=GOOD),
    "server.html": CALC.format(title="Server EMI calculator", body=SERVER),
    "lead.html": LEAD,
    # A home loan calculator built from a personal-loan preset: it snaps typed values to small limits.
    "homeclamp.html": CALC.format(title="Home Loan EMI Calculator", body=GOOD)
        .replace('value="₹10,00,000"', 'value="₹5,00,000"', 1)
        .replace("calc();\n</script>",
                 "calc();\nconst limits = {amt: [50000, 1000000], rate: [12, 28], yrs: [1, 5]};\n"
                 "for (const [id, [lo, hi]] of Object.entries(limits)) $(id).addEventListener('change', () => "
                 "{ const v = num($(id).value); $(id).value = String(Math.min(hi, Math.max(lo, isNaN(v) ? lo : v))); "
                 "calc(); });\n</script>", 1),
    "homegood.html": CALC.format(title="Home Loan EMI Calculator", body=GOOD),
    # A loan page carrying a SIP calculator's labels.
    "siplabels.html": CALC.format(title="Home Loan EMI Calculator", body=GOOD)
        .replace(">Loan amount<", ">Monthly Investment<", 1)
        .replace(">Interest rate (% p.a.)<", ">Expected return rate (p.a)<", 1)
        .replace(">Tenure (years)<", ">Time Period<", 1),
    # The heading promises ₹2 lakh for 5 years; the calculator opens at ₹3 lakh for 1 year.
    "preset.html": CALC.format(title="2 Lakh Loan for 5 Years", body=GOOD)
        .replace('value="₹10,00,000"', 'value="₹3,00,000"', 1)
        .replace('value="10 years"', 'value="1 years"', 1),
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


def test_text_boxes_with_numeric_placeholders_are_filled_and_tested(site):
    report = site[0]["bmi-clean.html"]
    assert set(report.fields_tested) >= {"Feet", "Inches", "Weight (lb)", "Age (optional)"}
    assert report.problems == []


def test_values_sent_to_an_ad_network_are_found_and_never_leave(site):
    leak, clean = site[0]["bmi-leak.html"], site[0]["bmi-clean.html"]
    problems = [p for p in leak.problems if p.kind == "ad-leak"]
    details = sorted(p.detail for p in problems)
    assert len(details) == 2, details
    assert details[1] == "typing 20 in 'Age (optional)' sent \"age=20\" to Google Ads"
    assert details[0].startswith('the result "') and '" was sent as "bmi_bucket=' in details[0]
    assert not any(p.kind == "ad-leak" for p in clean.problems)  # the event name alone is fine
    assert clean.leaks_checked and leak.leaks_checked
    # Both the POST and its image-GET resend were caught by the harness, not sent.
    sent = leak.tracker_requests
    assert any("fmt=3" in r for r in sent) and any("fmt=3" not in r and "rmkt" in r for r in sent)
    assert any("google-analytics.com" in r for r in sent)  # analytics: blocked, but not an ad leak

    outcome = {o.name: o for o in widget_findings([leak, clean])}["calculator-ad-leak"]
    finding = outcome.findings[0]
    assert finding.severity.name == "HIGH" and finding.urls == [leak.url]
    assert any("typing 20 in 'Age (optional)' sent \"age=20\" to Google Ads" in e for e in finding.evidence)
    passed = {o.name: o for o in widget_findings([clean])}["calculator-ad-leak"]
    assert passed.findings == [] and "No calculator sent" in passed.passed_note


def test_ad_leak_rules():
    from bughunter.widgets import ad_network, find_ad_leaks
    assert ad_network("https://www.google.com/rmkt/collect/1/") == "Google Ads"
    assert ad_network("https://www.facebook.com/tr?id=1") == "Meta Pixel"
    assert ad_network("https://www.google-analytics.com/g/collect") is None
    ads = "https://www.google.com/ccm/collect?rcb=60&"
    # Typed after the page loaded and sent as a custom parameter: a leak.
    assert len(find_ad_leaks([ads + "en=x", ads + "epn.loan_amount=500000"], [(1, "500000", "Loan")])) == 1
    # The tag's own counters, values sent before anything was typed, and tiny values don't count.
    assert find_ad_leaks([ads + "en=x"], [(0, "60", "Rate")]) == []
    assert find_ad_leaks([ads + "ep.age=35", ads + "ep.age=35"], [(1, "35", "Age")]) == []
    assert find_ad_leaks([ads + "ep.n=5"], [(0, "5", "N")]) == []
    # A result shown in words ("Mild") sent as a parameter is a leak too; numbers and short words aren't matched.
    leaks = find_ad_leaks([ads + "en=x", ads + "ep.tier=mild&ep.score=9"], [(1, "4", "Q1")], {"Mild": "Severity", "9": "Score"})
    assert [p.detail for p in leaks] == ['the result "Mild" was sent as "tier=mild" to Google Ads']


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


def test_home_loan_calculator_that_snaps_to_small_limits(site):
    report = site[0]["homeclamp.html"]
    assert report.range_checked
    assert kinds(report) == {"range-too-small"}
    detail = report.problems[0].detail
    assert "typical home loan (₹50,00,000 at 8.5% for 20 years)" in detail
    assert '"Loan amount" from ₹50,00,000 to 1000000' in detail
    assert '"Interest rate (% p.a.)" from 8.5% to 12' in detail
    assert '"Tenure (years)" from 20 years to 5' in detail
    # ₹10L at 12% for 5 years is what it then shows; the loan typed in costs ₹43,391 a month.
    assert "shows an EMI of ₹22,244 instead of ₹43,391" in detail


def test_home_loan_calculator_with_room_passes(site):
    report = site[0]["homegood.html"]
    assert report.range_checked and report.labels_checked
    assert report.problems == []


def test_loan_page_with_investment_labels(site):
    report = site[0]["siplabels.html"]
    assert kinds(report) == {"label-mismatch"}
    assert '"Monthly Investment"' in report.problems[0].detail
    assert "labels of an investment calculator" in report.problems[0].detail


def test_calculator_opening_values_must_match_the_heading(site):
    report = site[0]["preset.html"]
    assert report.defaults_checked
    assert kinds(report) == {"default-mismatch"}
    assert 'the page is "2 Lakh Loan for 5 Years" but its calculator opens at ₹3,00,000 for 12 months' \
        in report.problems[0].detail


def test_page_fit_findings_and_pass_notes(site):
    outcomes = widget_findings(list(site[0].values()))
    titles = {f.title for o in outcomes for f in o.findings}
    assert "Loan calculator can't hold a typical loan of its own kind (1)" in titles
    assert "Calculator fields are labelled for a different calculator (1)" in titles
    assert "Calculator opens with values that contradict the page title (1)" in titles
    good_only = widget_findings([site[0]["homegood.html"]])
    notes = " ".join(o.passed_note or "" for o in good_only)
    assert "Home and car loan calculators accepted a typical loan of their kind." in notes
    assert "match the page they are on" in notes
    assert "amount and tenure their page heading promises" not in notes  # its heading names none


def test_brokerage_calculator_missing_stt_and_wrong_charges(site):
    report = site[0]["brokerage-wrong.html"]
    assert report.brokerage_checked
    problem = next(p for p in report.problems if p.kind == "brokerage-wrong")
    assert problem.value == "10 shares bought at ₹25,000 and sold at ₹25,000"
    assert problem.field == "Total charges"
    # ₹5,00,000 of turnover: STT ₹500 on delivery; stamp duty ₹37.50 on the buy side, not ₹75; SEBI ₹0.50.
    assert "lists no STT, which every equity trade pays (₹500 here on delivery" in problem.detail
    assert "₹62.50 on intraday" in problem.detail
    assert "stamp duty of ₹75 on both the buy and the sell side; it is due on the buy side only (₹37.50 at 0.015%)" \
        in problem.detail
    assert "SEBI fee of ₹0.05 instead of ₹0.50" in problem.detail
    findings = {f.check: f for o in widget_findings([report]) for f in o.findings}
    finding = findings["calculator-brokerage"]
    assert finding.severity.label == "High"
    assert finding.title == "Brokerage calculator gets the statutory charges wrong (1)"
    assert finding.evidence[0].endswith("for 10 shares bought at ₹25,000 and sold at ₹25,000, it lists no STT, which "
                                        "every equity trade pays (₹500 here on delivery at 0.1% a side, ₹62.50 on "
                                        "intraday at 0.025% of the sell side); charges stamp duty of ₹75 on both the "
                                        "buy and the sell side; it is due on the buy side only (₹37.50 at 0.015%); "
                                        "shows a SEBI fee of ₹0.05 instead of ₹0.50 (₹10 per crore of turnover)")


def test_correct_brokerage_calculator_passes(site):
    report = site[0]["brokerage-good.html"]
    assert report.brokerage_checked and report.problems == []
    notes = " ".join(o.passed_note or "" for o in widget_findings([report]))
    assert "Brokerage calculators list STT" in notes
    # Without a brokerage calculator, no claim about one.
    notes = " ".join(o.passed_note or "" for o in widget_findings([site[0]["good.html"]]))
    assert "Brokerage" not in notes


def test_brokerage_rules():
    fields = [{"label": l, "name": "", "id": "", "index": i, "value": v, "type": "number"}
              for i, (l, v) in enumerate([("Quantity of shares", "100"), ("Buy price per share", "1000"),
                                          ("Sell price per share", "1010")])]
    roles = assign_broker_roles(fields)
    assert {r: f["index"] for r, f in roles.items()} == {"quantity": 0, "buy": 1, "sell": 2}
    vals = {0: "100", 1: "1000", 2: "1010"}
    labels = {"a": "Stamp Duty", "b": "SEBI charges", "c": "Exchange Transaction Charges", "d": "Total Charges"}
    # Intraday, correct: stamp 0.003% of ₹1,00,000 = ₹3; SEBI ₹0.20; STT inside the total without a line.
    ok = {"a": "₹3.00", "b": "₹0.20", "c": "₹5.97", "d": "₹34.42"}
    assert check_brokerage(roles, ok, labels, vals, {}) == (True, None)
    # The same, but STT is on a line of its own the results didn't change (e.g. "STT" next to "₹0").
    assert check_brokerage(roles, {**ok, "d": "₹9.17"}, labels, vals, {"x": "STT"}) == (True, None)
    # Neither a line nor room in the total for it: STT is missing.
    ran, problem = check_brokerage(roles, {**ok, "d": "₹9.17"}, labels, vals, {})
    assert ran and "lists no STT" in problem.detail
    # Not a brokerage calculator: no quantity field, or no itemised charges.
    assert check_brokerage({k: v for k, v in roles.items() if k != "quantity"}, ok, labels, vals, {}) == (False, None)
    assert check_brokerage(roles, {"d": "₹9.17"}, labels, vals, {}) == (False, None)


def test_label_and_default_rules():
    loan = [{"label": "Loan amount", "name": "", "id": "", "index": 0, "value": "₹5,00,000", "type": "text"},
            {"label": "Tenure (Months)", "name": "", "id": "", "index": 1, "value": "60", "type": "text"}]
    fd = [{"label": "Deposit amount", "name": "", "id": "", "index": 0, "value": "1,00,000", "type": "text"},
          {"label": "Interest rate", "name": "", "id": "", "index": 1, "value": "7", "type": "text"}]
    assert check_labels("Fixed Deposit Calculator", fd) == (True, None)  # FDs have interest rates too
    assert check_labels("Home Loan EMI Calculator", loan) == (True, None)
    assert check_labels("Loan vs SIP: which first?", loan) == (False, None)  # about both
    roles = assign_roles(loan)
    assert check_defaults("5 Lakh Loan for 5 Years", roles) == (True, None)
    assert check_defaults("Home loans up to 5 crore", roles) == (False, None)  # a limit, not a promise
    assert check_defaults("Personal Loan EMI Calculator", roles) == (False, None)
    # A typed box and its slider share a label: the box is the amount field.
    slider = {**loan[0], "index": 2, "type": "range"}
    assert assign_roles(loan + [slider])["principal"]["index"] == 0


def test_many_calculators_are_spread_across_loan_types():
    base = "https://bank.test/"
    paths = ["", "emi-calculator/"] + [f"emi-calculator/{s}/" for s in (
        "hdb-emi-calculator", "ubi-emi-calculator", "sbi-home-loan-calculator", "pnb-home-loan-calculator",
        "bob-home-loan-calculator", "home-loan-emi-calculator", "car-loan-emi-calculator", "icici-car-loan-calculator",
        "2-lakh-loan-for-5-years", "3-lakh-loan-for-5-years", "4-lakh-loan-emi-calculator")]
    pages = {base + p: SimpleNamespace(url=base + p, final_url=base + p, fetched=True, broken=False, is_html=True)
             for p in paths}
    chosen = pick_widget_pages(SimpleNamespace(pages=pages, root_url=base), 6)
    assert len(chosen) == 6 and chosen[-1] == base  # the homepage keeps its place
    slugs = " ".join(chosen)
    assert "home-loan" in slugs and "car-loan" in slugs and "lakh" in slugs

    # The page limit stopped the crawl before the home loan calculators, but the sitemap lists them;
    # and articles that merely mention EMIs don't take calculators' places.
    crawled = {u: p for u, p in pages.items() if "home-loan" not in u}
    crawled.update({base + f"advice/{s}/": SimpleNamespace(url=base + f"advice/{s}/", final_url=base + f"advice/{s}/",
                                                          fetched=True, broken=False, is_html=True)
                    for s in ("what-is-emi-and-how-banks-work-it-out", "emi-or-lump-sum-for-weddings-and-travel")})
    result = SimpleNamespace(pages=crawled, root_url=base, sitemap_urls=[u for u in pages if "home-loan" in u])
    chosen = pick_widget_pages(result, 7)
    assert any("home-loan" in u for u in chosen)
    assert sum("advice/" in u for u in chosen) <= 1  # one per section at most, from the first pass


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
    assert round(emi(8_000_000, 7.1, 240)) == 62_505  # matches a lender's own calculator to the rupee
    assert emi(120_000, 0, 12) == 10_000
