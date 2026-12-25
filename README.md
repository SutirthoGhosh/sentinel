# Sentinel — Local AI-Free Motion Surveillance

> **GitHub Repository** – Clone this repo to set up Sentinel on another machine. The repository contains all source code, scripts, documentation, CI workflow, and licensing. Sensitive files such as `.env`, `data/`, and `recordings/` are excluded via `.gitignore` and must be created locally on each machine.


A fully local, **AI-free** motion surveillance app for Windows 11. It watches a webcam with classic OpenCV
background subtraction, records every motion event to H.264 MP4, optionally pushes each clip to Telegram,
and gives you a dark, premium dashboard at **http://127.0.0.1:8000**.

- **No cloud, no accounts, no neural networks.** Detection is OpenCV MOG2 (Gaussian mixture background
  model); video is encoded locally with FFmpeg/libx264; footage stays in `recordings/` on this PC.
- **Runs in the background.** The backend keeps watching and recording when the browser tab is closed.
- **Local only.** The server binds to `127.0.0.1` by default, validates the `Host` header, requires a
  CSRF header on every state-changing request, and sets a strict Content-Security-Policy.

---

## Highlights

| Area | What you get |
| --- | --- |
| Camera | Auto-detects devices, prefers an external USB camera in Auto mode, lets you pin a device and pick resolution / frame rate. Single capture thread owns the camera. Graceful disconnect handling and automatic reconnect. |
| Live preview | MJPEG stream with LIVE / MOTION / REC badges, state pill (idle, motion, recording, cooldown), snapshot button, and a fullscreen preview with an Exit button and `Esc` support. |
| Motion detection | Real OpenCV MOG2 background subtraction on a 480 px grayscale analysis copy, with **outdoor/sunlight hardening**: robust illumination normalisation (auto-exposure swings, clouds, lights switching), frame-to-frame brightness-jump suppression, shadow rejection, morphology cleanup, and figure/major-movement gates — figure-sized upright blobs only, spatial tracking across frames, sustained frame-to-frame movement, and a texture-preservation guard that rejects sun patches and dappled light. Tiny movements, leaf/glint flicker and static light changes are ignored. Adjustable sensitivity, minimum area, confirmation frames (default 5) and cooldown. Motion detection can be toggled independently of the live preview. |
| Recording | Starts immediately on motion (with a pre-roll buffer so the seconds before movement are included), keeps recording while motion continues, holds for a post-motion grace period, splits long motion into segments at the maximum clip length, and finalizes clips cleanly when monitoring stops or the server shuts down. |
| Telegram | Optional video alerts through the Bot API `sendVideo` endpoint with caption `🚨 Motion Detected!`, date/time, duration and status. Built-in "Test connection", automatic retries with backoff for transient failures, no duplicate uploads, per-event status badges, and manual resend from the Recordings list. |
| Storage | Videos are stored as `recordings/YYYY-MM-DD/motion_HHMMSS.mp4`. Automatic retention (days) and total-size cap cleanup; active recordings and clips mid-upload are never deleted. |
| Dashboard | Glass-dark UI (cyan → indigo → violet) with camera panel, control center, motion sparkline, system health, activity feed, recordings library (play in dialog, download, delete, send/retry alert) and a full settings page with dirty-tracking and validation. |
| Security | Loopback binding, Host allowlist, `X-Requested-With` CSRF check, CSP without inline scripts, no external fonts/CDNs, Telegram token is write-only (never returned by the API, never written to logs). |

---

## Requirements

- **Windows 11** (the scripts are `.bat` files; the Python app itself also runs on macOS/Linux).
- **Python 3.10 or newer** — tested with Python 3.12.10. Install from <https://www.python.org/downloads/>
  and tick *"Add python.exe to PATH"*.
- A **webcam** (built-in or USB). An external USB camera is preferred automatically when present.
- **FFmpeg** is recommended. The launcher checks for it and the app auto-detects it from `FFMPEG_PATH`,
  the system `PATH`, or the bundled `imageio-ffmpeg` package. Without any FFmpeg binary the recorder falls
  back to OpenCV's MP4V encoder (playable, but less compatible than H.264).
