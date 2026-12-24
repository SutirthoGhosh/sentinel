"""Recording engine.

A :class:`RecordingSession` streams JPEG frames (rolling pre-roll + live
frames) into FFmpeg and produces a browser/Telegram friendly H.264 MP4
(``yuv420p`` + ``faststart``).  Frames are retimed to a constant frame rate
using their capture timestamps so dropped or slow camera frames never speed
up or cut short the video.  If FFmpeg/libx264 is unavailable, an OpenCV MP4V
writer is used as a fallback.

Output is written to ``*.part.mp4`` and atomically renamed only after the
file has been closed and validated, so an interrupted recording can never be
mistaken for a finished one.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable

import cv2
import numpy as np

from .camera import Frame, FrameHub

log = logging.getLogger(__name__)

MAX_GAP_SECONDS = 3.0  # cap for duplicated frames when the camera stalls


class RecordingError(RuntimeError):
    """Raised when a recording cannot be started, written or finalized."""


@dataclass(frozen=True)
class EncoderInfo:
    ffmpeg_available: bool
    ffmpeg: str | None
    encoder: str
    label: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecordingResult:
    ok: bool
    final_path: str | None
    duration_sec: float
    size_bytes: int
    width: int
    height: int
    fps: float
    frames_written: int
    started_at: float | None  # wall-clock time of the first frame
    ended_at: float | None
    error: str | None
    encoder: str


# --------------------------------------------------------------------------
# Encoder discovery
# --------------------------------------------------------------------------
def _run_encoders(exe: str) -> str | None:
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def _bundled_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        return exe if exe and os.path.isfile(exe) else None
    except Exception:
        return None


def find_encoder(configured_path: str = "") -> EncoderInfo:
    """Pick the best available video encoder (FFmpeg+libx264, else OpenCV)."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path: str | None, origin: str) -> None:
        if not path:
            return
        resolved = path if os.path.isfile(path) else (shutil.which(path) or "")
        if not resolved:
            return
        key = os.path.normcase(os.path.abspath(resolved))
        if key in seen:
            return
        seen.add(key)
        candidates.append((resolved, origin))

    add(configured_path.strip() if configured_path else None, "configured")
    add(shutil.which("ffmpeg"), "system")
    add(_bundled_ffmpeg(), "bundled")

    no_x264: str | None = None
    for exe, origin in candidates:
        encoders = _run_encoders(exe)
        if encoders is None:
            continue
        if "libx264" in encoders:
            detail = {"configured": "FFMPEG_PATH", "system": "system PATH", "bundled": "bundled with imageio-ffmpeg"}.get(origin, origin)
            return EncoderInfo(
                ffmpeg_available=True,
                ffmpeg=exe,
                encoder="libx264",
                label=f"FFmpeg / libx264 ({detail})",
                detail=exe,
            )
        no_x264 = no_x264 or exe

    if no_x264:
        detail = "FFmpeg was found but has no libx264 encoder; using the OpenCV MP4V fallback."
    else:
        detail = "FFmpeg was not found; using the OpenCV MP4V fallback (install FFmpeg for H.264 videos)."
    return EncoderInfo(
        ffmpeg_available=False,
        ffmpeg=no_x264,
        encoder="mp4v",
        label="OpenCV / MP4V (fallback)",
        detail=detail,
    )


def build_ffmpeg_args(ffmpeg: str, fps: float, max_duration: float, output_path: str) -> list[str]:
    # Cap the bitrate so a maximum-length recording stays below Telegram's
    # 50 MB sendVideo limit (target <= ~45 MB).
    target_kbps = 0.85 * 49.0 * 8.0 * 1024.0 / max(15.0, float(max_duration))
    kbps = int(min(2800, max(600, target_kbps)))
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-framerate", f"{float(fps):g}",
        "-i", "-",
        "-an",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "27",
        "-maxrate", f"{kbps}k",
        "-bufsize", f"{kbps * 2}k",
        "-pix_fmt", "yuv420p",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-movflags", "+faststart",
        str(output_path),
    ]


def validate_video(path: Path) -> tuple[bool, int, int, float]:
    """Check that ``path`` is a decodable video. Returns (ok, width, height, duration)."""
    cap = None
    try:
        if not path.is_file() or path.stat().st_size < 512:
            return False, 0, 0, 0.0
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return False, 0, 0, 0.0
        ok, frame = cap.read()
        if not ok or frame is None or frame.size == 0:
            return False, 0, 0, 0.0
        h, w = frame.shape[:2]
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
        if frames > 1:
            # Seek to the tail to make sure the container index is intact.
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0.0, frames - 2))
            tail_ok, tail = cap.read()
            if not tail_ok or tail is None:
                return False, 0, 0, 0.0
        if fps <= 0 or frames < 1:
            return False, 0, 0, 0.0
        return True, w, h, frames / fps
    except cv2.error:
        return False, 0, 0, 0.0
    finally:
        if cap is not None:
            cap.release()


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.08 * (attempt + 1))


