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
- Pages that crash with server errors, or never load
- Sitemap health: dead URLs, URLs that redirect, unreadable sitemap files
- Missing-page handling: soft 404s (unknown URLs answering 200), 404 pages with a misleading title
- http:// to https:// redirect, and insecure http:// files on secure pages
- Missing and duplicate page titles
- Slow server responses
- Links to other websites that are dead (404, 5xx, domain gone). LinkedIn-style bot blocks
  (401/403/429/999) count as "couldn't verify", never as broken.

**Real browser (Chromium, a sample of pages from each section of the site)**
- Uncaught JavaScript errors and console errors
- Images, scripts and styles that fail to load
- Files preloaded but never used, and other console warnings
- On a 375px phone: sideways scrolling (with the element causing it), missing viewport tag,
  and fixed bars covering too much of the screen

**Page text (no AI needed)**
- Raw source code printed on the page (e.g. a widget whose `<script>` tags a CMS stripped)
- Leaked placeholders: `NaN`, `undefined`, `null`, `{{price}}`, `[object Object]`, `₹∞`

**AI review (optional, any OpenAI-compatible model)**
- Typos, broken sentences, numbers that don't add up, stale dates
- Contradictions inside a page ("from 8.00%" vs "lowest rate 7.20%")
- Contradictions *between* pages: the AI extracts checkable facts (rates, fees, "48 hours",
  "80+ lenders") from site-wide text and each page, groups them by entity, and a judge call
  decides which differing values are real contradictions (e.g. a rate ticker vs a bank's page)
- Anti-hallucination: every issue and fact must quote the page, and quotes are checked against
  the real text. Anything the model made up is dropped and counted in the report.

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

- **Read-only.** It only sends GET/HEAD requests and loads pages. It never clicks, types into
  or submits anything, so it can't create accounts, send forms or place orders.
- **Polite.** It respects robots.txt (including `Crawl-delay`), spaces out requests
  (`--delay`, default 0.25s) and caps parallel requests (`--concurrency`, default 4).

## Setup

```
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
python -m playwright install chromium
```

## Usage

```
bughunter audit https://example.com                 # defaults: 300 pages, 6 in the browser
bughunter audit example.com --max-pages 1000 --browser-pages 10
bughunter audit example.com --browser-pages 0       # crawl checks only, no browser
bughunter audit example.com --no-external           # skip links to other websites
```

Each run writes a Markdown report for people and a JSON report for tools to `./reports`.

## Tests

```
pytest
```

The tests crawl a fake site with planted bugs (no network access) and check that each one is
reported, and that known false positives (bot blocks, cancelled requests, titles streamed
into `<body>`) are not.

## Roadmap

1. ~~Crawler and basic checks~~ (done)
2. ~~AI review of page content: typos, contradictions between pages, suspicious numbers~~ (done)
3. Edge-case testing of calculators and forms, without ever submitting them
4. Automatic screen recording of each bug, with captions
5. MCP server (`audit_site(url)`) and a simple web UI