- Internet access is needed once to install Python dependencies, and only afterwards if you enable Telegram.
  The dashboard has no external assets and makes no outbound requests other than `api.telegram.org` when
  alerts are on.

---

## Quick start

1. Double-click **`start.bat`** in the project folder.
   On first run it creates `.venv`, installs `requirements.txt` (about a minute), copies `.env.example`
   to `.env`, checks FFmpeg, starts the server and opens the dashboard in your default browser.
2. The dashboard opens at **http://127.0.0.1:8000**. On the very first launch a short **setup checklist**
   appears (camera ready, optional Telegram, local privacy note). Choose *Start monitoring* / *Go to dashboard*.
3. That's it. The console window that `start.bat` opens is the server — you can minimize it. Closing it
   stops the app (an active recording is finalized first).

To stop the app, double-click **`stop.bat`** (graceful shutdown via the local control endpoint; active
recordings are finalized). If the HTTP endpoint is unreachable, `stop.py` falls back to terminating the PID
stored in `data/app.pid`.

### Scripts

| File | Purpose |
| --- | --- |
| `start.bat` | First-run setup + launch. Starts `launcher.py`, which creates `.venv`, installs/updates dependencies, creates `.env`, checks FFmpeg and runs `run.py`. Passes arguments through, e.g. `start.bat --no-browser`. |
| `stop.bat` | Gracefully stops the running server via `stop.py`. |
| `setup.bat` | First-run setup only (creates the venv, installs dependencies, creates `.env`, checks FFmpeg) without starting the server. |

### Manual launch (optional)

```powershell
.\.venv\Scripts\python.exe launcher.py            # same as start.bat
.\.venv\Scripts\python.exe launcher.py --no-browser
.\.venv\Scripts\python.exe run.py --no-browser     # server directly (venv must exist)
.\.venv\Scripts\python.exe stop.py                 # graceful stop
```

Only one backend instance can run at a time (Windows named mutex + port check). If the app is already
running, `start.bat` tells you so instead of opening a second camera pipeline.

---

## Using the dashboard

### Live monitor

- **Camera panel** — live MJPEG preview with `LIVE`, `Motion`, `Recording` / `REC 00:12` and state badges,
  camera name, resolution / measured fps / backend detail, device selector, scan button, snapshot button
  (saves `sentinel-snapshot-YYYYMMDD-HHMMSS.jpg` to your Downloads folder) and fullscreen button
  (`Esc` or *Exit fullscreen* returns to the page).
- **Control center** — big Start/Stop monitoring button, a Motion detection switch that applies instantly
  (independent of preview/monitoring), telemetry tiles (state, moving area %, recording time, cooldown),
  and chips summarizing the active tuning. *Edit recording settings* jumps to Settings.
- **System health** — camera, motion engine, video encoder, Telegram alerts and local storage status at a
  glance, plus a storage meter.
- **Motion signal** — moving-area sparkline for the last minute, current readout, threshold and engine
  chips.
- **Recent activity** — timestamped feed of monitor, camera, recording and alert events.
- **Recordings** — newest-first clip library with thumbnails. Each card shows time, date, Telegram badge,
  duration, resolution / fps, size, camera and filename, with **Play**, **Download**, **Delete** and
  (when Telegram alerts are on, or the clip already went through Telegram) **Send alert / Retry alert /
  Resend**. *Play* opens a player dialog streaming the MP4; *Delete* asks for confirmation first.
  *Load more* paginates beyond the first 20 clips.

### Settings

All changes are written to `.env`; camera, resolution, frame rate and pre-roll changes take effect when
monitoring restarts. The sticky save bar shows *All changes saved* / *Unsaved changes*, validates inputs
inline, and *Discard* reverts to the saved values.

