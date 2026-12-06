from bughunter.browser_checks import BrowserPageReport, browser_findings
from bughunter.models import Severity


def layout(scroll_width=375, covered=0.0, viewport=True):
    return {"width": 375, "height": 812, "scrollWidth": scroll_width, "hasViewportMeta": viewport,
            "offenders": [{"element": "div.hero", "right": scroll_width, "width": 500}] if scroll_width > 376 else [],
            "overlays": [{"element": "div.bar", "top": 700, "height": 112}] if covered else [],
            "coveredFraction": covered}


def by_check(outcomes):
    return {f.check: f for o in outcomes for f in o.findings}


def test_browser_findings_group_and_rank():
    reports = [
        BrowserPageReport(
            "https://example.test/",
            page_errors=["TypeError: x is undefined"],
            console=[("warning", "The resource https://example.test/a.css was preloaded using link preload but not used"),
                     ("error", "Failed to load resource: the server responded with a status of 404 ()")],
            bad_responses=[(404, "https://example.test/logo.png"), (400, "https://tracker.other/pixel")],
            failed_requests=[("https://example.test/aborted.js", "net::ERR_ABORTED")],
            layout=layout(scroll_width=520, covered=0.2),
        ),
        BrowserPageReport("https://example.test/a", page_errors=["TypeError: x is undefined"],
                          layout=layout(viewport=False)),
    ]
    found = by_check(browser_findings(reports, "example.test"))

    assert found["js-errors"].severity == Severity.HIGH
    assert found["js-errors"].evidence == ["TypeError: x is undefined (on 2 of 2 pages)"]
    assert "console-errors" not in found  # "Failed to load resource" is reported as a broken file instead
    assert found["broken-files"].evidence == ["https://example.test/logo.png -> 404 (on 1 of 2 pages)"]
    assert found["broken-third-party-files"].severity == Severity.LOW
    assert "unused-preloads" in found
    assert found["mobile-overflow"].urls == ["https://example.test/"]
    assert found["no-viewport-meta"].urls == ["https://example.test/a"]
    assert found["mobile-overlays"].severity == Severity.LOW


def test_clean_pages_produce_passed_notes():
    outcomes = browser_findings([BrowserPageReport("https://example.test/", layout=layout())], "example.test")
    assert not by_check(outcomes)
    assert all(o.passed_note for o in outcomes)
