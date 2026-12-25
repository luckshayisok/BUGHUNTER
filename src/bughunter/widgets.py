"""Edge-case testing of calculators, and read-only checks of form fields.

For each chosen page, in a real browser:

* Calculators: number fields (loan amount, rate, tenure...) are set to unusual values
  (0, negative, empty, letters, huge) one at a time, and the results the page shows
  are checked for NaN, Infinity, "undefined", exponent notation, negative amounts and
  JavaScript errors. EMI calculators are also checked against the standard EMI
  formula, and their totals against their own EMI.
* Calculators against their own page: a home or car loan calculator must accept a typical
  loan of that kind without changing it to the field's limits; a loan page's fields must
  not be labelled like an investment calculator's (or the reverse); and a page titled
  "2 Lakh Loan for 5 Years" must open at that amount and tenure.
* Brokerage calculators (quantity, buy and sell price): the charges they list are checked against
  the statutory ones every Indian equity trade pays. STT must be there, stamp duty is due on the
  buy side only, and SEBI's fee is ₹10 per crore of turnover.
* Number fields are found by type, label, keyboard (inputmode) or a numeric placeholder ("e.g. 160"),
  and empty ones get an ordinary value first (the placeholder's number), so the calculator shows results.
* Ad networks: if a value typed into the calculator shows up as a parameter in a request to an ad
  network's tag (Google Ads, Meta Pixel...), the page is sending what visitors type to advertisers.
* Forms: phone and email fields that open the wrong keyboard on phones, and fields
  with no label at all. These are read from the HTML; nothing is typed into them.

Safety, enforced in code rather than by convention:
* every request other than GET is blocked at the network level, so nothing the
  page does can submit, save or send anything;
* every request to an ad or analytics beacon is blocked too, GET included, so the values typed
  while testing never reach a tracker (tags resend a blocked POST as an image GET);
* form submission, form.submit(), requestSubmit() and window.open are disabled
  before the page's own scripts run;
* nothing is clicked and no key is pressed: only field values are changed;
* personal fields (name, phone, email, PAN, OTP, address, PIN code, card, search...)
  are never touched.
"""

from __future__ import annotations

import re
from contextlib import suppress
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import unquote_plus

from .crawler import CrawlResult, site_key
from .limits import LIMIT_ERROR
from .models import CheckOutcome, Demo, Finding, Severity
from .sampling import _final

SETTLE_MS = 1_500
STEP_MS = 400  # wait after changing a value, for the page to recalculate
MAX_FIELDS_PER_PAGE = 6
PAGE_LIMIT_S = 180  # the waits for a slow page with every field to test add up to about 70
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
  const NUMERIC_HINT = /amount|rate|interest|tenure|year|month|week|days?\b|hours?\b|salary|income|price|emi|loan|age|duration|term|weight|height|feet|\bft\b|inch|\bcm\b|\bkg\b|\blbs?\b|waist|neck|\bhip|dose|\bmg\b|quantity|\bqty\b|units?\b|count|%|₹|\$/i;
  // "e.g. 160", "18–120", "1.5": a placeholder that is a number says the field takes one.
  const NUMERIC_PLACEHOLDER = /^(?:e\.?g\.?:?\s*)?\d[\d.,]*(?:\s*[–-]\s*\d[\d.,]*)?$/i;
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
      if (!(type !== 'text' || /\d/.test(el.value) || NUMERIC_HINT.test(hay) || ['numeric', 'decimal'].includes(el.inputMode)
            || NUMERIC_PLACEHOLDER.test(clean(el.placeholder)))) continue;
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

# What a page is about, read from its heading, and what its calculator's fields say they are.
PAGE_LOAN = re.compile(r"\b(?:loans?|emi|mortgage)\b", re.I)
PAGE_INVEST = re.compile(r"\b(?:sip|lumpsum|mutual funds?|investments?|fd|fixed deposits?|rd|recurring deposits?|"
                         r"ppf|nps|swp|savings)\b", re.I)
FIELD_INVEST = re.compile(r"investment|\binvest\b|expected return|return rate|rate of return|\bsip\b|deposit", re.I)
FIELD_LOAN = re.compile(r"\bloan\b|principal|tenure|interest", re.I)

# A typical loan of each kind (amount in rupees, rate in % a year, tenure in years). A calculator
# on a page about that kind of loan that can't even hold these values can't help its visitors.
TYPICAL_LOANS = [
    (re.compile(r"home loan|housing loan|mortgage|loan against property|\blap\b|property loan", re.I),
     "home loan", 5_000_000, 8.5, 20),
    (re.compile(r"\b(?:car|auto) loan", re.I), "car loan", 800_000, 9.5, 5),
]

