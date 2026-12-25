# AI Bug Hunter

Point it at a website and get a ranked, plain-language bug report: what's broken, why it
matters, and where to fix it.

![AI Bug Hunter auditing a demo site](docs/demo.gif)

*A real run on [a demo site with planted bugs](demo/site), sped up. Rebuild it with
`pip install -e ".[demo]"`, `python demo/record.py`, then `python demo/make_gif.py`.*

```
bughunter audit https://example.com
```

```
example.com: 7 issues found
  1. [Medium] Broken links to other websites (8)
  2. [Low] Files preloaded but never used (9)
  3. [Low] The 404 page's title doesn't say the page is missing
  ...
Report: reports/example.com-20261205-2101.md
```

## What it checks

**Crawl (fast, every page up to `--max-pages`)**
- Broken internal links, with the page that links to them
- Pages that crash with server errors, or never load. A page that fails is tried twice more, 10 and
  30 seconds later, so a site that was only busy or being deployed isn't reported (the retries stop
  after 4 minutes, and the report shows how many tries each page got)
- Sites that limit the audit: a 429 ("too many requests") or a Cloudflare challenge is never reported
  as a broken page. The crawl waits as long as `Retry-After` asks (10 to 30 seconds if it doesn't say),
  leaves more time between requests, and asks for the page again later. If the site says it a fourth
  time, or asks for a wait of over 2 minutes, the crawl stops and browser checks are skipped. The top
  of the report then says that coverage is partial and how many pages weren't checked. Cloudflare's own
  addresses (`/cdn-cgi/`, including its decoy pages) are never crawled
- Sitemap health: dead URLs, URLs that redirect, unreadable sitemap files
- Missing-page handling: soft 404s (unknown URLs answering 200), 404 pages with a misleading title
- http:// to https:// redirect, and insecure http:// files on secure pages
- Missing and duplicate page titles
- Slow server responses
- Links to other websites that are dead (404, 5xx, domain gone). LinkedIn-style bot blocks
  (401/403/429/999) count as "couldn't verify", never as broken.
- Sites that build their pages with JavaScript (the HTML is an empty `<div id="root">` shell) are
  read in Chromium after their scripts run, so their links, titles and text are crawled as visitors
  see them. Status codes still come from the server; the browser sends GET requests only.
  `--no-render` turns this off.

**Real browser (Chromium, a sample of pages from each section of the site)**
- Uncaught JavaScript errors and console errors
- Images, scripts and styles that fail to load
- Files preloaded but never used, and other console warnings
- On a 375px phone: sideways scrolling (with the element causing it), missing viewport tag,
  and fixed bars covering too much of the screen

**Calculators and forms (real browser, calculator-like pages first)**
- Edge cases: each number field is set to 0, a negative number, nothing, letters and a huge
  number, one at a time. Results showing NaN, Infinity, `undefined`, scientific notation or
  negative amounts are reported, and so are JavaScript errors.
- EMI calculators are checked against the standard reducing-balance formula, and their totals
  (total interest, total payable) against their own EMI
- Calculators against their own page: a home or car loan calculator must accept a typical loan
  of that kind (₹50 lakh at 8.5% for 20 years; ₹8 lakh at 9.5% for 5 years) without snapping
  it to small limits; a loan page's fields mustn't carry an investment calculator's labels
  ("Monthly Investment", "Expected return rate") or the reverse; and a page headed "2 Lakh Loan
  for 5 Years" must open at that amount and tenure
- Brokerage calculators (quantity, buy and sell price) are checked against the statutory charges
  every Indian equity trade pays: STT must be listed (or fit inside the total), stamp duty is due
  on the buy side only, and SEBI's fee is ₹10 per crore of turnover
- Number fields are found by type, label, keyboard (`inputmode`) or a numeric placeholder
  ("e.g. 160"), so plain text boxes count too, and empty fields get the placeholder's number first
  so the calculator has something to show
- Calculators that send what visitors type, or their results, to advertising networks: if a typed
  value (an age, a weight, a loan amount) or a result shown in words ("Overweight") shows up as a
  parameter in a request to Google Ads, Meta Pixel, TikTok, Microsoft, LinkedIn, Pinterest, Snapchat
  or X's ad tags, it's reported with the parameter and network. Sending only the event name passes.
- On sites with dozens of calculators, extra calculator pages are spread across loan types
  (home, car, fixed amounts) rather than taken from one section
- A page that freezes the browser is stopped after 3 minutes and noted, and the audit carries on
- Read-only form checks: phone fields that open a letter keyboard on phones, email fields
  without the email keyboard, fields with no label

**Page text (no AI needed)**
- Raw source code printed on the page (e.g. a widget whose `<script>` tags a CMS stripped)
- Leaked placeholders: `NaN`, `undefined`, `null`, `{{price}}`, `[object Object]`, `₹∞`, lorem ipsum

**Hidden text and links**
- Pages with placeholder text or broken internal links (up to 8) are opened in Chromium at desktop and
  phone width. What CSS hides at both widths is reported separately, as Low and "hidden from visitors".
  If it sits in something people open (a menu, tab, dialog or carousel) it keeps its severity and the
  evidence says so. When this can't be told, for example with `--browser-pages 0`, it's reported as usual.

**AI review (optional, any OpenAI-compatible model)**
- Typos, broken sentences, numbers that don't add up, stale dates
- Contradictions inside a page ("from 8.00%" vs "lowest rate 7.20%")
- Contradictions *between* pages: the AI extracts checkable facts (rates, fees, "48 hours",
  "80+ lenders") from site-wide text and each page, groups them by entity, and a judge call
  decides which differing values are real contradictions (e.g. a rate ticker vs a bank's page)
- Anti-hallucination: every issue and fact must quote the page, and quotes are checked against
  the real text. Anything the model made up is dropped and counted in the report.

## Bug videos

```
bughunter audit https://example.com --video            # audit, then record the video
bughunter video reports/example.com-20261206-1900.json  # or record from a saved report
bughunter video reports/....json --signature "Found by Asha · asha@example.com" --video-scenes 6
```

One continuous screen recording, most severe bugs first: a title card, then each bug (the page
opens, the exact text or link is outlined in red, a caption explains the problem, and for
calculator bugs the value is typed in first so you see the result break), then a summary card.
Captions are drawn on the video and also saved as an `.srt` subtitle file. The video is WebM
(plays in Chrome, Google Drive, YouTube and Loom); if `ffmpeg` is installed an MP4 is made too.
Recording follows the same safety rules: nothing is clicked or submitted, and "typing" only sets
a field's value.

## Web page

```
bughunter serve                 # opens http://127.0.0.1:8787 in your browser
bughunter serve --port 9000 --no-open
```

Type a site, pick how many pages to check, and watch the audit's progress live. The finished
report shows the bugs ranked by severity with their pages and evidence, links to the Markdown
and JSON files, and a **Record bug video** button that plays the video right on the page.
Earlier reports from `./reports` are listed on the left. Audits run one at a time; a second one
waits for the first.

The page only listens on 127.0.0.1. It refuses requests addressed to any other host name (so a
website can't reach it through DNS rebinding), only starts work for requests sent from the page
itself, serves nothing but report files, and puts text from audited sites on the page as plain
text, never as HTML.

## Use it from Claude (MCP)

`bughunter mcp` is an MCP server, so Claude can run audits and explain the results. It has four
tools: `audit_site(url, max_pages, browser_pages, widget_pages, ai, video)`, `list_saved_reports`,
`get_report(name, full)` and `record_video(name, max_scenes, signature)`. Progress is reported
while an audit runs, and reports are saved to `bughunter-reports` in your home folder (change it
with `--out`).

Claude Code:

```
claude mcp add bughunter -- C:\path\to\ai-bug-hunter\.venv\Scripts\bughunter.exe mcp
```

Claude Desktop: Settings → Developer → Edit Config, and add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "bughunter": {
      "command": "C:\\path\\to\\ai-bug-hunter\\.venv\\Scripts\\bughunter.exe",
      "args": ["mcp"]
    }
  }
}
```

Restart Claude Desktop, then ask something like *"Audit example.com and tell me the three bugs
worth fixing first."* If `GROQ_API_KEY` is set (see below) the AI review runs too; to give the
key only to Claude Desktop, add `"env": {"GROQ_API_KEY": "your-key"}` next to `"args"`.

## AI setup

Groq (fast, has a free tier). Get a key at console.groq.com, then in PowerShell:

```
setx GROQ_API_KEY "your-key"        # open a new terminal afterwards
bughunter audit https://example.com # AI review turns on automatically when the key is set
```

Other providers: `--ai ollama` (local, no key), `--ai openrouter`, `--ai openai`, or any
OpenAI-compatible server with `--ai-base-url http://host:8000/v1 --ai-model name`.
`--ai-pages` limits how many pages the AI reads (default 20) to stay within free-tier quotas.

## Safety rules

- **Never submits anything.** The crawler only sends GET/HEAD requests. In the browser, every
  request other than GET is blocked at the network level, and form submission, `form.submit()`,
  `requestSubmit()` and `window.open` are disabled before the page's scripts run, so it can't
  create accounts, send forms or place orders.
- **Test values stay private.** During calculator tests every request to an ad or analytics
  beacon is blocked too, GET included, because tags resend a blocked POST as an image request.
  The values typed while testing never reach a site's trackers.
- **Never clicks or presses keys.** Calculator tests only change the values of number fields.
  Personal fields (name, phone, email, PAN, OTP, address, PIN code, card, search) are never
  touched. A calculator that asks the server for its results isn't judged, because the blocking
  could cause what it shows.
- **Polite.** It respects robots.txt (including `Crawl-delay`), spaces out requests
  (`--delay`, default 0.25s) and caps parallel requests (`--concurrency`, default 4). When a site
  limits it, it slows down or stops, and never tries to get around bot protection.

## Setup

```
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev,mcp]"      # mcp: needed for bughunter mcp and bughunter serve
python -m playwright install chromium
```

## Usage

```
bughunter audit https://example.com                 # defaults: 300 pages, 6 in the browser
bughunter audit example.com --max-pages 1000 --browser-pages 10
bughunter audit example.com --browser-pages 0       # crawl checks only, no browser
bughunter audit example.com --no-external           # skip links to other websites
bughunter audit example.com --no-render             # never read pages in a browser during the crawl
bughunter audit example.com --widget-pages 0        # skip calculator and form tests
```

Each run writes a Markdown report for people and a JSON report for tools to `./reports`.

## Tests

```
pytest
```

The tests crawl a fake site with planted bugs (no network access) and check that each one is
reported, and that known false positives (bot blocks, rate limits, cancelled requests, titles
streamed into `<body>`, content no visitor can see) are not. Calculator tests run real Chromium
against local buggy, wrong, correct and server-side calculators and a self-submitting lead form,
and the local server confirms it never received a single submission. The MCP server is tested
through a real MCP client, and the web page through its API, including the requests it must
refuse.

## Roadmap

1. ~~Crawler and basic checks~~ (done)
2. ~~AI review of page content: typos, contradictions between pages, suspicious numbers~~ (done)
3. ~~Edge-case testing of calculators and forms, without ever submitting them~~ (done)
4. ~~Automatic screen recording of each bug, with captions~~ (done)
5. ~~MCP server (`audit_site(url)`) and a simple web UI~~ (done)
