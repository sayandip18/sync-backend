"""Start the service on a free local port, run tests/public against it, stop it.

`make test` uses this so the public tests run against the real app without a second terminal.
Set BASE_URL to test an already-running service instead.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_up(url: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except urllib.error.HTTPError:
            return  # any HTTP answer means the server is listening
        except OSError:
            time.sleep(0.3)
    raise SystemExit(f"service did not start at {url}")


def main() -> int:
    if os.environ.get("BASE_URL_EXTERNAL"):
        return subprocess.call([sys.executable, "-m", "pytest", "tests/public", "-q"], cwd=ROOT)
    port = _free_port()
    env = {**os.environ, "BASE_URL": f"http://127.0.0.1:{port}"}
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
    )
    try:
        _wait_up(env["BASE_URL"] + "/openapi.json")
        return subprocess.call(
            [sys.executable, "-m", "pytest", "tests/public", "-q", "--import-mode=prepend"],
            cwd=ROOT,
            env=env,
        )
    finally:
        server.terminate()
        server.wait(timeout=15)


if __name__ == "__main__":
    sys.exit(main())