| Card | Settings |
| --- | --- |
| Capture device | Camera (`Auto — prefer external USB camera` or a specific device), resolution, frame rate, start monitoring at launch, Scan for cameras. Changing the camera requires stopping monitoring first. |
| Motion & triggers | Motion detection on/off, sensitivity (1–100), minimum motion area (% of frame), confirmation frames, cooldown after a recording. |
| Clip behavior | Pre-roll seconds, post-motion grace seconds, maximum clip length. |
| Telegram notifications | Enable alerts, bot token (password field, write-only), chat ID, Test connection, step-by-step help for creating a bot. |
| Retention & disk usage | Current recordings usage, oldest clip, free disk space, retention days, storage cap in MB, Run cleanup now. |
| Local server | Encoder and paths, setup guide, and **Stop local server** (asks for confirmation). |

The header's **Setup guide** reopens the first-run checklist at any time, with live camera and Telegram
readiness chips and shortcuts into the relevant settings.

---

## Telegram alerts (optional)

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot` and follow the prompts. Copy the
   token it gives you (it looks like `123456789:AA...`).
2. Send any message to your new bot (press *Start*), then get your numeric chat ID — for example via
   [@userinfobot](https://t.me/userinfobot), or by opening
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and reading `result[0].message.chat.id`.
   Group chat IDs are negative (usually starting with `-100`).
3. In Sentinel open **Settings → Telegram notifications**, paste the token and chat ID, turn on
   *Send alerts to Telegram*, then click **Test connection** (it can test the values typed in the form
   before saving). A test message is sent with `sendMessage`.
4. Click **Save changes**. From then on, every finalized recording is uploaded with `sendVideo` to that
   chat. The caption contains `🚨 Motion Detected!`, date and time, clip duration and status.

Notes:

- The token is stored only in the local `.env` file. It is returned to the browser only as a boolean
  (`telegram_token_configured`) and is never written to logs. Leave the token field blank when saving to
  keep the stored token; tick *Remove the stored token when saving* to delete it.
- Delivery runs in a single background worker so clips are sent one at a time and never uploaded twice
  (each event is claimed atomically before upload). Each upload is tried up to three times with backoff
  on connection errors, `5xx` responses and `429` rate limits (honoring `retry_after`). Read timeouts are
  **not** retried, because Telegram may already have processed the upload and a retry could duplicate the
  alert; permanent request errors fail immediately. Each clip shows its badge (*Alert pending*, *Sending
  alert…*, *Sent to Telegram*, *Alert failed*, *Alerts off*), and failures show the error on the card with
  a **Retry alert** button.
- Telegram's Bot API limits video uploads to 50 MB; clips larger than that fail with a clear error.

---

## How motion detection works

Classic OpenCV only — no neural networks, no training data, no cloud. The pipeline is tuned for
outdoor cameras hit by sunlight and auto-exposure changes:

- Frames are downscaled to 480 px wide, converted to grayscale, lightly blurred and **illumination
  normalised**: each frame is affine-normalised (median brightness + inter-quartile contrast) against a
  very slowly adapting reference. Auto-exposure ramps, passing clouds, white-balance shifts and lights
  switching therefore produce almost the same normalised image instead of a trigger.
- Frame-to-frame mean brightness **jumps** (above 18 grey levels) freeze model learning and suppress
  triggers while the exposure settles. Whole-frame foreground coverage above 65% is also treated as a
  global lighting change.
- The normalised frames feed OpenCV's `BackgroundSubtractorMOG2` with `detectShadows=True`; shadow pixels
  are discarded (threshold 200). The mask is cleaned with open/close morphology (no dilation, so tiny
  specks cannot inflate into figure-sized blobs).
- Connected components are kept only if they look like a **person / figure or major moving object**:
  - at least the configured **minimum motion area %** (default 0.6% of the 480 px analysis frame),
  - upright figure proportions: height ≥ 7% of frame, width ≥ 2%, aspect ratio 0.6–4.5, fill ≥ 0.35,
    and no single component covering more than half the frame,
  - **spatial tracking**: the blob must overlap the previous frame's foreground by at least 5% (random
    flicker and teleporting light patches fail),
  - **sustained movement**: at least 4% of the blob's pixels must change by ≥ 5 grey levels since the
    previous frame (a newly lit static patch is rejected; a walking figure keeps changing every frame),
  - **texture-preservation guard**: when a textured background patch reappears in the foreground with the
    same texture just brighter/darker (correlation ≥ 0.88), it is treated as a sun/shadow/lighting change
    and ignored.
- **Sensitivity** maps logarithmically to the MOG2 variance threshold: higher sensitivity = lower
  threshold = subtler changes count. Default 55. For outdoor/sun-exposed cameras around **40** works well
  because lighting changes are already normalised/filtered.
- **Confirmation frames** must be qualifying consecutively before motion is declared (default **5**,
  roughly 0.3–0.5 s of sustained movement). Single-frame flicker, dappled light and passing glints never
  reach the trigger.
- After a clip finishes, new triggers are ignored for **cooldown** seconds (default 10) so one visit does
  not flood the library.
- The motion switch on the dashboard (or `MOTION_ENABLED`) disables triggers without stopping the camera
  or preview; monitoring stays on, status shows *Monitoring without motion detection*, and no clips are
  recorded.

Tuning tips: for a sunny/outdoor camera start with sensitivity **40**, minimum area **0.6%** and
confirmation frames **5**. If distant people are missed, lower the minimum area slightly (0.3–0.5%) or
raise sensitivity toward 50; if sun glints or large reflections still trigger, keep sensitivity lower and
raise confirmation frames before lowering minimum area. Tiny movements are intentionally rejected.

---

## Recordings, storage and retention

- Files: `recordings/YYYY-MM-DD/motion_HHMMSS.mp4` (local time of the event start). While recording, the
  file is written as `motion_HHMMSS.part.mp4` and atomically renamed when finalized. Metadata is kept in
  SQLite (`data/surveillance.db`).
- Each event starts recording on the first confirmed motion frame. A rolling in-memory **pre-roll** buffer
  (default 3 s) is prepended so approach movement is visible. Frames are retimed to the target fps and
  encoded as H.264 (`libx264`, `yuv420p`, `faststart`) to be playable in browsers and on phones.
- Recording continues while motion is present and for **post-motion grace** seconds (default 10 s) after the
  last motion. If motion never stops, a clip is finalized at **maximum clip length** (default 120 s) and a
  new segment starts immediately while motion continues.
- Automatic cleanup runs shortly after each recording and every minute (`StorageManager` maintenance):
  clips older than **retention days** (default 7) are removed, then the oldest remaining clips are removed
  until total size is under the **storage cap** (default 5000 MB). Active recordings, clips queued or
  uploading to Telegram, and files in the database that are still being written are never deleted.
  *Run cleanup now* in Settings triggers the same logic immediately.
- Stopping monitoring, stopping the server from the dashboard, `stop.bat`, or closing the console window
  finalizes any clip in progress on a best-effort basis. Recordings interrupted by a crash or forced kill
  are discarded on the next start (their `.part` files are removed), and any orphaned `.part` files are
  removed during cleanup. Finalized clips are left untouched.

---

## Configuration (`.env`)

`.env` is created from `.env.example` on first run and updated whenever you save Settings. Changes made by
hand require restarting the server. `SERVER_HOST` and `SERVER_PORT` are only read from `.env` at startup.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SERVER_HOST` | `127.0.0.1` | Bind address. Keep it on loopback — the dashboard has no login. |
| `SERVER_PORT` | `8000` | Dashboard port. |
| `CAMERA_INDEX` | `-1` | `-1` = Auto (prefer external USB camera, else first working camera); `0`, `1`, … pins a device. |
| `CAMERA_WIDTH` / `CAMERA_HEIGHT` | `1280` / `720` | Requested capture resolution. |
| `CAMERA_FPS` | `20` | Requested capture / recording frame rate. |
| `AUTO_START` | `true` | Start monitoring automatically when the backend starts. |
| `MOTION_ENABLED` | `true` | Arm motion detection (also toggled live from the dashboard). |
| `MOTION_SENSITIVITY` | `55` | 1 (least sensitive) … 100 (most sensitive). About `40` suits outdoor/sunny cameras. |
| `MOTION_MIN_AREA_PERCENT` | `0.6` | Minimum figure-sized moving area, % of the 480 px analysis frame (0.02–25). |
| `MOTION_CONFIRM_FRAMES` | `5` | Consecutive qualifying figure-movement frames required (1–10). |
| `MOTION_COOLDOWN_SECONDS` | `10` | Ignore new triggers after a recording finishes (0–600). |
| `PRE_ROLL_SECONDS` | `3` | Rolling buffer kept before the trigger (0–10). |
| `POST_MOTION_SECONDS` | `10` | Keep recording this long after motion ends (1–120). |
| `MAX_RECORDING_SECONDS` | `120` | Maximum length of one clip; longer motion starts a new segment (5–1800). |
| `RETENTION_DAYS` | `7` | Delete clips older than this (1–365). |
| `MAX_STORAGE_MB` | `5000` | Total recordings budget; oldest clips are removed first (50–1,000,000). |
| `TELEGRAM_ENABLED` | `false` | Upload finished recordings to Telegram. |
| `TELEGRAM_BOT_TOKEN` | empty | Bot token from @BotFather (secret). |
| `TELEGRAM_CHAT_ID` | empty | Target chat ID (numeric, may be negative for groups). |
| `FFMPEG_PATH` | empty | Optional full path to `ffmpeg.exe`; auto-detected when empty. |
| `SETUP_DISMISSED` | `false` | Set to `true` when the first-run checklist is dismissed. |

