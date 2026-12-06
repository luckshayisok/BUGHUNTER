"""Edge-case testing of calculators, and read-only checks of form fields.

For each chosen page, in a real browser:

* Calculators: number fields (loan amount, rate, tenure...) are set to unusual values
  (0, negative, empty, letters, huge) one at a time, and the results the page shows
  are checked for NaN, Infinity, "undefined", exponent notation, negative amounts and
  JavaScript errors. EMI calculators are also checked against the standard EMI
  formula, and their totals against their own EMI.
* Forms: phone and email fields that open the wrong keyboard on phones, and fields
  with no label at all. These are read from the HTML; nothing is typed into them.

Safety, enforced in code rather than by convention:
* every request other than GET is blocked at the network level, so nothing the
  page does can submit, save or send anything;
* form submission, form.submit(), requestSubmit() and window.open are disabled
  before the page's own scripts run;
* nothing is clicked and no key is pressed: only field values are changed;
* personal fields (name, phone, email, PAN, OTP, address, PIN code, card, search...)
  are never touched.
"""

from __future__ import annotations

import re
from contextlib import suppress
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable

from .crawler import CrawlResult, site_key
from .models import CheckOutcome, Demo, Finding, Severity
from .sampling import _final

SETTLE_MS = 1_500
STEP_MS = 400  # wait after changing a value, for the page to recalculate
MAX_FIELDS_PER_PAGE = 6
EMI_TOLERANCE = 0.01  # 1%

