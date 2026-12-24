#!/usr/bin/env python3
"""First-run bootstrap and launcher (standard library only).

What it does automatically:
  1. Creates ``.venv`` with the current Python interpreter if missing.
  2. Installs/updates dependencies from ``requirements.txt`` when they changed.
  3. Creates ``.env`` from ``.env.example`` on first run.
  4. Checks FFmpeg availability.
  5. Starts ``run.py`` (unless ``--setup-only`` is given).

Usage:
    launcher.py                 install/verify everything, then start the app
    launcher.py --setup-only    install/verify everything and exit
    launcher.py --no-browser    start without opening the default browser
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VENV_DIR = BASE_DIR / ".venv"
REQUIREMENTS = BASE_DIR / "requirements.txt"
HASH_FILE = VENV_DIR / ".requirements.sha256"
ENV_FILE = BASE_DIR / ".env"
ENV_EXAMPLE = BASE_DIR / ".env.example"
IMPORT_CHECK = "import fastapi, uvicorn, cv2, numpy, requests, dotenv, imageio_ffmpeg"


def venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def say(message: str) -> None:
    print(message, flush=True)


def run(cmd: list[str]) -> int:
    say("  > " + " ".join(str(c) for c in cmd))
    try:
        return subprocess.call([str(c) for c in cmd], cwd=str(BASE_DIR))
    except OSError as exc:
        say(f"  ! Could not run command: {exc}")
        return 1


def in_project_venv() -> bool:
    try:
        return Path(sys.prefix).resolve() == VENV_DIR.resolve()
    except OSError:
        return False


def bootstrap_venv(args: list[str]) -> int:
    vpy = venv_python()
    if not vpy.is_file():
        say("[setup] Creating the virtual environment (.venv)...")
        rc = run([sys.executable, "-m", "venv", str(VENV_DIR)])
        if rc != 0 or not venv_python().is_file():
            say("[setup] Could not create the virtual environment.")
            say("        On Windows, install Python 3.11+ from python.org (with pip) and try again.")
            return 1
    # Re-run this script inside the virtual environment.
    return subprocess.call([str(venv_python()), str(Path(__file__).resolve()), *args], cwd=str(BASE_DIR))


def dependencies_ok() -> bool:
    rc = subprocess.call(
        [sys.executable, "-c", IMPORT_CHECK],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return rc == 0


def ensure_dependencies() -> bool:
    if not REQUIREMENTS.is_file():
        say("[setup] requirements.txt is missing.")
        return False
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()
    current = HASH_FILE.read_text(encoding="utf-8").strip() if HASH_FILE.is_file() else ""
    if current == digest and dependencies_ok():
        say("[check] Python dependencies are installed and up to date.")
        return True
    say("[setup] Installing Python dependencies (first run can take a minute)...")
    rc = run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(REQUIREMENTS)])
    if rc != 0 or not dependencies_ok():
        say("[setup] Dependency installation failed.")
        say("        Check your internet connection and run start.bat again.")
        return False
    try:
        HASH_FILE.write_text(digest, encoding="utf-8")
    except OSError:
        pass
    say("[setup] Dependencies installed.")
    return True


def ensure_env_file() -> None:
    if ENV_FILE.is_file():
        return
    if ENV_EXAMPLE.is_file():
        shutil.copyfile(ENV_EXAMPLE, ENV_FILE)
    say("[setup] Created .env from .env.example (local configuration, safe to edit).")


def report_environment() -> None:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        say(f"[check] FFmpeg found: {system_ffmpeg}")
    elif importlib.util.find_spec("imageio_ffmpeg") is not None:
        say("[check] System FFmpeg not found - the bundled imageio-ffmpeg binary will be used.")
    else:
        say("[warn]  FFmpeg not found. Video encoding will use the OpenCV fallback (less compatible).")
        say("        Install FFmpeg from https://ffmpeg.org and add it to PATH for H.264 videos.")


def main() -> int:
    args = sys.argv[1:]
    setup_only = "--setup-only" in args
    passthrough = [a for a in args if a != "--setup-only"]

    if sys.version_info < (3, 10):
        say(f"[error] Python 3.10+ is required, but {sys.version.split()[0]} is running.")
        say("        Install Python 3.11 or newer from https://www.python.org/downloads/ and run start.bat again.")
        return 1

    if not in_project_venv():
        return bootstrap_venv(args)

    say("[check] Running inside the project virtual environment (.venv).")
    if not ensure_dependencies():
        return 1
    ensure_env_file()
    report_environment()

    if setup_only:
        say("")
        say("Setup complete. Next steps:")
        say("  1. Start the app:      start.bat   (opens http://127.0.0.1:8000 in your browser)")
        say("  2. Stop the app:       stop.bat")
        say("  3. Connect Telegram:   Settings page in the dashboard")
        return 0

    rc = run([sys.executable, str(BASE_DIR / "run.py"), *passthrough])
    if rc == 1:
        say("The server exited with an error. Check the messages above.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
