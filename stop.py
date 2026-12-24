#!/usr/bin/env python3
"""Gracefully stop the local surveillance server (used by stop.bat).

Asks the backend to shut down via the loopback-only control endpoint so any
active recording is finalized cleanly. Falls back to terminating the PID from
``data/app.pid`` if the HTTP request is not possible.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PID_FILE = DATA_DIR / "app.pid"


def read_port() -> int:
    port = 8000
    env_file = BASE_DIR / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("SERVER_PORT="):
                try:
                    port = int(line.split("=", 1)[1].strip().strip('"'))
                except ValueError:
                    pass
    return port


def healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as response:
            return response.status == 200
    except Exception:
        return False


def main() -> int:
    port = read_port()
    if not healthy(port):
        if PID_FILE.is_file():
            try:
                PID_FILE.unlink()
            except OSError:
                pass
        print(f"Local Surveillance is not running on port {port}.")
        return 0

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/system/shutdown",
        data=json.dumps({}).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Requested-With": "surveillance-dashboard",
        },
    )
    requested = False
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
        requested = True
    except urllib.error.HTTPError as exc:
        print(f"Server refused the shutdown request (HTTP {exc.code}). Trying PID fallback...")
    except Exception as exc:
        print(f"Could not contact the server ({type(exc).__name__}). Trying PID fallback...")

    if requested:
        print("Shutdown requested - finalizing recordings and stopping workers...")
        deadline = time.time() + 25.0
        while time.time() < deadline:
            if not healthy(port):
                time.sleep(0.4)
                print("Local Surveillance stopped.")
                return 0
            time.sleep(0.3)

    pid = None
    try:
        pid = int(PID_FILE.read_text(encoding="ascii").strip())
    except Exception:
        pid = None
    if pid:
        print(f"Terminating process {pid}...")
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=False)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(1.0)
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    if not healthy(port):
        print("Local Surveillance stopped.")
        return 0
    print("Could not stop the server automatically.")
    print("Close its console window, or end the python process in Task Manager.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