HARNESS_JS = r"""
(() => {
  if (window.__bh) return;
  const bh = window.__bh = { submits: 0 };

  // Safety: while we test, nothing on this page can submit a form or open a window.
  window.addEventListener('submit', (e) => { e.preventDefault(); e.stopImmediatePropagation(); bh.submits++; }, true);
  HTMLFormElement.prototype.submit = function () { bh.submits++; };
  HTMLFormElement.prototype.requestSubmit = function () { bh.submits++; };
  window.open = function () { return null; };

  const SENSITIVE = /phone|mobile|whats ?app|e-?mail|\bname\b|full ?name|first ?name|last ?name|your ?name|\bpan\b|pan ?(card|number|no)|aadha|\botp\b|pass(word)?|\bdob\b|birth|address|pin ?code|pincode|\bzip\b|postal|\bcity\b|card|cvv|account|ifsc|\bupi\b|search|coupon|promo|captcha|company|employer|message|comment|referral/i;
  const SENSITIVE_AUTOCOMPLETE = /tel|email|name|address|postal|cc-|bday|one-time-code/i;
  const NUMERIC_HINT = /amount|rate|interest|tenure|year|month|salary|income|price|emi|loan|age|duration|term|%|₹/i;
  const SKIP_TYPES = ['hidden', 'submit', 'button', 'reset', 'image', 'file', 'checkbox', 'radio', 'color',
                      'date', 'datetime-local', 'month', 'week', 'time'];

  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const explicitLabel = (el) => !!(clean(el.getAttribute('aria-label')) || el.getAttribute('aria-labelledby')
    || (el.labels && el.labels.length && clean(el.labels[0].innerText)) || clean(el.title));

  bh.labelOf = (el) => {
    const aria = clean(el.getAttribute('aria-label'));
    if (aria) return aria;
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const t = clean(by.split(/\s+/).map((id) => document.getElementById(id)).filter(Boolean).map((n) => n.innerText).join(' '));
      if (t) return t;
    }
    if (el.labels && el.labels.length && clean(el.labels[0].innerText)) return clean(el.labels[0].innerText);
    if (clean(el.title)) return clean(el.title);
    // Nearby text: the first short line of words in a small surrounding block.
    let node = el.parentElement;
    for (let i = 0; i < 4 && node; i++, node = node.parentElement) {
      const text = node.innerText || '';
      if (text.length > 300) break;
      for (const line of text.split('\n')) {
        const t = clean(line);
        if (t.length >= 3 && t.length <= 60 && /[a-z]{3}/i.test(t) && t !== clean(el.value)) return t;
      }
    }
    return clean(el.placeholder) || clean(el.name) || clean(el.id);
  };

  bh.discover = () => {
    const fields = [], forms = [];
    let n = 0;
    for (const el of document.querySelectorAll('input, select, textarea')) {
      const type = (el.type || 'text').toLowerCase();
      if (SKIP_TYPES.includes(type) || !visible(el)) continue;
      const label = bh.labelOf(el);
      const autocomplete = el.getAttribute('autocomplete') || '';
      const hay = [el.name, el.id, el.getAttribute('aria-label'), el.placeholder, label].join(' ');
      const sensitive = SENSITIVE.test(hay) || SENSITIVE_AUTOCOMPLETE.test(autocomplete)
        || ['tel', 'email', 'password', 'search', 'url'].includes(type);
      const info = { label, name: el.name || '', id: el.id || '', type, tag: el.tagName.toLowerCase(),
                     inputmode: el.inputMode || '', placeholder: clean(el.placeholder), autocomplete,
                     explicit_label: explicitLabel(el), in_form: !!el.closest('form'), sensitive };
      forms.push(info);
      if (el.tagName !== 'INPUT' || sensitive || el.readOnly || el.disabled) continue;
      if (!['text', 'number', 'range'].includes(type)) continue;
      if (!(type !== 'text' || /\d/.test(el.value) || NUMERIC_HINT.test(hay))) continue;
      el.dataset.bhField = String(n);
      fields.push({ ...info, index: n++, value: el.value, min: el.min || '', max: el.max || '' });
    }
    return { fields, forms };
  };

  const fieldEl = (i) => document.querySelector(`[data-bh-field="${i}"]`);

  // Change a value the way typing would, without pressing any key: works with React and Vue.
  bh.set = (i, value) => {
    const el = fieldEl(i);
    if (!el) return false;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(el, value);
    for (const type of ['input', 'keyup', 'change']) el.dispatchEvent(new Event(type, { bubbles: true }));
    el.dispatchEvent(new FocusEvent('focusout', { bubbles: true }));
    el.dispatchEvent(new FocusEvent('blur'));
    return true;
  };

  bh.values = () => Array.from(document.querySelectorAll('[data-bh-field]')).map((el) => [Number(el.dataset.bhField), el.value]);

  // Every short leaf element's text, keyed by a stable id, so changes can be spotted.
  let nextLeaf = 0;
  bh.snapshot = () => {
    const out = {};
    if (!document.body) return out;
    for (const el of document.body.querySelectorAll('*')) {
      if (el.children.length || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(el.tagName)) continue;
      const t = clean(el.textContent);
      if (!t || t.length > 120) continue;
      if (!el.dataset.bhLeaf) el.dataset.bhLeaf = String(nextLeaf++);
      out[el.dataset.bhLeaf] = t;
    }
    return out;
  };

  // The label shown next to a result: "Monthly EMI" for "₹62,505".
  bh.labelNear = (id) => {
    const el = document.querySelector(`[data-bh-leaf="${id}"]`);
    if (!el) return '';
    const own = clean((el.parentElement ? el.parentElement.innerText : '').replace(el.textContent, ''));
    if (own && own.length <= 60 && /[a-z]{2}/i.test(own)) return own;
    let node = el;
    for (let depth = 0; depth < 4 && node; depth++, node = node.parentElement) {
      let sib = node.previousElementSibling;
      for (let k = 0; k < 3 && sib; k++, sib = sib.previousElementSibling) {
        const t = clean(sib.innerText);
        if (t && t.length <= 60 && /[a-z]{2}/i.test(t)) return t;
      }
    }
    return '';
  };
})();
"""

