"""A page whose JavaScript never stops running must not hang the audit."""

import asyncio
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bughunter import browser_checks, render, widgets

FIELD = '<label for="amt">Loan amount</label><input id="amt" type="number" value="1000"><p id="out">₹1,000</p>'
PAGES = {
    # Freezes as soon as a value is typed.
    "typed.html": f"<title>Typed</title>{FIELD}<script>document.getElementById('amt')"
                  ".addEventListener('input', () => { while (true) {} });</script>",
    # Works at first, then freezes on the edge-case value 0, after the calculator has been found.
    "edge.html": f"<title>Edge</title>{FIELD}<script>const amt = document.getElementById('amt');"
                 "amt.addEventListener('input', () => { if (amt.value === '0') while (true) {} "
                 "document.getElementById('out').textContent = '₹' + amt.value; });</script>",
    # Never finishes loading.
    "loading.html": "<title>Loading</title><p>hi</p><script>while (true) {}</script>",
    # Loads, then freezes a moment later.
    "later.html": "<title>Later</title><p>hi</p><script>setTimeout(() => { while (true) {} }, 300)</script>",
    "phone.html": '<title>Contact</title><form><label for="p">Phone</label><input id="p" name="phone" type="text"></form>',
}


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    root = tmp_path_factory.mktemp("frozen")
    for name, html in PAGES.items():
        (root / name).write_text('<!doctype html><meta charset="utf-8">' + html, encoding="utf-8")

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def finishes(coro, within=30):
    return asyncio.run(asyncio.wait_for(coro, within))


@pytest.mark.parametrize("name", ["typed.html", "edge.html"])
def test_frozen_calculator_is_stopped_and_the_next_page_still_tested(base, monkeypatch, name):
    monkeypatch.setattr(widgets, "PAGE_LIMIT_S", 7)
    frozen, after = finishes(widgets.run_widget_tests([base + name, base + "phone.html"]))
    assert "7 seconds" in frozen.error
    assert after.error is None and after.form_fields
    # An unfinished page must not be counted as having passed the checks it never finished.
    outcomes = widgets.widget_findings([frozen])
    assert not any(o.passed_note and "edge-case" in o.passed_note for o in outcomes)


def test_calculator_page_that_freezes_while_loading(base, monkeypatch):
    monkeypatch.setattr(browser_checks, "NAV_TIMEOUT_MS", 2_000)
    frozen, after = finishes(widgets.run_widget_tests([base + "loading.html", base + "phone.html"]))
    assert "Timeout" in frozen.error
    assert after.error is None and after.form_fields


def test_phone_layout_check_survives_a_frozen_page(base, monkeypatch):
    monkeypatch.setattr(browser_checks, "LAYOUT_LIMIT_S", 2)
    frozen, after = finishes(browser_checks.run_browser_checks([base + "later.html", base + "phone.html"]))
    assert frozen.layout is None and "2 seconds" in frozen.layout_error
    assert after.layout is not None


def test_reading_a_frozen_page_gives_up(base, monkeypatch):
    monkeypatch.setattr(render, "READ_LIMIT_S", 9)

    async def read():
        renderer = render.Renderer()
        await renderer.start()
        try:
            return await renderer.html(base + "later.html"), await renderer.html(base + "phone.html")
        finally:
            await renderer.close()

    frozen, after = finishes(read())
    assert frozen is None
    assert "Phone" in after