---

## Tests

The test suite uses `pytest` and needs the dev dependencies (`requirements-dev.txt`):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest                 # full suite (about 70 s)
.\.venv\Scripts\python.exe -m pytest -m "not slow"   # skip the multi-second end-to-end tests
```

Coverage includes configuration and `.env` persistence, token secrecy, motion detection on synthetic
frames (static scenes, figure/walking movement, confirmation frames, tiny movements, minimum area,
sun patches/dappled light/exposure swings), storage retention / cap / active-file protection, the
recorder (synthetic camera through FFmpeg, frame validity and cleanup), Telegram captions and retry /
dedup logic against a local mock Bot API server, the full HTTP API (CSRF/Host/security headers, camera
scan and lock, MJPEG stream, snapshot, events, settings, shutdown) and end-to-end integration runs with a
synthetic camera and mock Telegram (`tests/test_integration.py`, marked `slow`).

The tests never touch your real camera, `.env`, database or `recordings/` — each test gets temporary
directories and a synthetic camera source.

---

## Architecture

```
run.py / launcher.py           entry points: bootstrap, logging, single-instance guard, uvicorn on 127.0.0.1
app/
  api.py                       FastAPI app, routes, pure-ASGI SecurityMiddleware (Host allowlist, CSRF, CSP,
                               security headers), static dashboard serving, status aggregation
  config.py                    Settings dataclass, validation, partial .env updates, write-only Telegram token
  camera.py                    CameraManager: single capture thread, device probing (Auto prefers external),
                               states stopped/connecting/streaming/unavailable, auto-reconnect, FrameHub (latest
                               raw frame + JPEG ring buffer)
  motion.py                    MotionDetector: MOG2 on 480 px gray with illumination normalisation,
                               sun/exposure/lighting-jump filters, figure-shape + tracking + continuous
                               movement gates, texture-preservation sun-patch rejection
  monitor.py                   SurveillanceMonitor: state machine idle → motion → recording → cooldown, pre-roll
                               ring, post-motion grace, max-duration splitting, motion toggle
  recorder.py                  RecordingSession: retimes frames to target fps, pipes to FFmpeg libx264
                               (imageio-ffmpeg/OpenCV fallback), finalizes/renames files, encoder detection
  storage.py                   StorageManager: path allocation, recovery of leftovers, retention / cap cleanup
                               with active-file protection, maintenance thread, usage stats
  database.py                  SQLite schema and event/activity queries (WAL mode)
  telegram.py                  (in app/telegram.py) Bot API client, caption builder, single delivery worker
                               with retry/backoff and duplicate protection
  activity.py                  Bounded in-memory activity feed mirrored to the log