# "2 Lakh Loan for 5 Years": the amount and tenure a page's heading promises.
TITLE_AMOUNT = re.compile(r"(?:₹|rs\.?\s*)?\d+(?:\.\d+)?\s*(?:lakhs?|lacs?|crores?|cr)\b|₹\s*\d[\d,]*", re.I)
TITLE_TENURE = re.compile(r"(\d+(?:\.\d+)?)\s*(years?|yrs?|months?)\b", re.I)
TITLE_VAGUE = re.compile(r"\b(?:up ?to|under|below|above|over|max(?:imum)?|min(?:imum)?|from|starting)\b", re.I)

# Brokerage calculators. Fields: checked in this order, since "Buy price per share" mentions shares.
BROKER_ROLES = [
    ("buy", re.compile(r"\bbuy", re.I)),
    ("sell", re.compile(r"\bsell", re.I)),
    ("quantity", re.compile(r"quantity|\bqty\b|(?:no\.?|number) of shares|\blots?\b|\bshares\b", re.I)),
]
# The charges a result panel lists, by label; "Total charges" first, STT before exchange charges.
CHARGE_LABELS = [
    ("total", re.compile(r"total (?:charges|expenses?|tax|cost)", re.I)),
    ("stt", re.compile(r"\bstt\b|securities transaction|\bctt\b|commodit(?:y|ies) transaction", re.I)),
    ("sebi", re.compile(r"\bsebi\b", re.I)),
    ("stamp", re.compile(r"stamp", re.I)),
    ("gst", re.compile(r"\bgst\b", re.I)),
    ("exchange", re.compile(r"exchange|transaction charge|\btxn\b|turnover charge", re.I)),
]
STT_LINE = re.compile(r"^(?:stt|ctt|securities transaction tax|commodit(?:y|ies) transaction tax)\b", re.I)
# Statutory rates (Indian Stamp Act and SEBI fees, unchanged since 2020): stamp duty is paid on the
# buy side only, at 0.015% for delivery, 0.003% for intraday and options, 0.002% for futures.
STAMP_RATES = (0.00015, 0.00003, 0.00002)
SEBI_FEE = 10 / 1e7  # ₹10 per crore of turnover
STT_DELIVERY = 0.001  # 0.1% on both the buy and the sell side
STT_INTRADAY = 0.00025  # 0.025% on the sell side: the least STT any equity trade pays

# Requests that report what a visitor does to an ad network or an analytics service. During the tests
# they are all blocked, GET included (tags resend a blocked POST as an image GET), so the values the
# tool types never reach them; they are kept to see what the page tried to send.
TRACKER_BEACON = re.compile(
    r"^https?://(?:[\w-]+\.)*(?:google\.[a-z.]+/(?:rmkt|ccm|pagead|g)/|googleadservices\.com/|doubleclick\.net/"
    r"|google-analytics\.com/(?:[gjr]/)?collect|analytics\.google\.com/g/collect|facebook\.com/tr"
    r"|analytics\.tiktok\.com/|bat\.bing\.com/|px\.ads\.linkedin\.com/|ct\.pinterest\.com/|tr\.snapchat\.com/"
    r"|t\.co/i/adsct|analytics\.twitter\.com/|clarity\.ms/collect)", re.I)
AD_NETWORKS = [  # the subset that feeds advertising: remarketing lists, conversions, audiences
    (re.compile(r"google\.[a-z.]+/(?:rmkt|ccm|pagead)/|googleadservices\.com/|doubleclick\.net/(?:pagead|ccm|activity)"
                r"|ad\.doubleclick\.net/", re.I), "Google Ads"),
    (re.compile(r"facebook\.com/tr", re.I), "Meta Pixel"),
    (re.compile(r"analytics\.tiktok\.com/", re.I), "TikTok Pixel"),
    (re.compile(r"bat\.bing\.com/", re.I), "Microsoft Advertising"),
    (re.compile(r"px\.ads\.linkedin\.com/", re.I), "LinkedIn Ads"),
    (re.compile(r"ct\.pinterest\.com/", re.I), "Pinterest Ads"),
    (re.compile(r"tr\.snapchat\.com/", re.I), "Snapchat Ads"),
    (re.compile(r"t\.co/i/adsct|analytics\.twitter\.com/", re.I), "X Ads"),
]
TRACKER_PAIR = re.compile(r"([A-Za-z_][\w.\[\]-]*)=([^&;=\s\"]*)")
# The tag's own bookkeeping, which can hold any small number by chance.
TRACKER_INTERNAL = {"random", "cv", "fst", "fmt", "bg", "guid", "async", "gtm", "gcd", "dma", "tag_exp", "u_w", "u_h",
                    "rcb", "frm", "npa", "pscdl", "auid", "uaa", "uab", "uafvl", "uamb", "uam", "uap", "uapv", "uaw",
                    "ept", "gcp", "v", "tid", "cid", "ir", "sr", "ul", "sid", "sct", "seg", "tfd", "tft", "rnd",
                    "navt", "apvc", "gaf", "ae", "label", "value", "ts", "ec", "rl", "if", "it", "dl", "dt", "en", "ev",
                    "id", "sw", "sh", "o", "p", "r"}


