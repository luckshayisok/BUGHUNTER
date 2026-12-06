"""Local web page for running audits: `bughunter serve`.

Listens on 127.0.0.1 only. Requests whose Host isn't this machine are refused (stops DNS-rebinding
pages from reaching it), and every request that starts work must come from this page itself
(Origin check plus a JSON body, which other sites can't send without a CORS preflight we never allow).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from .crawler import CrawlError
from .service import (
    AI_CHOICES,
    REPORT_FILES,
    ReportNotFound,
    audit_and_save,
    list_reports,
    load_report,
    record_video,
    report_files,
    report_path,
)

MAX_LOG_LINES = 400
MAX_JOBS_KEPT = 30
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
MEDIA_TYPES = {".md": "text/markdown; charset=utf-8", ".json": "application/json", ".webm": "video/webm",
               ".mp4": "video/mp4", ".srt": "text/plain; charset=utf-8"}


@dataclass
class Job:
    id: str
    kind: str  # "audit" or "video"
    target: str  # the URL, or the report name
    state: str = "queued"  # queued → running → done | failed
    log: list[str] = field(default_factory=list)
    report: str | None = None  # report name, once there is one
    error: str | None = None
    message: str | None = None  # a closing line, e.g. why no video was made
    created: float = field(default_factory=time.time)

    def add(self, line: str) -> None:
        self.log.append(line)
        if len(self.log) > MAX_LOG_LINES:
            del self.log[: len(self.log) - MAX_LOG_LINES]

    def to_dict(self, since: int = 0) -> dict:
        return {"id": self.id, "kind": self.kind, "target": self.target, "state": self.state,
                "log": self.log[since:], "log_size": len(self.log), "report": self.report,
                "error": self.error, "message": self.message}


class Jobs:
    """Runs one job at a time (audits are heavy, and politeness to sites matters); the rest wait."""

    def __init__(self, reports_dir: Path) -> None:
        self.reports_dir = reports_dir
        self.jobs: dict[str, Job] = {}
        self.lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()

    def _new(self, kind: str, target: str) -> Job:
        job = Job(uuid.uuid4().hex[:12], kind, target)
        self.jobs[job.id] = job
        for old in sorted(self.jobs.values(), key=lambda j: j.created)[:-MAX_JOBS_KEPT]:
            if old.state in ("done", "failed"):
                del self.jobs[old.id]
        return job

    def _start(self, job: Job, work) -> Job:
        task = asyncio.create_task(self._run(job, work))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return job

    async def _run(self, job: Job, work) -> None:
        if self.lock.locked():
            job.add("Waiting for the job before this one to finish…")
        async with self.lock:
            job.state = "running"
            try:
                await work(job)
                job.state = "done"
            except Exception as exc:  # shown on the page; the server keeps going
                first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                job.error = first
                job.state = "failed"

    def audit(self, url: str, options: dict) -> Job:
        async def work(job: Job) -> None:
            try:
                saved = await audit_and_save(url, self.reports_dir, progress=job.add, **options)
            except CrawlError as exc:
                raise RuntimeError(f"Audit failed: {exc}") from exc
            job.report = saved.name
            job.add(f"Done: {len(saved.report.findings)} issues found.")

        return self._start(self._new("audit", url), work)

    def video(self, name: str, max_scenes: int, signature: str | None) -> Job:
        async def work(job: Job) -> None:
            job.report = name
            try:
                video = await record_video(self.reports_dir, name, max_scenes=max_scenes,
                                           signature=signature, progress=job.add)
            except ReportNotFound:
                raise
            except ValueError as exc:  # nothing in the report can be shown on screen
                job.message = f"No video: {exc}"
                return
            for line in video.skipped:
                job.add(f"Not shown: {line}")
            job.message = f"Video recorded: {len(video.shown)} scenes."

        return self._start(self._new("video", name), work)


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _body(request: Request) -> dict:
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    return body


HAS_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d)")  # "javascript:x" yes, "localhost:8000" no


def _website(text: str) -> str | None:
    """An http(s) address from what was typed, or None. "example.com" becomes https://example.com."""
    url = text.strip()
    if url and not HAS_SCHEME.match(url):
        url = "https://" + url
    try:
        parts = urlsplit(url)
        parts.port  # raises on a bad port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return url