BAD_OUTPUT = re.compile(r"\bNaN\b|\bInfinity\b|∞|\bundefined\b|\[object Object\]|\d(?:\.\d+)?e[+-]?\d{2,}")
NEGATIVE_MONEY = re.compile(r"(?:₹|Rs\.?|INR|\$)\s*-\s*\d|-\s*(?:₹|Rs\.?|INR|\$)\s*\d", re.I)

ROLE_PATTERNS = [  # checked in this order: "Loan tenure" is a tenure, not an amount
    ("rate", re.compile(r"interest|\brate\b|\broi\b|_rate|rate_", re.I)),
    ("tenure", re.compile(r"tenure|term|duration|period|years?|months?|\byrs?\b", re.I)),
    ("principal", re.compile(r"amount|principal|loan", re.I)),
]
EMI_LABEL = re.compile(r"\bemi\b|monthly (?:payment|instal)", re.I)
INTEREST_LABEL = re.compile(r"(?:total )?interest(?: payable| amount)?", re.I)
TOTAL_LABEL = re.compile(r"total (?:amount|payable|payment|repayment)|amount payable", re.I)

PHONE_HINT = re.compile(r"phone|mobile|whats ?app|contact (?:no|number)", re.I)
EMAIL_HINT = re.compile(r"e-?mail", re.I)


@dataclass
class Problem:
    kind: str  # bad-output, negative, crash, emi-wrong, totals-wrong
    field: str  # the field changed, or the result checked
    value: str  # the value entered
    detail: str
    # To replay it in the bug video: which field to type what into, and what to outline after.
    replay_field: str = ""
    replay_value: str | None = None
    shown: str = ""


@dataclass
class WidgetPageReport:
    url: str
    fields_tested: list[str] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    form_fields: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    blocked_requests: list[str] = field(default_factory=list)
    submits_blocked: int = 0
    emi_checked: bool = False  # an EMI calculator was found and its maths compared with the formula
    totals_checked: bool = False
    error: str | None = None


# ------------------------------------------------------------------ numbers


def parse_number(text: str) -> float | None:
    """'₹80,00,000' -> 8000000, '7.1 %' -> 7.1, '20 years' -> 20, '50L' -> 5000000, '1.5 Cr' -> 15000000."""
    t = (text or "").lower().replace(",", "").replace("₹", "").replace("rs.", "").replace("inr", "")
    m = re.search(r"-?\d+(?:\.\d+)?", t)
    if not m:
        return None
    value = float(m.group())
    rest = t[m.end():].strip()
    if re.match(r"(?:cr\b|crore)", rest):
        value *= 1e7
    elif re.match(r"(?:l\b|lakh|lac)", rest):
        value *= 1e5
    elif re.match(r"k\b", rest):
        value *= 1e3
    return value


def emi(principal: float, annual_rate: float, months: float) -> float:
    """Standard reducing-balance EMI."""
    r = annual_rate / 1200
    if months <= 0:
        return float("nan")
    if r == 0:
        return principal / months
    growth = (1 + r) ** months
    return principal * r * growth / (growth - 1)


def _close(shown: float, expected: float, slack: float = 2) -> bool:
    return abs(shown - expected) <= max(EMI_TOLERANCE * abs(expected), slack)


def _rupees(value: float) -> str:
    return f"₹{value:,.0f}"


def assign_roles(fields: list[dict]) -> dict[str, dict]:
    """Which field is the loan amount, the interest rate and the tenure (only when unambiguous)."""
    found: dict[str, list[dict]] = defaultdict(list)
    for f in fields:
        hay = " ".join([f.get("label", ""), f.get("name", ""), f.get("id", "")])
        for role, pattern in ROLE_PATTERNS:
            if pattern.search(hay):
                found[role].append(f)
                break
    return {role: items[0] for role, items in found.items() if len(items) == 1}


