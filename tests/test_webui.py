"""Local web page: runs an audit in the background, serves only report files, refuses other sites."""

import time

import pytest
from starlette.testclient import TestClient

from bughunter.webui import create_app

PORT = 8787
BASE = f"http://127.0.0.1:{PORT}"
ORIGIN = {"Origin": BASE}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path, PORT), base_url=BASE) as client:
        yield client


def test_page_loads_with_security_headers(client):
    page = client.get("/")
    assert page.status_code == 200 and "Bug Hunter" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/app.js").headers["content-type"].startswith("text/javascript")


def test_other_hosts_and_origins_are_refused(client):
    assert client.get("/api/reports", headers={"Host": "evil.example"}).status_code == 421
    body = {"url": "https://example.com"}
    assert client.post("/api/audits", json=body).status_code == 403  # no Origin
    assert client.post("/api/audits", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/audits", data={"url": "x"}, headers=ORIGIN).status_code == 415  # a plain form post
    assert client.post("/api/audits", content="[1]", headers={**ORIGIN, "Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/audits", json={"url": "javascript:alert(1)"}, headers=ORIGIN).status_code == 400


def test_only_report_files_are_served(client, tmp_path):
    (tmp_path / "notes.txt").write_text("private", encoding="utf-8")
    for path in ["/files/notes.txt", "/files/..%2Fnotes.txt", "/files/x.exe", "/files/example.com-20260101-1200.md"]:
        assert client.get(path).status_code == 404, path
    assert client.get("/api/reports/..%2Fnotes").status_code == 404


def test_audit_runs_in_the_background(client, tiny_site):
    started = client.post("/api/audits", headers=ORIGIN, json={
        "url": tiny_site, "ai": "none", "max_pages": 20, "browser_pages": 0, "widget_pages": 0})
    assert started.status_code == 202
    job_id = started.json()["id"]

    deadline = time.time() + 60
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["state"] in ("done", "failed"):
            break
        time.sleep(0.3)
    assert job["state"] == "done", job
    assert any("Crawl" in line for line in job["log"])

    name = job["report"]
    report = client.get(f"/api/reports/{name}").json()
    titles = [f["title"] for f in report["report"]["findings"]]
    assert any("Broken internal links" in t for t in titles)
    assert set(report["files"]) == {"md", "json"}
    listed = client.get("/api/reports").json()["reports"]
    assert listed[0]["name"] == name and listed[0]["issues"] == len(titles)

    md = client.get(f"/files/{name}.md?download=1")
    assert md.status_code == 200 and "attachment" in md.headers["content-disposition"]
    assert client.post(f"/api/reports/{name}x/video", json={}, headers=ORIGIN).status_code == 404


def test_typed_addresses():
    from bughunter.webui import _website

    assert _website("example.com") == "https://example.com"
    assert _website(" localhost:8000/x ") == "https://localhost:8000/x"
    assert _website("http://127.0.0.1:9/") == "http://127.0.0.1:9/"
    for bad in ["javascript:alert(1)", "file:///C:/x", "", "https://", "example.com:99999"]:
        assert _website(bad) is None, bad
