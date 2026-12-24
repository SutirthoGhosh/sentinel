/* =========================================================================
   Sentinel · Local Motion Surveillance — dashboard controller
   Vanilla JS, no dependencies, no inline handlers, no external requests.
   ========================================================================= */
(() => {
  'use strict';

  const POLL_MS = 1200;
  const CSRF_HEADERS = { 'X-Requested-With': 'surveillance-dashboard' };
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

  const state = {
    status: null,
    connected: true,
    view: 'dashboard',
    settings: null,
    options: null,
    savedForm: null,
    camList: null,
    scanning: false,
    events: new Map(),
    eventsOrder: [],
    eventsTotal: 0,
    eventsLimit: 20,
    eventsLoading: false,
    eventsSig: '',
    lastEventsFetch: 0,
    activitySig: '',
    chart: [],
    streamKey: null,
    streamBrokenKey: null,
    pending: { monitor: false, motion: false, camera: false },
    polling: false,
    pollTimer: null,
    shuttingDown: false,
    setupAutoShown: false,
    confirmResolver: null,
    fsHome: null,
  };

  // ------------------------------------------------------------- utilities
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const pad2 = (n) => String(n).padStart(2, '0');

  const esc = (value) =>
    String(value ?? '').replace(/[&<>"']/g, (ch) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
    ));

  /** Internal icon reference (names are code constants, never API data). */
  const icon = (name, cls = 'icon') =>
    `<svg class="${cls}" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;

  function fmtClock(sec) {
    let total = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h > 0 ? `${h}:${pad2(m)}:${pad2(s)}` : `${pad2(m)}:${pad2(s)}`;
  }

  function fmtTime(ts) {
    const d = ts instanceof Date ? ts : new Date(Number(ts) * 1000);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }

  function fmtDate(ts) {
    const d = new Date(Number(ts) * 1000);
    return `${MONTHS[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}`;
  }

  function fmtDateTime(ts) {
    if (!ts) return '—';
    return `${fmtDate(ts)} · ${fmtTime(ts)}`;
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return `${Math.round(n)} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let v = n / 1024;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    return `${v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2)} ${units[i]}`;
  }

  function fmtSecs(n) {
    n = Number(n) || 0;
    if (n >= 60) {
      const m = n / 60;
      return `${Number.isInteger(m) ? m : m.toFixed(1)} min`;
    }
    return `${Number.isInteger(n) ? n : Math.round(n * 10) / 10}s`;
  }

  function fmtDuration(sec) {
    sec = Math.max(0, Number(sec) || 0);
    if (sec < 60) return `${sec.toFixed(1)}s`;
    const m = Math.floor(sec / 60);
    return `${m}m ${pad2(Math.round(sec % 60))}s`;
  }

  function fmtRelative(ts) {
    if (!ts) return '';
    const diff = Math.max(0, Date.now() / 1000 - Number(ts));
    if (diff < 5) return 'just now';
    if (diff < 60) return `${Math.floor(diff)}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return fmtDateTime(ts);
  }

  function stamp() {
    const d = new Date();
    return `${d.getFullYear()}${pad2(d.getMonth() + 1)}${pad2(d.getDate())}-${pad2(d.getHours())}${pad2(d.getMinutes())}${pad2(d.getSeconds())}`;
  }

  function clockTick() {
    const d = new Date();
    const time = $('#clock-time');
    const date = $('#clock-date');
    if (time) time.textContent = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    if (date) date.textContent = `${DAYS[d.getDay()]}, ${MONTHS[d.getMonth()]} ${d.getDate()}`;
  }

  // -------------------------------------------------------------- API layer
  function formatValidation(detail) {
    if (!Array.isArray(detail)) return null;
    const parts = detail
      .map((item) => (item && typeof item === 'object' ? String(item.msg || '') : ''))
      .filter(Boolean);
    return parts.length ? parts.join(' ') : null;
  }

  async function api(path, opts = {}) {
    const { method = 'GET', body, timeout = 15000 } = opts;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      try { controller.abort(); } catch (_) { /* ignore */ }
    }, timeout);
    const headers = { Accept: 'application/json' };
    const init = { method, headers, cache: 'no-store', signal: controller.signal };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    if (method !== 'GET' && method !== 'HEAD') Object.assign(headers, CSRF_HEADERS);

    let res;
    try {
      res = await fetch(path, init);
    } catch (err) {
      const e = new Error(
        err && err.name === 'AbortError'
          ? 'The local server took too long to respond.'
          : 'Cannot reach the local server. Is it still running?'
      );
      e.network = true;
      throw e;
    } finally {
      clearTimeout(timer);
    }

    let data = null;
    try {
      const text = await res.text();
      if (text) data = JSON.parse(text);
    } catch (_) { /* non-JSON response */ }

    if (!res.ok) {
      let message = data && typeof data.detail === 'string' ? data.detail : null;
      if (!message && data) message = formatValidation(data.detail);
      if (!message) message = `Request failed (HTTP ${res.status}).`;
      const e = new Error(message);
      e.status = res.status;
      e.data = data;
      throw e;
    }
    return data;
  }

  // ---------------------------------------------------------------- toasts
  function toast(message, kind = 'info', { timeout = 4200 } = {}) {
    const stack = $('#toast-stack');
    if (!stack) return;
    const iconName = kind === 'success' ? 'check-circle' : (kind === 'error' || kind === 'warning') ? 'alert' : 'info';
    const el = document.createElement('div');
    el.className = 'toast';
    el.dataset.kind = kind;
    el.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    el.innerHTML = `${icon(iconName, 'icon toast-icon')}<div class="toast-msg"></div><button type="button" class="toast-close" aria-label="Dismiss notification">${icon('x')}</button>`;
    $('.toast-msg', el).textContent = String(message);
    let closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      el.classList.add('is-leaving');
      setTimeout(() => el.remove(), 240);
    };
    $('.toast-close', el).addEventListener('click', close);
    stack.appendChild(el);
    while (stack.children.length > 4) stack.firstElementChild.remove();
    if (timeout > 0) setTimeout(close, timeout);
  }

  // --------------------------------------------------------------- dialogs
  function syncBodyLock() {
    const anyDialog = !!document.querySelector('dialog[open]');
    const fs = !!$('#camera-stage.is-fullscreen');
    document.body.classList.toggle('modal-open', anyDialog || fs);
  }

  function openDialog(dlg) {
    if (!dlg.open) dlg.showModal();
    syncBodyLock();
  }

  function initConfirm() {
    const dlg = $('#confirm-dialog');
    $('#btn-confirm-ok').addEventListener('click', () => settleConfirm(true));
    $('#btn-confirm-cancel').addEventListener('click', () => settleConfirm(false));
    dlg.addEventListener('cancel', (e) => { e.preventDefault(); settleConfirm(false); });
    dlg.addEventListener('click', (e) => { if (e.target === dlg) settleConfirm(false); });
    dlg.addEventListener('close', () => {
      if (state.confirmResolver) {
        const resolve = state.confirmResolver;
        state.confirmResolver = null;
        resolve(false);
      }
      syncBodyLock();
    });
  }

  function settleConfirm(value) {
    const dlg = $('#confirm-dialog');
    const resolve = state.confirmResolver;
    state.confirmResolver = null;
    if (dlg.open) dlg.close();
    syncBodyLock();
    if (resolve) resolve(!!value);
  }

  function askConfirm({ title, message, confirmLabel = 'Confirm', cancelLabel = 'Cancel', tone = 'danger', iconName = 'alert' }) {
    return new Promise((resolve) => {
      const dlg = $('#confirm-dialog');
      $('#confirm-title').textContent = title;
      $('#confirm-message').textContent = message;
      const okBtn = $('#btn-confirm-ok');
      okBtn.textContent = confirmLabel;
      okBtn.className = tone === 'danger' ? 'btn danger-solid' : 'btn primary';
      $('#btn-confirm-cancel').textContent = cancelLabel;
      const iconBox = $('#confirm-icon');
      iconBox.dataset.tone = tone;
      iconBox.innerHTML = icon(iconName);
      state.confirmResolver = resolve;
      openDialog(dlg);
      setTimeout(() => okBtn.focus(), 30);
    });
  }

  // ----------------------------------------------------------- player dialog
  const TG_LABELS = {
    sent: 'Sent to Telegram',
    pending: 'Alert pending',
    sending: 'Sending alert…',
    failed: 'Alert failed',
    disabled: 'Alerts off',
  };

  function setBadge(el, status) {
    el.dataset.tg = status || 'disabled';
    el.textContent = TG_LABELS[status] || 'Alerts off';
  }

  function initPlayer() {
    const dlg = $('#player-dialog');
    const video = $('#player-video');
    const close = () => { if (dlg.open) dlg.close(); syncBodyLock(); };
    $('#btn-player-close').addEventListener('click', close);
    $('#btn-player-close-foot').addEventListener('click', close);
    dlg.addEventListener('click', (e) => { if (e.target === dlg) close(); });
    dlg.addEventListener('close', () => {
      try { video.pause(); } catch (_) { /* ignore */ }
      video.removeAttribute('src');
      try { video.load(); } catch (_) { /* ignore */ }
      $('#player-error').hidden = true;
      video.hidden = false;
      playerEventId = null;
      syncBodyLock();
    });
    video.addEventListener('error', () => {
      if (!dlg.open || !video.getAttribute('src')) return;
      $('#player-error').hidden = false;
      video.hidden = true;
    });
    video.addEventListener('playing', () => {
      $('#player-error').hidden = true;
      video.hidden = false;
    });
  }

  function openPlayer(ev) {
    const dlg = $('#player-dialog');
    const video = $('#player-video');
    $('#player-title').textContent = `Motion recording · ${fmtTime(ev.started_at)}`;
    $('#player-sub').textContent =
      `${fmtDate(ev.started_at)} · ${fmtDuration(ev.duration_sec)} · ${fmtBytes(ev.size_bytes)} · ` +
      `${ev.width}×${ev.height} @ ${Math.round(Number(ev.fps) || 0)} fps · ${ev.camera || 'Camera'}`;
    setBadge($('#player-badge'), ev.telegram_status);
    playerEventId = ev.id;
    const dl = $('#btn-player-download');
    dl.href = ev.download_url;
    dl.setAttribute('download', ev.filename || 'recording.mp4');
    $('#player-error').hidden = true;
    video.hidden = false;
    video.src = ev.video_url;
    try { video.load(); } catch (_) { /* ignore */ }
    openDialog(dlg);
    const attempt = video.play();
    if (attempt && typeof attempt.catch === 'function') attempt.catch(() => {});
  }

  // ============================================================ STATUS POLL
  async function pollStatus() {
    if (state.polling || state.shuttingDown) return;
    state.polling = true;
    try {
      const s = await api('/api/status', { timeout: 6000 });
      if (state.shuttingDown) return;
      setConnected(true);
      applyStatus(s);
    } catch (err) {
      if (state.shuttingDown) return;
      if (err.network || !err.status || err.status >= 500) setConnected(false);
    } finally {
      state.polling = false;
      if (!state.shuttingDown) {
        clearTimeout(state.pollTimer);
        state.pollTimer = setTimeout(pollStatus, document.hidden ? 5000 : POLL_MS);
      }
    }
  }

  function setConnected(ok) {
    const wasConnected = state.connected;
    state.connected = ok;
    if (state.shuttingDown) return;
    const banner = $('#offline-banner');
    if (!ok) {
      banner.hidden = false;
      $('#offline-text').textContent =
        'Connection to the local server was lost. Retrying automatically — start it again with start.bat if needed.';
      $('#btn-retry').hidden = false;
      $('#headline-wrap').dataset.tone = 'error';
      $('#headline').textContent = 'Local server unreachable';
      $('#headline-sub').textContent =
        'The dashboard cannot reach Sentinel right now. If the server stopped, monitoring and recording stopped too.';
      const mb = $('#btn-toggle-monitor');
      if (mb) mb.disabled = true;
      return;
    }
    banner.hidden = true;
    if (!wasConnected) {
      loadEvents({ silent: true });
      if (state.view === 'settings' && state.settings && !formDirty()) loadSettings({ quiet: true });
    }
  }

  function applyStatus(s) {
    if (!s || typeof s !== 'object') return;
    const prev = state.status;
    state.status = s;
    const wasMonitoring = prev ? !!prev.monitoring : null;
    const prevRecording = prev && prev.recording ? !!prev.recording.active : false;

    renderHeadline(s);
    renderCamera(s);
    renderControls(s);
    renderHealth(s);
    renderMotion(s);
    renderActivity(s.activity || []);
    maybeShowSetup();
    maybeRefreshEvents(s, prevRecording);

    if ($('#setup-dialog').open) refreshSetupView();

    if (wasMonitoring === true && !s.monitoring && !state.shuttingDown) {
      refreshCameraList({ quiet: true });
    }
  }

  // ------------------------------------------------------------ shared bits
  function cameraConfiguredLabel() {
    const idx = state.settings ? Number(state.settings.camera_index) : -1;
    if (!Number.isFinite(idx) || idx < 0) return 'auto camera (prefers external USB)';
    const devices = state.camList && Array.isArray(state.camList.devices) ? state.camList.devices : [];
    const dev = devices.find((d) => Number(d.index) === idx);
    if (dev) return `${dev.name || `Camera ${idx}`} (device ${idx})`;
    return `camera device ${idx}`;
  }

  function cameraDisplayName(cam, s) {
    if (cam && cam.device_name) return cam.device_name;
    if (cam && s && s.monitoring && cam.device_index != null) return `Camera ${cam.device_index}`;
    return cameraConfiguredLabel();
  }

  function setUse(btn, name) {
    const use = btn ? btn.querySelector('use') : null;
    if (use) use.setAttribute('href', `#i-${name}`);
  }

  // --------------------------------------------------------------- headline
  function renderHeadline(s) {
    const cam = s.camera || {};
    const motion = s.motion || {};
    const rec = s.recording || {};
    const live = cam.state === 'streaming';
    let tone = 'off';
    let text = 'Monitoring is stopped';
    let sub = 'Nothing is being recorded. Start monitoring to open the camera and watch for motion.';

    if (!s.monitoring) {
      tone = 'off';
      text = 'Monitoring is stopped';
      sub = 'Nothing is being recorded. Start monitoring to open the camera and watch for motion.';
    } else if (cam.state === 'unavailable') {
      tone = 'error';
      text = 'Camera unavailable';
      sub = `${cam.error || 'The camera could not be opened.'} Sentinel keeps retrying and reconnects automatically.`;
    } else if (!live) {
      tone = 'warn';
      text = 'Connecting to camera…';
      sub = `Opening device ${cam.device_index != null ? cam.device_index : 'auto'} at ${cam.requested_width || '?'}×${cam.requested_height || '?'} @ ${cam.requested_fps || '?'} fps.`;
    } else if (s.state === 'motion') {
      tone = 'motion';
      text = 'Motion detected';
      sub = `Recording starts immediately. Pre-roll keeps the ${fmtSecs(s.pre_roll_seconds)} before movement, and clips hold for ${fmtSecs(s.post_motion_seconds)} after motion ends.`;
    } else if (s.state === 'recording' || rec.active) {
      tone = 'recording';
      text = 'Recording motion';
      const left = rec.post_motion_remaining;
      sub = left != null && left > 0
        ? `Clip is ${fmtClock(rec.elapsed)} long. Recording continues while motion is present and for ${fmtSecs(left)} more of post-motion grace.`
        : `Clip is ${fmtClock(rec.elapsed)} long and keeps recording while motion is present (max ${fmtSecs(rec.max_seconds)} per clip).`;
    } else if (s.state === 'cooldown') {
      tone = 'cooldown';
      text = `Cooldown · ${Math.ceil(Number(s.cooldown_remaining) || 0)}s`;
      sub = 'New triggers are ignored briefly so one visit does not create a flood of alerts.';
    } else if (!motion.enabled) {
      tone = 'warn';
      text = 'Monitoring without motion detection';
      sub = 'The camera is live, but motion detection is switched off, so no clips will be recorded.';
    } else {
      tone = 'live';
      text = 'Live · watching for motion';
      sub = `${fmtSecs(s.post_motion_seconds)} post-motion grace · ${fmtSecs(s.pre_roll_seconds)} pre-roll · clips up to ${fmtSecs(rec.max_seconds)} · stored on this PC.`;
    }

    const wrap = $('#headline-wrap');
    if (wrap.dataset.tone !== tone) wrap.dataset.tone = tone;
    const h = $('#headline');
    if (h.textContent !== text) h.textContent = text;
    const hs = $('#headline-sub');
    if (hs.textContent !== sub) hs.textContent = sub;
  }

  // ----------------------------------------------------------------- camera
  function attachStream(s) {
    const img = $('#live-view');
    const cam = s.camera || {};
    const shouldShow = !!(s.monitoring && cam.state === 'streaming' && cam.connected_since);
    if (!shouldShow) {
      if (!img.hidden || img.getAttribute('src')) {
        img.hidden = true;
        img.removeAttribute('src');
      }
      state.streamKey = null;
      state.streamBrokenKey = null;
      return;
    }
    const key = String(cam.connected_since);
    if (img.hidden || state.streamKey !== key || !img.getAttribute('src')) {
      img.hidden = false;
      state.streamKey = key;
      state.streamBrokenKey = null;
      img.src = `/api/stream?k=${encodeURIComponent(key)}&r=${Date.now()}`;
    }
  }

  function placeholderInfo(s, live) {
    const cam = s.camera || {};
    const enc = s.encoder || {};
    if (!s.monitoring) {
      if (enc.ffmpeg_available === false) {
        return {
          tone: 'warn',
          icon: 'alert',
          title: 'Video encoder fallback active',
          text: `${enc.detail || 'FFmpeg was not found.'} Monitoring still works; install FFmpeg for the most compatible H.264 clips.`,
        };
      }
      return {
        tone: 'idle',
        icon: 'camera-off',
        title: 'Camera is off',
        text: 'Start monitoring to open the camera and watch for motion. Recording runs on this PC, even when this tab is closed.',
      };
    }
    if (cam.state === 'unavailable') {
      return {
        tone: 'error',
        icon: 'camera-off',
        title: 'Camera unavailable',
        text: `${cam.error || 'The camera could not be opened.'} Sentinel keeps retrying and reconnects automatically when the device returns.`,
      };
    }
    if (cam.state === 'connecting') {
      return {
        tone: 'loading',
        icon: 'camera',
        title: 'Opening camera…',
        text: `Waiting for the first frame from device ${cam.device_index != null ? cam.device_index : 'auto'}.`,
      };
    }
    if (live) {
      return {
        tone: 'loading',
        icon: 'camera',
        title: 'Starting live preview…',
        text: 'The camera is streaming. The preview will appear in a moment.',
      };
    }
    return {
      tone: 'idle',
      icon: 'camera',
      title: 'Camera idle',
      text: 'Waiting for monitoring to start.',
    };
  }

  function statePillInfo(s, live) {
    if (!s.monitoring) return { tone: 'off', text: 'Monitoring off' };
    const cam = s.camera || {};
    if (cam.state === 'unavailable') return { tone: 'error', text: 'Camera unavailable' };
    if (!live) return { tone: 'warn', text: 'Connecting camera' };
    switch (s.state) {
      case 'motion':
        return { tone: 'motion', text: 'Motion detected' };
      case 'recording':
        return { tone: 'recording', text: 'Recording' };
      case 'cooldown':
        return { tone: 'cooldown', text: `Cooldown · ${Math.ceil(Number(s.cooldown_remaining) || 0)}s` };
      case 'idle':
        return s.motion && s.motion.enabled
          ? { tone: 'idle', text: 'Armed · watching' }
          : { tone: 'warn', text: 'Motion detection off' };
      default:
        return { tone: 'idle', text: 'Armed' };
    }
  }

  function cameraDetail(s, live) {
    const cam = s.camera || {};
    const enc = s.encoder || {};
    if (live) {
      const parts = [];
      if (cam.width && cam.height) parts.push(`${cam.width}×${cam.height}`);
      if (cam.measured_fps) parts.push(`${Number(cam.measured_fps).toFixed(1)} fps`);
      if (cam.backend) parts.push(`${cam.backend} backend`);
      parts.push(`device ${cam.device_index != null ? cam.device_index : 'auto'}`);
      if (cam.device_name) parts.push(cam.device_name);
      return parts.join(' · ');
    }
    if (s.monitoring) {
      if (cam.state === 'unavailable') return cam.error || 'Camera unavailable — retrying automatically.';
      return `Opening device ${cam.device_index != null ? cam.device_index : 'auto'} · requested ${cam.requested_width || '?'}×${cam.requested_height || '?'} @ ${cam.requested_fps || '?'} fps`;
    }
    return `Idle · encoder: ${enc.label || 'checking…'}${enc.ffmpeg_available ? '' : ' (fallback)'}`;
  }

  function renderCamera(s) {
    const cam = s.camera || {};
    const live = !!s.monitoring && cam.state === 'streaming';
    attachStream(s);

    const img = $('#live-view');
    const showingStream = !img.hidden;
    const ph = $('#camera-placeholder');
    if (showingStream) {
      ph.hidden = true;
    } else {
      ph.hidden = false;
      const info = placeholderInfo(s, live);
      const sig = [info.tone, info.icon, info.title, info.text].join('|');
      if (ph.dataset.sig !== sig) {
        ph.dataset.sig = sig;
        ph.dataset.tone = info.tone;
        ph.innerHTML = `<div class="ph-inner"><div class="ph-orb">${icon(info.icon)}</div><div class="ph-title"></div><div class="ph-text"></div></div>`;
        $('.ph-title', ph).textContent = info.title;
        $('.ph-text', ph).textContent = info.text;
      }
    }

    const stage = $('#camera-stage');
    stage.classList.toggle('is-live', live);
    stage.dataset.state = live && ['idle', 'motion', 'recording', 'cooldown'].includes(s.state) ? s.state : 'off';

    const liveBadge = $('#live-badge');
    liveBadge.classList.toggle('is-live', live);
    liveBadge.classList.toggle('is-warn', !!s.monitoring && !live);
    $('#live-badge-text').textContent = live
      ? 'LIVE'
      : !s.monitoring
        ? 'OFFLINE'
        : cam.state === 'unavailable' ? 'NO SIGNAL' : 'CONNECTING';

    $('#motion-badge').hidden = !(s.monitoring && s.motion_detected);

    const pill = $('#state-pill');
    const pillInfo = statePillInfo(s, live);
    pill.dataset.tone = pillInfo.tone;
    $('#state-pill-text').textContent = pillInfo.text;

    const recActive = !!(s.recording && s.recording.active);
    $('#rec-badge').hidden = !recActive;
    if (recActive) $('#rec-time').textContent = fmtClock(s.recording.elapsed);

    $('#camera-name-text').textContent = cameraDisplayName(cam, s);

    const camSelect = $('#camera-select');
    camSelect.disabled = !(state.connected && !s.monitoring && !state.scanning && !!state.settings && !state.pending.camera && !state.pending.monitor);
    camSelect.title = s.monitoring
      ? 'Stop monitoring to change the camera'
      : state.scanning ? 'Scanning for cameras…' : 'Camera used when monitoring starts';

    const scanBtn = $('#btn-scan');
    scanBtn.disabled = !state.connected || !!s.monitoring || state.scanning || state.pending.monitor;
    scanBtn.classList.toggle('is-spinning', state.scanning);
    scanBtn.title = s.monitoring ? 'Stop monitoring to scan for cameras' : 'Scan for cameras';

    $('#btn-snapshot').disabled = !(state.connected && live);
    $('#btn-fullscreen').disabled = !(state.connected && s.monitoring && cam.state !== 'stopped');
    $('#camera-detail').textContent = cameraDetail(s, live);
  }

  // --------------------------------------------------------------- controls
  function renderControls(s) {
    const running = !!s.monitoring;
    const motion = s.motion || {};
    const rec = s.recording || {};
    const cam = s.camera || {};
    const busy = state.pending.monitor;

    const btn = $('#btn-toggle-monitor');
    btn.classList.toggle('stop', running);
    btn.classList.toggle('start', !running);
    btn.classList.toggle('is-busy', busy);
    btn.disabled = !state.connected || busy || state.shuttingDown || state.scanning;
    setUse(btn, running ? 'stop' : 'play');
    $('#btn-toggle-label').textContent = running ? 'Stop monitoring' : 'Start monitoring';

    const hint = $('#monitor-hint');
    let hintText;
    if (!state.connected) hintText = 'Waiting for the local server…';
    else if (busy) hintText = running ? 'Stopping capture and finalizing the current clip…' : 'Opening the camera and starting capture…';
    else if (state.scanning) hintText = 'Scanning for cameras…';
    else if (!running) hintText = `Idle. Start monitoring to open ${cameraConfiguredLabel()} and record motion clips. It keeps running if you close this tab.`;
    else if (cam.state === 'unavailable') hintText = cam.error || 'Camera unavailable — retrying automatically.';
    else if (cam.state !== 'streaming') hintText = 'Opening the camera and waiting for the first frame…';
    else if (s.state === 'motion') hintText = 'Motion detected — recording starts immediately.';
    else if (s.state === 'recording' || rec.active) {
      hintText = rec.post_motion_remaining != null
        ? `Recording ${fmtClock(rec.elapsed)} · continues while motion is present, then ${fmtSecs(Math.max(0, rec.post_motion_remaining))} grace left.`
        : `Recording ${fmtClock(rec.elapsed)} · keeps going while motion is present (max ${fmtSecs(rec.max_seconds)}).`;
    } else if (s.state === 'cooldown') hintText = `Cooldown · ${Math.ceil(Number(s.cooldown_remaining) || 0)}s remaining before the next trigger.`;
    else if (!motion.enabled) hintText = 'Monitoring is live, but motion detection is off — no clips will be recorded.';
    else hintText = `Watching for motion · ${fmtSecs(s.post_motion_seconds)} grace after motion · ${fmtSecs(s.cooldown_seconds)} cooldown between clips.`;
    if (hint.textContent !== hintText) hint.textContent = hintText;

    const mt = $('#motion-toggle');
    const cfgEnabled = !!motion.configured_enabled;
    mt.checked = cfgEnabled;
    mt.disabled = !state.connected || state.pending.motion || state.shuttingDown;
    const mtHint = $('#motion-toggle-hint');
    let mtText;
    if (!cfgEnabled) mtText = 'Off. Motion is ignored and no clips will be recorded.';
    else if (running) mtText = 'Armed. Changes apply instantly.';
    else mtText = 'Arms automatically when monitoring starts.';
    if (mtHint.textContent !== mtText) mtHint.textContent = mtText;

    // telemetry tiles
    const tileState = $('#tile-state');
    let stateText = 'Stopped';
    let stateTone = 'muted';
    if (running) {
      if (s.state === 'motion') { stateText = 'Motion'; stateTone = 'warn'; }
      else if (s.state === 'recording' || rec.active) { stateText = 'Recording'; stateTone = 'danger'; }
      else if (s.state === 'cooldown') { stateText = 'Cooldown'; stateTone = 'info'; }
      else if (cam.state !== 'streaming') { stateText = cam.state === 'unavailable' ? 'No camera' : 'Opening…'; stateTone = 'warn'; }
      else if (!motion.enabled) { stateText = 'Detection off'; stateTone = 'warn'; }
      else { stateText = 'Armed'; stateTone = 'ok'; }
    }
    tileState.textContent = stateText;
    tileState.dataset.tone = stateTone;

    const area = Number(motion.area_percent) || 0;
    const minArea = Number(motion.min_area_percent) || 0;
    const tileArea = $('#tile-area');
    tileArea.textContent = `${area.toFixed(1)}%`;
    tileArea.dataset.tone = running && motion.enabled && area >= minArea ? 'warn' : '';

    const tileRec = $('#tile-record');
    tileRec.textContent = rec.active ? fmtClock(rec.elapsed) : '—';
    tileRec.dataset.tone = rec.active ? 'danger' : '';

    const tileCooldown = $('#tile-cooldown');
    const cool = Number(s.cooldown_remaining) || 0;
    tileCooldown.textContent = cool > 0 ? `${Math.ceil(cool)}s` : '—';
    tileCooldown.dataset.tone = cool > 0 ? 'info' : '';

    // configuration summary chips
    const chips = $('#config-chips');
    const chipData = [
      ['Sensitivity', motion.sensitivity],
      ['Min area', `${motion.min_area_percent}%`],
      ['Grace', fmtSecs(s.post_motion_seconds)],
      ['Pre-roll', fmtSecs(s.pre_roll_seconds)],
      ['Max clip', fmtSecs(rec.max_seconds != null ? rec.max_seconds : 60)],
      ['Cooldown', fmtSecs(s.cooldown_seconds)],
    ];
    const chipSig = JSON.stringify(chipData);
    if (chips.dataset.sig !== chipSig) {
      chips.dataset.sig = chipSig;
      chips.innerHTML = chipData
        .map(([label, value]) => `<span class="cfg-chip">${esc(label)} <b>${esc(value)}</b></span>`)
        .join('');
    }
  }

  // ----------------------------------------------------------------- health
  function setHealth(id, tone, text) {
    const dot = $(`#health-${id}-dot`);
    if (dot) dot.dataset.tone = tone || 'idle';
    const sub = $(`#health-${id}-sub`);
    if (sub && sub.textContent !== text) sub.textContent = text;
  }

  function renderHealth(s) {
    const cam = s.camera || {};
    const motion = s.motion || {};
    const enc = s.encoder || {};
    const tg = s.telegram || {};
    const st = s.storage || {};

    if (s.monitoring && cam.state === 'streaming') {
      setHealth('camera', 'ok', `${cameraDisplayName(cam, s)} · ${cam.width}×${cam.height} @ ${Number(cam.measured_fps || 0).toFixed(1)} fps`);
    } else if (s.monitoring && cam.state === 'connecting') {
      setHealth('camera', 'busy', `Opening device ${cam.device_index != null ? cam.device_index : 'auto'}…`);
    } else if (s.monitoring && cam.state === 'unavailable') {
      setHealth('camera', 'danger', cam.error || 'Camera unavailable — retrying automatically');
    } else {
      setHealth('camera', 'idle', `Stopped · ${cameraConfiguredLabel()}`);
    }

    if (!s.monitoring) {
      setHealth('detect', 'idle', 'Waiting for monitoring to start');
    } else if (cam.state !== 'streaming') {
      setHealth('detect', 'warn', 'Waiting for camera frames');
    } else if (!motion.enabled) {
      setHealth('detect', 'warn', 'Monitoring, but motion detection is off');
    } else if (s.state === 'motion' || s.state === 'recording') {
      setHealth('detect', 'busy', `${s.state === 'motion' ? 'Motion detected' : 'Recording motion'} · ${Number(motion.area_percent || 0).toFixed(2)}% moving · ${motion.components || 0} region(s)`);
    } else if (s.state === 'cooldown') {
      setHealth('detect', 'info', `Cooldown · ${Math.ceil(Number(s.cooldown_remaining) || 0)}s remaining`);
    } else {
      setHealth('detect', 'ok', `Armed · MOG2 · sensitivity ${motion.sensitivity} · min area ${motion.min_area_percent}%`);
    }

    if (enc.ffmpeg_available) {
      setHealth('encoder', 'ok', `${enc.label || 'FFmpeg H.264'} ready`);
    } else {
      setHealth('encoder', 'warn', enc.detail || 'OpenCV MP4V fallback — install FFmpeg for H.264 clips');
    }

    let tgTone = 'idle';
    let tgText;
    if (!tg.enabled) {
      tgText = tg.configured ? 'Off · bot credentials saved locally' : 'Off · recordings stay on this PC';
    } else if (!tg.configured) {
      tgTone = 'warn';
      tgText = 'Enabled but missing bot token or chat ID — fix in Settings';
    } else if (tg.busy) {
      tgTone = 'busy';
      tgText = 'Uploading a clip to Telegram…';
    } else if (tg.last_error) {
      tgTone = 'warn';
      tgText = `Telegram error: ${tg.last_error}`;
    } else if (tg.last_sent_at) {
      tgTone = 'ok';
      tgText = `Ready · last clip sent ${fmtRelative(tg.last_sent_at)}`;
    } else if (tg.last_test_ok) {
      tgTone = 'ok';
      tgText = `Connected · test delivered ${fmtRelative(tg.last_test_at)}`;
    } else {
      tgTone = 'ok';
      tgText = 'Ready · waiting for the first clip';
    }
    setHealth('telegram', tgTone, tgText);

    const usedPct = Math.max(0, Math.min(100, Number(st.used_percent) || 0));
    const stTone = usedPct >= 95 ? 'danger' : usedPct >= 80 ? 'warn' : 'ok';
    const count = Number(st.recordings_count) || 0;
    setHealth(
      'storage',
      stTone,
      `${count} clip${count === 1 ? '' : 's'} · ${fmtBytes(st.recordings_bytes)} of ${Number(st.max_storage_mb) || 0} MB cap · ${Number(st.disk_free_gb || 0).toFixed(1)} GB free on disk`
    );
    const bar = $('#health-storage-bar');
    const meter = $('#health-storage-meter');
    if (bar) {
      bar.style.width = `${usedPct}%`;
      bar.dataset.tone = usedPct >= 95 ? 'danger' : usedPct >= 80 ? 'warn' : '';
    }
    if (meter) meter.setAttribute('aria-valuenow', String(Math.round(usedPct)));

    const ver = `v${s.version || '1.0.0'}`;
    const pill = $('#health-version-pill');
    if (pill && pill.textContent !== ver) pill.textContent = ver;
    const fv = $('#footer-version');
    if (fv && fv.textContent !== (s.version || '1.0.0')) fv.textContent = s.version || '1.0.0';
    updateStorageBox(st);
    updateSystemInfo();
  }

  // ------------------------------------------------------------ motion chart
  function drawMotionChart(now, threshold) {
    const W = 320;
    const TOP = 8;
    const BOTTOM = 112;
    const samples = state.chart;
    let peak = 0;
    for (const p of samples) if (p.area > peak) peak = p.area;
    let yMax = Math.max(2, threshold * 2.4, peak * 1.15);
    if (yMax > 4) yMax = Math.ceil(yMax / 2) * 2;
    else yMax = Math.ceil(yMax * 4) / 4;

    const yFor = (v) => BOTTOM - Math.max(0, Math.min(1, v / yMax)) * (BOTTOM - TOP);
    const xFor = (t) => Math.max(0, Math.min(W, ((t - (now - 60)) / 60) * W));

    let line = '';
    let first = null;
    let last = null;
    for (const p of samples) {
      const x = xFor(p.t).toFixed(1);
      const y = yFor(p.area).toFixed(1);
      line += `${first ? 'L' : 'M'}${x} ${y} `;
      if (!first) first = { x, y };
      last = { x, y };
    }
    const lineEl = $('#chart-line');
    const areaEl = $('#chart-area');
    if (lineEl) lineEl.setAttribute('d', line || 'M0 112');
    if (areaEl) {
      if (!first) areaEl.setAttribute('d', '');
      else if (samples.length === 1) areaEl.setAttribute('d', `M${first.x} ${first.y} L${last.x} 112 L${first.x} 112 Z`);
      else areaEl.setAttribute('d', `${line}L${last.x} 112 L${first.x} 112 Z`);
    }
    const th = $('#chart-threshold');
    if (th) {
      const ty = yFor(threshold).toFixed(1);
      th.setAttribute('y1', ty);
      th.setAttribute('y2', ty);
    }
  }

  function renderMotion(s) {
    const now = Date.now() / 1000;
    const motion = s.motion || {};
    const liveArea = s.monitoring && motion.enabled ? Number(motion.area_percent) || 0 : 0;
    state.chart.push({ t: now, area: liveArea });
    while (state.chart.length && state.chart[0].t < now - 61) state.chart.shift();
    const threshold = Math.max(0.01, Number(motion.min_area_percent) || 0.5);

    const big = $('#motion-area-value');
    if (big) big.textContent = liveArea.toFixed(2);
    drawMotionChart(now, threshold);

    const trend = $('#motion-trend');
    if (trend) {
      let text = 'Not monitoring';
      let tone = '';
      if (s.monitoring && !motion.enabled) {
        text = 'Detection off';
        tone = 'info';
      } else if (s.monitoring && (s.state === 'motion' || s.state === 'recording')) {
        text = s.state === 'motion' ? 'Motion now' : 'Recording';
        tone = s.state === 'motion' ? 'motion' : 'danger';
      } else if (s.monitoring) {
        const recent = state.chart.filter((p) => p.t >= now - 10);
        const recentPeak = recent.reduce((m, p) => Math.max(m, p.area), 0);
        if (recentPeak >= threshold) { text = 'Recent activity'; tone = 'motion'; }
        else { text = 'Calm'; tone = 'ok'; }
      }
      if (trend.textContent !== text) trend.textContent = text;
      trend.dataset.tone = tone;
    }

    const meta = $('#motion-meta');
    if (meta) {
      const ago = motion.last_motion_ago;
      const agoText = ago == null ? 'none yet' : ago < 1 ? 'just now' : `${Math.round(Number(ago))}s ago`;
      const chips = [
        ['tone', 'Threshold', `${Number(motion.min_area_percent ?? 0).toFixed(2)}%`],
        ['', 'Confirm', `${motion.confirm_frames ?? '—'} frame${Number(motion.confirm_frames) === 1 ? '' : 's'}`],
        ['', 'Regions', String(motion.components ?? 0)],
        ['', 'Foreground', `${Number(motion.foreground_percent ?? 0).toFixed(2)}%`],
        ['', 'Last motion', agoText],
        ['info', 'Engine', 'MOG2 · OpenCV'],
      ];
      const sig = JSON.stringify(chips);
      if (meta.dataset.sig !== sig) {
        meta.dataset.sig = sig;
        meta.innerHTML = chips
          .map(([tone, label, value]) => `<span class="cfg-chip"${tone ? ` data-tone="${tone}"` : ''}>${esc(label)} <b>${esc(value)}</b></span>`)
          .join('');
      }
    }
  }

  // --------------------------------------------------------------- activity
  function renderActivity(list) {
    const ul = $('#activity-list');
    if (!ul) return;
    const items = Array.isArray(list) ? list.slice(0, 12) : [];
    const sig = items.map((a) => `${a.ts}|${a.level}|${a.message}`).join('\n');
    if (ul.dataset.sig === sig) return;
    ul.dataset.sig = sig;
    ul.innerHTML = '';
    if (!items.length) {
      const empty = document.createElement('li');
      empty.className = 'activity-empty';
      empty.textContent = 'No activity yet. Events will appear here as Sentinel starts working.';
      ul.appendChild(empty);
      return;
    }
    const levels = new Set(['info', 'success', 'warning', 'error']);
    for (const a of items) {
      const li = document.createElement('li');
      li.className = 'activity-item';
      li.dataset.level = levels.has(a.level) ? a.level : 'info';

      const dot = document.createElement('span');
      dot.className = 'activity-dot';

      const body = document.createElement('div');
      body.className = 'activity-body';
      const msg = document.createElement('div');
      msg.className = 'activity-msg';
      msg.textContent = String(a.message ?? '');
      const time = document.createElement('div');
      time.className = 'activity-time';
      time.textContent = fmtRelative(a.ts);
      time.title = fmtDateTime(a.ts);
      body.append(msg, time);
      li.append(dot, body);
      ul.appendChild(li);
    }
  }

  // -------------------------------------------------- event refresh triggers
  function maybeRefreshEvents(s, prevRecording) {
    if (state.view !== 'dashboard' || !state.connected || state.shuttingDown) return;
    const now = Date.now();
    const pending = !!(s.telegram && s.telegram.busy)
      || Array.from(state.events.values()).some((e) => e.telegram_status === 'pending' || e.telegram_status === 'sending');
    const finished = !!prevRecording && !(s.recording && s.recording.active);
    const totalChanged = Number(s.events_total || 0) !== state.eventsTotal;
    const interval = pending ? 2500 : 8000;
    if (totalChanged || finished || now - state.lastEventsFetch > interval) {
      loadEvents({ silent: true });
    }
  }

  // ================================================================= EVENTS
  let playerEventId = null;

  async function loadEvents({ silent = false, manual = false, more = false } = {}) {
    if (state.eventsLoading || state.shuttingDown) return;
    state.eventsLoading = true;
    const limit = more ? Math.min(100, state.eventsLimit + 20) : state.eventsLimit;
    const listEl = $('#events-list');
    if (!silent && listEl) listEl.classList.add('is-loading');
    try {
      const data = await api(`/api/events?limit=${limit}&offset=0`, { timeout: 10000 });
      state.eventsLimit = limit;
      state.eventsTotal = Number(data.total) || 0;
      const items = Array.isArray(data.items) ? data.items : [];
      state.events = new Map(items.map((ev) => [ev.id, ev]));
      state.eventsOrder = items.map((ev) => ev.id);
      state.lastEventsFetch = Date.now();
      renderEvents();
      if (manual) toast('Recordings refreshed.', 'info', { timeout: 2200 });
    } catch (err) {
      if (manual) toast(err.message, 'error');
    } finally {
      state.eventsLoading = false;
      if (listEl) listEl.classList.remove('is-loading');
    }
  }

  function renderEvents() {
    const listEl = $('#events-list');
    const emptyEl = $('#events-empty');
    const subEl = $('#events-subtitle');
    const moreWrap = $('#events-load-more-wrap');
    if (!listEl || !subEl || !emptyEl || !moreWrap) return;

    const ids = state.eventsOrder.filter((id) => state.events.has(id));
    const items = ids.map((id) => state.events.get(id));
    const total = Math.max(state.eventsTotal, items.length);

    const subtitle = total === 0
      ? 'No clips stored yet. Recordings appear here automatically after motion is detected.'
      : `Showing ${items.length} of ${total} clip${total === 1 ? '' : 's'} · newest first · stored locally in recordings/YYYY-MM-DD/`;
    if (subEl.textContent !== subtitle) subEl.textContent = subtitle;

    const sig = JSON.stringify([
      total,
      telegramReady(),
      items.map((e) => [e.id, e.telegram_status, e.telegram_error, e.telegram_sent_at, e.can_delete, e.can_resend, e.size_bytes, e.duration_sec]),
    ]);
    if (sig === state.eventsSig) return;
    state.eventsSig = sig;

    emptyEl.hidden = items.length > 0;
    moreWrap.hidden = items.length === 0 || items.length >= total;
    if (!items.length) {
      listEl.innerHTML = '';
      return;
    }
    listEl.innerHTML = items.map(eventCard).join('');
  }

  function telegramReady() {
    const tg = state.status && state.status.telegram;
    return !!(tg && tg.enabled && tg.configured);
  }

  function eventCard(ev) {
    const tg = TG_LABELS[ev.telegram_status] ? ev.telegram_status : 'disabled';
    const time = fmtTime(ev.started_at);
    const date = fmtDate(ev.started_at);
    const resendLabel = tg === 'failed' ? 'Retry alert' : tg === 'sent' ? 'Resend' : 'Send alert';
    const resendIcon = tg === 'sent' ? 'refresh' : 'send';
    // Only offer manual delivery when Telegram alerts are on (or when this clip already went through Telegram).
    const showResend = !!ev.can_resend && (telegramReady() || tg === 'failed' || tg === 'sent');
    const errorHtml = tg === 'failed' && ev.telegram_error
      ? `<div class="event-error">${icon('alert')}<span>${esc(ev.telegram_error)}</span></div>`
      : '';
    return `
      <article class="event-item" data-id="${Number(ev.id)}">
        <button type="button" class="event-thumb" data-action="play" data-id="${Number(ev.id)}" aria-label="Play recording from ${esc(date)} ${esc(time)}" title="Play recording">
          <video class="event-thumb-video" src="${esc(ev.video_url)}#t=0.1" muted playsinline preload="metadata" tabindex="-1" aria-hidden="true"></video>
          <span class="event-thumb-play"><span>${icon('play')}</span></span>
        </button>
        <div class="event-main">
          <div class="event-title-row">
            <span class="event-title">Motion · ${esc(time)}</span>
            <span class="event-date">${esc(date)}</span>
            <span class="badge" data-tg="${esc(tg)}">${esc(TG_LABELS[tg])}</span>
          </div>
          <div class="event-meta">
            <span>${icon('clock')}${esc(fmtDuration(ev.duration_sec))}</span>
            <span>${icon('film')}${esc(ev.width)}×${esc(ev.height)} · ${Math.round(Number(ev.fps) || 0)} fps</span>
            <span>${icon('drive')}${esc(fmtBytes(ev.size_bytes))}</span>
            <span>${icon('camera')}${esc(ev.camera || 'Camera')}</span>
          </div>
          <div class="event-filename" title="${esc(ev.filename)}">${esc(ev.filename)}</div>
          ${errorHtml}
        </div>
        <div class="event-actions">
          <button type="button" class="event-act play" data-action="play" data-id="${Number(ev.id)}">${icon('play')}<span class="act-label">Play</span></button>
          ${showResend ? `<button type="button" class="event-act resend" data-action="resend" data-id="${Number(ev.id)}" title="Send this recording to Telegram">${icon(resendIcon)}<span class="act-label">${esc(resendLabel)}</span></button>` : ''}
          <a class="event-act" href="${esc(ev.download_url)}" download="${esc(ev.filename)}" title="Download clip" aria-label="Download clip">${icon('download')}<span class="act-label">Download</span></a>
          <button type="button" class="event-act danger" data-action="delete" data-id="${Number(ev.id)}" ${ev.can_delete ? '' : 'disabled'} title="Delete recording" aria-label="Delete recording">${icon('trash')}<span class="act-label">Delete</span></button>
        </div>
      </article>`;
  }

  async function resendEvent(ev, btn) {
    if (btn) {
      btn.classList.add('is-busy');
      btn.disabled = true;
    }
    try {
      const res = await api(`/api/events/${Number(ev.id)}/telegram`, { method: 'POST', body: {}, timeout: 15000 });
      ev.telegram_status = 'pending';
      ev.telegram_error = null;
      ev.can_resend = false;
      state.eventsSig = '';
      renderEvents();
      if (res.status) applyStatus(res.status);
      toast('Telegram alert queued. It will upload in the background.', 'success');
      setTimeout(() => loadEvents({ silent: true }), 1500);
    } catch (err) {
      toast(err.message, 'error');
      if (btn && btn.isConnected) {
        btn.classList.remove('is-busy');
        btn.disabled = false;
      }
    }
  }

  async function deleteEvent(ev, btn) {
    const confirmed = await askConfirm({
      title: 'Delete this recording?',
      message: `This permanently removes the ${fmtDuration(ev.duration_sec)} clip (${fmtBytes(ev.size_bytes)}) from ${ev.filename}. This cannot be undone.`,
      confirmLabel: 'Delete recording',
      cancelLabel: 'Keep it',
      tone: 'danger',
      iconName: 'trash',
    });
    if (!confirmed) return;
    if (btn) {
      btn.classList.add('is-busy');
      btn.disabled = true;
    }
    try {
      const res = await api(`/api/events/${Number(ev.id)}`, { method: 'DELETE', timeout: 12000 });
      state.events.delete(ev.id);
      state.eventsOrder = state.eventsOrder.filter((id) => id !== ev.id);
      state.eventsTotal = Math.max(0, state.eventsTotal - 1);
      state.eventsSig = '';
      renderEvents();
      const pd = $('#player-dialog');
      if (pd && pd.open && playerEventId === ev.id) {
        pd.close();
        syncBodyLock();
      }
      if (res.status) applyStatus(res.status);
      toast('Recording deleted.', 'success');
      setTimeout(() => loadEvents({ silent: true }), 700);
    } catch (err) {
      toast(err.message, 'error');
      if (btn && btn.isConnected) {
        btn.classList.remove('is-busy');
        btn.disabled = false;
      }
    }
  }

  function initEvents() {
    $('#events-list').addEventListener('click', (e) => {
      const trigger = e.target.closest('[data-action]');
      if (!trigger) return;
      const id = Number(trigger.dataset.id);
      const ev = state.events.get(id);
      if (!ev) return;
      const action = trigger.dataset.action;
      if (action === 'play') openPlayer(ev);
      else if (action === 'resend') resendEvent(ev, trigger);
      else if (action === 'delete') deleteEvent(ev, trigger);
    });
    $('#btn-refresh-events').addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.classList.add('is-busy');
      btn.disabled = true;
      state.eventsLimit = 20;
      await loadEvents({ manual: true });
      btn.classList.remove('is-busy');
      btn.disabled = false;
    });
    $('#btn-load-more').addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.classList.add('is-busy');
      btn.disabled = true;
      await loadEvents({ more: true });
      btn.classList.remove('is-busy');
      btn.disabled = false;
    });
  }

  // =============================================================== SETTINGS
  const NUMBER_RULES = [
    ['#s-min-area', 'motion_min_area_percent', 'Minimum motion area', 0.02, 25, false],
    ['#s-confirm-frames', 'motion_confirm_frames', 'Confirmation frames', 1, 10, true],
    ['#s-cooldown', 'motion_cooldown_seconds', 'Cooldown', 0, 600, false],
    ['#s-pre-roll', 'pre_roll_seconds', 'Pre-roll buffer', 0, 10, false],
    ['#s-post-motion', 'post_motion_seconds', 'Post-motion grace', 1, 120, false],
    ['#s-max-recording', 'max_recording_seconds', 'Maximum clip length', 5, 1800, false],
    ['#s-retention', 'retention_days', 'Retention period', 1, 365, true],
    ['#s-max-storage', 'max_storage_mb', 'Storage cap', 50, 1000000, true],
  ];

  function settingsToForm(s) {
    const str = (v) => (v == null ? '' : String(v));
    return {
      camera_index: Number(s.camera_index),
      resolution: `${Number(s.camera_width)}x${Number(s.camera_height)}`,
      camera_fps: String(s.camera_fps),
      auto_start: !!s.auto_start,
      motion_enabled: !!s.motion_enabled,
      motion_sensitivity: Number(s.motion_sensitivity),
      motion_min_area_percent: str(s.motion_min_area_percent),
      motion_confirm_frames: str(s.motion_confirm_frames),
      motion_cooldown_seconds: str(s.motion_cooldown_seconds),
      pre_roll_seconds: str(s.pre_roll_seconds),
      post_motion_seconds: str(s.post_motion_seconds),
      max_recording_seconds: str(s.max_recording_seconds),
      retention_days: str(s.retention_days),
      max_storage_mb: str(s.max_storage_mb),
      telegram_enabled: !!s.telegram_enabled,
      telegram_chat_id: String(s.telegram_chat_id || ''),
      telegram_bot_token: '',
      clear_telegram_token: false,
    };
  }

  function readFormRaw() {
    return {
      camera_index: Number($('#s-camera-index').value),
      resolution: $('#s-resolution').value,
      camera_fps: $('#s-camera-fps').value,
      auto_start: $('#s-auto-start').checked,
      motion_enabled: $('#s-motion-enabled').checked,
      motion_sensitivity: Number($('#s-sensitivity').value),
      motion_min_area_percent: $('#s-min-area').value.trim(),
      motion_confirm_frames: $('#s-confirm-frames').value.trim(),
      motion_cooldown_seconds: $('#s-cooldown').value.trim(),
      pre_roll_seconds: $('#s-pre-roll').value.trim(),
      post_motion_seconds: $('#s-post-motion').value.trim(),
      max_recording_seconds: $('#s-max-recording').value.trim(),
      retention_days: $('#s-retention').value.trim(),
      max_storage_mb: $('#s-max-storage').value.trim(),
      telegram_enabled: $('#s-telegram-enabled').checked,
      telegram_chat_id: $('#s-telegram-chat').value.trim(),
      telegram_bot_token: $('#s-telegram-token').value.trim(),
      clear_telegram_token: $('#s-clear-token').checked,
    };
  }

  function formDirty() {
    if (!state.savedForm) return false;
    return JSON.stringify(readFormRaw()) !== JSON.stringify(state.savedForm);
  }

  function setSavebar(kind, label) {
    const box = $('#savebar-state');
    if (!box) return;
    box.dataset.state = kind;
    const lbl = $('#savebar-label');
    if (lbl) lbl.textContent = label;
    const saveBtn = $('#btn-save-settings');
    const discBtn = $('#btn-discard-settings');
    const idleSaved = kind === 'saved';
    if (saveBtn) saveBtn.disabled = !!state.saving || idleSaved;
    if (discBtn) discBtn.disabled = !!state.saving || idleSaved;
  }

  function refreshSavebar() {
    if (state.saving) return;
    if (state.saveError) {
      setSavebar('error', 'Save failed — see the message above');
      return;
    }
    const dirty = formDirty();
    setSavebar(dirty ? 'dirty' : 'saved', dirty ? 'Unsaved changes' : 'All changes saved');
  }

  function showSettingsError(message) {
    const banner = $('#settings-error-banner');
    const text = $('#settings-error-text');
    if (!banner || !text) return;
    text.textContent = String(message || 'Something went wrong.');
    banner.hidden = false;
  }

  function hideSettingsError() {
    const banner = $('#settings-error-banner');
    if (banner) banner.hidden = true;
  }

  function cameraOptionData(selectedIndex) {
    const devices = state.camList && Array.isArray(state.camList.devices) ? state.camList.devices : [];
    const opts = [{ value: '-1', label: 'Auto — prefer external USB camera' }];
    const seen = new Set();
    for (const d of devices) {
      const idx = Number(d.index);
      seen.add(idx);
      const name = d.name || `Camera ${idx}`;
      const tags = [];
      if (d.external) tags.push('external');
      if (!d.available) tags.push('unavailable');
      opts.push({
        value: String(idx),
        label: `Device ${idx} — ${name}${tags.length ? ` (${tags.join(', ')})` : ''}`,
      });
    }
    const want = Number(selectedIndex);
    if (Number.isFinite(want) && want >= 0 && !seen.has(want)) {
      opts.push({ value: String(want), label: `Device ${want} — not detected by last scan` });
    }
    return opts;
  }

  function renderCameraSelectOptions(preferredIndex = null) {
    const dash = $('#camera-select');
    const formSel = $('#s-camera-index');
    if (!dash || !formSel) return;
    const savedIdx = state.settings ? Number(state.settings.camera_index) : -1;
    const curDash = dash.options.length ? Number(dash.value) : null;
    const curForm = formSel.options.length ? Number(formSel.value) : null;
    const dashIdx = preferredIndex != null ? Number(preferredIndex)
      : (curDash != null && Number.isFinite(curDash) ? curDash : savedIdx);
    const formIdx = preferredIndex != null ? Number(preferredIndex)
      : (curForm != null && Number.isFinite(curForm) ? curForm : savedIdx);
    const fill = (sel, idx) => {
      const opts = cameraOptionData(idx);
      sel.innerHTML = opts
        .map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`)
        .join('');
      const exists = opts.some((o) => Number(o.value) === Number(idx));
      sel.value = exists ? String(idx) : '-1';
    };
    fill(dash, dashIdx);
    fill(formSel, formIdx);
  }

  function renderResolutionOptions(s) {
    const sel = $('#s-resolution');
    if (!sel) return;
    const list = state.options && Array.isArray(state.options.resolutions)
      ? state.options.resolutions
      : [
          { width: 640, height: 480, label: '640 × 480 (SD)' },
          { width: 1280, height: 720, label: '1280 × 720 (HD)' },
          { width: 1920, height: 1080, label: '1920 × 1080 (Full HD)' },
        ];
    const opts = list.map((r) => ({ value: `${r.width}x${r.height}`, label: r.label || `${r.width} × ${r.height}` }));
    const want = `${Number(s.camera_width)}x${Number(s.camera_height)}`;
    if (!opts.some((o) => o.value === want)) {
      opts.push({ value: want, label: `${s.camera_width} × ${s.camera_height} (current)` });
    }
    sel.innerHTML = opts.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    sel.value = want;
  }

  function renderFpsOptions(s) {
    const sel = $('#s-camera-fps');
    if (!sel) return;
    const values = state.options && Array.isArray(state.options.fps_options)
      ? state.options.fps_options.slice()
      : [10, 15, 20, 24, 30];
    const want = String(Number(s.camera_fps));
    if (!values.map(String).includes(want)) values.push(Number(s.camera_fps));
    values.sort((a, b) => Number(a) - Number(b));
    sel.innerHTML = values
      .map((v) => `<option value="${esc(v)}">${esc(v)} fps</option>`)
      .join('');
    sel.value = want;
  }

  function updateStorageBox(st) {
    if (!st) return;
    const usedPct = Math.max(0, Math.min(100, Number(st.used_percent) || 0));
    const count = Number(st.recordings_count) || 0;
    const summary = $('#settings-storage-summary');
    if (summary) {
      summary.textContent = `${fmtBytes(st.recordings_bytes)} of ${Number(st.max_storage_mb) || 0} MB cap · ${count} clip${count === 1 ? '' : 's'}`;
    }
    const bar = $('#settings-storage-bar');
    const meter = $('#settings-storage-meter');
    if (bar) {
      bar.style.width = `${usedPct}%`;
      bar.dataset.tone = usedPct >= 95 ? 'danger' : usedPct >= 80 ? 'warn' : '';
    }
    if (meter) meter.setAttribute('aria-valuenow', String(Math.round(usedPct)));
    const oldest = $('#settings-storage-oldest');
    if (oldest) oldest.textContent = st.oldest_recording_at ? fmtDateTime(st.oldest_recording_at) : 'No recordings yet';
    const disk = $('#settings-storage-disk');
    if (disk) disk.textContent = `${Number(st.disk_free_gb || 0).toFixed(1)} GB free`;
  }

  function updateSystemInfo() {
    const s = state.settings;
    if (!s) return;
    const enc = state.status && state.status.encoder;
    const encEl = $('#settings-encoder');
    if (encEl && enc) encEl.textContent = enc.label || enc.encoder || 'Unknown';
    const srv = $('#settings-server');
    if (srv) srv.textContent = `http://${s.server_host}:${s.server_port}`;
    const ver = $('#settings-version');
    if (ver) ver.textContent = `v${state.version || '1.0.0'}`;
  }

  function fillForm(s) {
    if (!s) return;
    state.settings = s;
    renderCameraSelectOptions(Number(s.camera_index));
    renderResolutionOptions(s);
    renderFpsOptions(s);
    const f = settingsToForm(s);
    $('#s-resolution').value = f.resolution;
    $('#s-camera-fps').value = f.camera_fps;
    $('#s-auto-start').checked = f.auto_start;
    $('#s-motion-enabled').checked = f.motion_enabled;
    $('#s-sensitivity').value = String(f.motion_sensitivity);
    $('#s-sensitivity-out').textContent = String(f.motion_sensitivity);
    $('#s-min-area').value = f.motion_min_area_percent;
    $('#s-confirm-frames').value = f.motion_confirm_frames;
    $('#s-cooldown').value = f.motion_cooldown_seconds;
    $('#s-pre-roll').value = f.pre_roll_seconds;
    $('#s-post-motion').value = f.post_motion_seconds;
    $('#s-max-recording').value = f.max_recording_seconds;
    $('#s-retention').value = f.retention_days;
    $('#s-max-storage').value = f.max_storage_mb;
    $('#s-telegram-enabled').checked = f.telegram_enabled;
    const tokenInput = $('#s-telegram-token');
    tokenInput.value = '';
    tokenInput.placeholder = s.telegram_token_configured
      ? 'Token saved — leave blank to keep it'
      : 'Paste the token from @BotFather';
    $('#s-telegram-chat').value = f.telegram_chat_id;
    $('#s-clear-token-wrap').hidden = !s.telegram_token_configured;
    $('#s-clear-token').checked = false;
    $$('#settings-form [aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));
    updateStorageBox(state.status && state.status.storage);
    updateSystemInfo();
    state.savedForm = settingsToForm(s);
    state.saveError = false;
    setSavebar('saved', 'All changes saved');
  }

  async function loadSettings({ quiet = false } = {}) {
    try {
      const data = await api('/api/settings', { timeout: 10000 });
      state.settings = data.settings;
      state.options = data.options || state.options;
      state.version = data.version || state.version;
      if (!state.savedForm) fillForm(data.settings);
      return data;
    } catch (err) {
      if (!quiet) {
        showSettingsError(err.message);
        state.saveError = true;
        setSavebar('error', 'Could not load settings');
      }
      return null;
    }
  }

  function applyExternalSettingChange(serverSettings, changedRaw) {
    if (serverSettings) state.settings = serverSettings;
    if (!state.savedForm) return;
    if (!formDirty()) {
      if (serverSettings && state.options) fillForm(serverSettings);
      else if (changedRaw) Object.assign(state.savedForm, changedRaw);
    } else if (changedRaw) {
      Object.assign(state.savedForm, changedRaw);
    }
    refreshSavebar();
  }

  function validateForm(raw) {
    for (const [id, key, label, lo, hi, integer] of NUMBER_RULES) {
      const text = raw[key];
      if (text === '') return { id, message: `${label} is required.` };
      const value = Number(text);
      if (!Number.isFinite(value)) return { id, message: `${label} must be a number.` };
      if (integer && Math.abs(value - Math.round(value)) > 1e-9) {
        return { id, message: `${label} must be a whole number.` };
      }
      if (value < lo || value > hi) {
        return { id, message: `${label} must be between ${lo} and ${hi}.` };
      }
    }
    return null;
  }

  async function onSaveSettings(e) {
    e.preventDefault();
    if (state.saving) return;
    hideSettingsError();
    $$('#settings-form [aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));
    const raw = readFormRaw();
    const invalid = validateForm(raw);
    if (invalid) {
      state.saveError = true;
      showSettingsError(invalid.message);
      setSavebar('error', 'Fix the highlighted field');
      const el = $(invalid.id);
      if (el) {
        el.setAttribute('aria-invalid', 'true');
        el.focus();
        if (el.scrollIntoView) el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      }
      return;
    }

    const [w, h] = raw.resolution.split('x').map(Number);
    const payload = {
      camera_index: raw.camera_index,
      camera_width: w,
      camera_height: h,
      camera_fps: Number(raw.camera_fps),
      auto_start: raw.auto_start,
      motion_enabled: raw.motion_enabled,
      motion_sensitivity: raw.motion_sensitivity,
      motion_min_area_percent: Number(raw.motion_min_area_percent),
      motion_confirm_frames: Number(raw.motion_confirm_frames),
      motion_cooldown_seconds: Number(raw.motion_cooldown_seconds),
      pre_roll_seconds: Number(raw.pre_roll_seconds),
      post_motion_seconds: Number(raw.post_motion_seconds),
      max_recording_seconds: Number(raw.max_recording_seconds),
      retention_days: Number(raw.retention_days),
      max_storage_mb: Number(raw.max_storage_mb),
      telegram_enabled: raw.telegram_enabled,
      telegram_chat_id: raw.telegram_chat_id,
    };
    if (raw.clear_telegram_token) payload.clear_telegram_token = true;
    else if (raw.telegram_bot_token) payload.telegram_bot_token = raw.telegram_bot_token;

    state.saving = true;
    state.saveError = false;
    setSavebar('saving', 'Saving to .env…');
    $('#btn-save-settings').classList.add('is-busy');
    try {
      const res = await api('/api/settings', { method: 'PUT', body: payload, timeout: 20000 });
      state.saving = false;
      fillForm(res.settings);
      if (res.status) applyStatus(res.status);
      toast(payload.telegram_bot_token ? 'Settings and bot token saved securely to .env.' : 'Settings saved. Changes apply immediately.', 'success');
      if (state.view === 'dashboard') loadEvents({ silent: true });
    } catch (err) {
      state.saving = false;
      state.saveError = true;
      showSettingsError(err.message);
      setSavebar('error', 'Save failed — see the message above');
      toast('Could not save settings.', 'error');
    } finally {
      state.saving = false;
      $('#btn-save-settings').classList.remove('is-busy');
      refreshSavebar();
    }
  }

  function onFormChanged(e) {
    const target = e ? e.target : null;
    if (target && target.id === 's-sensitivity') {
      $('#s-sensitivity-out').textContent = target.value;
    }
    if (target && target.matches && target.matches('.input, .select')) {
      target.removeAttribute('aria-invalid');
    }
    state.saveError = false;
    hideSettingsError();
    refreshSavebar();
  }

  function discardSettings() {
    if (state.saving) return;
    if (!state.settings) {
      loadSettings({ quiet: false });
      return;
    }
    state.saveError = false;
    fillForm(state.settings);
    hideSettingsError();
    toast('Unsaved changes discarded.', 'info', { timeout: 2200 });
  }

  // ------------------------------------------------- controls & side effects
  async function onMotionToggle() {
    const input = $('#motion-toggle');
    if (!input) return;
    if (!state.connected || state.pending.motion || state.shuttingDown) {
      if (state.status) renderControls(state.status);
      return;
    }
    const wanted = input.checked;
    state.pending.motion = true;
    input.disabled = true;
    try {
      const res = await api('/api/settings', {
        method: 'PUT',
        body: { motion_enabled: wanted },
        timeout: 12000,
      });
      if (res.status) applyStatus(res.status);
      applyExternalSettingChange(res.settings, { motion_enabled: wanted });
      toast(
        wanted ? 'Motion detection armed.' : 'Motion detection paused — monitoring stays on.',
        wanted ? 'success' : 'info',
        { timeout: 2800 }
      );
    } catch (err) {
      input.checked = !wanted;
      toast(err.message, 'error');
    } finally {
      state.pending.motion = false;
      if (state.status) renderControls(state.status);
      refreshSavebar();
    }
  }

  async function onCameraSelectChange() {
    const sel = $('#camera-select');
    if (!sel || sel.disabled) return;
    if (!state.settings || (state.status && state.status.monitoring) || state.pending.camera) {
      if (state.status) renderCamera(state.status);
      return;
    }
    const idx = Number(sel.value);
    const prev = Number(state.settings.camera_index ?? -1);
    if (idx === prev) return;
    state.pending.camera = true;
    sel.disabled = true;
    try {
      const res = await api('/api/settings', {
        method: 'PUT',
        body: { camera_index: idx },
        timeout: 12000,
      });
      if (res.status) applyStatus(res.status);
      applyExternalSettingChange(res.settings, { camera_index: idx });
      toast(
        idx < 0
          ? 'Camera set to Auto — prefers an external USB camera.'
          : `Camera set to device ${idx}. It opens the next time monitoring starts.`,
        'success',
        { timeout: 3000 }
      );
    } catch (err) {
      sel.value = String(prev);
      toast(err.message, 'error');
    } finally {
      state.pending.camera = false;
      if (state.status) applyStatus(state.status);
      refreshSavebar();
    }
  }

  async function refreshCameraList({ manual = false, quiet = false } = {}) {
    if (state.scanning) return null;
    if (state.status && state.status.monitoring) {
      if (manual) toast('Stop monitoring first — the camera is in use.', 'warning');
      return null;
    }
    state.scanning = true;
    try {
      const data = await api('/api/cameras', { timeout: 30000 });
      state.camList = data;
      renderCameraSelectOptions();
      if (state.status) applyStatus(state.status);
      if (manual) {
        const devices = Array.isArray(data.devices) ? data.devices : [];
        const usable = devices.filter((d) => d.available);
        if (!devices.length) {
          toast('No camera devices were found on this computer.', 'warning');
        } else if (!usable.length) {
          toast(
            `Found ${devices.length} device name${devices.length === 1 ? '' : 's'}, but none could be opened. Close other camera apps and try again.`,
            'warning',
            { timeout: 5200 }
          );
        } else {
          toast(
            `Found ${usable.length} working camera${usable.length === 1 ? '' : 's'}${devices.length > usable.length ? ` (${devices.length - usable.length} unavailable)` : ''}.`,
            'success',
            { timeout: 3500 }
          );
        }
      }
      return data;
    } catch (err) {
      if (manual || !quiet) toast(err.message, 'error');
      return null;
    } finally {
      state.scanning = false;
      if (state.status) applyStatus(state.status);
    }
  }

  async function scanCameras(btn) {
    if (state.scanning) return;
    if (state.status && state.status.monitoring) {
      toast('Stop monitoring first — the camera is in use.', 'warning');
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-spinning');
    }
    await refreshCameraList({ manual: true });
    if (btn) {
      btn.classList.remove('is-spinning');
      if (state.status) applyStatus(state.status);
    }
  }

  async function testTelegram(btn) {
    if (state.pending.telegram) return;
    state.pending.telegram = true;
    const result = $('#telegram-test-result');
    const text = $('#telegram-test-text');
    const use = result.querySelector('use');
    const setResult = (tone, msg) => {
      result.hidden = false;
      result.dataset.tone = tone;
      text.textContent = msg;
      if (use) use.setAttribute('href', `#i-${tone === 'error' ? 'alert' : tone === 'loading' ? 'send' : 'check-circle'}`);
    };
    setResult('loading', 'Sending a test message via Telegram…');
    if (btn) {
      btn.classList.add('is-busy');
      btn.disabled = true;
    }
    const payload = {};
    const token = $('#s-telegram-token').value.trim();
    const chat = $('#s-telegram-chat').value.trim();
    if (token) payload.token = token;
    if (chat) payload.chat_id = chat;
    try {
      const res = await api('/api/telegram/test', { method: 'POST', body: payload, timeout: 25000 });
      if (res.ok) {
        setResult('ok', `Test message delivered${res.bot_username ? ` by @${res.bot_username}` : ''}. Check your Telegram chat.`);
        toast('Telegram test succeeded.', 'success');
      } else {
        setResult('error', `Telegram test failed: ${res.error || 'unknown error'}`);
        toast('Telegram test failed. Details are shown in Settings.', 'error');
      }
    } catch (err) {
      setResult('error', err.message);
      toast(err.message, 'error');
    } finally {
      state.pending.telegram = false;
      if (btn) {
        btn.classList.remove('is-busy');
        btn.disabled = false;
      }
      // Pull the updated Telegram test result into the health rows right away.
      clearTimeout(state.pollTimer);
      pollStatus();
    }
  }

  async function runCleanup(btn) {
    if (state.pending.cleanup) return;
    state.pending.cleanup = true;
    if (btn) {
      btn.classList.add('is-busy');
      btn.disabled = true;
    }
    const hint = $('#cleanup-hint');
    const prevHint = hint ? hint.textContent : '';
    if (hint) hint.textContent = 'Running cleanup with the saved retention and cap settings…';
    try {
      const res = await api('/api/storage/cleanup', { method: 'POST', body: {}, timeout: 30000 });
      const result = res.result || {};
      updateStorageBox(res.storage || (state.status && state.status.storage));
      if (hint) {
        hint.textContent = `Removed ${Number(result.removed) || 0} clip(s) and freed ${fmtBytes(result.freed_bytes || 0)}.`;
      }
      toast(
        `Cleanup finished — removed ${Number(result.removed) || 0} clip(s), freed ${fmtBytes(result.freed_bytes || 0)}.`,
        'success'
      );
      loadEvents({ silent: true });
      clearTimeout(state.pollTimer);
      pollStatus();
    } catch (err) {
      if (hint) hint.textContent = prevHint;
      toast(err.message, 'error');
    } finally {
      state.pending.cleanup = false;
      if (btn) {
        btn.classList.remove('is-busy');
        btn.disabled = false;
      }
    }
  }

  async function shutdownServer() {
    const confirmed = await askConfirm({
      title: 'Stop the local server?',
      message: 'Monitoring, recording and Telegram alerts stop immediately. Any clip in progress is finalized and saved. Start Sentinel again later with start.bat.',
      confirmLabel: 'Stop server',
      cancelLabel: 'Keep running',
      tone: 'danger',
      iconName: 'power',
    });
    if (!confirmed) return;
    try {
      await api('/api/system/shutdown', { method: 'POST', body: {}, timeout: 8000 });
      state.shuttingDown = true;
      clearTimeout(state.pollTimer);
      const banner = $('#offline-banner');
      banner.hidden = false;
      $('#offline-text').textContent = 'Sentinel has stopped. You can close this tab, or run start.bat to launch it again.';
      $('#btn-retry').hidden = true;
      $('#headline-wrap').dataset.tone = 'off';
      $('#headline').textContent = 'Local server stopped';
      $('#headline-sub').textContent = 'Monitoring and recording are off. Your recordings remain on this computer.';
      toast('Local server is shutting down.', 'info');
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================== SETUP GUIDE
  function setChip(el, text, cls) {
    if (!el) return;
    el.className = `chip${cls ? ` ${cls}` : ''}`;
    el.textContent = text;
  }

  function showSetupError(message) {
    const box = $('#setup-error');
    const text = $('#setup-error-text');
    if (!box || !text) return;
    text.textContent = String(message || 'Something went wrong.');
    box.hidden = false;
  }

  function hideSetupError() {
    const box = $('#setup-error');
    if (box) box.hidden = true;
  }

  function refreshSetupView() {
    const s = state.status;
    if (!s) return;
    const cam = s.camera || {};
    const tg = s.telegram || {};
    const cfg = state.settings || {};

    // Camera step
    const camIcon = $('#setup-camera-icon');
    const camChip = $('#setup-camera-chip');
    const camText = $('#setup-camera-text');
    let camTone = 'idle';
    let camIconName = 'camera';
    let camChipText = 'Not started';
    let camChipCls = 'chip-warn';
    let camMsg;
    if (!s.monitoring) {
      const devices = state.camList && Array.isArray(state.camList.devices) ? state.camList.devices : null;
      const usable = devices ? devices.filter((d) => d.available) : null;
      if (usable && usable.length === 0) {
        camTone = 'danger';
        camIconName = 'camera-off';
        camChipText = 'No camera found';
        camChipCls = 'chip-danger';
        camMsg = 'No working camera was found on this computer. Connect a USB webcam (external cameras are preferred automatically), then rescan in Settings › Camera.';
      } else {
        const names = usable && usable.length
          ? ` Found ${usable.length} working camera${usable.length === 1 ? '' : 's'}.`
          : '';
        camMsg = `The camera is idle. Start monitoring to open ${cameraConfiguredLabel()} and watch for motion.${names}`;
      }
    } else if (cam.state === 'streaming') {
      camTone = 'ok';
      camIconName = 'camera';
      camChipText = 'Ready';
      camChipCls = 'chip-ok';
      camMsg = `${cameraDisplayName(cam, s)} is live at ${cam.width}×${cam.height} (~${Number(cam.measured_fps || 0).toFixed(1)} fps). ` +
        (s.motion && s.motion.enabled
          ? 'Motion detection is armed.'
          : 'Motion detection is currently switched off — enable it to record clips.');
    } else if (cam.state === 'unavailable') {
      camTone = 'danger';
      camIconName = 'camera-off';
      camChipText = 'Action needed';
      camChipCls = 'chip-danger';
      camMsg = `The camera could not be opened. ${cam.error || ''} Close other apps that use the webcam, check the cable, or choose another device in Settings. Sentinel keeps retrying automatically.`;
    } else {
      camTone = 'info';
      camIconName = 'camera';
      camChipText = 'Connecting';
      camChipCls = '';
      camMsg = `Opening camera device ${cam.device_index != null ? cam.device_index : 'auto'} — waiting for the first frame…`;
    }
    if (camIcon) {
      camIcon.dataset.tone = camTone;
      camIcon.innerHTML = icon(camIconName);
    }
    setChip(camChip, camChipText, camChipCls);
    if (camText) camText.textContent = camMsg;

    // Telegram step
    const tgIcon = $('#setup-telegram-icon');
    const tgChip = $('#setup-telegram-chip');
    const tgText = $('#setup-telegram-text');
    const enabled = !!tg.enabled;
    const hasToken = !!(tg.token_configured || cfg.telegram_token_configured);
    const hasChat = !!(tg.chat_id_set || (cfg.telegram_chat_id && String(cfg.telegram_chat_id).trim()));
    const configured = hasToken && hasChat;
    let tgTone = 'idle';
    let tgIconName = 'send';
    let tgChipText = 'Optional';
    let tgChipCls = '';
    let tgMsg;
    if (enabled && configured) {
      tgTone = 'ok';
      tgIconName = 'check-circle';
      tgChipText = 'Ready';
      tgChipCls = 'chip-ok';
      tgMsg = tg.busy
        ? 'Alerts are on and a clip is uploading right now.'
        : 'Alerts are on. Every finished clip is uploaded to your Telegram chat with its date, duration and status.';
    } else if (enabled && !configured) {
      tgTone = 'warn';
      tgIconName = 'alert';
      tgChipText = 'Incomplete';
      tgChipCls = 'chip-warn';
      tgMsg = 'Alerts are switched on, but the bot token or chat ID is missing. Open Telegram settings and save both, or alerts will be marked as failed.';
    } else if (!enabled && configured) {
      tgTone = 'info';
      tgIconName = 'send';
      tgChipText = 'Configured · off';
      tgChipCls = '';
      tgMsg = 'Bot credentials are saved, but alerts are switched off. Turn on “Send alerts to Telegram” to receive clips in your chat.';
    } else if (!enabled && hasToken && !hasChat) {
      tgTone = 'warn';
      tgIconName = 'send';
      tgChipText = 'Chat ID needed';
      tgChipCls = 'chip-warn';
      tgMsg = 'A bot token is saved. Add your numeric chat ID in Telegram settings to finish setup.';
    } else {
      tgMsg = 'Add a bot token and chat ID to receive each recording in Telegram. You can skip this and still record locally.';
    }
    if (tgIcon) {
      tgIcon.dataset.tone = tgTone;
      tgIcon.innerHTML = icon(tgIconName);
    }
    setChip(tgChip, tgChipText, tgChipCls);
    if (tgText) tgText.textContent = tgMsg;

    // Primary action follows the monitoring state
    const running = !!s.monitoring;
    const primary = $('#setup-primary');
    const label = $('#setup-primary-label');
    if (label) label.textContent = running ? 'Go to dashboard' : 'Start monitoring';
    setUse(primary, running ? 'activity' : 'play');
    // When already monitoring, the primary button dismisses to the dashboard; hide the duplicate ghost button.
    const secondary = $('#setup-open-dashboard');
    if (secondary) secondary.hidden = running;
  }

  function openSetup() {
    hideSetupError();
    refreshSetupView();
    openDialog($('#setup-dialog'));
  }

  function openSetupFromButton() {
    if ($('#setup-dialog').open) return;
    openSetup();
  }

  async function markSetupDismissed() {
    if (!state.status || !state.status.first_run) return;
    try {
      const res = await api('/api/settings', { method: 'PUT', body: { setup_dismissed: true }, timeout: 8000 });
      if (res.settings) state.settings = res.settings;
      if (state.status) state.status.first_run = false;
    } catch (_) { /* non-critical */ }
  }

  function dismissSetup(markOnServer = true) {
    const dlg = $('#setup-dialog');
    if (dlg.open) dlg.close();
    syncBodyLock();
    if (markOnServer) markSetupDismissed();
  }

  function maybeShowSetup() {
    if (state.setupAutoShown || !state.status || !state.status.first_run || !state.settings || state.shuttingDown) return;
    if ($('#setup-dialog').open || $('#player-dialog').open || $('#confirm-dialog').open) return;
    if ($('#camera-stage').classList.contains('is-fullscreen')) return;
    state.setupAutoShown = true;
    openSetup();
  }

  async function onSetupPrimary() {
    const s = state.status;
    const btn = $('#setup-primary');
    if (!s || !btn) return;
    if (s.monitoring) {
      dismissSetup(true);
      goToView('dashboard');
      return;
    }
    if (state.pending.monitor || state.scanning) return;
    hideSetupError();
    state.pending.monitor = true;
    btn.classList.add('is-busy');
    btn.disabled = true;
    renderControls(s);
    try {
      const res = await api('/api/monitoring/start', { method: 'POST', body: {}, timeout: 30000 });
      state.pending.monitor = false;
      if (res.status) applyStatus(res.status);
      dismissSetup(true);
      toast('Monitoring started. Watching for motion.', 'success');
      loadEvents({ silent: true });
    } catch (err) {
      state.pending.monitor = false;
      showSetupError(err.message);
      clearTimeout(state.pollTimer);
      pollStatus();
    } finally {
      state.pending.monitor = false;
      btn.classList.remove('is-busy');
      btn.disabled = false;
      if (state.status) {
        renderControls(state.status);
        if ($('#setup-dialog').open) refreshSetupView();
      }
    }
  }

  function initSetup() {
    const dlg = $('#setup-dialog');
    $('#setup-close').addEventListener('click', () => dismissSetup(true));
    $('#setup-remind').addEventListener('click', () => dismissSetup(true));
    dlg.addEventListener('cancel', (e) => {
      e.preventDefault();
      dismissSetup(true);
    });
    dlg.addEventListener('click', (e) => {
      if (e.target === dlg) dismissSetup(true);
    });
    dlg.addEventListener('close', syncBodyLock);
    $('#setup-open-dashboard').addEventListener('click', () => {
      dismissSetup(true);
      goToView('dashboard');
    });
    $('#setup-primary').addEventListener('click', onSetupPrimary);
    $('#setup-goto-telegram').addEventListener('click', () => {
      dismissSetup(true);
      goToView('settings');
      setTimeout(() => {
        const card = $('#telegram-card');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        const target = state.settings && state.settings.telegram_token_configured
          ? $('#s-telegram-chat')
          : $('#s-telegram-token');
        if (target) target.focus({ preventScroll: true });
      }, 280);
    });
    $('#setup-goto-camera').addEventListener('click', () => {
      dismissSetup(true);
      goToView('settings');
      setTimeout(() => {
        const title = $('#set-camera-title');
        const root = title ? title.closest('.settings-card') : null;
        if (root) root.scrollIntoView({ behavior: 'smooth', block: 'center' });
        const sel = $('#s-camera-index');
        if (state.status && state.status.monitoring) {
          toast('Stop monitoring in the dashboard before changing the camera.', 'info', { timeout: 4500 });
        } else if (sel) {
          sel.focus({ preventScroll: true });
        }
      }, 280);
    });
  }

  // ================================================================ ACTIONS
  async function toggleMonitoring() {
    if (!state.status || state.pending.monitor || state.shuttingDown) return;
    if (!state.connected) {
      toast('Waiting for the local server to come back…', 'warning');
      return;
    }
    if (state.scanning) {
      toast('Wait for the camera scan to finish first.', 'info', { timeout: 2400 });
      return;
    }
    const running = !!state.status.monitoring;
    state.pending.monitor = true;
    renderControls(state.status);
    try {
      const res = await api(running ? '/api/monitoring/stop' : '/api/monitoring/start', {
        method: 'POST',
        body: {},
        timeout: running ? 25000 : 30000,
      });
      state.pending.monitor = false;
      if (res.status) applyStatus(res.status);
      if (running) {
        toast('Monitoring stopped. Any clip in progress was finalized.', 'info');
        loadEvents({ silent: true });
        refreshCameraList({ quiet: true });
      } else {
        toast('Monitoring started. Watching for motion.', 'success');
      }
    } catch (err) {
      state.pending.monitor = false;
      toast(err.message, 'error');
      clearTimeout(state.pollTimer);
      pollStatus();
    } finally {
      state.pending.monitor = false;
      if (state.status) renderControls(state.status);
    }
  }

  async function takeSnapshot(btn) {
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    btn.classList.add('is-spinning');
    try {
      const res = await fetch(`/api/snapshot.jpg?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) {
        let msg = `Snapshot failed (HTTP ${res.status}).`;
        try {
          const data = await res.json();
          if (data && data.detail) msg = String(data.detail);
        } catch (_) { /* ignore */ }
        throw new Error(msg);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `sentinel-snapshot-${stamp()}.jpg`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      toast('Snapshot saved to your Downloads folder.', 'success', { timeout: 3000 });
    } catch (err) {
      toast(err.message || 'Could not save a snapshot.', 'error');
    } finally {
      btn.classList.remove('is-spinning');
      if (state.status) applyStatus(state.status);
    }
  }

  function initFullscreen() {
    const stage = $('#camera-stage');
    const exitBtn = document.createElement('button');
    exitBtn.type = 'button';
    exitBtn.className = 'fs-exit';
    exitBtn.id = 'btn-fs-exit';
    exitBtn.innerHTML = `${icon('minimize')}<span>Exit fullscreen</span>`;
    stage.appendChild(exitBtn);
    exitBtn.addEventListener('click', exitFullscreen);
    document.addEventListener('fullscreenchange', () => {
      if (!document.fullscreenElement && stage.classList.contains('is-fullscreen')) {
        exitFullscreen();
      }
    });
  }

  function enterFullscreen() {
    const stage = $('#camera-stage');
    if (!stage.classList.contains('is-fullscreen')) {
      // Move the stage to <body> while fullscreen: the glass .card ancestor uses
      // backdrop-filter, which would otherwise become the containing block for
      // position:fixed and trap the stage inside the card.
      state.fsHome = { parent: stage.parentElement, next: stage.nextElementSibling };
      document.body.appendChild(stage);
      stage.classList.add('is-fullscreen');
      syncBodyLock();
      if (typeof stage.requestFullscreen === 'function') {
        try {
          const p = stage.requestFullscreen();
          if (p && typeof p.catch === 'function') p.catch(() => {});
        } catch (_) { /* ignore */ }
      }
    }
    const exitBtn = $('#btn-fs-exit');
    if (exitBtn) exitBtn.focus();
  }

  function exitFullscreen() {
    const stage = $('#camera-stage');
    if (!stage.classList.contains('is-fullscreen')) return;
    stage.classList.remove('is-fullscreen');
    const home = state.fsHome;
    state.fsHome = null;
    if (home && home.parent) {
      if (home.next && home.next.parentElement === home.parent) home.parent.insertBefore(stage, home.next);
      else home.parent.appendChild(stage);
    }
    if (document.fullscreenElement && typeof document.exitFullscreen === 'function') {
      try {
        const p = document.exitFullscreen();
        if (p && typeof p.catch === 'function') p.catch(() => {});
      } catch (_) { /* ignore */ }
    }
    syncBodyLock();
    if (state.status) renderCamera(state.status);
    const fb = $('#btn-fullscreen');
    if (fb && !fb.disabled) fb.focus();
  }

  function toggleFullscreen() {
    const stage = $('#camera-stage');
    if (stage.classList.contains('is-fullscreen')) exitFullscreen();
    else enterFullscreen();
  }

  // ============================================================== NAVIGATION
  function goToView(view, { updateHash = true } = {}) {
    const target = view === 'settings' ? 'settings' : 'dashboard';
    state.view = target;
    $$('.view').forEach((el) => {
      el.hidden = el.id !== `view-${target}`;
    });
    $$('.nav-item').forEach((btn) => {
      const on = btn.dataset.view === target;
      btn.classList.toggle('active', on);
      if (on) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
    if (updateHash && location.hash !== `#${target}`) {
      try { history.replaceState(null, '', `#${target}`); } catch (_) { location.hash = target; }
    }
    if (target === 'settings') {
      if (!state.savedForm) {
        loadSettings({ quiet: false }).then(() => refreshSavebar());
      } else if (!formDirty()) {
        loadSettings({ quiet: true }).then(() => refreshSavebar());
      } else {
        refreshSavebar();
      }
    } else {
      loadEvents({ silent: true });
    }
  }

  // ==================================================================== BOOT
  function bindEvents() {
    initConfirm();
    initPlayer();
    initSetup();
    initFullscreen();
    initEvents();

    $$('.nav-item').forEach((btn) => {
      btn.addEventListener('click', () => goToView(btn.dataset.view));
    });
    $('#brand-home').addEventListener('click', (e) => {
      e.preventDefault();
      goToView('dashboard');
    });
    $$('.js-goto-settings').forEach((btn) => {
      btn.addEventListener('click', () => goToView('settings'));
    });

    // camera card
    $('#camera-select').addEventListener('change', onCameraSelectChange);
    $('#btn-scan').addEventListener('click', (e) => scanCameras(e.currentTarget));
    $('#btn-snapshot').addEventListener('click', (e) => takeSnapshot(e.currentTarget));
    $('#btn-fullscreen').addEventListener('click', toggleFullscreen);
    const liveImg = $('#live-view');
    liveImg.addEventListener('error', () => {
      if (liveImg.hidden || !liveImg.getAttribute('src')) return;
      const brokenKey = state.streamKey;
      state.streamBrokenKey = brokenKey;
      setTimeout(() => {
        if (state.streamKey && state.streamKey === state.streamBrokenKey && state.status) {
          state.streamKey = null;
          attachStream(state.status);
          renderCamera(state.status);
        }
      }, 2200);
    });

    // monitoring controls
    $('#btn-toggle-monitor').addEventListener('click', toggleMonitoring);
    $('#motion-toggle').addEventListener('change', onMotionToggle);

    // settings form
    const form = $('#settings-form');
    form.addEventListener('input', onFormChanged);
    form.addEventListener('change', onFormChanged);
    form.addEventListener('submit', onSaveSettings);
    $('#btn-discard-settings').addEventListener('click', discardSettings);
    $('#btn-scan-settings').addEventListener('click', (e) => scanCameras(e.currentTarget));
    $('#btn-test-telegram').addEventListener('click', (e) => testTelegram(e.currentTarget));
    $('#btn-cleanup-now').addEventListener('click', (e) => runCleanup(e.currentTarget));
    $('#btn-shutdown-server').addEventListener('click', shutdownServer);

    // setup guide openers
    $('#btn-setup-guide').addEventListener('click', openSetupFromButton);
    $('#btn-open-setup-settings').addEventListener('click', openSetupFromButton);
    $('#btn-open-setup-settings-2').addEventListener('click', openSetupFromButton);

    // offline banner
    $('#btn-retry').addEventListener('click', () => {
      $('#offline-text').textContent = 'Trying to reconnect…';
      clearTimeout(state.pollTimer);
      pollStatus();
    });

    window.addEventListener('hashchange', () => {
      const v = location.hash.replace('#', '');
      if ((v === 'settings' || v === 'dashboard') && v !== state.view) goToView(v, { updateHash: false });
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !state.shuttingDown) {
        clearTimeout(state.pollTimer);
        pollStatus();
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      const stage = $('#camera-stage');
      if (!stage.classList.contains('is-fullscreen')) return;
      if (document.querySelector('dialog[open]')) return;
      exitFullscreen();
    });
  }

  async function init() {
    clockTick();
    setInterval(clockTick, 1000);
    bindEvents();

    const initial = location.hash.replace('#', '') === 'settings' ? 'settings' : 'dashboard';
    goToView(initial, { updateHash: false });
    pollStatus();

    const data = await loadSettings({ quiet: true });
    if (data) {
      state.settings = data.settings;
      state.options = data.options || state.options;
      state.version = data.version || state.version;
      if (!state.savedForm) fillForm(data.settings);
      refreshSavebar();
    }
    if (state.status && !state.status.monitoring) refreshCameraList({ quiet: true });
    maybeShowSetup();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }
})();