def _tenure_months(f: dict, value: float) -> tuple[float, bool]:
    """(months, sure): years unless the field says months; a bare number over 50 is ambiguous."""
    hay = " ".join([f.get("label", ""), f.get("name", ""), f.get("id", ""), f.get("current", "")]).lower()
    if "month" in hay:
        return value, True
    if re.search(r"year|yr", hay):
        return value * 12, True
    return value * 12, value <= 50


def check_emi(roles: dict[str, dict], outputs: dict[str, str], labels: dict[str, str],
              values: dict[int, str]) -> tuple[bool, Problem | None]:
    """Compare the EMI the page shows with the standard formula, for the values in its fields.

    Returns (checked, problem): checked is False when the page isn't a recognisable EMI calculator.
    """
    if not {"principal", "rate", "tenure"} <= roles.keys():
        return False, None
    emi_ids = [i for i in outputs if EMI_LABEL.search(labels.get(i, "")) and "total" not in labels.get(i, "").lower()]
    if not emi_ids:
        return False, None
    principal = parse_number(values.get(roles["principal"]["index"], ""))
    rate = parse_number(values.get(roles["rate"]["index"], ""))
    tenure_text = values.get(roles["tenure"]["index"], "")
    tenure = parse_number(tenure_text)
    shown = parse_number(outputs[emi_ids[0]])
    if not all(v and v > 0 for v in (principal, rate, tenure, shown)) or rate > 50:
        return False, None
    months, sure = _tenure_months({**roles["tenure"], "current": tenure_text}, tenure)
    expected = emi(principal, rate, months)
    if _close(shown, expected):
        return True, None
    # Before accusing the page, rule out readings of its fields we might have got wrong.
    alternatives = [emi(principal, rate, tenure), emi(principal, rate, tenure * 12)]
    if not sure or any(_close(shown, alt) for alt in alternatives):
        return False, None
    off = (shown - expected) / expected * 100
    return True, Problem(
        "emi-wrong", labels.get(emi_ids[0], "EMI"), f"{_rupees(principal)} at {rate:g}% for {months:g} months",
        f"shows {_rupees(shown)} but the standard EMI formula gives {_rupees(expected)} ({off:+.1f}%)",
    )


def check_totals(outputs: dict[str, str], labels: dict[str, str], roles: dict[str, dict],
                 values: dict[int, str]) -> tuple[bool, Problem | None]:
    """Total interest should be EMI x months - loan amount, and total payable EMI x months."""
    if not {"principal", "tenure"} <= roles.keys():
        return False, None
    by_label = {}
    for i, text in outputs.items():
        label = labels.get(i, "")
        if EMI_LABEL.search(label) and "total" not in label.lower():
            by_label.setdefault("emi", parse_number(text))
        elif TOTAL_LABEL.search(label):
            by_label.setdefault("total", parse_number(text))
        elif INTEREST_LABEL.search(label) and "rate" not in label.lower():
            by_label.setdefault("interest", parse_number(text))
    principal = parse_number(values.get(roles["principal"]["index"], ""))
    tenure_text = values.get(roles["tenure"]["index"], "")
    tenure = parse_number(tenure_text)
    monthly = by_label.get("emi")
    if not (principal and tenure and monthly) or ("interest" not in by_label and "total" not in by_label):
        return False, None
    months, sure = _tenure_months({**roles["tenure"], "current": tenure_text}, tenure)
    if not sure:
        return False, None
    paid = monthly * months
    slack = months + 10  # the EMI shown is rounded to the rupee
    if by_label.get("interest") is not None and not _close(by_label["interest"], paid - principal, slack):
        return True, Problem("totals-wrong", "Total interest", f"EMI {_rupees(monthly)} for {months:g} months",
                       f"shows {_rupees(by_label['interest'])} but EMI x months - loan amount = {_rupees(paid - principal)}")
    if by_label.get("total") is not None and not _close(by_label["total"], paid, slack):
        return True, Problem("totals-wrong", "Total amount payable", f"EMI {_rupees(monthly)} for {months:g} months",
                       f"shows {_rupees(by_label['total'])} but EMI x months = {_rupees(paid)}")
    return True, None