static/
  index.html                   Single-page dashboard (no inline scripts, no external assets)
  css/style.css                Dark glass theme, animations, responsive layout, reduced-motion support
  js/app.js                    Vanilla JS controller (polling, MJPEG attach/retry, forms, dialogs, player)
  favicon.svg                  Favicon (also served at /favicon.ico)
tests/                         pytest suite with synthetic camera + mock Telegram server
data/                          Runtime state (created automatically): surveillance.db, surveillance.log, app.pid
recordings/                    Recorded clips (created automatically): YYYY-MM-DD/motion_HHMMSS.mp4
.env / .env.example            Local configuration (`.env` is created on first run, git-ignored)
start.bat / stop.bat / setup.bat   Windows launchers
run.py / launcher.py / stop.py     Server entry, bootstrap, graceful stop
```

### HTTP API summary

All state-changing requests must include the header `X-Requested-With: surveillance-dashboard`, and the
`Host` header must be a loopback address (or `localhost`).

| Method & path | Purpose |
| --- | --- |
| `GET /api/health` | `{ok, version}` liveness probe. |
| `GET /api/status` | Full live state: monitoring, state, camera, motion metrics, recording, Telegram, encoder, storage, activity, uptime, first-run flag. |
| `POST /api/monitoring/start`, `POST /api/monitoring/stop` | Start (optional settings overrides in the body) or stop monitoring; active clips are finalized on stop. |
| `GET /api/cameras` | Probe camera devices (refused with 409 while monitoring owns the camera). |
| `GET /api/stream` | MJPEG preview (`multipart/x-mixed-replace`). |
| `GET /api/snapshot.jpg` | Latest JPEG frame (503 until a frame is available). |
| `GET /api/settings`, `PUT /api/settings` | Read public settings + options, or apply a partial validated update. |
| `POST /api/telegram/test` | Send a test message; optionally accepts unsaved `token` / `chat_id` overrides. |
| `GET /api/events` | Paginated recording history with Telegram status, URLs and permissions. |
| `GET /api/events/{id}/video`, `GET /api/events/{id}/download` | Stream inline / download the clip with HTTP Range support (needed for seeking in the player). |
| `POST /api/events/{id}/telegram` | Queue/resend the clip to Telegram (409 if alerts are off or unconfigured). |
| `DELETE /api/events/{id}` | Delete a recording and its metadata (409 while it is still uploading). |
| `POST /api/storage/cleanup` | Run retention / cap cleanup immediately. |
| `POST /api/system/shutdown` | Graceful shutdown of the local server. |

---

## Security & privacy notes

- Sentinel is designed for **local use only**. There is no login; anyone who can open `127.0.0.1:8000` on
  this PC can view the dashboard. Do not bind the server to `0.0.0.0` or expose it through a tunnel.
- The Host allowlist blocks DNS-rebinding style requests; the CSRF header blocks simple cross-site form
  posts; the CSP allows scripts only from the same origin, styles from the same origin plus inline style
  attributes (used for dynamic CSS custom properties), images from `self`/`data:`/`blob:`, and media from
  `self`/`blob:`. No inline `<script>` blocks, inline event handlers or external assets are used. The
  response also sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`,
  `Referrer-Policy: no-referrer` and a restrictive `Permissions-Policy`.
