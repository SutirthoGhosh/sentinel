"""Production entry point for the Local Surveillance server.

Run via ``start.bat`` (recommended) or ``.venv\\Scripts\\python.exe run.py``.

* Single-instance guard: only one process may own the camera pipeline.
* Console + rotating file logging (``data/surveillance.log``), never secrets.
* Uvicorn bound to the loopback address from ``.env`` (default 127.0.0.1).
* PID file for ``stop.py`` / ``stop.bat`` and a local shutdown endpoint.
"""

from __future__ import annotations

import ctypes
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

log = logging.getLogger("run")

_MUTEX_NAME = "Local\\LocalAISurveillanceApp_Singleton"
_mutex_handle = None
_lock_file = None


def acquire_single_instance() -> bool:
    """Return False if another instance of this backend is already running."""
    global _mutex_handle, _lock_file
    data_dir = BASE_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        last_error = ctypes.get_last_error()
        if not handle:
            return True  # cannot create mutex; do not block startup because of this
        if last_error == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _mutex_handle = handle
        return True
    try:  # pragma: no cover - non-Windows fallback
        import fcntl

        _lock_file = open(data_dir / ".instance.lock", "w")
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def configure_logging(data_dir: Path) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if root.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        file_handler = RotatingFileHandler(
            data_dir / "surveillance.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError:  # pragma: no cover
        pass
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    for noisy in ("urllib3", "requests", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def port_in_use(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("localhost", "0.0.0.0", "::") else host
    family = socket.AF_INET6 if ":" in probe_host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((probe_host, port))
            return False
        except OSError:
            return True


def _open_browser_when_ready(url: str, health_url: str, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as response:
                if response.status == 200:
                    break
        except Exception:
            time.sleep(0.3)
    else:
        return
    try:
        webbrowser.open(url)
    except Exception:  # pragma: no cover
        pass


def main() -> int:
    args = set(sys.argv[1:])
    no_browser = "--no-browser" in args or os.environ.get("SURVEILLANCE_NO_BROWSER") == "1"
    data_dir = BASE_DIR / "data"

    if not acquire_single_instance():
        print("Local Surveillance is already running (another backend instance owns the camera).")
        print("Open the dashboard in your browser or run stop.bat first.")
        return 1

    configure_logging(data_dir)

    from app.config import SettingsManager

    s = SettingsManager(BASE_DIR).get()
    host, port = s.server_host, s.server_port
    if port_in_use(host, port):
        print(f"Port {port} on {host} is already in use by another program.")
        print("Stop that program or change SERVER_PORT in .env, then start again.")
        return 1

    import uvicorn

    from app.api import create_app

    app = create_app(BASE_DIR)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=20,
    )
    server = uvicorn.Server(config)

    def request_shutdown() -> None:
        server.should_exit = True

    app.state.request_shutdown = request_shutdown

    pid_file = data_dir / "app.pid"
    try:
        pid_file.write_text(str(os.getpid()), encoding="ascii")
    except OSError:  # pragma: no cover
        pass

    url_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{url_host}:{port}"
    print("=" * 66)
    print("  LOCAL AI-FREE MOTION SURVEILLANCE")
    print(f"  Dashboard : {url}")
    print("  Privacy   : local only - camera footage stays on this computer")
    print("  Stop      : press Ctrl+C here or run stop.bat")
    print("=" * 66, flush=True)

    if not no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(url, f"{url}/api/health"),
            name="open-browser",
            daemon=True,
        ).start()

    exit_code = 0
    try:
        server.run()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    except SystemExit as exc:  # pragma: no cover - uvicorn exits on bind errors
        exit_code = int(exc.code or 0)
    finally:
        try:
            pid_file.unlink(missing_ok=True)
        except OSError:
            pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