def _int(value, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def create_app(reports_dir: Path, port: int) -> Starlette:
    reports_dir = reports_dir.expanduser().resolve()
    jobs = Jobs(reports_dir)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://{host}" for host in allowed_hosts}
    web = resources.files("bughunter") / "web"

    async def static(request: Request) -> Response:
        name, media_type = STATIC[request.url.path]
        return Response((web / name).read_bytes(), media_type=media_type)

    async def config(request: Request) -> JSONResponse:
        return JSONResponse({"ai_key_set": bool(os.environ.get("GROQ_API_KEY")), "ai_choices": list(AI_CHOICES),
                             "reports_dir": str(reports_dir)})

    async def start_audit(request: Request) -> JSONResponse:
        body = await _body(request)
        url = _website(str(body.get("url", "")))
        if not url:
            return _error("Enter a website address, e.g. https://example.com")
        ai = body.get("ai", "auto")
        if ai not in AI_CHOICES:
            return _error(f"ai must be one of: {', '.join(AI_CHOICES)}")
        options = {
            "ai": ai,
            "max_pages": _int(body.get("max_pages"), 100, 1, 1000),
            "browser_pages": _int(body.get("browser_pages"), 6, 0, 30),
            "widget_pages": _int(body.get("widget_pages"), 4, 0, 20),
        }
        return JSONResponse(jobs.audit(url, options).to_dict(), status_code=202)

    async def get_job(request: Request) -> JSONResponse:
        job = jobs.jobs.get(request.path_params["job_id"])
        if not job:
            return _error("No such job", 404)
        return JSONResponse(job.to_dict(_int(request.query_params.get("since"), 0, 0, 10**9)))

    async def get_reports(request: Request) -> JSONResponse:
        running = [j.to_dict() for j in jobs.jobs.values() if j.state in ("queued", "running")]
        return JSONResponse({"reports": list_reports(reports_dir), "running": running})

    async def get_report(request: Request) -> JSONResponse:
        try:
            name = report_path(reports_dir, request.path_params["name"]).stem
            data, _ = load_report(reports_dir, name)
        except ReportNotFound as exc:
            return _error(str(exc), 404)
        return JSONResponse({"name": name, "report": data, "files": report_files(reports_dir, name)})

    async def start_video(request: Request) -> JSONResponse:
        body = await _body(request)
        try:
            name = report_path(reports_dir, request.path_params["name"]).stem
        except ReportNotFound as exc:
            return _error(str(exc), 404)
        signature = str(body.get("signature") or "").strip()[:120] or None
        job = jobs.video(name, _int(body.get("max_scenes"), 8, 1, 15), signature)
        return JSONResponse(job.to_dict(), status_code=202)

    async def get_file(request: Request) -> Response:
        filename = request.path_params["filename"]
        suffix = Path(filename).suffix
        if suffix not in REPORT_FILES:
            return PlainTextResponse("Not found", 404)
        try:
            path = report_path(reports_dir, filename, suffix)
        except ReportNotFound:
            return PlainTextResponse("Not found", 404)
        download = request.query_params.get("download") == "1"
        return FileResponse(path, media_type=MEDIA_TYPES[suffix],
                            content_disposition_type="attachment" if download else "inline",
                            filename=path.name)

    routes = [Route(path, static) for path in STATIC] + [
        Route("/api/config", config),
        Route("/api/audits", start_audit, methods=["POST"]),
        Route("/api/jobs/{job_id}", get_job),
        Route("/api/reports", get_reports),
        Route("/api/reports/{name}", get_report),
        Route("/api/reports/{name}/video", start_video, methods=["POST"]),
        Route("/files/{filename}", get_file),
    ]

    async def guard(request: Request, call_next):
        if request.headers.get("host", "") not in allowed_hosts:
            return PlainTextResponse("This server only answers on 127.0.0.1.", 421)
        if request.method not in ("GET", "HEAD"):
            if request.headers.get("origin") not in allowed_origins:
                return _error("Requests must come from the Bug Hunter page.", 403)
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return _error("Send JSON.", 415)
        try:
            response = await call_next(request)
        except ValueError:  # bad JSON body
            return _error("Send a valid JSON body.")
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    app = Starlette(routes=routes, middleware=[Middleware(BaseHTTPMiddleware, dispatch=guard)])
    app.state.jobs = jobs
    return app


def serve(reports_dir: Path, port: int = 8787, open_browser: bool = True) -> None:
    import uvicorn

    app = create_app(reports_dir, port)
    url = f"http://127.0.0.1:{port}/"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    print(f"Bug Hunter is running at {url}  (Ctrl+C to stop)", flush=True)
    print(f"Reports are saved in {reports_dir.resolve()}", flush=True)
    if open_browser:
        import threading
        import webbrowser

        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    server.run()