- API responses, the MJPEG stream and snapshots are sent with `Cache-Control: no-store`; recording files
  are served with `Cache-Control: private, max-age=0, must-revalidate` and are only accessible through the
  loopback-only API.
- The Telegram bot token is stored in `.env` only. It is never sent back to the frontend, never logged,
  and excluded from `/api/status` and `/api/settings` responses (only booleans indicate whether it is set).
- Footage never leaves the computer unless Telegram alerts are enabled and a clip is uploaded to the chat
  you configured.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `start.bat` closes immediately or says Python was not found | Install Python 3.10+ from python.org with *"Add python.exe to PATH"* ticked, then run `start.bat` again. |
| First dependency install fails | Check the internet connection/proxy and run `setup.bat` again. |
| Dashboard says *Camera unavailable* | Close other apps using the camera (Teams, Zoom, Camera app), check Windows camera privacy settings, or click *Scan for cameras* after stopping monitoring to see which device is usable. The app retries every few seconds automatically. |
| Two cameras listed, one marked *unavailable* | Some devices (for example certain virtual or disconnected cameras) cannot be opened. Auto mode picks the first usable device, preferring external USB cameras. |
| Preview is smooth but dropped frames / low fps | Reduce resolution or frame rate in Settings. DirectShow is used on Windows when available. |
| Nothing is recorded although people move | Check the Motion detection switch; for outdoor/sunny scenes use sensitivity ~40, minimum area 0.6%, confirmation frames 5. For small/distant people lower minimum area to 0.3–0.5%. Watch the *Moving area* readout on the dashboard and the live badge; make sure monitoring is started. |
| Clips are recorded constantly outdoors | Sun patches, exposure shifts, shadows, dappled light and tiny flicker are filtered automatically, but reflective surfaces or a strongly swaying camera can still move like a figure. Lower sensitivity toward 30–40, keep confirmation frames at 5 or higher, raise minimum area, and avoid pointing the camera at sunlit reflective glass. |
| Browser cannot play a clip | Check Health → Video encoder. Without FFmpeg the OpenCV fallback produces MP4V files that some browsers do not decode; install FFmpeg or let the bundled `imageio-ffmpeg` binary be used. |
| Telegram test fails with *chat not found* / *Unauthorized* | Wrong token or chat ID; send a message to the bot first and use the numeric chat ID (negative for groups). |
| Port 8000 is already in use | Stop the other program or change `SERVER_PORT` in `.env` (restart required). |
| `stop.bat` cannot reach the server | `stop.py` falls back to terminating the PID in `data/app.pid`; if that fails, close the server console window. |