def _probe_value(current: str) -> str:
    """A different, ordinary value for a field, to see which results depend on it."""
    number = parse_number(current)
    if not number or number <= 0:
        return "12"
    new = number * 1.5 if number >= 10 else number + 1
    return f"{new:.2f}".rstrip("0").rstrip(".")


def _bad_part(text: str) -> str:
    """The broken bit to outline: "₹∞" rather than the whole results panel."""
    m = BAD_OUTPUT.search(text)
    if not m:
        return text[:40]
    start = max(0, text.rfind(" ", 0, m.start()) + 1)
    end = text.find(" ", m.end())
    return text[start:end if end != -1 else len(text)]


def _edge_values(f: dict) -> list[str]:
    values = ["0", "-5", "", "99999999999"]
    if f["type"] == "text":
        values.insert(3, "abc")
    return values


# ------------------------------------------------------------------ browser


async def run_widget_tests(urls: list[str], progress: Callable[[str], None] | None = None) -> list[WidgetPageReport]:
    from playwright.async_api import async_playwright

    from .browser_checks import DESKTOP

    reports: list[WidgetPageReport] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            context = await browser.new_context(**DESKTOP)
            await context.add_init_script(HARNESS_JS)
            for i, url in enumerate(urls, 1):
                if progress:
                    progress(f"Calculator and form check {i}/{len(urls)}: {url}")
                report = WidgetPageReport(url)
                page = await context.new_page()
                try:
                    await _test_page(page, report)
                except Exception as exc:  # one odd page must not stop the audit
                    report.error = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
                finally:
                    with suppress(Exception):
                        report.submits_blocked = await page.evaluate("() => window.__bh ? window.__bh.submits : 0")
                    await page.close()
                reports.append(report)
        finally:
            await browser.close()
    return reports