@dataclass
class Problem:
    # bad-output, negative, crash, crash-any, emi-wrong, totals-wrong, range-too-small, label-mismatch, default-mismatch
    kind: str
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
    range_checked: bool = False  # a typical loan for the page's loan type was typed in
    labels_checked: bool = False  # the page's topic and its fields' labels could both be told
    defaults_checked: bool = False  # the heading named an amount or tenure to compare with
    brokerage_checked: bool = False  # a brokerage calculator's charges were compared with the statutory ones
    tracker_requests: list[str] = field(default_factory=list)  # blocked ad/analytics requests: URL and body, decoded
    leaks_checked: bool = False  # values were typed while the page had an ad network's tag running
    error: str | None = None
    limited: dict | None = None  # headers of a reply that limited the audit while the page loaded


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
    """Indian digit grouping, as the sites themselves show it: ₹50,00,000."""
    sign, digits = ("-" if value < 0 else ""), f"{abs(value):.0f}"
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + sign + ",".join(([head] if head else []) + groups + [tail])


def _money(value: float) -> str:
    """Like _rupees, but keeps the paise: ₹37.50, ₹0.05, ₹5,00,000."""
    cents = round(abs(value) * 100)
    whole, paise = divmod(cents, 100)
    text = _rupees(whole) + (f".{paise:02d}" if paise else "")
    return text.replace("₹", "₹-", 1) if value < 0 and cents else text


def _plain(value: float) -> str:
    """A number as a visitor would type it: 5000000, 8.5 (never 5e+06)."""
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.4f}".rstrip("0").rstrip(".")


def assign_roles(fields: list[dict]) -> dict[str, dict]:
    """Which field is the loan amount, the interest rate and the tenure (only when unambiguous).

    A typed box and its slider often share a label; the box is the one visitors type into.
    """
    found: dict[str, list[dict]] = defaultdict(list)
    for f in fields:
        hay = " ".join([f.get("label", ""), f.get("name", ""), f.get("id", "")])
        for role, pattern in ROLE_PATTERNS:
            if pattern.search(hay):
                found[role].append(f)
                break
    roles = {}
    for role, items in found.items():
        typed = [f for f in items if f.get("type") != "range"]
        if len(items) > 1 and typed:
            items = typed
        if len(items) == 1:
            roles[role] = items[0]
    return roles


def assign_broker_roles(fields: list[dict]) -> dict[str, dict]:
    """The quantity, buy price and sell price fields of a brokerage calculator (only when unambiguous)."""
    found: dict[str, list[dict]] = defaultdict(list)
    for f in fields:
        hay = " ".join([f.get("label", ""), f.get("name", ""), f.get("id", "")])
        role = next((r for r, pattern in BROKER_ROLES if pattern.search(hay)), None)
        if role:
            found[role].append(f)
    roles = {}
    for role, items in found.items():
        typed = [f for f in items if f.get("type") != "range"]
        items = typed if len(items) > 1 and typed else items
        if len(items) == 1:
            roles[role] = items[0]
    return roles


def _near(shown: float, expected: float, share: float = 0.05) -> bool:
    """Equal to the paisa, or within a small share; charges are often rounded to the rupee."""
    return abs(shown - expected) <= max(0.011, share * abs(expected))


def check_brokerage(roles: dict[str, dict], outputs: dict[str, str], labels: dict[str, str],
                    values: dict[int, str], snap: dict[str, str]) -> tuple[bool, Problem | None]:
    """A brokerage calculator's charges against the statutory ones (STT, stamp duty, SEBI fee).

    Only what holds for every equity segment is judged, since the tool never clicks a segment tab:
    every trade pays STT, stamp duty is charged on the buy side only, and SEBI takes ₹10 per crore.
    """
    if not {"quantity", "buy", "sell"} <= roles.keys():
        return False, None
    qty, buy, sell = (parse_number(values.get(roles[r]["index"], "")) for r in ("quantity", "buy", "sell"))
    if not all(v and v > 0 for v in (qty, buy, sell)):
        return False, None
    charges: dict[str, float] = {}
    total_label = ""
    for i, text in outputs.items():
        label = labels.get(i, "")
        kind = next((k for k, pattern in CHARGE_LABELS if pattern.search(label)), None)
        amount = parse_number(text)
        if kind and amount is not None and kind not in charges:
            charges[kind] = amount
            total_label = label if kind == "total" else total_label
    if len(charges.keys() & {"stt", "stamp", "sebi", "gst", "exchange"}) < 2:
        return False, None  # not an itemised breakdown of charges

    bought, sold = qty * buy, qty * sell
    turnover = bought + sold
    issues = []
    listed_stt = "stt" in charges or any(STT_LINE.match(t) and len(t) <= 40 for t in snap.values())
    if not listed_stt:
        # It may still be inside the total without a line of its own; only accuse when it can't be.
        hidden = charges["total"] - sum(v for k, v in charges.items() if k != "total") if "total" in charges else 0
        least = STT_INTRADAY * sold
        if hidden < 0.9 * least:
            issues.append(f"lists no STT, which every equity trade pays ({_money(STT_DELIVERY * turnover)} here on "
                          f"delivery at 0.1% a side, {_money(least)} on intraday at 0.025% of the sell side)")
    stamp = charges.get("stamp")
    if stamp:
        buy_side = any(_near(stamp, bought * rate, 0.02) or abs(stamp - bought * rate) <= 0.5 for rate in STAMP_RATES)
        both = next((rate for rate in STAMP_RATES if _near(stamp, turnover * rate, 0.02)), None)
        if not buy_side and both:
            issues.append(f"charges stamp duty of {_money(stamp)} on both the buy and the sell side; it is due on the "
                          f"buy side only ({_money(bought * both)} at {both * 100:g}%)")
    sebi, expected = charges.get("sebi"), turnover * SEBI_FEE
    if sebi is not None and expected >= 0.1 and not (_near(sebi, expected) or _near(sebi, expected * 1.18)):
        issues.append(f"shows a SEBI fee of {_money(sebi)} instead of {_money(expected)} (₹10 per crore of turnover)")
    if not issues:
        return True, None
    trade = f"{qty:g} shares bought at {_money(buy)} and sold at {_money(sell)}"
    where = total_label or "Charges"
    return True, Problem("brokerage-wrong", where, trade, "; ".join(issues), shown=where)


