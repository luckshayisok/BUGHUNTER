"""Sites that build their pages with JavaScript: the crawl must read them as a browser does."""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bughunter.crawler import Crawler
from bughunter.render import needs_rendering

# Every route gets the same shell; the script draws the page for location.pathname, as a React or
# Vite app does. Only the rendered pricing page links to /missing.html, which doesn't exist.
SHELL = """<!doctype html><html><head><meta charset="utf-8"><title>Acme</title></head>
<body><div id="root"></div><noscript>You need to enable JavaScript to run this app.</noscript>
<script>
const routes = {
  '/': ['Acme Loans - Home', '<h1>Loans for small shops</h1><a href="/about.html">About</a> <a href="/pricing.html">Pricing</a>'],
  '/about.html': ['About Acme Loans', '<h1>About us</h1><p>We lend to shop owners.</p><a href="/">Home</a>'],
  '/pricing.html': ['Acme Loans - Pricing', '<h1>Pricing</h1><a href="/missing.html">Old rate card</a>'],
};
const [title, body] = routes[location.pathname] || ['Not found', '<h1>Page not found</h1>'];
setTimeout(() => {
  document.title = title;
  document.getElementById('root').innerHTML = body + '<p>' + 'Simple loans with clear terms. '.repeat(10) + '</p>';
  fetch('/track', {method: 'POST'});
}, 50);
</script></body></html>"""


@pytest.fixture(scope="module")
def spa_site(tmp_path_factory):
    root = tmp_path_factory.mktemp("spa")
    for name in ("index.html", "about.html", "pricing.html"):
        (root / name).write_text(SHELL, encoding="utf-8")
    requests: list[tuple[str, str]] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(("GET", self.path))
            super().do_GET()

        def do_POST(self):  # the app's tracking call: the browser must never send it
            requests.append(("POST", self.path))
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/", requests
    server.shutdown()


def crawl(url, render):
    return asyncio.run(Crawler(url, max_external=0, delay=0, render=render).run())


def test_javascript_site_is_read_as_a_browser_shows_it(spa_site):
    base, requests = spa_site
    result = crawl(base, "auto")
    pages = {url.rsplit("/", 1)[-1]: p for url, p in result.pages.items()}
    assert {"", "about.html", "pricing.html", "missing.html"} <= pages.keys()
    assert pages["about.html"].title == "About Acme Loans"  # set by the script, not the shell's "Acme"
    assert "We lend to shop owners." in pages["about.html"].text
    assert pages["missing.html"].status == 404  # a broken link only the rendered page has
    assert result.rendered_pages >= 3 and result.render_note is None
    assert [r for r in requests if r[0] != "GET"] == []  # the app's POST was blocked in the browser


def test_rendering_can_be_turned_off(spa_site):
    base, _ = spa_site
    result = crawl(base, "never")
    assert list(result.pages) == [base] and result.rendered_pages == 0


def test_which_pages_need_rendering():
    shell = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
    assert needs_rendering(shell, 0, "")
    assert not needs_rendering(shell, 12, "")  # server-rendered app with real links
    assert not needs_rendering('<html><body><a href="/a">A</a></body></html>', 0, "")  # no app mount point
    assert not needs_rendering(shell, 1, "word " * 200)  # the HTML already carries the content