async def _test_page(page, report: WidgetPageReport) -> None:
    from .browser_checks import _load

    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc).strip().splitlines()[0][:200] if str(exc).strip() else "error"))

    async def guard(route) -> None:
        # Safety net: only GET requests leave the browser, so nothing can be submitted or saved.
        if route.request.method != "GET":
            report.blocked_requests.append(f"{route.request.method} {route.request.url[:120]}")
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", guard)
    report.error = await _load(page, report.url, SETTLE_MS)
    if report.error:
        return

    found = await page.evaluate("() => window.__bh ? window.__bh.discover() : {fields: [], forms: []}")
    report.form_fields = found["forms"]
    fields = found["fields"][:MAX_FIELDS_PER_PAGE]
    if not fields:
        return
    blocked_on_load = len(report.blocked_requests)
    start_url = page.url

    async def set_value(f: dict, value: str) -> None:
        await page.evaluate("([i, v]) => window.__bh.set(i, v)", [f["index"], value])
        await page.wait_for_timeout(STEP_MS)

    async def snapshot() -> dict[str, str]:
        return await page.evaluate("() => window.__bh.snapshot()")

    async def values() -> dict[int, str]:
        return {int(i): v for i, v in await page.evaluate("() => window.__bh.values()")}

    def changed(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
        return {i: t for i, t in after.items() if before.get(i) != t}

    try:
        # 1. Find the results: change one field to an ordinary value and see what updates.
        roles = assign_roles(fields)
        probe = roles.get("principal") or fields[0]
        base = await snapshot()
        await page.wait_for_timeout(STEP_MS)
        noise = set(changed(base, await snapshot()))  # tickers, carousels and timers change on their own
        errors_before_probe = len(errors)
        await set_value(probe, _probe_value(probe["value"]))
        probe_snap, probe_values = await snapshot(), await values()
        await set_value(probe, probe["value"])
        restored, restored_values = await snapshot(), await values()
        # An error from an ordinary value happens to every visitor, not just on odd input: say so, once.
        always_crashes = errors[errors_before_probe:]
        if always_crashes:
            probe_name = probe["label"] or probe["name"] or probe["id"] or f"field {probe['index'] + 1}"
            report.problems.append(Problem("crash-any", probe_name, repr(_probe_value(probe["value"])),
                                           always_crashes[0], probe_name, _probe_value(probe["value"])))
        output_ids = set(changed(base, probe_snap)) - noise
        if not output_ids:
            report.notes.append("number fields found, but nothing on the page changed when they did "
                                "(it may need a button press, which this tool never does)")
            return
        report.fields_tested = [f["label"] or f["name"] or f["id"] or f"field {f['index'] + 1}" for f in fields]
        labels = {i: await page.evaluate("(i) => window.__bh.labelNear(i)", i) for i in output_ids}

        # 2. Check the maths at the page's own values, and at the probe values.
        for snap, vals in ((restored, restored_values), (probe_snap, probe_values)):
            outputs = {i: snap[i] for i in output_ids if i in snap}
            emi_ran, emi_problem = check_emi(roles, outputs, labels, vals)
            totals_ran, totals_problem = check_totals(outputs, labels, roles, vals)
            report.emi_checked |= emi_ran
            report.totals_checked |= totals_ran
            problem = emi_problem or totals_problem
            if problem:
                problem.shown = problem.field  # outline the result's label, e.g. "Monthly EMI"
                if snap is probe_snap:
                    problem.replay_field, problem.replay_value = report.fields_tested[fields.index(probe)], \
                        _probe_value(probe["value"])
                report.problems.append(problem)
                break

        # 3. Edge cases, one field and one value at a time, restoring the field after each.
        seen: set[tuple[str, str]] = set()
        for f, name in zip(fields, report.fields_tested):
            for value in _edge_values(f):
                errors_before = len(errors)
                await set_value(f, value)
                snap, vals = await snapshot(), await values()
                results = [t for i, t in changed(restored, snap).items() if i not in noise]
                in_fields = [v for v in vals.values() if v]  # "₹NaN" in a field is as visible as in a result
                bad = next((t for t in results + in_fields if BAD_OUTPUT.search(t)), None)
                negative = next((t for t in results if NEGATIVE_MONEY.search(t)), None)
                entered = repr(value) if value else "empty"
                if bad and (name, "bad-output") not in seen:
                    seen.add((name, "bad-output"))
                    report.problems.append(Problem("bad-output", name, entered, f'shows "{bad[:80]}"', name, value,
                                               _bad_part(bad)))
                elif negative and (name, "negative") not in seen:
                    seen.add((name, "negative"))
                    report.problems.append(Problem("negative", name, entered, f'shows "{negative[:80]}"', name, value,
                                               negative[:40]))
                new_errors = [e for e in errors[errors_before:] if e not in always_crashes]
                if new_errors and (name, "crash") not in seen:
                    seen.add((name, "crash"))
                    report.problems.append(Problem("crash", name, entered, new_errors[0], name, value))
                if page.url != start_url:
                    report.notes.append(f"the page navigated away after {name} was changed; testing stopped")
                    return
                await set_value(f, f["value"])
    finally:
        sent = [r for r in report.blocked_requests[blocked_on_load:]
                if site_key(r.split(" ", 1)[1]) == site_key(report.url)]
        if sent:
            # The calculator asks this site's server for its results; our blocking may have caused
            # what we saw, so don't judge it.
            report.notes = ["it sends data to the site's server when values change, which this tool blocks, "
                            "so its results were not judged"]
            report.problems = []


# ------------------------------------------------------------------ choosing pages

WIDGET_URL_HINTS = ["calculat", "emi", "eligib", "estimat", "afford", "compare", "quote", "pricing", "plan",
                    "apply", "contact", "get-started", "signup", "sign-up"]


def pick_widget_pages(result: CrawlResult, count: int) -> list[str]:
    """Calculator-like pages first, one per kind and section of the site, then the homepage."""
    if count <= 0:
        return []
    candidates: list[str] = []
    for page in result.pages.values():
        if not page.fetched or page.broken or not page.is_html:
            continue
        final = _final(page.final_url, page.url)
        if site_key(final) == site_key(result.root_url) and final not in candidates:
            candidates.append(final)

    chosen: list[str] = []
    groups_used: set[tuple[str, str]] = set()
    for hint in WIDGET_URL_HINTS:
        for url in sorted(candidates, key=len):
            path = url.split("://", 1)[-1].split("/", 1)[-1].lower()
            if hint not in path:
                continue
            group = (path.split("/")[0], hint)
            if group in groups_used or url in chosen:
                continue
            groups_used.add(group)
            chosen.append(url)
            if len(chosen) >= count:
                return chosen
    if result.root_url in candidates and result.root_url not in chosen:
        chosen.append(result.root_url)
    return chosen[:count]


# ------------------------------------------------------------------ findings


def _field_key(f: dict) -> str:
    return f"{f['tag']}[name={f['name']!r}]" if f["name"] else f"{f['tag']}#{f['id']}" if f["id"] else f"{f['tag']} '{f['label']}'"


def _demo(url: str, p: Problem) -> Demo:
    typed = "Clearing" if p.replay_value == "" else f'Typing "{p.replay_value}" in'
    if p.kind in ("emi-wrong", "totals-wrong"):
        caption = f"For {p.value}, this calculator {p.detail}."
    elif p.kind == "crash":
        caption = f'{typed} "{p.field}" crashes the calculator: {p.detail}'
    elif p.kind == "crash-any":
        caption = f'Changing "{p.field}" to any value and leaving the field crashes the calculator: {p.detail}'
    else:
        caption = f'{typed} "{p.field}" makes the calculator show "{p.shown}".'
    return Demo(url, caption, highlight=p.shown, field=p.replay_field, value=p.replay_value)


def widget_findings(reports: list[WidgetPageReport]) -> list[CheckOutcome]:
    outcomes: list[CheckOutcome] = []
    problems: dict[str, list[str]] = defaultdict(list)
    urls: dict[str, set[str]] = defaultdict(set)
    demos: dict[str, list[Demo]] = defaultdict(list)
    tested = 0
    ran = {"emi-wrong": any(r.emi_checked for r in reports), "totals-wrong": any(r.totals_checked for r in reports)}
    for report in reports:
        tested += len(report.fields_tested)
        for p in report.problems:
            if p.kind in ("emi-wrong", "totals-wrong"):
                line = f"{report.url}: {p.field} for {p.value} {p.detail}"
            else:
                line = f"{report.url}: setting '{p.field}' to {p.value} {p.detail}"
            problems[p.kind].append(line)
            urls[p.kind].add(report.url)
            demos[p.kind].append(_demo(report.url, p))

    ran["crash"] = not problems["crash-any"]  # "no error on edge cases" would mislead if any value errors

    def add(kind: str, check: str, severity: Severity, title: str, detail: str, passed: str) -> None:
        if problems[kind]:
            outcomes.append(CheckOutcome(check, [Finding(check, severity, f"{title} ({len(problems[kind])})", detail,
                                                         urls=sorted(urls[kind]), evidence=problems[kind],
                                                         demos=demos[kind][:2])]))
        elif tested and ran.get(kind, True):
            outcomes.append(CheckOutcome(check, [], passed))

    add("emi-wrong", "calculator-math", Severity.HIGH, "EMI calculator gives the wrong answer",
        "The EMI shown doesn't match the standard reducing-balance formula for the values in the calculator's own "
        "fields. Visitors plan their budget on this number.",
        "EMI calculators match the standard EMI formula.")
    add("totals-wrong", "calculator-totals", Severity.HIGH, "Calculator totals don't add up",
        "The total interest or total amount shown doesn't match the calculator's own EMI multiplied by the number "
        "of months.",
        "Calculator totals agree with their own EMI.")
    add("bad-output", "calculator-edge-cases", Severity.MEDIUM, "Calculator breaks on unusual input",
        "Typing 0, a negative number, letters, nothing or a very large number makes the calculator show NaN, "
        "Infinity, 'undefined' or scientific notation instead of a helpful message. Visitors do this by accident "
        "while editing a field.",
        f"Calculator fields handled edge-case values (0, negative, empty, letters, huge) without showing NaN or Infinity.")
    add("negative", "calculator-negative", Severity.MEDIUM, "Calculator shows negative amounts",
        "A negative number in a field is accepted and produces a negative amount instead of being rejected.",
        "Calculators never showed negative amounts.")
    add("crash-any", "calculator-crash-always", Severity.MEDIUM,
        "Calculator throws a JavaScript error whenever a field is changed",
        "Even an ordinary value makes the calculator's code throw an error (often when the visitor leaves the "
        "field), so results can stop updating or show numbers for an old value.",
        "Ordinary values never made a calculator throw a JavaScript error.")
    add("crash", "calculator-crash", Severity.MEDIUM, "Calculator throws a JavaScript error on unusual input",
        "Changing a field to an unusual value crashes the calculator's code, which can freeze it until the page "
        "is reloaded.",
        "No calculator threw a JavaScript error on edge-case input.")

    # Form fields: read from the HTML of every tested page, grouped so a site-wide form counts once.
    phone: dict[str, set[str]] = defaultdict(set)
    email: dict[str, set[str]] = defaultdict(set)
    unlabeled: dict[str, set[str]] = defaultdict(set)
    total_fields = 0
    for report in reports:
        for f in report.form_fields:
            total_fields += 1
            hay = " ".join([f["label"], f["name"], f["id"], f["placeholder"]])
            key = _field_key(f)
            if PHONE_HINT.search(hay) and f["type"] not in ("tel", "number") and f["inputmode"] not in ("tel", "numeric", "decimal"):
                phone[key].add(report.url)
            if EMAIL_HINT.search(hay) and f["type"] != "email" and f["inputmode"] != "email":
                email[key].add(report.url)
            if not f["explicit_label"] and not f["placeholder"]:
                unlabeled[key].add(report.url)

    def form_outcome(groups: dict[str, set[str]], check: str, title: str, detail: str, passed: str) -> None:
        if groups:
            evidence = [f"{key} on {len(pages)} page(s), e.g. {sorted(pages)[0]}" for key, pages in groups.items()]
            all_urls = sorted({u for pages in groups.values() for u in pages})
            outcomes.append(CheckOutcome(check, [Finding(check, Severity.LOW, f"{title} ({len(groups)})", detail,
                                                         urls=all_urls, evidence=evidence)]))
        elif total_fields:
            outcomes.append(CheckOutcome(check, [], passed))

    form_outcome(phone, "form-phone-keyboard", "Phone number fields open a letter keyboard on phones",
                 "These fields don't use type=\"tel\" (or inputmode=\"numeric\"), so mobile visitors get the full "
                 "letter keyboard when typing their number. Small friction, but it is on the lead form.",
                 "Phone fields open the number keypad on phones.")
    form_outcome(email, "form-email-keyboard", "Email fields don't use the email keyboard",
                 "These fields don't use type=\"email\", so phones don't show the @ key and browsers can't check "
                 "the address.",
                 "Email fields use the email keyboard.")
    form_outcome(unlabeled, "form-unlabeled", "Form fields with no label",
                 "Screen readers announce these fields as just \"edit text\": they have no label, aria-label or "
                 "placeholder.",
                 "Every form field has a label.")
    return outcomes