def _name(f: dict) -> str:
    return f["label"] or f["name"] or f["id"] or f"field {f['index'] + 1}"


def check_labels(heading: str, fields: list[dict]) -> tuple[bool, Problem | None]:
    """A loan page whose fields are labelled like an investment calculator's, or the reverse."""
    loan_page, invest_page = bool(PAGE_LOAN.search(heading)), bool(PAGE_INVEST.search(heading))
    if loan_page == invest_page:  # neither, or both ("SIP vs loan prepayment")
        return False, None
    names = [_name(f) for f in fields]
    invest = [n for n in names if FIELD_INVEST.search(n)]
    loan = [n for n in names if FIELD_LOAN.search(n)]
    if not (invest or loan):
        return False, None
    wrong, kind = (invest, "an investment") if loan_page else (loan, "a loan")
    if (loan_page and loan) or (invest_page and invest) or not wrong:
        return True, None
    quoted = ", ".join(f'"{n}"' for n in names[:4])
    return True, Problem("label-mismatch", wrong[0], "", f'the page is "{heading}" but the calculator\'s fields are '
                         f"{quoted}, the labels of {kind} calculator", shown=wrong[0])


def check_defaults(heading: str, roles: dict[str, dict]) -> tuple[bool, Problem | None]:
    """A heading like "2 Lakh Loan for 5 Years" against the values the calculator opens with."""
    if not PAGE_LOAN.search(heading) or TITLE_VAGUE.search(heading):
        return False, None
    wrong, checked = [], False
    amount = TITLE_AMOUNT.search(heading)
    if amount and "principal" in roles:
        promised, opens = parse_number(amount.group()), parse_number(roles["principal"]["value"])
        if promised and opens:
            checked = True
            if not _close(opens, promised, 1):
                wrong.append(_rupees(opens))
    tenure = TITLE_TENURE.search(heading)
    if tenure and "tenure" in roles:
        promised = float(tenure.group(1)) * (1 if tenure.group(2).lower().startswith("m") else 12)
        value = parse_number(roles["tenure"]["value"])
        if value:
            months, sure = _tenure_months(roles["tenure"], value)
            if sure:
                checked = True
                if not _close(months, promised, 0.5):
                    wrong.append(f"{months:g} months")
    if not wrong:
        return checked, None
    return True, Problem("default-mismatch", heading, "", f'the page is "{heading}" but its calculator opens at '
                         f"{' for '.join(wrong)}", shown=heading[:60])


def typical_loan(heading: str) -> tuple[str, float, float, float] | None:
    for pattern, kind, amount, rate, years in TYPICAL_LOANS:
        if pattern.search(heading):
            return kind, amount, rate, years
    return None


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


def _fill_value(f: dict) -> str:
    """An ordinary value for an empty field, so the calculator has something to work with:
    the number its placeholder suggests ("e.g. 160", "18–120"), its minimum, or 5 (a height in feet,
    a count, hours: small numbers pass most validation)."""
    m = re.search(r"\d+(?:\.\d+)?", f.get("placeholder", ""))
    if m:
        return m.group()
    return f["min"] if parse_number(f.get("min", "")) else "5"


def ad_network(url: str) -> str | None:
    return next((name for pattern, name in AD_NETWORKS if pattern.search(url)), None)


def _tracker_pairs(text: str) -> set[tuple[str, str]]:
    pairs = set()
    for key, value in TRACKER_PAIR.findall(text):
        key = re.sub(r"^(?:epn?|upn?)\.", "", key)
        if key.lower() not in TRACKER_INTERNAL and not key.startswith("_"):
            pairs.add((key, value))
    return pairs