def _silent_popen_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            kwargs["startupinfo"] = si
        except Exception:  # pragma: no cover
            pass
    return kwargs


class RecordingSession:
    """One recording in progress. Thread-safe; finalizes itself when stopped."""

    def __init__(
        self,
        *,
        hub: FrameHub,
        encoder: EncoderInfo,
        fps: float,
        pre_roll: list[Frame],
        part_path: Path,
        final_path: Path,
        width: int,
        height: int,
        max_duration: float,
        session_id: int | None = None,
    ):
        self._hub = hub
        self._encoder = encoder
        self._fps = max(1.0, float(fps))
        self._pre_roll = list(pre_roll)
        self._part_path = Path(part_path)
        self._final_path = Path(final_path)
        self._width = int(width)
        self._height = int(height)
        self._max_duration = float(max_duration)
        self._session_id = hub.session if session_id is None else int(session_id)

        self._stop_event = threading.Event()
        self._stop_seq: int | None = None
        self._stop_deadline = 0.0
        self._done = threading.Event()
        self._result: RecordingResult | None = None

        self._start_mono: float | None = None
        self._start_wall: float | None = None
        self._last_wall: float | None = None
        self._next_idx = 0
        self._prev_payload: bytes | None = None
        self._last_seq = self._pre_roll[-1].seq if self._pre_roll else -1
        self._written = 0
        self._error: str | None = None
        self._thread = threading.Thread(target=self._run, name="recording-writer", daemon=True)

    # ------------------------------------------------------------ public API
    def start(self) -> None:
        self._thread.start()

    @property
    def session_id(self) -> int:
        return self._session_id

    @property
    def part_path(self) -> Path:
        return self._part_path

    @property
    def final_path(self) -> Path:
        return self._final_path

    @property
    def finished(self) -> bool:
        return self._done.is_set()

    def duration_now(self) -> float:
        """Current media duration of the recording in seconds."""
        return self._written / self._fps

    def request_stop(self, *, wait_frames: bool = True, max_wait: float = 0.75) -> None:
        """Ask the writer to finish, including frames up to the current moment."""
        if self._stop_event.is_set():
            return
        self._stop_seq = self._hub.seq
        self._stop_deadline = time.monotonic() + (max_wait if wait_frames else 0.0)
        self._stop_event.set()
        self._hub.wake()

    def wait(self, timeout: float = 30.0) -> RecordingResult:
        if not self._done.wait(timeout):
            return RecordingResult(
                ok=False,
                final_path=None,
                duration_sec=self.duration_now(),
                size_bytes=0,
                width=self._width,
                height=self._height,
                fps=self._fps,
                frames_written=self._written,
                started_at=self._start_wall,
                ended_at=None,
                error="Timed out while finalizing the recording",
                encoder=self._encoder.encoder,
            )
        assert self._result is not None
        return self._result

    def stop_and_wait(self, timeout: float = 30.0, *, wait_frames: bool = True) -> RecordingResult:
        self.request_stop(wait_frames=wait_frames)
        return self.wait(timeout)

    # -------------------------------------------------------------- internals
    def _consume(self, frame: Frame, write: Callable[[bytes], None]) -> None:
        if self._start_mono is None:
            self._start_mono = frame.mono
            self._start_wall = frame.ts
        target = int(round((frame.mono - self._start_mono) * self._fps))
        if target < self._next_idx:
            return  # camera delivered faster than the target frame rate
        max_gap = int(self._fps * MAX_GAP_SECONDS)
        if target - self._next_idx > max_gap:
            target = self._next_idx + max_gap
        while self._next_idx < target:
            # Duplicate the previous frame so real time is preserved on gaps.
            write(self._prev_payload if self._prev_payload is not None else frame.jpeg)
            self._next_idx += 1
            self._written += 1
        write(frame.jpeg)
        self._prev_payload = frame.jpeg
        self._next_idx += 1
        self._written += 1
        self._last_wall = frame.ts

    def _run(self) -> None:
        proc: subprocess.Popen[bytes] | None = None
        err_file: BinaryIO | None = None
        writer: cv2.VideoWriter | None = None
        try:
            self._part_path.parent.mkdir(parents=True, exist_ok=True)
            if self._encoder.ffmpeg_available and self._encoder.ffmpeg:
                err_file = tempfile.TemporaryFile()
                args = build_ffmpeg_args(
                    self._encoder.ffmpeg, self._fps, self._max_duration, str(self._part_path)
                )
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=err_file,
                    **_silent_popen_kwargs(),
                )

                def write(payload: bytes) -> None:
                    assert proc is not None and proc.stdin is not None
                    try:
                        proc.stdin.write(payload)
                    except (BrokenPipeError, OSError) as exc:
                        raise RecordingError(
                            "FFmpeg stopped accepting video data" + self._stderr_hint(err_file)
                        ) from exc

            else:
                writer = cv2.VideoWriter(
                    str(self._part_path),
                    cv2.VideoWriter_fourcc(*"mp4v"),
                    self._fps,
                    (self._width, self._height),
                )
                if not writer.isOpened():
                    raise RecordingError("OpenCV could not create the video file (MP4V fallback)")

                def write(payload: bytes) -> None:
                    assert writer is not None
                    img = cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        raise RecordingError("Could not decode a buffered frame")
                    if img.shape[1] != self._width or img.shape[0] != self._height:
                        img = cv2.resize(img, (self._width, self._height))
                    writer.write(img)

            # 1. Pre-roll: footage from before the motion trigger.
            for frame in self._pre_roll:
                self._consume(frame, write)

            # 2. Live frames until stop is requested and consumed.
            first_frame_deadline = time.monotonic() + 8.0
            while True:
                frames = self._hub.frames_after(self._last_seq)
                for frame in frames:
                    if frame.seq > self._last_seq:
                        self._last_seq = frame.seq
                    self._consume(frame, write)

                if self._stop_event.is_set():
                    stop_seq = self._stop_seq
                    if (
                        stop_seq is None
                        or self._last_seq >= stop_seq
                        or self._hub.session != self._session_id
                        or time.monotonic() >= self._stop_deadline
                    ):
                        break
                    self._hub.wait_for_frames(self._last_seq, 0.02)
                elif self._hub.session != self._session_id and self._last_seq >= 0:
                    # The camera session changed underneath us; finish cleanly.
                    break
                elif self._last_seq < 0 and time.monotonic() > first_frame_deadline:
                    raise RecordingError("No camera frames arrived for this recording")
                else:
                    self._hub.wait_for_frames(self._last_seq, 0.05)

            if self._written == 0:
                raise RecordingError("Recording ended before any video frame was written")

            # 3. Finalize the container.
            if proc is not None:
                ok, detail = self._finish_ffmpeg(proc, err_file)
                proc = None
                err_file = None
                if not ok:
                    raise RecordingError(detail or "FFmpeg failed to finalize the video")
            if writer is not None:
                writer.release()
                writer = None

            # 4. Validate and atomically publish.
            ok, vw, vh, _vdur = validate_video(self._part_path)
            if not ok:
                raise RecordingError("The recorded video failed validation and was discarded")
            try:
                _replace_with_retry(self._part_path, self._final_path)
            except OSError as exc:
                raise RecordingError(f"Could not move the finished recording into place: {exc}") from exc

            duration = self._written / self._fps
            size = self._final_path.stat().st_size
            started = self._start_wall or time.time()
            self._result = RecordingResult(
                ok=True,
                final_path=str(self._final_path),
                duration_sec=duration,
                size_bytes=size,
                width=vw or self._width,
                height=vh or self._height,
                fps=self._fps,
                frames_written=self._written,
                started_at=started,
                ended_at=started + duration,
                error=None,
                encoder=self._encoder.encoder,
            )
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            log.error("Recording failed: %s", self._error)
            self._result = RecordingResult(
                ok=False,
                final_path=None,
                duration_sec=0.0,
                size_bytes=0,
                width=self._width,
                height=self._height,
                fps=self._fps,
                frames_written=self._written,
                started_at=self._start_wall,
                ended_at=None,
                error=self._error,
                encoder=self._encoder.encoder,
            )
        finally:
            if proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                if proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
            if err_file is not None:
                try:
                    err_file.close()
                except Exception:
                    pass
            if writer is not None:
                try:
                    writer.release()
                except Exception:
                    pass
            if self._result is None or not self._result.ok:
                try:
                    self._part_path.unlink(missing_ok=True)
                except OSError:
                    pass
            elif self._part_path.exists():  # pragma: no cover - safety net
                try:
                    self._part_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._done.set()

    @staticmethod
    def _stderr_hint(err_file: BinaryIO | None) -> str:
        if err_file is None:
            return ""
        try:
            err_file.seek(0)
            text = err_file.read().decode("utf-8", "replace").strip()
            return f": {text[-300:]}" if text else ""
        except Exception:
            return ""

    @staticmethod
    def _finish_ffmpeg(proc: subprocess.Popen[bytes], err_file: BinaryIO | None) -> tuple[bool, str]:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            code = proc.wait(timeout=25)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            return False, "FFmpeg timed out while finalizing the video"
        detail = ""
        if code != 0:
            hint = _read_stderr(err_file)
            detail = f"FFmpeg exited with code {code}" + (f": {hint}" if hint else "")
        if err_file is not None:
            try:
                err_file.close()
            except Exception:
                pass
        return code == 0, detail


def _read_stderr(err_file: BinaryIO | None) -> str:
    if err_file is None:
        return ""
    try:
        err_file.seek(0)
        return err_file.read().decode("utf-8", "replace").strip()[-500:]
    except Exception:
        return ""
