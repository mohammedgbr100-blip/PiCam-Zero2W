/* PiCam HUD client, core deck. Every overlay, filter and animation runs here, in the
   viewer's browser. The node only streams the raw MJPEG feed, a 4 Hz
   telemetry channel (SSE) and the JSON API.

   Sections (search for the '/* ----' banners): prefs, helpers, grain, live feed + view
   filters, layout (aspect, rotation), motion zones, tracker, SIGNAL scope, telemetry,
   event log, animation loop, status, tape, archive, modules (alerts, automation,
   timelapse, optics), boot.
   hud2.js adds the second deck and cam2.js the second camera (main/side view) through
   window.HUD and HOOKS (see the end of this file). */
'use strict';
(() => {
  const $ = (id) => document.getElementById(id);
  const SVGNS = 'http://www.w3.org/2000/svg';
  const S = {
    st: null, feat: null, tel: null, busy: false,
    view: 'norm', gain: 2, grid: false, zonesVis: true, fx: 'hi', tab: 'rec', raw: false,
    recLimit: 40, lastRecKey: '', recs: [],
    es: null, offset: null, recBase: null, sig: [], sigDirty: true,
    trk: null, lastBboxAt: 0, tagHtml: '', lastSeq: 0,
    wires: true, heat: false, trail: false, track: false,
    vz: { z: 1, cx: 0.5, cy: 0.5 },          // this viewer's own zoom (display coordinates)
    main: 1, cam: null,                      // camera in the big viewport; view settings per camera
  };
  // hud2.js (sensor, zoom, sentinel, forensics, evidence) and cam2.js (CAM-02, dual view) plug in
  // through these; view = VIEW/RAW changed, main = the camera in the viewport changed
  const HOOKS = { layout: [], tel: [], log: [], status: [], frame: [], tab: [], lists: [], view: [], main: [] };
  const run = (list, arg) => { for (const f of list) { try { f(arg); } catch (e) { console.error(e); } } };

  /* ---------------- prefs (per viewer, optional) ---------------- */
  const PREFS = ['view', 'gain', 'grid', 'zonesVis', 'fx', 'tab', 'wires', 'heat', 'trail', 'track', 'raw', 'main', 'cam'];
  try {
    const p = JSON.parse(localStorage.getItem('picam.hud') || '{}');
    for (const k of PREFS) if (k in p) S[k] = p[k];
  } catch (e) { /* storage unavailable: defaults */ }
  // VIEW, NV gain, RAW and FX belong to the camera in the big viewport: one set per camera
  // (S.cam[1], S.cam[2]); S.view, S.gain, S.raw and S.fx are the set of the camera shown now.
  const VIEWK = ['view', 'gain', 'raw', 'fx'];
  const pickView = () => { const o = {}; for (const k of VIEWK) o[k] = S[k]; return o; };
  let shown = 1;                         // the camera the S.view... set belongs to right now
  function savePrefs() {
    S.cam[shown] = pickView();
    try {
      const o = {}; for (const k of PREFS) o[k] = S[k];
      localStorage.setItem('picam.hud', JSON.stringify(o));
    } catch (e) { /* ignore */ }
  }
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches && !localStorage.getItem('picam.hud')) S.fx = 'lo';
  {
    const c = S.cam && typeof S.cam === 'object' ? S.cam : {};
    S.cam = { 1: Object.assign(pickView(), c[1]), 2: Object.assign({ view: 'norm', gain: 2, raw: false, fx: S.fx }, c[2]) };
    Object.assign(S, S.cam[1]);          // CAM-01 is shown until the status says there is a CAM-02
  }

  /* ---------------- helpers ---------------- */
  async function api(path, body) {
    const opt = body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const r = await fetch(path, opt);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    return j;
  }
  const pad = (n, w = 2) => String(Math.floor(n)).padStart(w, '0');
  function hms(ms) {
    if (ms == null || ms < 0) return '--:--:--.---';
    const t = Math.floor(ms);
    return pad(t / 3600000) + ':' + pad((t / 60000) % 60) + ':' + pad((t / 1000) % 60) + '.' + pad(t % 1000, 3);
  }
  function clockStr(ms) {
    const d = new Date(ms);
    return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()) + '.' + pad(d.getMilliseconds(), 3);
  }
  function dur(s) {
    s = Math.max(0, Math.round(s || 0));
    return s >= 3600 ? pad(s / 3600) + ':' + pad((s / 60) % 60) + ':' + pad(s % 60) : pad(s / 60) + ':' + pad(s % 60);
  }
  function upStr(s) {
    if (s == null) return '---';
    const d = Math.floor(s / 86400);
    return (d ? d + 'D ' : '') + pad((s / 3600) % 24) + ':' + pad((s / 60) % 60) + ':' + pad(s % 60);
  }
  function size(b) {
    if (b > 1e9) return (b / 1e9).toFixed(2) + ' GB';
    if (b > 1e6) return (b / 1e6).toFixed(1) + ' MB';
    return Math.max(1, Math.round(b / 1e3)) + ' KB';
  }
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  let msgTimer = 0;
  function msg(text, kind) {
    const el = $('msg');
    el.textContent = text ? '> ' + text : '';
    el.className = 'msg ' + (kind || '');
    clearTimeout(msgTimer);
    if (text && kind !== 'bad') msgTimer = setTimeout(() => { el.textContent = ''; }, 6000);
  }
  function flash(el, text, ok) { el.innerHTML = '<span class="' + (ok ? 'ok' : 'warn') + '">' + esc(text) + '</span>'; }
  function svg(tag, attrs, parent) {
    const n = document.createElementNS(SVGNS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  // The node never rotates the stream itself: every rotation (90, 180, 270) is applied here.
  const rot = () => (S.st ? (S.st.display_rotation != null ? S.st.display_rotation : S.st.rotation) : 0);
  const quarter = () => rot() === 90 || rot() === 270;

  /* ---------------- grain tile (generated once, animated by CSS position only) ---------------- */
  (function makeGrain() {
    try {
      const c = document.createElement('canvas'); c.width = c.height = 128;
      const g = c.getContext('2d'); const d = g.createImageData(128, 128);
      for (let i = 0; i < d.data.length; i += 4) {
        const v = Math.random() * 255; d.data[i] = d.data[i + 1] = d.data[i + 2] = v; d.data[i + 3] = 255;
      }
      g.putImageData(d, 0, 0);
      $('grain').style.backgroundImage = 'url(' + c.toDataURL() + ')';
    } catch (e) { /* no grain */ }
  })();

  /* ---------------- live feed + view filters ---------------- */
  function feedImg() { return $('stage').querySelector('img'); }
  function setLive(on) {
    on = on && mainCam() === 1;          // CAM-02 in the viewport: CAM-01's stream is closed
    let img = feedImg();
    if (on && !img) {
      img = document.createElement('img');
      img.alt = 'Live feed';
      img.decoding = 'async';
      img.src = '/stream.mjpg?t=' + Date.now();
      img.onerror = () => setTimeout(() => { if (S.st && S.st.camera_on && feedImg() === img) img.src = '/stream.mjpg?t=' + Date.now(); }, 2000);
      $('stage').prepend(img);
      applyView();
    } else if (!on && img) {
      img.src = ''; img.remove();
    }
    $('nosig').hidden = !!on;
    $('nosig-sub').textContent = S.st && S.st.error ? 'CAM FAULT' : 'CAM OFFLINE';
  }
  // RAW = the live stream exactly as the Pi sends it: no colour filter, no scan lines,
  // vignette or grain, no HUD lines or overlays on the picture (CSS: body.raw in hud.css).
  const viewClass = () => (S.raw ? '' : S.view === 'nv' ? 'v-nv' + S.gain : S.view === 'mono' ? 'v-mono' : '');
  const viewLabel = () => (S.raw ? 'VIEW RAW' : 'VIEW ' + (S.view === 'nv' ? 'NV G' + S.gain : S.view.toUpperCase()));
  function applyView() {
    const img = feedImg();
    if (img) img.className = viewClass();
    document.body.classList.toggle('raw', S.raw);
    $('b-raw').classList.toggle('on', S.raw);
    for (const b of $('views').children) b.classList.toggle('on', !S.raw && b.dataset.view === S.view);
    for (const b of $('gains').children) b.classList.toggle('on', Number(b.dataset.gain) === S.gain);
    $('gains').classList.toggle('live', !S.raw && S.view === 'nv');
    const ls = S.st && S.st.live_size;
    $('v-mode').textContent = viewLabel() + (ls ? ' · PREVIEW ' + ls[0] + 'X' + ls[1] : '');
    run(HOOKS.view);
  }
  $('views').onclick = (e) => { const v = e.target.dataset && e.target.dataset.view; if (v) { S.view = v; S.raw = false; applyView(); savePrefs(); } };
  $('b-raw').onclick = () => { S.raw = !S.raw; applyView(); savePrefs(); };
  $('gains').onclick = (e) => { const g = e.target.dataset && Number(e.target.dataset.gain); if (g) { S.gain = g; applyView(); savePrefs(); } };
  function applyToggles() {
    $('b-grid').classList.toggle('on', S.grid);
    $('b-zonesv').classList.toggle('on', S.zonesVis);
    $('b-fx').textContent = 'FX ' + S.fx.toUpperCase();
    $('b-fx').classList.toggle('on', S.fx === 'hi');
    document.body.classList.toggle('fx-hi', S.fx === 'hi');
    document.body.classList.toggle('fx-lo', S.fx !== 'hi');
  }
  $('b-grid').onclick = () => { S.grid = !S.grid; applyToggles(); drawHud(); savePrefs(); };
  $('b-zonesv').onclick = () => { S.zonesVis = !S.zonesVis; applyToggles(); drawZones(); savePrefs(); };
  $('b-fx').onclick = () => { S.fx = S.fx === 'hi' ? 'lo' : 'hi'; applyToggles(); savePrefs(); };

  /* ---------------- main camera: which one fills the viewport (this viewer only) ---------------- */
  // A second camera (status.cam2, drawn by cam2.js) can take the big viewport; CAM-01 then shows
  // in cam2.js's side panel. Nothing is sent to the node: only this browser changes.
  // body[data-main] lets hud.css hide what belongs to the other camera (.m1 / .m2).
  // A network CAM-02 is configured, so it counts even before it first ran; a webcam once found. One the
  // viewer switched on or off by its own power counts too, else a CAM-02 off since boot could not be turned on.
  const has2 = () => {
    const c = S.st && S.st.cam2, p = c && c.settings && c.settings.power;
    return !!(c && c.enabled && (c.seen || c.on || c.source === 'rtsp' || p === 'on' || p === 'off'));
  };
  const mainCam = () => (S.main === 2 && has2() ? 2 : 1);
  function syncMain() {
    const m = mainCam();
    document.body.classList.toggle('has2', has2());
    document.body.dataset.main = String(m);
    if (m === shown) return false;
    S.cam[shown] = pickView();
    Object.assign(S, S.cam[m]);
    shown = m;
    if (zEditing) zoneMode(false);
    S.trk = null;
    applyView(); applyToggles();
    run(HOOKS.main, m);
    return true;
  }
  function setMain(n) {
    S.main = n === 2 ? 2 : 1;
    const changed = syncMain();
    savePrefs();
    if (changed) { setLive(!!(S.st && S.st.camera_on) && !document.hidden); layout(); }
  }

  /* ---------------- layout: aspect, rotation, HUD geometry ---------------- */
  // what the viewport shows: CAM-01's preview, or CAM-02 (cam2.js gives HUD.geo2)
  function geo() {
    const g2 = mainCam() === 2 && window.HUD && window.HUD.geo2 ? window.HUD.geo2() : null;
    if (g2) return { two: true, size: g2.size, src: g2.src, q: g2.rot % 180 !== 0 };
    return { two: false, size: S.st && S.st.live_size ? S.st.live_size : [4, 3], src: S.st && S.st.main_size ? S.st.main_size : [1280, 960], q: quarter() };
  }
  // rotation plus this viewer's zoom, as one transform on the stage (image + stream-space overlays)
  function stageTransform() {
    const vp = $('viewport'), stage = $('stage'), r = rot(), z = S.vz;
    const zoom = z.z > 1.001
      ? 'translate(' + ((0.5 - z.cx) * z.z * vp.clientWidth).toFixed(1) + 'px,' + ((0.5 - z.cy) * z.z * vp.clientHeight).toFixed(1) + 'px) scale(' + z.z.toFixed(3) + ') '
      : '';
    stage.style.transform = (quarter() ? 'translate(-50%, -50%) ' : '') + zoom + (r ? 'rotate(' + r + 'deg)' : '');
  }
  function layout() {
    const vp = $('viewport'), stage = $('stage'), g = geo();
    const [lw, lh] = g.size;
    vp.style.setProperty('--ar', (g.q ? lh / lw : lw / lh).toFixed(4));    // full screen size (hud.css)
    if (g.q) {
      vp.style.aspectRatio = lh + ' / ' + lw;
      vp.style.maxWidth = 'calc(78vh * ' + lh + ' / ' + lw + ')';
    } else {
      vp.style.aspectRatio = lw + ' / ' + lh;
      vp.style.maxWidth = '';
    }
    if (!g.two) {                    // CAM-02's stage is placed by cam2.js (HOOKS.layout)
      if (g.q) {
        stage.style.inset = 'auto';
        stage.style.width = vp.clientHeight + 'px';
        stage.style.height = vp.clientWidth + 'px';
        stage.style.left = '50%'; stage.style.top = '50%';
      } else {
        stage.removeAttribute('style');
      }
      stageTransform();
    }
    drawHud();
    drawZones();
    run(HOOKS.layout);
  }
  window.addEventListener('resize', layout);

  // reticle, edge rulers in source-pixel units, corner brackets, optional grid
  function drawHud() {
    const vp = $('viewport'), hud = $('hud');
    const W = vp.clientWidth, H = vp.clientHeight;
    if (!W || !H) return;
    hud.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    hud.textContent = '';
    const gm = geo(), ms = gm.src;               // null: size not known yet, rulers without numbers
    const [srcW, srcH] = !ms ? [0, 0] : gm.q ? [ms[1], ms[0]] : ms;
    if (S.grid) {
      const defs = svg('defs', {}, hud);
      const pat = svg('pattern', { id: 'dotg', width: 16, height: 16, patternUnits: 'userSpaceOnUse' }, defs);
      svg('rect', { x: 0, y: 0, width: 1, height: 1, class: 'dots' }, pat);
      svg('rect', { x: 0, y: 0, width: W, height: H, fill: 'url(#dotg)' }, hud);
      for (const f of [1 / 3, 2 / 3]) {
        svg('line', { x1: Math.round(W * f) + .5, y1: 0, x2: Math.round(W * f) + .5, y2: H, class: 'grid' }, hud);
        svg('line', { x1: 0, y1: Math.round(H * f) + .5, x2: W, y2: Math.round(H * f) + .5, class: 'grid' }, hud);
      }
    }
    // corner brackets
    const m = 8, L = 24, p = [];
    for (const [x, y, dx, dy] of [[m, m, 1, 1], [W - m, m, -1, 1], [m, H - m, 1, -1], [W - m, H - m, -1, -1]]) {
      p.push('M' + (x + dx * L) + ' ' + (y + .5 * dy) + 'H' + (x + .5 * dx) + 'V' + (y + dy * L));
    }
    svg('path', { d: p.join(''), class: 'l' }, hud);
    // bottom ruler (x, source px; the top edge carries the burned-in timestamp) and left ruler (y)
    const tick = [];
    for (let i = 1; i < 32; i++) {
      const x = Math.round(W * i / 32) + .5, major = i % 8 === 0;
      tick.push('M' + x + ' ' + (H - m - 2) + 'v' + (major ? -8 : -4));
      if (major && ms) svg('text', { x: x + 3, y: H - m - 4, class: 't' }, hud).textContent = Math.round(srcW * i / 32);
    }
    for (let i = 1; i < 24; i++) {
      const y = Math.round(H * i / 24) + .5, major = i % 6 === 0;
      tick.push('M' + (m + 2) + ' ' + y + 'h' + (major ? 8 : 4));
      if (major && ms) svg('text', { x: m + 12, y: y + 3, class: 't' }, hud).textContent = Math.round(srcH * i / 24);
    }
    svg('path', { d: tick.join(''), class: 'l2' }, hud);
    // centre reticle
    const cx = Math.round(W / 2) + .5, cy = Math.round(H / 2) + .5, g = 6, r = 18;
    svg('path', { d: 'M' + (cx - r) + ' ' + cy + 'H' + (cx - g) + 'M' + (cx + g) + ' ' + cy + 'H' + (cx + r) +
      'M' + cx + ' ' + (cy - r) + 'V' + (cy - g) + 'M' + cx + ' ' + (cy + g) + 'V' + (cy + r), class: 'l' }, hud);
    svg('circle', { cx, cy, r: Math.round(Math.min(W, H) * .11), class: 'l2', 'stroke-dasharray': '2 6' }, hud);
  }

  /* ---------------- motion zones (inside the rotating stage) ---------------- */
  let zEditing = false, zDraft = null, zPaint = null;
  const zoneDims = () => (S.feat ? S.feat.zone_grid : [16, 12]);
  function zonesFrom(rows) {
    const [cols, nrows] = zoneDims();
    return Array.from({ length: nrows }, (_, r) => Array.from({ length: cols }, (_, c) => (rows ? rows[r][c] === '1' : true)));
  }
  function drawZones() {
    const cv = $('zcanvas'), ctx = cv.getContext('2d');
    const [cols, rows] = zoneDims();
    ctx.clearRect(0, 0, cv.width, cv.height);
    cv.classList.toggle('editing', zEditing);
    const grid = zEditing ? zDraft : (S.zonesVis && S.feat && S.feat.zones ? zonesFrom(S.feat.zones) : null);
    if (!grid) return;
    const cw = cv.width / cols, ch = cv.height / rows;
    ctx.fillStyle = zEditing ? 'rgba(255,59,48,.42)' : 'rgba(255,59,48,.18)';
    for (let r = 0; r < rows; r++) for (let c = 0; c < cols; c++) if (!grid[r][c]) ctx.fillRect(c * cw, r * ch, cw, ch);
    if (zEditing) {
      ctx.strokeStyle = 'rgba(255,214,10,.45)'; ctx.lineWidth = 1;
      ctx.beginPath();
      for (let c = 1; c < cols; c++) { ctx.moveTo(c * cw + .5, 0); ctx.lineTo(c * cw + .5, cv.height); }
      for (let r = 1; r < rows; r++) { ctx.moveTo(0, r * ch + .5); ctx.lineTo(cv.width, r * ch + .5); }
      ctx.stroke();
    }
  }
  // pointer position -> stream coordinates 0..1 (undoes the CSS rotation and this viewer's zoom)
  function toStream(ev) {
    const stage = $('stage'), rect = stage.getBoundingClientRect();
    const a = rot() * Math.PI / 180, z = S.vz.z;
    const dx = ev.clientX - (rect.left + rect.width / 2), dy = ev.clientY - (rect.top + rect.height / 2);
    const W = stage.offsetWidth, H = stage.offsetHeight;
    return [((dx * Math.cos(a) + dy * Math.sin(a)) / z + W / 2) / W, ((-dx * Math.sin(a) + dy * Math.cos(a)) / z + H / 2) / H];
  }
  function cellAt(ev) {
    const [u, v] = toStream(ev), [cols, rows] = zoneDims();
    const c = Math.floor(u * cols), r = Math.floor(v * rows);
    return r >= 0 && r < rows && c >= 0 && c < cols ? [r, c] : null;
  }
  const zc = $('zcanvas');
  zc.addEventListener('pointerdown', (ev) => {
    if (!zEditing) return;
    const cell = cellAt(ev); if (!cell) return;
    zPaint = !zDraft[cell[0]][cell[1]];
    zDraft[cell[0]][cell[1]] = zPaint; drawZones();
    zc.setPointerCapture(ev.pointerId);
  });
  zc.addEventListener('pointermove', (ev) => {
    if (!zEditing || zPaint === null) return;
    const cell = cellAt(ev); if (!cell) return;
    if (zDraft[cell[0]][cell[1]] !== zPaint) { zDraft[cell[0]][cell[1]] = zPaint; drawZones(); }
  });
  for (const t of ['pointerup', 'pointercancel']) zc.addEventListener(t, () => { zPaint = null; });
  function zoneMode(on) {
    if (on && mainCam() !== 1) setMain(1);       // zones belong to CAM-01's picture
    zEditing = on;
    zDraft = on ? zonesFrom(S.feat ? S.feat.zones : null) : null;
    $('zonebar').hidden = !on;
    drawZones();
    if (on) $('viewport').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  $('z-edit').onclick = () => { if (S.feat) zoneMode(true); };
  $('z-cancel').onclick = () => zoneMode(false);
  $('z-all').onclick = () => { zDraft = zDraft.map((r) => r.map(() => true)); drawZones(); };
  $('z-none').onclick = () => { zDraft = zDraft.map((r) => r.map(() => false)); drawZones(); };
  $('z-save').onclick = async () => {
    const rows = zDraft.map((r) => r.map((x) => (x ? '1' : '0')).join(''));
    try { S.feat = await api('/api/features', { zones: rows }); zoneMode(false); renderFeatures(); msg('ZONES SAVED', 'ok'); }
    catch (e) { msg(e.message, 'bad'); }
  };

  /* ---------------- tracker: corner brackets on the motion box; colour = white observed,
     yellow recording, red moving; a line links it to the data tag ---------------- */
  // stream coordinates -> display coordinates (rotation, then this viewer's zoom), all 0..1
  function mapPt(x, y) {
    const r = rot(), z = S.vz;
    const p = r === 90 ? [1 - y, x] : r === 180 ? [1 - x, 1 - y] : r === 270 ? [y, 1 - x] : [x, y];
    return z.z > 1.001 ? [(p[0] - z.cx) * z.z + 0.5, (p[1] - z.cy) * z.z + 0.5] : p;
  }
  function mapBox(b) {
    const p = mapPt(b[0], b[1]), q = mapPt(b[2], b[3]);
    return [Math.min(p[0], q[0]), Math.min(p[1], q[1]), Math.max(p[0], q[0]), Math.max(p[1], q[1])];
  }
  function trackerState(t) {
    // RED corners = active motion over the trigger; YELLOW = being recorded; WHITE = observed only
    const corner = t.moving ? 'red' : t.rec ? 'yel' : 'white';
    const box = t.rec ? 'yel' : 'white';
    const label = t.moving ? (t.rec ? 'ACTIVE // REC' : 'ACTIVE') : t.rec ? 'LOGGED' : 'OBSERVED';
    return { corner, box, label };
  }
  function drawTracker(now) {
    const trk = $('trk'), tag = $('ttag'), vp = $('viewport');
    const t = S.tel;
    const W = vp.clientWidth, H = vp.clientHeight;
    const fresh = t && t.on && t.bbox;
    if (fresh) S.lastBboxAt = now;
    if (!t || !t.on || zEditing || mainCam() !== 1 || (!fresh && now - S.lastBboxAt > 1500) || !W) {   // CAM-01 data only
      if (S.trk) { trk.textContent = ''; tag.hidden = true; S.trk = null; S.tagHtml = ''; }
      return;
    }
    if (fresh) {
      const b = mapBox(t.bbox), target = [b[0] * W, b[1] * H, b[2] * W, b[3] * H];
      if (!S.trk) S.trk = target.slice();
      for (let i = 0; i < 4; i++) S.trk[i] += (target[i] - S.trk[i]) * 0.25;   // smooth between 4 Hz updates
      S.lastBox = t.bbox;
    }
    if (!S.trk || !S.lastBox) return;         // box was reset (zoom, new settings) and nothing new yet
    let [x0, y0, x1, y1] = S.trk.map(Math.round);
    if (x1 - x0 < 16) { const c = (x0 + x1) / 2; x0 = Math.round(c - 8); x1 = x0 + 16; }
    if (y1 - y0 < 16) { const c = (y0 + y1) / 2; y0 = Math.round(c - 8); y1 = y0 + 16; }
    const st = trackerState(t);
    trk.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    trk.textContent = '';
    svg('rect', { x: x0 + .5, y: y0 + .5, width: x1 - x0, height: y1 - y0, class: 'box', 'data-c': st.box,
      'stroke-dasharray': st.box === 'white' ? '2 4' : '6 3', opacity: .7 }, trk);
    const L = Math.max(6, Math.min(16, Math.round((x1 - x0) / 3), Math.round((y1 - y0) / 3)));
    svg('path', { class: 'corner', 'data-c': st.corner, d:
      'M' + x0 + ' ' + (y0 + L) + 'V' + y0 + 'H' + (x0 + L) + 'M' + (x1 - L) + ' ' + y0 + 'H' + x1 + 'V' + (y0 + L) +
      'M' + x1 + ' ' + (y1 - L) + 'V' + y1 + 'H' + (x1 - L) + 'M' + (x0 + L) + ' ' + y1 + 'H' + x0 + 'V' + (y1 - L) }, trk);
    // tag placement: right of the box, else left; clamped inside the viewport
    const tw = tag.offsetWidth || 176, th = tag.offsetHeight || 92;
    let tx = x1 + 32, side = 1;
    if (tx + tw > W - 8) { tx = x0 - 32 - tw; side = -1; }
    tx = clamp(tx, 8, Math.max(8, W - tw - 8));
    const ty = clamp(y0 - 8, 8, Math.max(8, H - th - 8));
    const ax = side > 0 ? x1 : x0, ay = y0;                       // anchor on the box
    const bx = side > 0 ? tx : tx + tw, by = ty + 8;              // anchor on the tag
    const ex = ax + side * 12;                                     // elbow
    svg('path', { class: 'link', 'data-c': st.corner, d: 'M' + (ax + .5) + ' ' + (ay + .5) + 'L' + (ex + .5) + ' ' + (by + .5) + 'H' + (bx + .5) }, trk);
    svg('rect', { class: 'node', 'data-c': st.corner, x: ax - 1.5, y: ay - 1.5, width: 3, height: 3 }, trk);
    svg('rect', { class: 'node', 'data-c': st.corner, x: bx - 1.5, y: by - 1.5, width: 3, height: 3 }, trk);
    const bb = S.lastBox;                      // the tag stays up 1.5 s after the last box
    const area = ((bb[2] - bb[0]) * (bb[3] - bb[1]) * 100);
    const html = '<div class="h"><span>TGT-01</span><span>' + st.label + '</span></div>' +
      '<div class="row2"><span>LVL</span><span>' + t.lvl.toFixed(2) + '%</span></div>' +
      '<div class="row2"><span>TRIG</span><span>' + t.trig.toFixed(2) + '%</span></div>' +
      '<div class="row2"><span>CELL</span><span>' + esc(t.cell || '----') + '</span></div>' +
      '<div class="row2"><span>AREA</span><span>' + area.toFixed(1) + '%</span></div>' +
      '<div class="row2"><span>T+</span><span>' + (t.event ? dur(t.event_s) : '--:--') + '</span></div>';
    if (html !== S.tagHtml) { tag.innerHTML = html; S.tagHtml = html; }
    tag.dataset.c = st.corner;
    tag.style.left = tx + 'px'; tag.style.top = ty + 'px';
    tag.hidden = false;
  }

  /* ---------------- SIGNAL scope (real motion energy) ---------------- */
  function pushSample(t) {
    S.sig.push({ v: t.on ? t.lvl : 0, m: !!t.moving, trig: t.trig });
    if (S.sig.length > 160) S.sig.shift();
    S.sigDirty = true;
  }
  function drawSig() {
    const cv = $('sig'), dpr = Math.min(2, window.devicePixelRatio || 1);
    const W = cv.clientWidth, H = cv.clientHeight;
    if (!W) return;
    if (cv.width !== Math.round(W * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
    const g = cv.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    g.strokeStyle = 'rgba(141,255,176,.10)'; g.lineWidth = 1;
    g.beginPath();
    for (let x = 16; x < W; x += 16) { g.moveTo(x + .5, 0); g.lineTo(x + .5, H); }
    for (let y = 16; y < H; y += 16) { g.moveTo(0, y + .5); g.lineTo(W, y + .5); }
    g.stroke();
    const n = 160, data = S.sig, trig = data.length ? data[data.length - 1].trig : (S.st ? S.st.motion_trigger : 1);
    let max = Math.max(trig * 2.5, 0.5);
    for (const s of data) max = Math.max(max, s.v * 1.15);
    const yOf = (v) => H - 4 - (v / max) * (H - 10);
    // trigger threshold
    g.setLineDash([4, 4]); g.strokeStyle = 'rgba(255,214,10,.8)';
    g.beginPath(); g.moveTo(0, Math.round(yOf(trig)) + .5); g.lineTo(W, Math.round(yOf(trig)) + .5); g.stroke();
    g.setLineDash([]);
    if (data.length > 1) {
      const step = W / (n - 1), off = n - data.length;
      g.beginPath();
      data.forEach((s, i) => { const x = (off + i) * step, y = yOf(s.v); if (i) g.lineTo(x, y); else g.moveTo(x, y); });
      g.lineTo((off + data.length - 1) * step, H); g.lineTo(off * step, H); g.closePath();
      g.fillStyle = 'rgba(141,255,176,.10)'; g.fill();
      g.beginPath();
      data.forEach((s, i) => { const x = (off + i) * step, y = yOf(s.v); if (i) g.lineTo(x, y); else g.moveTo(x, y); });
      g.strokeStyle = '#8dffb0'; g.lineWidth = 1.25; g.stroke();
      g.fillStyle = '#ff3b30';
      data.forEach((s, i) => { if (s.m) g.fillRect((off + i) * step - 1, yOf(s.v) - 1, 3, 3); });
    }
    const last = data[data.length - 1];
    $('s-lvl').textContent = 'LVL ' + (last ? last.v.toFixed(2) : '--.--') + '%';
    $('s-trig').textContent = 'TRIG ' + trig.toFixed(2) + '%';
    S.sigDirty = false;
  }

  /* ---------------- telemetry channel (SSE, 4 Hz) ---------------- */
  function setFeed(state) {
    const el = $('t-feed').parentElement;
    el.dataset.state = state;
    $('t-feed').textContent = state === 'live' ? 'LIVE' : state === 'lost' ? 'LOST' : 'INIT';
  }
  function connect() {
    if (S.es) return;
    const es = new EventSource('/api/telemetry');
    S.es = es;
    es.onmessage = (e) => {
      let t; try { t = JSON.parse(e.data); } catch (err) { return; }
      const prevOn = S.tel ? S.tel.on : null;
      S.tel = t;
      const off = t.t - Date.now();
      S.offset = S.offset == null ? off : S.offset * 0.8 + off * 0.2;
      S.recBase = { ms: t.rec_ms, at: performance.now(), rec: t.rec };
      pushSample(t);
      setFeed('live');
      $('t-fps').textContent = t.on ? t.fps.toFixed(1) : '--.-';
      if (prevOn !== null && prevOn !== t.on) refresh();       // camera switched elsewhere
      if (S.st && (S.st.recording !== t.rec || S.st.mode !== t.mode)) { S.st.recording = t.rec; S.st.mode = t.mode; renderControls(); }
      run(HOOKS.tel, t);
    };
    es.addEventListener('log', (e) => { try { const l = JSON.parse(e.data); addLogs(l); run(HOOKS.log, l); } catch (err) { /* ignore */ } });
    es.onerror = () => { setFeed('lost'); };
  }
  function disconnect() { if (S.es) { S.es.close(); S.es = null; } }

  /* ---------------- event log ---------------- */
  function addLogs(list) {
    const ol = $('log');
    if (ol.firstElementChild && ol.firstElementChild.classList.contains('dim')) ol.textContent = '';
    for (const e of list) {
      if (e.seq <= S.lastSeq) continue;
      S.lastSeq = e.seq;
      const li = document.createElement('li');
      li.innerHTML = '<span class="tm">' + clockStr(e.t * 1000).slice(0, 8) + '</span><span class="k-' + esc(e.kind) + '">' + esc(e.kind) +
        '</span><span>' + esc(e.msg) + '</span>';
      li.className = 'fresh';
      ol.prepend(li);
      setTimeout(() => li.classList.remove('fresh'), 2500);
    }
    while (ol.children.length > 60) ol.lastElementChild.remove();
  }

  /* ---------------- animation loop (paused when hidden) ---------------- */
  let raf = 0, lastFrame = 0, lastSig = 0;
  function frame(now) {
    raf = requestAnimationFrame(frame);
    if (now - lastFrame < 33) return;           // ~30 fps is plenty for text and boxes
    lastFrame = now;
    const srv = Date.now() + (S.offset || 0);
    $('t-clock').textContent = clockStr(srv);
    const rb = S.recBase, rec = rb && rb.rec;
    $('t-rectime').textContent = rec ? hms(rb.ms + (now - rb.at)) : '--:--:--.---';
    $('t-rec').dataset.state = rec ? 'rec' : 'idle';
    $('v-rec').hidden = !rec;
    $('viewport').classList.toggle('recording', !!rec);
    run(HOOKS.frame, now);            // viewer zoom moves first, the tracker is drawn on top of it
    drawTracker(now);
    if (S.sigDirty || now - lastSig > 1000) { drawSig(); lastSig = now; }
  }
  function startLoop() { if (!raf) raf = requestAnimationFrame(frame); }
  function stopLoop() { if (raf) cancelAnimationFrame(raf); raf = 0; }

  /* ---------------- status (slow fields, every 3 s) ---------------- */
  function renderControls() {
    const st = S.st; if (!st) return;
    const p = $('b-power');
    p.disabled = S.busy;
    p.textContent = st.camera_on ? 'CAM-01 OFF' : 'CAM-01 ON';       // CAM-02 has its own power (cam2.js)
    p.className = 'btn ' + (st.camera_on ? 'btn-danger' : 'btn-pri');
    $('b-snap').disabled = S.busy || !st.camera_on;
    for (const b of $('modes').children) { b.classList.toggle('on', b.dataset.mode === st.mode); b.disabled = S.busy; }
    const km = $('k-mode');
    km.textContent = { off: 'OFF', motion: 'MOTION', continuous: 'CONT' }[st.mode] || st.mode;
    if (st.alerts_paused) {                // paused by automation (someone home): recording goes on
      const w = document.createElement('span'); w.className = 'warn'; w.textContent = ' · ALERTS PAUSED';
      km.appendChild(w);
    }
  }
  function render() {
    const st = S.st; if (!st) return;
    $('t-host').textContent = (st.host || 'NODE').toUpperCase();
    $('t-node').textContent = location.host;
    const dbm = st.wifi_dbm;
    $('t-dbm').textContent = dbm == null ? '---' : dbm + 'DBM';
    const bars = dbm == null ? 0 : dbm >= -55 ? 4 : dbm >= -65 ? 3 : dbm >= -75 ? 2 : 1;
    [...$('t-bars').children].forEach((b, i) => b.classList.toggle('on', i < bars));
    $('t-temp').textContent = st.cpu_temp == null ? '--.-°C' : st.cpu_temp.toFixed(1) + '°C';
    $('t-load').textContent = st.load == null ? '-.--' : st.load.toFixed(2);
    renderControls();
    syncMain();           // a CAM-02 that appears or goes away can change what the viewport shows
    setLive(st.camera_on && !document.hidden);
    const ms = st.main_size || [0, 0];
    applyView();          // the label shows the preview size, which follows the settings
    $('v-label').textContent = 'CAM-01 · ' + ms[0] + 'X' + ms[1] + '@' + st.fps_set + (st.fov ? ' · ' + st.fov : '') + ' · ROT ' + st.rotation + (st.mirror ? ' · MIR' : '');
    $('k-state').innerHTML = st.error && !st.camera_on ? '<span class="bad">FAULT</span>' : st.camera_on ? 'ONLINE'
      : '<span class="dim">OFFLINE</span>' + (st.camera_held_off ? ' <span class="warn">· HELD OFF</span>' : '');
    $('k-state').title = st.camera_held_off ? 'Switched off by hand: schedule and presence will not switch it on. CAM-01 ON ends the hold.' : '';
    $('k-res').textContent = ms[0] + 'X' + ms[1] + ' @' + st.fps_set + (st.fov ? ' ' + st.fov : '');
    $('k-sensor').textContent = st.sensor_mode ? st.sensor_mode[0] + 'X' + st.sensor_mode[1] : '---';
    $('k-bit').textContent = st.bitrate_mbps.toFixed(1) + ' MBPS' + (st.quality ? ' · ' + st.quality.toUpperCase() : '');
    $('k-rot').textContent = st.rotation + '° / ' + (st.mirror ? 'ON' : 'OFF');
    $('k-zones').textContent = st.zones_active ? 'MASKED' : 'FULL FRAME';
    $('k-store').textContent = st.recordings + ' / ' + (st.storage_gb != null ? st.storage_gb : st.recordings_gb).toFixed(2) + ' OF ' + st.max_gb + ' GB';
    $('k-disk').textContent = st.disk_free_gb.toFixed(1) + ' GB';
    $('k-mem').textContent = st.mem_free_mb == null ? '---' : st.mem_free_mb + ' / ' + st.mem_total_mb + ' MB';
    $('k-up').textContent = upStr(st.uptime);
    $('k-last').textContent = st.last_motion ? st.last_motion.slice(5) : '---';
    $('f-policy').textContent = st.retention_days > 0 ? 'RETENTION ' + st.retention_days + 'D OR ' + st.max_gb + ' GB'
      : 'LOOP ' + st.max_gb + ' GB // OLDEST DELETED FIRST';
    if (st.error && !st.camera_on) msg('CAMERA FAULT: ' + st.error, 'bad');
    layout();
    run(HOOKS.status, st);
  }
  async function refresh() {
    try { S.st = await api('/api/status'); render(); }
    catch (e) { msg('NODE UNREACHABLE', 'bad'); setFeed('lost'); }
  }
  async function act(fn) {
    S.busy = true; renderControls();
    try { S.st = await fn(); msg(''); }
    catch (e) { msg(e.message, 'bad'); }
    S.busy = false; render(); loadLists();
  }
  $('b-power').onclick = () => act(() => api('/api/camera', { on: !S.st.camera_on }));
  $('modes').onclick = (e) => {
    const m = e.target.dataset && e.target.dataset.mode;
    if (m && S.st && (m !== S.st.mode || S.st.alerts_paused)) act(() => api('/api/mode', { mode: m }));   // the active mode too while paused: it resumes the alerts
  };
  $('b-snap').onclick = () => act(async () => { const r = await api('/api/snapshot', {}); msg('STILL SAVED ' + r.saved, 'ok'); return api('/api/status'); });

  /* ---------------- tape (today's recordings on a 24 h strip) ---------------- */
  function renderTape() {
    const track = $('tape-track');
    const d0 = new Date(); d0.setHours(0, 0, 0, 0);
    const day = d0.getTime() / 1000;
    track.textContent = '';
    let n = 0;
    for (const r of S.recs) {
      if (r.start == null || r.start + r.dur < day || r.start >= day + 86400) continue;
      const a = document.createElement('a');
      const live = S.st && S.st.recording_file === r.name;
      a.className = live ? 'live' : r.name.includes('_motion') ? 'mot' : 'cont';
      a.style.left = clamp((r.start - day) / 864, 0, 100) + '%';
      a.style.width = Math.max(0.15, r.dur / 864) + '%';
      a.title = r.name.slice(11, 19).replace(/-/g, ':') + ' · ' + dur(r.dur);
      a.onclick = () => openPlayer('/files/recordings/' + encodeURIComponent(r.name), r.name);
      track.append(a); n++;
    }
    $('tape-now').style.left = clamp((Date.now() / 1000 - day) / 864, 0, 100) + '%';
    $('tape-sub').textContent = 'TODAY // ' + n + ' CLIP' + (n === 1 ? '' : 'S');
  }

  /* ---------------- archive ---------------- */
  function actions(kind, f, live) {
    const td = document.createElement('td');
    const url = '/files/' + kind + '/' + encodeURIComponent(f.name);
    const play = document.createElement('button'); play.className = 'btn'; play.textContent = 'PLAY';
    play.onclick = () => openPlayer(url, f.name);
    const dl = document.createElement('a'); dl.href = url + '?dl=1';
    const dlb = document.createElement('button'); dlb.className = 'btn'; dlb.textContent = 'DL'; dl.append(dlb);
    td.append(play, ' ', dl);
    if (!live && kind === 'recordings') {
      // evidence: LOCK keeps the clip out of clean-up; CHK recomputes its fingerprint
      const lock = document.createElement('button'); lock.className = 'btn' + (f.locked ? ' tog on' : ''); lock.textContent = f.locked ? 'UNLOCK' : 'LOCK';
      lock.onclick = async () => {
        try { await api('/api/lock', { type: kind, name: f.name, locked: !f.locked }); S.lastRecKey = ''; loadLists(); }
        catch (e) { msg(e.message, 'bad'); }
      };
      const chk = document.createElement('button'); chk.className = 'btn'; chk.textContent = 'CHK';
      chk.title = 'Recompute the SHA-256 of this file and compare it with the sealed value';
      chk.onclick = async () => {
        chk.disabled = true; msg('VERIFYING ' + f.name + ' ...');
        try {
          const r = await api('/api/evidence/verify', { type: kind, name: f.name });
          const st = r.file.state;
          msg(f.name + ' // ' + st + (st === 'INTACT' ? ' // SHA-256 ' + r.file.sha.slice(0, 16) + '... MATCHES THE LEDGER' : '') +
            (st === 'RESEALED' ? ' // SEALED AGAIN WITH DIFFERENT CONTENT: THE ORIGINAL WAS REPLACED' : '') +
            (r.chain.ok ? '' : ' // LEDGER CHAIN BROKEN'), st === 'INTACT' && r.chain.ok ? 'ok' : 'bad');
        } catch (e) { msg(e.message, 'bad'); }
        chk.disabled = false;
      };
      td.append(' ', lock, ' ', chk);
    }
    if (!live) {
      const del = document.createElement('button'); del.className = 'btn btn-warn'; del.textContent = 'DEL';
      del.disabled = !!f.locked;
      del.onclick = async () => {
        if (!confirm('DELETE ' + f.name + '?')) return;
        try { await api('/api/delete', { type: kind, name: f.name }); S.lastRecKey = ''; loadLists(); refresh(); }
        catch (e) { msg(e.message, 'bad'); }
      };
      td.append(' ', del);
    }
    return td;
  }
  function renderRecs() {
    const key = S.recs.slice(0, S.recLimit).map((r) => r.name + (r.sha || '') + (r.locked ? 'L' : '') + (r.thumb ? 'T' : '')).join(',') +
      '|' + (S.st ? S.st.recording_file : '') + '|' + S.recLimit;
    if (key === S.lastRecKey) return;
    S.lastRecKey = key;
    const tb = $('recs'); tb.textContent = '';
    if (!S.recs.length) { tb.innerHTML = '<tr><td colspan="8" class="dim">NO RECORDINGS</td></tr>'; }
    for (const r of S.recs.slice(0, S.recLimit)) {
      const live = S.st && S.st.recording_file === r.name, mot = r.name.includes('_motion');
      const tr = document.createElement('tr'); if (live) tr.className = 'live';
      tr.innerHTML = '<td class="th">' + (r.thumb ? '<img loading="lazy" alt="" src="/files/thumbs/' + encodeURIComponent(r.name) + '.jpg">' : '') + '</td>' +
        '<td>' + r.name.slice(0, 10) + '</td><td>' + r.name.slice(11, 19).replace(/-/g, ':') + '</td>' +
        '<td class="' + (mot ? 't-mot' : 't-cont') + '">' + (live ? '● LIVE' : mot ? 'MOT' : 'CONT') + (r.name.includes('_cam2') ? ' C2' : '') + '</td>' +
        '<td>' + dur(r.dur) + '</td><td>' + size(r.size) + '</td>' +
        '<td class="seal">' + (r.locked ? '<span class="warn">LOCKED</span> ' : '') +
        (r.sha ? '<span title="SHA-256 ' + esc(r.sha) + '...">' + esc(r.sha.slice(0, 8)) + '</span>' : '<span class="dim">' + (live ? 'OPEN' : 'UNSEALED') + '</span>') + '</td>';
      tr.append(actions('recordings', r, live));
      tb.append(tr);
    }
    $('recmore').hidden = S.recs.length <= S.recLimit;
  }
  $('recmore').onclick = () => { S.recLimit += 40; renderRecs(); };
  async function loadLists() {
    try {
      S.recs = await api('/api/recordings');
      renderRecs(); renderTape();
      if (S.tab === 'tl') {
        const tls = await api('/api/timelapses'), tb = $('tls'); tb.textContent = '';
        if (!tls.length) tb.innerHTML = '<tr><td colspan="3" class="dim">NO TIMELAPSE YET</td></tr>';
        for (const f of tls) {
          const tr = document.createElement('tr');
          tr.innerHTML = '<td>' + esc(f.name.slice(10, 20)) + '</td><td>' + size(f.size) + '</td>';
          tr.append(actions('timelapse', f, false)); tb.append(tr);
        }
      }
      if (S.tab === 'stills') {
        const snaps = await api('/api/snapshots'), box = $('stills'); box.textContent = '';
        if (!snaps.length) box.innerHTML = '<span class="dim">NO STILLS</span>';
        for (const s of snaps.slice(0, 48)) {
          const a = document.createElement('a'); a.href = '/files/snapshots/' + encodeURIComponent(s.name); a.target = '_blank';
          const src = s.thumb ? '/files/thumbs/' + encodeURIComponent(s.name) + '.jpg' : a.href;   // 5MP stills list by thumbnail
          a.innerHTML = '<img loading="lazy" alt="" src="' + src + '"><span>' + esc(s.name.slice(0, 10) + ' ' + s.name.slice(11, 19).replace(/-/g, ':')) +
            (s.full ? ' · 5MP ' + size(s.size) : '') + (s.name.includes('_cam2') ? ' · CAM-02' : '') + '</span>';
          box.append(a);
        }
      }
      run(HOOKS.lists);
    } catch (e) { /* status poll reports connection problems */ }
  }
  const TABS = ['rec', 'ev', 'tl', 'stills'];
  function showTab(tab) {
    if (!TABS.includes(tab)) tab = 'rec';
    S.tab = tab;
    for (const b of $('tabs').children) b.classList.toggle('on', b.dataset.tab === tab);
    for (const t of TABS) $('tab-' + t).hidden = t !== tab;
  }
  function setTab(tab) {
    showTab(tab); savePrefs();
    loadLists();
    run(HOOKS.tab, S.tab);
  }
  $('tabs').onclick = (e) => { const t = e.target.dataset && e.target.dataset.tab; if (t) setTab(t); };

  function openPlayer(url, name) {
    $('ptitle').textContent = name;
    $('pvideo').src = url;
    $('player').showModal();
    $('pvideo').play().catch(() => {});
  }
  $('pclose').onclick = () => $('player').close();
  $('player').addEventListener('close', () => { const v = $('pvideo'); v.pause(); v.removeAttribute('src'); v.load(); });

  /* ---------------- modules ---------------- */
  const dirty = new Set();
  for (const sec of ['sec-tg', 'sec-auto', 'sec-tl']) {
    for (const ev of ['input', 'change']) $(sec).addEventListener(ev, (e) => { if (e.target.matches('input,select')) dirty.add(sec); });
  }
  const secOf = (id) => $(id).closest('details').id;
  function setIf(id, prop, val) { const el = $(id); if (!dirty.has(secOf(id)) && document.activeElement !== el) el[prop] = val; }

  function renderFeatures() {
    const f = S.feat; if (!f) return;
    const t = f.telegram, linked = t.token_set && t.chat_id;
    $('tg-sub').textContent = linked ? (t.enabled ? 'ARMED' : 'LINKED / OFF') : 'NOT LINKED';
    let s = linked ? '<span class="ok u">LINKED</span> → ' + esc(t.chat_name || t.chat_id)
      : t.token_set ? '<span class="warn u">TOKEN SAVED, LINK PENDING</span>' : '<span class="dim u">NOT LINKED</span>';
    if (t.status.last_ok) s += ' · LAST OK ' + esc(t.status.last_ok.slice(5));
    if (t.status.last_error) s += '<br><span class="warn">LAST ERROR: ' + esc(t.status.last_error) + '</span>';
    $('tg-status').innerHTML = s;
    $('tg-token').placeholder = t.token_set ? 'TOKEN STORED // LEAVE EMPTY TO KEEP' : '123456789:AA...';
    setIf('tg-enabled', 'checked', !!t.enabled);
    setIf('tg-photo', 'checked', !!t.send_photo);
    setIf('tg-clips', 'checked', !!t.send_clips);
    setIf('tg-cooldown', 'value', String(t.cooldown));
    $('tg-test').disabled = !linked;
    $('tg-forget').hidden = !t.token_set;

    const [cols, rows] = f.zone_grid;
    const ignored = f.zones ? f.zones.join('').split('').filter((x) => x === '0').length : 0;
    $('z-status').textContent = ignored ? 'MASKED ' + ignored + ' / ' + (cols * rows) + ' CELLS (RED ON FEED)' : 'FULL FRAME WATCHED';
    $('z-sub').textContent = ignored ? 'MASKED' : 'FULL';
    drawZones();

    const a = f.automation, sch = f.schedule, pr = f.presence;
    setIf('sch-enabled', 'checked', !!sch.enabled);
    setIf('sch-start', 'value', sch.start);
    setIf('sch-end', 'value', sch.end);
    setIf('pr-enabled', 'checked', !!pr.enabled);
    setIf('pr-away', 'value', String(pr.away_minutes));
    setIf('auto-disarm', 'value', f.auto.disarm_action);
    const parts = [];
    if (sch.enabled) parts.push('SCHEDULE ' + (a.schedule_active ? '<span class="ok">IN WINDOW</span>' : 'OUT OF WINDOW'));
    if (pr.enabled && pr.devices.length) parts.push('PRESENCE ' + (a.away === null ? 'PROBING' : a.away ? '<span class="warn">NOBODY HOME</span>' : '<span class="ok">HOME</span>'));
    if (a.armed_by_rules !== null && parts.length) parts.push('RULES → ' + (a.armed_by_rules ? 'ARM' : 'DISARM'));
    if (a.alerts_paused) parts.push('<span class="warn">ALERTS PAUSED</span> (RECORDING GOES ON; CAMERA MOVED / COVERED ALERTS STILL SENT)');
    if (a.camera_held_off && parts.length) parts.push('<span class="warn">CAMERA HELD OFF</span> (SWITCHED OFF BY HAND: RULES WILL NOT START IT UNTIL CAM-01 ON)');
    $('auto-status').innerHTML = parts.length ? parts.join(' · ') : '<span class="dim">AUTO-ARM INACTIVE</span>';
    if (a.error) $('auto-status').innerHTML += '<br><span class="warn">' + esc(a.error) + '</span>';
    if (a.probe_error) $('auto-status').innerHTML += '<br><span class="warn">PRESENCE CHECK FAILED: ' + esc(a.probe_error) + '</span>';
    $('auto-sub').textContent = (sch.enabled || (pr.enabled && pr.devices.length)) ? 'ACTIVE' : 'INACTIVE';
    const box = $('pr-devices'); box.textContent = '';
    if (!pr.status.length) box.innerHTML = '<span class="dim">NO DEVICES</span>';
    for (const d of pr.status) {
      const el = document.createElement('div'); el.className = 'dev';
      el.innerHTML = '<span class="nm">' + esc(d.name || 'DEVICE') + '</span>' +
        '<span class="' + (d.present ? 'st-in' : 'st-out') + '">' + (d.present ? 'HOME' : 'AWAY') + '</span>' +
        '<span class="dim">' + esc(d.mac) + (d.ip ? ' · ' + esc(d.ip) : '') + (d.last_seen ? ' · SEEN ' + esc(d.last_seen.slice(5)) : '') + '</span>';
      const del = document.createElement('button'); del.className = 'btn btn-warn'; del.textContent = 'REMOVE';
      del.onclick = () => saveFeatures({ presence: { devices: pr.devices.filter((x) => x.mac !== d.mac) } }, $('auto-status'));
      el.append(del); box.append(el);
    }

    const tl = f.timelapse;
    setIf('tl-enabled', 'checked', !!tl.enabled);
    setIf('tl-interval', 'value', String(tl.interval));
    $('tl-sub').textContent = tl.enabled ? 'RECORDING FRAMES' : 'INACTIVE';
    let ts = 'FRAMES TODAY ' + tl.status.frames_today;
    if (tl.status.building) ts += ' · BUILDING ' + tl.status.building;
    if (tl.status.last_error) ts += ' · LAST ERROR ' + tl.status.last_error;
    $('tl-status').textContent = ts;
    $('tl-build').disabled = !!tl.status.building;
  }
  async function loadFeatures() {
    try { S.feat = await api('/api/features'); renderFeatures(); } catch (e) { /* status poll reports */ }
  }
  async function saveFeatures(body, statusEl) {
    try {
      S.feat = await api('/api/features', body);
      if (statusEl) dirty.delete(secOf(statusEl.id));
      renderFeatures();
      if (statusEl) flash(statusEl, 'SAVED', true);
      return true;
    } catch (e) { if (statusEl) flash(statusEl, e.message, false); else msg(e.message, 'bad'); return false; }
  }
  $('tg-link').onclick = async () => {
    const btn = $('tg-link'); btn.disabled = true; $('tg-status').textContent = 'LINKING...';
    try {
      const r = await api('/api/telegram/link', { token: $('tg-token').value.trim() });
      S.feat = r.features; $('tg-token').value = ''; dirty.delete('sec-tg'); renderFeatures();
      flash($('tg-status'), 'LINKED TO ' + (r.chat_name || 'CHAT') + '. CONFIRMATION SENT IN TELEGRAM.', true);
    } catch (e) {
      let m = e.message;
      if (/no messages yet/.test(m)) m = 'SEND ANY MESSAGE TO THE BOT IN TELEGRAM FIRST, THEN PRESS LINK AGAIN.';
      else if (/Unauthorized|invalid bot token/.test(m)) m = 'TOKEN REJECTED. COPY THE FULL TOKEN FROM BOTFATHER.';
      flash($('tg-status'), m, false);
    }
    btn.disabled = false;
  };
  $('tg-save').onclick = () => saveFeatures({ telegram: {
    enabled: $('tg-enabled').checked, send_photo: $('tg-photo').checked, send_clips: $('tg-clips').checked,
    cooldown: Number($('tg-cooldown').value), token: $('tg-token').value.trim() || undefined } }, $('tg-status'));
  $('tg-test').onclick = async () => {
    $('tg-test').disabled = true;
    try { await api('/api/telegram/test', {}); flash($('tg-status'), 'TEST MESSAGE AND STILL SENT.', true); }
    catch (e) { flash($('tg-status'), 'SEND FAILED: ' + e.message, false); }
    $('tg-test').disabled = false;
  };
  $('tg-forget').onclick = () => { if (confirm('UNLINK TELEGRAM AND DELETE THE STORED BOT TOKEN?')) saveFeatures({ telegram: { forget: true } }, $('tg-status')); };
  $('auto-save').onclick = () => saveFeatures({
    schedule: { enabled: $('sch-enabled').checked, start: $('sch-start').value, end: $('sch-end').value },
    presence: { enabled: $('pr-enabled').checked, away_minutes: Number($('pr-away').value) },
    auto: { disarm_action: $('auto-disarm').value } }, $('auto-status'));
  $('pr-this').onclick = async () => {
    try {
      const r = await api('/api/presence/this', { name: $('pr-name').value.trim() || 'PHONE' });
      S.feat = r.features; $('pr-name').value = ''; renderFeatures();
      flash($('auto-status'), 'DEVICE ADDED ' + r.mac + '. ENABLE PRESENCE, THEN SAVE.', true);
    } catch (e) { flash($('auto-status'), e.message, false); }
  };
  $('pr-add').onclick = () => {
    const mac = $('pr-mac').value.trim(); if (!mac) return;
    const devs = S.feat.presence.devices.concat([{ mac, name: $('pr-name').value.trim() || 'DEVICE' }]);
    saveFeatures({ presence: { devices: devs } }, $('auto-status')).then((ok) => { if (ok) { $('pr-mac').value = ''; $('pr-name').value = ''; } });
  };
  $('tl-save').onclick = () => saveFeatures({ timelapse: { enabled: $('tl-enabled').checked, interval: Number($('tl-interval').value) } }, $('tl-status'));
  $('tl-build').onclick = async () => {
    try { await api('/api/timelapse/build', {}); $('tl-status').textContent = 'BUILD STARTED // APPEARS IN ARCHIVE > TIMELAPSE'; setTimeout(loadFeatures, 3000); }
    catch (e) { flash($('tl-status'), e.message, false); }
  };

  /* optics */
  let settingsOpts = null;
  function fillFps(wanted) {
    const res = $('s-res').value, fps = $('s-fps');
    const o = settingsOpts.resolution.find((r) => r.value === res);
    const max = o ? o.max_fps : 15;
    fps.textContent = '';
    for (const f of settingsOpts.fps) if (f <= max) fps.add(new Option(f + ' FPS', f));
    const pick = Math.min(Number(wanted) || max, max);
    fps.value = String(settingsOpts.fps.filter((f) => f <= pick).pop());
  }
  async function loadSettings() {
    try {
      const s = await api('/api/settings');
      settingsOpts = s.options;
      const res = $('s-res'); res.textContent = '';
      for (const o of s.options.resolution) res.add(new Option(o.label + ' // MAX ' + o.max_fps + ' FPS', o.value));
      res.value = s.current.resolution;
      fillFps(s.current.fps);
      res.onchange = () => fillFps($('s-fps').value);
      $('s-rot').value = String(s.current.rotation);
      $('s-mirror').checked = !!s.current.mirror;
      $('s-quality').value = s.current.quality || 'standard';
      $('s-preview').value = s.current.preview || 'standard';
      const cur = s.options.resolution.find((r) => r.value === s.current.resolution);
      $('o-sub').textContent = (cur ? cur.label.split(' // ')[0] : s.current.resolution.toUpperCase()) + ' @' + s.current.fps + ' · ROT ' + s.current.rotation;
    } catch (e) { msg('OPTICS UNAVAILABLE', 'bad'); }
  }
  $('s-save').onclick = async () => {
    if (!settingsOpts) return;
    const body = { resolution: $('s-res').value, fps: Number($('s-fps').value), rotation: Number($('s-rot').value), mirror: $('s-mirror').checked,
      quality: $('s-quality').value, preview: $('s-preview').value };
    $('s-note').textContent = 'APPLYING...';
    await act(() => api('/api/settings', body));
    const img = feedImg(); if (img) { img.remove(); setLive(S.st.camera_on && !document.hidden); }
    S.trk = null;
    $('s-note').innerHTML = '<span class="ok">APPLIED</span> ' + esc(S.st.resolution) + ' · ' + S.st.bitrate_mbps + ' MBPS';
    loadSettings();
  };

  /* ---------------- boot ---------------- */
  window.HUD = { S, HOOKS, $, api, svg, esc, msg, flash, clamp, dur, size, clockStr, rot, quarter, mapPt, mapBox, toStream,
    layout, stageTransform, refresh, loadLists, loadSettings, openPlayer, savePrefs, act, setLive, feedImg,
    has2, mainCam, setMain, viewClass, viewLabel,
    geo2: null,                      // cam2.js: CAM-02's picture { size, src, rot } while it is main
    editing: () => zEditing };
  applyView(); applyToggles();
  showTab(S.tab);
  refresh().then(loadLists);
  loadSettings(); loadFeatures();
  connect(); startLoop();
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
  setInterval(() => { if (!document.hidden) loadLists(); }, 15000);
  setInterval(() => { if (!document.hidden) loadFeatures(); }, 20000);
  setInterval(() => { if (!document.hidden) renderTape(); }, 60000);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { disconnect(); stopLoop(); setLive(false); }
    else { connect(); startLoop(); refresh(); loadFeatures(); }
  });
})();