def _word_result(text: str) -> str:
    """A result in words, normalised: "Obese Class I" -> "obese class i"; "" for numbers and long text."""
    t = re.sub(r"[\s_\-]+", " ", text.strip().lower())
    return t if len(t) <= 30 and len(re.findall(r"[a-z]", t)) >= 4 else ""


def find_ad_leaks(requests: list[str], typed: list[tuple[int, str, str]],
                  results: dict[str, str] | None = None) -> list[Problem]:
    """Values the tool typed, or results the page showed in words, that show up in a request to an
    ad network as a parameter's value.

    `requests` holds blocked tracker requests in order; `typed` holds (requests seen so far, value,
    field name) for each value typed; `results` maps result texts the calculator showed ("Overweight")
    to their labels. Pairs the page sent before anything was typed don't count."""
    if not typed:
        return []
    baseline = set().union(*(_tracker_pairs(r) for r in requests[:typed[0][0]])) if typed[0][0] else set()
    problems: list[Problem] = []
    reported: set[tuple[str, str]] = set()
    shown = {_word_result(text): (text, label) for text, label in (results or {}).items() if _word_result(text)}
    # Results: one line per network, naming each parameter they were sent under.
    result_hits: dict[str, tuple[str, str, dict[str, str]]] = {}  # network -> (text, label, {key: sent})
    for request in requests[typed[0][0]:]:
        network = ad_network(request.split(" ", 1)[0])
        for key, sent in _tracker_pairs(request) if network else ():
            hit = shown.get(_word_result(sent))
            if hit and (key, sent) not in baseline:
                result_hits.setdefault(network, (*hit, {}))[2].setdefault(key, sent)
    for network, (text, label, keys) in result_hits.items():
        sent_as = ", ".join(f'"{k}={v}"' for k, v in keys.items())
        problems.append(Problem("ad-leak", label or text, text,
                                f'the result "{text}" was sent as {sent_as} to {network}'))
    for n, (start, value, name) in enumerate(typed):
        if len(value) < 2 or parse_number(value) == 0:
            continue
        # Requests sent soon after this value was typed (before the next two changes), so a value
        # isn't credited to a field that merely shares it.
        end = typed[n + 2][0] if n + 2 < len(typed) else len(requests)
        for request in requests[start:end]:
            network = ad_network(request.split(" ", 1)[0])
            if not network:
                continue
            for key, sent in _tracker_pairs(request):
                if sent == value and (key, sent) not in baseline and (network, key) not in reported:
                    reported.add((network, key))
                    problems.append(Problem("ad-leak", name, value,
                                            f"typing {value} in '{name}' sent \"{key}={value}\" to {network}",
                                            name, value))
    return problems


def _edge_values(f: dict) -> list[str]:
    values = ["0", "-5", "", "99999999999"]
    if f["type"] == "text":
        values.insert(3, "abc")
    return values


# ------------------------------------------------------------------ browser


async def run_widget_tests(urls: list[str], progress: Callable[[str], None] | None = None) -> list[WidgetPageReport]:
    from playwright.async_api import async_playwright

    from .browser_checks import DESKTOP, with_time_limit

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
                    await with_time_limit(page, _test_page(page, report), PAGE_LIMIT_S)
                except Exception as exc:  # one odd page must not stop the audit
                    report.error = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
                    # Keep the problems already found, but don't claim checks that never finished.
                    report.fields_tested = []
                    report.range_checked = report.leaks_checked = False
                finally:
                    with suppress(Exception):
                        report.submits_blocked = await with_time_limit(
                            page, page.evaluate("() => window.__bh ? window.__bh.submits : 0"), 5)
                    await page.close()
                reports.append(report)
                if report.limited is not None:
                    break  # the site asked the audit to back off, so open no more pages
        finally:
            await browser.close()
    return reports


