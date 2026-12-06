"""A tiny local website with one broken link, shared by the MCP and web page tests."""

import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

PAGES = {
    "index.html": '<!doctype html><html><head><meta charset="utf-8"><title>Tiny Loans</title></head><body>'
                  '<h1>Tiny Loans</h1><a href="/about.html">About</a> <a href="/missing.html">Careers</a></body></html>',
    "about.html": '<!doctype html><html><head><meta charset="utf-8"><title>About Tiny Loans</title></head><body>'
                  '<h1>About</h1><a href="/">Home</a></body></html>',
}


@pytest.fixture(scope="session")
def tiny_site(tmp_path_factory):
    root = tmp_path_factory.mktemp("tinysite")
    for name, html in PAGES.items():
        (root / name).write_text(html, encoding="utf-8")

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()
