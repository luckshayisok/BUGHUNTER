"""Run the real tool on the demo site and save its output with timings.

    python demo/record.py            # needs GROQ_API_KEY for the AI part
    python demo/make_gif.py          # turns the recording into docs/demo.gif

The demo site (demo/site) is a made-up lender with bugs planted on purpose.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
PORT = 8765
COMMAND = ["bughunter", "audit", f"http://localhost:{PORT}"]


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


def main() -> int:
    handler = functools.partial(QuietHandler, directory=str(HERE / "site"))
    server = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    start = time.monotonic()
    lines: list[tuple[float, str]] = []
    proc = subprocess.Popen(
        [sys.executable, "-m", "bughunter", *COMMAND[1:], "--out", "demo/out"],
        cwd=HERE.parent,  # relative report paths, so no local folder names end up in the recording
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.stdout
    for line in proc.stdout:
        line = line.rstrip("\n")
        lines.append((round(time.monotonic() - start, 2), line))
        print(line, flush=True)
    code = proc.wait()
    server.shutdown()

    (HERE / "transcript.json").write_text(
        json.dumps({"command": " ".join(COMMAND), "exit_code": code, "lines": lines}, indent=1, ensure_ascii=False),
        encoding="utf-8",
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