async def _test_page(page, report: WidgetPageReport) -> None:
    from .browser_checks import _load, watch_for_limits

    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc).strip().splitlines()[0][:200] if str(exc).strip() else "error"))

    async def guard(route) -> None:
        # Ad and analytics beacons never leave, GET included, so the test values never reach them.
        if TRACKER_BEACON.search(route.request.url):
            body = ""
            with suppress(Exception):  # a compressed or binary body has no text to read
                body = route.request.post_data or ""
            report.tracker_requests.append(f"{unquote_plus(route.request.url)} {unquote_plus(body)[:2000]}")
            await route.abort()
        # Safety net: only GET requests leave the browser, so nothing can be submitted or saved.
        elif route.request.method != "GET":
            report.blocked_requests.append(f"{route.request.method} {route.request.url[:120]}")
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", guard)
    watch_for_limits(page, report)
    report.error = await _load(page, report.url, SETTLE_MS)
    if report.limited is not None:  # a script that didn't arrive can break a calculator that works for visitors
        report.error = LIMIT_ERROR
    if report.error:
        return

    found = await page.evaluate("() => window.__bh ? window.__bh.discover() : {fields: [], forms: []}")
    report.form_fields = found["forms"]
    fields = found["fields"][:MAX_FIELDS_PER_PAGE]
    if not fields:
        return
    blocked_on_load = len(report.blocked_requests)
    start_url = page.url
    typed: list[tuple[int, str, str]] = []  # (tracker requests so far, value, field), for the ad-leak check
    results: dict[str, str] = {}  # every result text the calculator showed, and its label

    async def set_value(f: dict, value: str) -> None:
        typed.append((len(report.tracker_requests), value, _name(f)))
        await page.evaluate("([i, v]) => window.__bh.set(i, v)", [f["index"], value])
        await page.wait_for_timeout(STEP_MS)

    async def snapshot() -> dict[str, str]:
        return await page.evaluate("() => window.__bh.snapshot()")

    async def values() -> dict[int, str]:
        return {int(i): v for i, v in await page.evaluate("() => window.__bh.values()")}

    def changed(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
        return {i: t for i, t in after.items() if before.get(i) != t}

    heading = await page.evaluate(
        "() => { const h = document.querySelector('h1');"
        " return ((h && h.innerText) || document.title || '').replace(/\\s+/g, ' ').trim(); }")

    try:
        # Empty fields ("e.g. 160") get an ordinary value first, or most calculators show nothing at all.
        for f in fields:
            if not f["value"].strip():
                f["value"] = _fill_value(f)
                await set_value(f, f["value"])
        roles = assign_roles(fields)
        broker_roles = assign_broker_roles(fields)
        # 0. Does the calculator fit the page it's on? Read-only: labels and opening values.
        for check, flag in ((lambda: check_labels(heading, fields), "labels_checked"),
                            (lambda: check_defaults(heading, roles), "defaults_checked")):
            ran, problem = check()
            if ran:
                setattr(report, flag, True)
            if problem:
                report.problems.append(problem)

        # 1. Find the results: change one field to an ordinary value and see what updates.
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
        report.fields_tested = [_name(f) for f in fields]
        labels = {i: await page.evaluate("(i) => window.__bh.labelNear(i)", i) for i in output_ids}

        def note_results(snap: dict[str, str]) -> None:
            for i in output_ids & snap.keys():
                results.setdefault(snap[i], labels.get(i, ""))

        note_results(restored)
        note_results(probe_snap)

        # 2. Check the maths at the page's own values, and at the probe values.
        for snap, vals in ((restored, restored_values), (probe_snap, probe_values)):
            outputs = {i: snap[i] for i in output_ids if i in snap}
            emi_ran, emi_problem = check_emi(roles, outputs, labels, vals)
            totals_ran, totals_problem = check_totals(outputs, labels, roles, vals)
            broker_ran, broker_problem = check_brokerage(broker_roles, outputs, labels, vals, snap)
            report.emi_checked |= emi_ran
            report.totals_checked |= totals_ran
            report.brokerage_checked |= broker_ran
            problem = emi_problem or totals_problem or broker_problem
            if problem:
                problem.shown = problem.field  # outline the result's label, e.g. "Monthly EMI"
                if snap is probe_snap:
                    problem.replay_field, problem.replay_value = report.fields_tested[fields.index(probe)], \
                        _probe_value(probe["value"])
                report.problems.append(problem)
                break

        # 3. A typical loan of the page's own kind: does the calculator keep what was typed?
        typical = typical_loan(heading)
        if typical and {"principal", "rate", "tenure"} <= roles.keys():
            report.range_checked = True
            problem = await _check_range(page, typical, roles, output_ids, labels, set_value, values, snapshot)
            if problem:
                report.problems.append(problem)

        # 4. Edge cases, one field and one value at a time, restoring the field after each.
        seen: set[tuple[str, str]] = set()
        for f, name in zip(fields, report.fields_tested):
            for value in _edge_values(f):
                errors_before = len(errors)
                await set_value(f, value)
                snap, vals = await snapshot(), await values()
                note_results(snap)
                shown = [t for i, t in changed(restored, snap).items() if i not in noise]
                in_fields = [v for v in vals.values() if v]  # "₹NaN" in a field is as visible as in a result
                bad = next((t for t in shown + in_fields if BAD_OUTPUT.search(t)), None)
                negative = next((t for t in shown if NEGATIVE_MONEY.search(t)), None)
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
        # Independent of the results: what the page tried to send to ad networks while values were typed.
        report.leaks_checked = bool(typed) and any(ad_network(r.split(" ", 1)[0]) for r in report.tracker_requests)
        report.problems += find_ad_leaks(report.tracker_requests, typed, results)


async def _check_range(page, typical, roles, output_ids, labels, set_value, values, snapshot) -> Problem | None:
    """Type a typical loan of the page's kind; report fields that change it, and the EMI then shown."""
    kind, amount, rate, years = typical
    plan = []
    for role, wanted in (("principal", amount), ("rate", rate), ("tenure", None)):
        f = roles[role]
        if role == "tenure":
            in_months = "month" in " ".join([f["label"], f["name"], f["id"]]).lower()
            wanted = years * 12 if in_months else years
        plan.append((role, f, wanted))
    try:
        for _, f, wanted in plan:
            await set_value(f, _plain(wanted))
        now = await values()
        snap = await snapshot()
    finally:
        for _, f, _ in plan:
            await set_value(f, f["value"])

    changed = []  # (field, what was typed, what it became)
    for role, f, wanted in plan:
        got = parse_number(now.get(f["index"], ""))
        if got is None or not _close(got, wanted, 0.01 * wanted):
            changed.append((f, wanted, f'"{_name(f)}" from {_shown(role, wanted, f)} to {now.get(f["index"], "") or "empty"}'))
    if not changed:
        return None

    asked = f"{_rupees(amount)} at {rate:g}% for {years:g} years"
    detail = f"a typical {kind} ({asked}) can't be entered: the calculator changes {', '.join(c[2] for c in changed)}"
    emi_ids = [i for i in output_ids if EMI_LABEL.search(labels.get(i, "")) and "total" not in labels.get(i, "").lower()]
    shown_emi = parse_number(snap.get(emi_ids[0], "")) if emi_ids else None
    real = emi(amount, rate, years * 12)
    if shown_emi and not _close(shown_emi, real):
        detail += f", and shows an EMI of {_rupees(shown_emi)} instead of {_rupees(real)}"
    field, typed, _ = changed[0]
    return Problem("range-too-small", _name(field), asked, detail, _name(field), _plain(typed), shown=_name(field))


def _shown(role: str, value: float, f: dict) -> str:
    if role == "principal":
        return _rupees(value)
    if role == "rate":
        return f"{value:g}%"
    return f"{value:g} months" if "month" in f["label"].lower() else f"{value:g} years"


# ------------------------------------------------------------------ choosing pages

WIDGET_URL_HINTS = ["calculat", "emi", "eligib", "estimat", "afford", "compare", "quote", "pricing", "plan",
                    "apply", "contact", "get-started", "signup", "sign-up"]


CALCULATOR_HINTS = ["calculat", "emi", "eligib", "estimat", "afford"]
COMMON_SLUG_WORDS = {"calculator", "calculators", "calculate", "emi", "online", "for", "the", "of", "and", "in", "to",
                     "india", "how", "what", "is", "a", "your", "check", "tool", "free"}


def _slug_words(url: str) -> set[str]:
    slug = next((s for s in reversed(url.split("?")[0].split("/")) if s), "")
    return {w for w in re.split(r"[-_.]+", slug.lower()) if w and not w.isdigit() and w not in COMMON_SLUG_WORDS}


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

    # Sites with dozens of calculators in one section: add more of them, each bringing words not seen
    # yet, the site's most common ones first ("home", "car", "lakh" before one bank's name), and keep
    # one place for the homepage. Calculators the sitemap lists count even if the page limit kept the
    # crawl from reaching them, and pages whose address says "calculator" come before articles.
    room = count - 1 if result.root_url in candidates and result.root_url not in chosen else count
    listed = [u for u in getattr(result, "sitemap_urls", []) or []
              if site_key(u) == site_key(result.root_url) and u not in candidates]
    pool = [u for u in candidates + listed if u not in chosen
            and any(h in u.split("://", 1)[-1].split("/", 1)[-1].lower() for h in CALCULATOR_HINTS)]
    words = {u: _slug_words(u) for u in pool}
    freq = Counter(w for ws in words.values() for w in ws)
    seen_words: set[str] = set().union(*(_slug_words(u) for u in chosen)) if chosen else set()

    def is_calculator(url: str) -> bool:
        segments = [s for s in url.split("?")[0].split("://", 1)[-1].split("/")[1:] if s]
        return any("calculator" in s.lower() for s in segments[-2:])

    while len(chosen) < room and pool:
        best = max(pool, key=lambda u: (is_calculator(u) and bool(words[u] - seen_words),
                                        sum(freq[w] for w in words[u] - seen_words), -len(u)))
        if not words[best] - seen_words:
            break
        chosen.append(best)
        seen_words |= words[best]
        pool.remove(best)
    if result.root_url in candidates and result.root_url not in chosen:
        chosen.append(result.root_url)
    return chosen[:count]


# ------------------------------------------------------------------ findings


PAGE_FIT_KINDS = ("range-too-small", "label-mismatch", "default-mismatch")
MATH_KINDS = ("emi-wrong", "totals-wrong", "brokerage-wrong")


def _field_key(f: dict) -> str:
    return f"{f['tag']}[name={f['name']!r}]" if f["name"] else f"{f['tag']}#{f['id']}" if f["id"] else f"{f['tag']} '{f['label']}'"


def _demo(url: str, p: Problem) -> Demo:
    typed = "Clearing" if p.replay_value == "" else f'Typing "{p.replay_value}" in'
    if p.kind in MATH_KINDS:
        caption = f"For {p.value}, this calculator {p.detail}."
    elif p.kind == "crash":
        caption = f'{typed} "{p.field}" crashes the calculator: {p.detail}'
    elif p.kind == "crash-any":
        caption = f'Changing "{p.field}" to any value and leaving the field crashes the calculator: {p.detail}'
    elif p.kind in PAGE_FIT_KINDS:
        caption = p.detail[0].upper() + p.detail[1:] + "."
    else:
        caption = f'{typed} "{p.field}" makes the calculator show "{p.shown}".'
    return Demo(url, caption, highlight=p.shown, field=p.replay_field, value=p.replay_value)


def widget_findings(reports: list[WidgetPageReport]) -> list[CheckOutcome]:
    outcomes: list[CheckOutcome] = []
    problems: dict[str, list[str]] = defaultdict(list)
    urls: dict[str, set[str]] = defaultdict(set)
    demos: dict[str, list[Demo]] = defaultdict(list)
    tested = 0
    ran = {"emi-wrong": any(r.emi_checked for r in reports), "totals-wrong": any(r.totals_checked for r in reports),
           "range-too-small": any(r.range_checked for r in reports),
           "label-mismatch": any(r.labels_checked for r in reports),
           "default-mismatch": any(r.defaults_checked for r in reports),
           "brokerage-wrong": any(r.brokerage_checked for r in reports),
           "ad-leak": any(r.leaks_checked for r in reports)}
    for report in reports:
        tested += len(report.fields_tested)
        for p in report.problems:
            if p.kind == "ad-leak":  # nothing on screen to show, so no video scene
                problems[p.kind].append(f"{report.url}: {p.detail}")
                urls[p.kind].add(report.url)
                continue
            if p.kind == "brokerage-wrong":
                line = f"{report.url}: for {p.value}, it {p.detail}"
            elif p.kind in ("emi-wrong", "totals-wrong"):
                line = f"{report.url}: {p.field} for {p.value} {p.detail}"
            elif p.kind in PAGE_FIT_KINDS:
                line = f"{report.url}: {p.detail}"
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
        elif (tested or kind in PAGE_FIT_KINDS) and ran.get(kind, True):
            outcomes.append(CheckOutcome(check, [], passed))

    add("ad-leak", "calculator-ad-leak", Severity.HIGH,
        "Calculator sends what visitors type, or their results, to advertising networks",
        "Values typed into the calculator (an age, a weight, a loan amount) or the result it shows (\"Overweight\") "
        "are sent as parameters to an ad network's tag, so they can end up in remarketing lists and ad targeting. On a health or money page that "
        "is sensitive data, and privacy policies usually promise it isn't used for ads. Send only the event name. "
        "(The tool blocked these requests, so its test values never reached the network.)",
        "No calculator sent the values typed into it, or its results, to an advertising network.")
    add("range-too-small", "calculator-range", Severity.HIGH,
        "Loan calculator can't hold a typical loan of its own kind",
        "Typing an ordinary loan for what the page is about gets changed to the fields' limits, so the calculator "
        "shows the EMI of a different, smaller loan. The visitor gets a wrong number or gives up.",
        "Home and car loan calculators accepted a typical loan of their kind.")
    add("label-mismatch", "calculator-labels", Severity.MEDIUM,
        "Calculator fields are labelled for a different calculator",
        "The page is about one thing (a loan, say) but its calculator's fields carry another calculator's labels "
        "(\"Monthly Investment\", \"Expected return rate\"), so visitors can't tell what to type where.",
        "Calculator field labels match the page they are on.")
    add("default-mismatch", "calculator-defaults", Severity.MEDIUM,
        "Calculator opens with values that contradict the page title",
        "The page promises a specific loan in its heading, but its calculator opens with a different amount or "
        "tenure, so the first EMI a visitor sees is for the wrong loan.",
        "Calculators open with the amount and tenure their page heading promises.")
    add("emi-wrong", "calculator-math", Severity.HIGH, "EMI calculator gives the wrong answer",
        "The EMI shown doesn't match the standard reducing-balance formula for the values in the calculator's own "
        "fields. Visitors plan their budget on this number.",
        "EMI calculators match the standard EMI formula.")
    add("totals-wrong", "calculator-totals", Severity.HIGH, "Calculator totals don't add up",
        "The total interest or total amount shown doesn't match the calculator's own EMI multiplied by the number "
        "of months.",
        "Calculator totals agree with their own EMI.")
    add("brokerage-wrong", "calculator-brokerage", Severity.HIGH,
        "Brokerage calculator gets the statutory charges wrong",
        "The charges listed for a trade leave out or miscalculate ones every Indian equity trade pays: STT, stamp "
        "duty (buy side only) or SEBI's fee (₹10 per crore of turnover). Traders use this number to judge whether "
        "a trade is worth making.",
        "Brokerage calculators list STT and charge stamp duty and SEBI's fee at the statutory rates.")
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