Logs are written to `data/surveillance.log` (rotated at 2 MB, three backups). They never contain the bot
token.

---

## Verification status and known limitations

Verified live on this machine:

- **Cameras:** the integrated camera (1280×720 @ ~20 fps via DirectShow) and the external **W100** camera
  (selected as device 1, opened at 640×480 @ ~20 fps) streamed live. Auto-start, MJPEG preview, camera
  scan and selection, start/stop monitoring and the camera lock while monitoring were exercised.
- **Motion → record → alert:** real movement triggered recordings with pre-roll, post-motion grace,
  cooldown and automatic clip finalization. Output was validated with `ffprobe` (H.264, 1280×720, 20 fps,
  MP4) and played back in the dashboard player; thumbnails, snapshot download, download, delete (with
  confirmation), motion toggle, settings save/discard/validation, fullscreen, setup guide, player and
  confirm dialogs, and graceful shutdown were all used live.
- **Telegram:** a real bot token and chat ID were configured in Settings. *Test connection* succeeded,
  finished clips were uploaded through `sendVideo`, and the events list showed *Sent to Telegram* with
  the activity log recording each successful alert.
- **Tests:** 96 automated tests pass (`pytest`), including end-to-end integration runs with a synthetic
  camera and a local mock Telegram Bot API server.

Limitations and notes:

- Device probing can mark a camera as unavailable if it is slow to start or momentarily in use. On this
  PC the W100 external camera was reported unavailable by the initial scan while the integrated camera
  was open, yet later opened successfully when selected explicitly as Camera 1 — at 640×480 even though
  1280×720 was requested (some webcams only expose specific modes). If a camera is flagged unavailable,
  scan again or select the device directly and start monitoring.
- Camera hardware, drivers and DirectShow behavior differ per PC; frame rate, supported resolutions and
  auto-reconnect timings depend on your webcam.
- The app is intended for a single local user on Windows 11; there is no multi-user login, HTTPS
  termination or remote-access hardening because it is bound to loopback.
- Recordings are kept only as long as the retention/cap policy allows — copy anything important elsewhere.
- Telegram uploads use the Bot API limit of 50 MB per video; larger clips fail with a visible error.
