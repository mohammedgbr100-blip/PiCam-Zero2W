/* PiCam HUD, second deck: sensor readback, sensor zoom, 5MP stills, imaging controls,
   tripwires, tamper, heatmap, event search, daily report, evidence ledger.
   Same rule as hud.js: every overlay is drawn in this browser from real node data. */
'use strict';
(() => {
  const H = window.HUD;
  if (!H) return;
  const { S, HOOKS, $, api, svg, esc, msg, flash, clamp, dur, size } = H;
  const X = {
    caps: null, img: null, intel: null, istate: null, ptz: { zoom: 1, x: 0.5, y: 0.5 },
    trail: [], wireKey: '', flashWire: {}, edit: null, aim: false, stillBusy: false,
    evs: [], evHours: 24, region: null, repDay: 0, lastSeen: 0,
  };
  const pad = (n) => String(Math.floor(n)).padStart(2, '0');
  const on = () => !!(S.st && S.st.camera_on);
  const stamp = (ts) => { const d = new Date(ts * 1000); return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()); };
  function shutter(us) {
    if (!us) return '---';
    if (us >= 300000) return (us / 1e6).toFixed(us >= 1e6 ? 1 : 2) + ' S';
    return '1/' + Math.round(1e6 / us) + ' S';
  }

  /* ---------------- overlay toggles ---------------- */
  const TOGS = [['b-wires', 'wires'], ['b-heat', 'heat'], ['b-trail', 'trail'], ['b-track', 'track']];
  function applyTogs() {
    for (const [id, k] of TOGS) $(id).classList.toggle('on', !!S[k]);
    $('heat').hidden = !S.heat;
    if (!S.track) resetVz();
    if (!S.trail) X.trail = [];
    drawWires(true);
  }
  for (const [id, k] of TOGS) {
    $(id).onclick = () => { S[k] = !S[k]; H.savePrefs(); applyTogs(); if (k === 'heat' && S.heat) loadHeat(); };
  }

  /* ---------------- top bar extras, banner, sensor pane ---------------- */
  HOOKS.status.push((st) => {
    $('t-pwr').hidden = st.power_ok !== false;
    $('t-sync').hidden = st.time_synced !== false;
    $('f-ver').textContent = st.version ? 'V' + st.version : '';
    X.ptz = st.ptz || X.ptz;
    renderZoom();
    $('b-still').disabled = !st.camera_on || !!st.busy || X.stillBusy;
  });
  const BUSY = { STILL: 'CAPTURING 5MP // VIDEO PAUSED', RECONF: 'RECONFIGURING SENSOR', HEAL: 'SELF-HEAL // RESTARTING PIPELINE' };
  HOOKS.tel.push((t) => {
    const s = t.sen || {}, live = t.on && s.exp;
    $('n-exp').textContent = live ? shutter(s.exp) + (s.fd ? ' · ' + (1e6 / s.fd).toFixed(1) + ' FPS' : '') : '---';
    $('n-gain').textContent = live && s.gain ? 'X' + s.gain.toFixed(1) + (s.dgain > 1.01 ? ' · DIG X' + s.dgain.toFixed(1) : '') : '---';
    $('n-lux').textContent = live && s.lux != null ? s.lux.toFixed(s.lux < 10 ? 1 : 0) + ' LUX' + (t.lit ? ' · ' + (t.lit === 'dark' ? 'DARK' : 'LIT') : '') : '---';
    $('n-cct').textContent = live && s.cct ? s.cct + ' K' : '---';
    $('n-focus').textContent = live && s.focus != null ? String(s.focus) : '---';
    $('n-tamper').innerHTML = t.tamper ? '<span class="bad">TAMPER // ' + esc(t.tamper) + '</span>' : t.on ? 'CLEAR' : '---';
    const b = $('v-banner'), text = t.busy ? (BUSY[t.busy] || t.busy) : t.tamper ? 'TAMPER // ' + t.tamper : '';
    b.hidden = !text; b.textContent = text; b.dataset.kind = t.busy ? 'busy' : 'bad';
    $('t-gov').hidden = !t.gov; if (t.gov) $('t-govv').textContent = t.gov + ' FPS';
    if (t.zoom != null && Math.abs(t.zoom - X.ptz.zoom) > 0.005) { X.ptz.zoom = t.zoom; renderZoom(); }   // changed from another screen
    $('i-status').textContent = live ? 'NOW // ' + shutter(s.exp) + ' · GAIN X' + (s.gain || 0).toFixed(1) + (s.lux != null ? ' · ' + s.lux.toFixed(1) + ' LUX' : '') + (s.cct ? ' · ' + s.cct + ' K' : '') : 'CAMERA OFF';
    // target path (stream coordinates), only while something is over the trigger
    if (S.trail) {
      const now = performance.now();
      if (t.on && t.bbox && t.lvl >= t.trig) X.trail.push([(t.bbox[0] + t.bbox[2]) / 2, (t.bbox[1] + t.bbox[3]) / 2, now]);
      while (X.trail.length && (now - X.trail[0][2] > 12000 || X.trail.length > 48)) X.trail.shift();
    }
    drawWires(false);
  });

  /* ---------------- sensor zoom (ScalerCrop on the node: recorded, real sensor detail) ---------------- */
  function renderZoom() {
    const z = X.ptz.zoom, live = on() && !(S.st && S.st.busy);
    $('b-zreset').textContent = z.toFixed(2) + 'X';
    $('b-zin').disabled = !live || z >= 5.99;
    $('b-zout').disabled = !live || z <= 1.001;
    $('b-zreset').disabled = !live || z <= 1.001;
    $('b-aim').disabled = !live || z <= 1.001;
    if (z <= 1.001 && X.aim) setAim(false);
    const lab = $('v-zoom'), ll = S.st && S.st.lossless_zoom ? S.st.lossless_zoom : 1;
    lab.hidden = z <= 1.001;
    lab.textContent = 'Z ' + z.toFixed(2) + 'X // ' + (z <= ll + 0.005 ? 'NATIVE DETAIL' : 'UPSCALED >' + ll.toFixed(2) + 'X');
  }
  async function setPtz(p) {
    try {
      const r = await api('/api/ptz', p);
      X.ptz = r.ptz;
      if (S.st) { S.st.ptz = r.ptz; S.st.zoom = r.ptz.zoom; S.st.lossless_zoom = r.lossless; }
      S.trk = null; X.trail = [];
      renderZoom();
    } catch (e) { msg(e.message, 'bad'); }
  }
  $('b-zin').onclick = () => setPtz({ zoom: Math.min(6, Number((X.ptz.zoom * 1.25).toFixed(2))) });
  $('b-zout').onclick = () => setPtz({ zoom: Math.max(1, Number((X.ptz.zoom / 1.25).toFixed(2))) });
  $('b-zreset').onclick = () => setPtz({ reset: true });
  function setAim(v) { X.aim = v; $('b-aim').classList.toggle('on', v); $('viewport').classList.toggle('aiming', v); }
  $('b-aim').onclick = () => setAim(!X.aim);
  $('viewport').addEventListener('click', (ev) => {
    if (!X.aim || X.edit || H.editing() || H.mainCam() !== 1) return;
    const [u, v] = H.toStream(ev);
    if (u < 0 || u > 1 || v < 0 || v > 1) return;
    const z = X.ptz.zoom, cx = clamp(X.ptz.x, 0.5 / z, 1 - 0.5 / z), cy = clamp(X.ptz.y, 0.5 / z, 1 - 0.5 / z);
    setPtz({ x: clamp(cx + (u - 0.5) / z, 0, 1), y: clamp(cy + (v - 0.5) / z, 0, 1) });
  });

  /* ---------------- 5MP still ---------------- */
  $('b-still').onclick = async () => {
    X.stillBusy = true; $('b-still').disabled = true;
    msg('CAPTURING 5MP STILL // VIDEO PAUSES FOR A FEW SECONDS');
    try {
      const r = await api('/api/still', {});
      msg('5MP STILL SAVED ' + r.saved + ' // ' + size(r.size), 'ok');
    } catch (e) { msg(e.message, 'bad'); }
    X.stillBusy = false;
    H.refresh(); H.loadLists();
  };

  /* ---------------- viewer-side track zoom (CSS only, nothing changes on the node) ---------------- */
  function resetVz() { if (S.vz.z !== 1) { S.vz.z = 1; S.vz.cx = S.vz.cy = 0.5; H.stageTransform(); } }
  HOOKS.frame.push((now) => {
    if (!S.track || H.mainCam() !== 1) return;          // follows CAM-01's motion box only
    const t = S.tel, v = S.vz;
    let gz = 1, gx = 0.5, gy = 0.5;
    if (t && t.on && t.bbox && t.lvl >= t.trig && !X.edit && !H.editing()) {
      const r = H.rot(), x = (t.bbox[0] + t.bbox[2]) / 2, y = (t.bbox[1] + t.bbox[3]) / 2;
      const p = r === 90 ? [1 - y, x] : r === 180 ? [1 - x, 1 - y] : r === 270 ? [y, 1 - x] : [x, y];
      const span = Math.max(t.bbox[2] - t.bbox[0], t.bbox[3] - t.bbox[1]);
      X.goal = { z: clamp(0.55 / Math.max(span, 0.05), 1.4, 3), x: p[0], y: p[1] };
      X.lastSeen = now;
    }
    if (X.goal && now - X.lastSeen < 2500) { gz = X.goal.z; gx = X.goal.x; gy = X.goal.y; }
    const k = 0.07;
    const nz = v.z + (gz - v.z) * k;
    const nx = clamp(v.cx + (gx - v.cx) * k, 0.5 / nz, 1 - 0.5 / nz), ny = clamp(v.cy + (gy - v.cy) * k, 0.5 / nz, 1 - 0.5 / nz);
    if (Math.abs(nz - v.z) + Math.abs(nx - v.cx) + Math.abs(ny - v.cy) < 0.0008) {
      if (gz === 1 && v.z !== 1 && v.z < 1.004) resetVz();
      return;
    }
    v.z = nz; v.cx = nx; v.cy = ny;
    H.stageTransform();
  });

  /* ---------------- tripwires + trail (inside the stage: stream coordinates) ---------------- */
  function drawWires(force) {
    const el = $('wires'), st = $('stage'), W = st.offsetWidth, Hh = st.offsetHeight;
    if (!W) return;
    const lines = S.wires && X.intel ? X.intel.tripwires : [];
    const cnt = (S.tel && S.tel.tw) || (X.istate && X.istate.counters) || {};
    const now = performance.now();
    const hot = lines.map((l) => (X.flashWire[l.id] && now - X.flashWire[l.id] < 1500 ? '1' : '0')).join('');
    const key = [W, Hh, H.rot(), JSON.stringify(lines), JSON.stringify(cnt), hot, S.trail ? X.trail.length + ':' + (X.trail.length ? X.trail[X.trail.length - 1][2] : 0) : '',
      X.region && S.tab === 'ev' ? X.region.join() : ''].join('|');
    if (!force && key === X.wireKey) return;
    X.wireKey = key;
    el.setAttribute('viewBox', '0 0 ' + W + ' ' + Hh);
    el.textContent = '';
    if (X.region && S.tab === 'ev') {
      const r = X.region;
      svg('rect', { x: r[0] * W, y: r[1] * Hh, width: (r[2] - r[0]) * W, height: (r[3] - r[1]) * Hh, class: 'region' }, el);
    }
    if (S.trail && X.trail.length > 1) {
      svg('polyline', { points: X.trail.map((p) => (p[0] * W).toFixed(1) + ',' + (p[1] * Hh).toFixed(1)).join(' '), class: 'trail' }, el);
      for (const p of X.trail) svg('rect', { x: p[0] * W - 1.5, y: p[1] * Hh - 1.5, width: 3, height: 3, class: 'trailpt' }, el);
    }
    lines.forEach((ln, i) => {
      const ax = ln.a[0] * W, ay = ln.a[1] * Hh, bx = ln.b[0] * W, by = ln.b[1] * Hh;
      const cls = hot[i] === '1' ? ' hot' : '';
      svg('line', { x1: ax, y1: ay, x2: bx, y2: by, class: 'wire' + cls }, el);
      for (const [x, y] of [[ax, ay], [bx, by]]) svg('rect', { x: x - 3, y: y - 3, width: 6, height: 6, class: 'wend' + cls }, el);
      // IN = from the positive side of A->B to the negative side: along the normal (dy, -dx)
      const dx = bx - ax, dy = by - ay, L = Math.hypot(dx, dy) || 1, nx = dy / L, ny = -dx / L;
      const mx = (ax + bx) / 2, my = (ay + by) / 2, ex = mx + nx * 26, ey = my + ny * 26;
      svg('path', { class: 'warrow' + cls, d: 'M' + (mx - nx * 8) + ' ' + (my - ny * 8) + 'L' + ex + ' ' + ey +
        'M' + ex + ' ' + ey + 'L' + (ex - nx * 8 + ny * 5) + ' ' + (ey - ny * 8 - nx * 5) +
        'M' + ex + ' ' + ey + 'L' + (ex - nx * 8 - ny * 5) + ' ' + (ey - ny * 8 + nx * 5) }, el);
      const c = cnt[ln.id] || { in: 0, out: 0 };
      const lx = mx - nx * 22, ly = my - ny * 22;
      const tx = svg('text', { x: lx, y: ly, class: 'wlabel' + cls, 'text-anchor': 'middle', 'dominant-baseline': 'middle',
        transform: 'rotate(' + (-H.rot()) + ' ' + lx + ' ' + ly + ')' }, el);
      tx.textContent = ln.name + ' // IN ' + c.in + ' · OUT ' + c.out;
    });
  }
  HOOKS.layout.push(() => drawWires(true));
  // CAM-02 took the viewport: CAM-01's aim, editors, track zoom and trail stop (they come back with CAM-01)
  HOOKS.main.push((m) => {
    if (m === 1) return;
    setAim(false); resetVz(); X.trail = []; X.goal = null;
    if (X.edit) stopEdit();
  });
  HOOKS.log.push((list) => {
    for (const e of list) {
      if (e.kind !== 'TRIPWIRE' || !X.intel || Date.now() / 1000 - e.t > 5) continue;
      const ln = X.intel.tripwires.find((l) => e.msg.startsWith(l.name + ' '));
      if (ln) { X.flashWire[ln.id] = performance.now(); setTimeout(() => drawWires(true), 1600); }
    }
    drawWires(true);
  });

  /* ---------------- on-feed editor: draw a tripwire, or drag a search region ---------------- */
  const ed = $('edit');
  function startEdit(mode, text) {
    if (H.mainCam() !== 1) H.setMain(1);              // tripwires and regions are drawn on CAM-01's picture
    X.edit = { mode, p0: null, p1: null };
    const st = $('stage');
    ed.setAttribute('viewBox', '0 0 ' + st.offsetWidth + ' ' + st.offsetHeight);
    ed.textContent = ''; ed.removeAttribute('hidden');     // SVG elements have no .hidden property
    $('editbar-text').textContent = text; $('editbar').hidden = false;
    setAim(false);
    $('viewport').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  function stopEdit() { X.edit = null; ed.setAttribute('hidden', ''); ed.textContent = ''; $('editbar').hidden = true; }
  $('edit-cancel').onclick = stopEdit;
  const pt = (ev) => H.toStream(ev).map((v) => clamp(v, 0, 1));
  function drawEdit() {
    const e = X.edit, st = $('stage'), W = st.offsetWidth, Hh = st.offsetHeight;
    ed.textContent = '';
    if (!e || !e.p0 || !e.p1) return;
    if (e.mode === 'wire') {
      svg('line', { x1: e.p0[0] * W, y1: e.p0[1] * Hh, x2: e.p1[0] * W, y2: e.p1[1] * Hh, class: 'wire hot' }, ed);
    } else {
      svg('rect', { x: Math.min(e.p0[0], e.p1[0]) * W, y: Math.min(e.p0[1], e.p1[1]) * Hh,
        width: Math.abs(e.p1[0] - e.p0[0]) * W, height: Math.abs(e.p1[1] - e.p0[1]) * Hh, class: 'region' }, ed);
    }
  }
  ed.addEventListener('pointerdown', (ev) => { if (!X.edit) return; X.edit.p0 = X.edit.p1 = pt(ev); ed.setPointerCapture(ev.pointerId); ev.preventDefault(); });
  ed.addEventListener('pointermove', (ev) => { if (X.edit && X.edit.p0) { X.edit.p1 = pt(ev); drawEdit(); } });
  ed.addEventListener('pointerup', async (ev) => {
    const e = X.edit; if (!e || !e.p0) return;
    e.p1 = pt(ev);
    const a = e.p0, b = e.p1;
    if (Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1]) < 0.06) { e.p0 = e.p1 = null; drawEdit(); msg('TOO SHORT // DRAG FURTHER', 'bad'); return; }
    stopEdit();
    if (e.mode === 'wire') {
      const lines = X.intel.tripwires.slice();
      let n = 1; while (lines.some((l) => l.id === 'L' + n)) n++;
      lines.push({ id: 'L' + n, name: 'LINE ' + n, a, b, alert: 'both' });
      if (await saveIntel({ tripwires: lines })) msg('TRIPWIRE LINE ' + n + ' ARMED // RENAME OR FLIP IT UNDER MODULES > SENTINEL', 'ok');
    } else {
      X.region = [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])];
      renderEvents(); drawWires(true);
      $('tab-ev').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  });
  ed.addEventListener('pointercancel', () => { if (X.edit) { X.edit.p0 = X.edit.p1 = null; drawEdit(); } });

  /* ---------------- sentinel module ---------------- */
  const snDirty = { v: false };
  for (const ev of ['input', 'change']) $('sec-sentinel').addEventListener(ev, (e) => { if (e.target.closest('.form')) snDirty.v = true; });
  async function saveIntel(body) {
    try {
      const r = await api('/api/intel', body);
      X.intel = r.config; X.istate = r.state;
      renderSentinel(); renderReportForm(); drawWires(true);
      return true;
    } catch (e) { msg(e.message, 'bad'); return false; }
  }
  function renderSentinel() {
    const c = X.intel, st = X.istate; if (!c || !st) return;
    const s = st.stats || {};
    const parts = [];
    if (s.scene_match != null) parts.push('SCENE MATCH ' + s.scene_match + '%');
    if (s.focus_pct != null) parts.push('SHARPNESS ' + s.focus_pct + '% OF NORMAL');
    if (st.lights) parts.push('LIGHTS ' + (st.lights === 'dark' ? 'OFF' : 'ON'));
    parts.push(st.tamper ? '<span class="bad">TAMPER // ' + esc(st.tamper) + '</span>' : 'TAMPER CLEAR');
    $('sn-status').innerHTML = parts.join(' · ');
    $('n-scene').textContent = on() && s.scene_match != null ? 'MATCH ' + s.scene_match + '%' + (s.focus_pct != null ? ' · SHARP ' + s.focus_pct + '%' : '') : '---';
    const guards = ['moved', 'obstructed', 'blind'].filter((k) => c.tamper[k]).length;
    $('sn-sub').textContent = c.tripwires.length + ' WIRE' + (c.tripwires.length === 1 ? '' : 'S') + ' · ' + guards + ' GUARD' + (guards === 1 ? '' : 'S') + (c.loiter_s ? ' · LOITER ' + c.loiter_s + 'S' : '');
    if (!snDirty.v) {
      $('sn-moved').checked = !!c.tamper.moved; $('sn-obstructed').checked = !!c.tamper.obstructed;
      $('sn-blind').checked = !!c.tamper.blind; $('sn-lights').checked = !!c.lights_log;
      $('sn-loiter').value = String(c.loiter_s);
    }
    $('sn-draw').disabled = c.tripwires.length >= 4;
    const box = $('sn-wires');
    if (box.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;   // do not rebuild while typing
    box.textContent = '';
    if (!c.tripwires.length) box.innerHTML = '<span class="dim">NO TRIPWIRES</span>';
    c.tripwires.forEach((ln, i) => {
      const cnt = st.counters[ln.id] || { in: 0, out: 0 };
      const row = document.createElement('div'); row.className = 'dev';
      const name = document.createElement('input'); name.type = 'text'; name.value = ln.name; name.maxLength = 16; name.spellcheck = false; name.className = 'wname';
      const edit = (patch) => saveIntel({ tripwires: c.tripwires.map((l, j) => (j === i ? Object.assign({}, l, patch) : l)) });
      name.onchange = () => edit({ name: name.value });
      const info = document.createElement('span'); info.className = 'st-in'; info.textContent = 'IN ' + cnt.in + ' · OUT ' + cnt.out;
      const sel = document.createElement('select');
      for (const [v, t] of [['both', 'ALERT BOTH WAYS'], ['in', 'ALERT ON IN'], ['out', 'ALERT ON OUT'], ['none', 'COUNT ONLY']]) sel.add(new Option(t, v));
      sel.value = ln.alert; sel.onchange = () => edit({ alert: sel.value });
      const flip = document.createElement('button'); flip.className = 'btn'; flip.textContent = 'FLIP IN/OUT';
      flip.onclick = () => edit({ a: ln.b, b: ln.a });
      const del = document.createElement('button'); del.className = 'btn btn-warn'; del.textContent = 'REMOVE';
      del.onclick = () => saveIntel({ tripwires: c.tripwires.filter((_, j) => j !== i) });
      row.append(name, info, sel, flip, del); box.append(row);
    });
  }
  async function loadIntel() {
    try { const r = await api('/api/intel'); X.intel = r.config; X.istate = r.state; renderSentinel(); renderReportForm(); drawWires(false); }
    catch (e) { /* status poll reports connection problems */ }
  }
  $('sn-draw').onclick = () => { if (X.intel) startEdit('wire', 'TRIPWIRE // PRESS ON THE FEED AT ONE END OF THE LINE, DRAG TO THE OTHER END, RELEASE. THE ARROW SHOWS THE "IN" SIDE.'); };
  $('sn-save').onclick = async () => {
    const ok = await saveIntel({ tamper: { moved: $('sn-moved').checked, obstructed: $('sn-obstructed').checked, blind: $('sn-blind').checked },
      lights_log: $('sn-lights').checked, loiter_s: Number($('sn-loiter').value) });
    if (ok) { snDirty.v = false; msg('SENTINEL SAVED', 'ok'); renderSentinel(); }
  };
  async function intelReset(what, text) {
    try { const r = await api('/api/intel/reset', { what }); X.istate = r.state; renderSentinel(); drawWires(true); msg(text, 'ok'); }
    catch (e) { msg(e.message, 'bad'); }
  }
  $('sn-resetc').onclick = () => { if (confirm('RESET ALL TRIPWIRE COUNTERS TO ZERO?')) intelReset('counters', 'COUNTERS RESET'); };
  $('sn-ack').onclick = () => intelReset('tamper', 'TAMPER STATE CLEARED // SCENE REFERENCE REBUILT');

  /* ---------------- heatmap overlay ---------------- */
  async function loadHeat() {
    try {
      const h = await api('/api/heatmap'), cv = $('heat');
      if (cv.width !== h.cols) { cv.width = h.cols; cv.height = h.rows; }
      const g = cv.getContext('2d'), im = g.createImageData(h.cols, h.rows);
      h.data.forEach((v, i) => {
        if (!v) return;
        const f = v / 255;
        im.data[i * 4] = 255; im.data[i * 4 + 1] = Math.round(214 - 155 * f); im.data[i * 4 + 2] = Math.round(10 + 38 * f);
        im.data[i * 4 + 3] = Math.round(255 * (0.18 + 0.52 * f));
      });
      g.putImageData(im, 0, 0);
    } catch (e) { /* ignore */ }
  }

  /* ---------------- events tab: review + region search ---------------- */
  function cellHit(hex, r) {
    if (!r) return true;
    const cols = 16, rows = 12;
    const c0 = clamp(Math.floor(r[0] * cols), 0, cols - 1), c1 = clamp(Math.ceil(r[2] * cols) - 1, 0, cols - 1);
    const r0 = clamp(Math.floor(r[1] * rows), 0, rows - 1), r1 = clamp(Math.ceil(r[3] * rows) - 1, 0, rows - 1);
    for (let y = r0; y <= r1; y++) for (let x = c0; x <= c1; x++) {
      const i = y * cols + x, byte = parseInt(hex.substr((i >> 3) * 2, 2), 16);
      if (byte & (0x80 >> (i & 7))) return true;
    }
    return false;
  }
  function renderEvents() {
    const box = $('events'), objOnly = $('ev-objects').checked;
    const names = {}; if (X.intel) for (const l of X.intel.tripwires) names[l.id] = l.name;
    const have = new Set(S.recs.map((r) => r.name));
    const list = X.evs.filter((e) => (!objOnly || !e.global) && cellHit(e.cells || '', X.region)).reverse();
    $('ev-clear').hidden = !X.region;
    $('ev-count').textContent = list.length + ' OF ' + X.evs.length + ' EVENT' + (X.evs.length === 1 ? '' : 'S') + (X.region ? ' // PASSED THROUGH THE MARKED REGION' : '');
    box.textContent = '';
    if (!list.length) { box.innerHTML = '<span class="dim">' + (X.evs.length ? 'NO EVENT MATCHES' : 'NO EVENTS INDEXED YET // EVENTS ARE INDEXED WHILE ARMED (MOTION OR CONT)') + '</span>'; return; }
    for (const e of list.slice(0, 120)) {
      const a = document.createElement('a'); a.className = 'evc' + (e.global ? ' glob' : '');
      const tags = (e.tw || []).map((x) => esc(names[x[0]] || x[0]) + ' ' + x[1].toUpperCase());
      if (e.global) tags.push('LIGHT CHANGE');
      a.innerHTML = (e.thumb ? '<img loading="lazy" alt="" src="/files/thumbs/' + encodeURIComponent(e.id) + '.jpg">' : '<i class="noth">NO IMAGE</i>') +
        '<span class="t">' + stamp(e.t0) + '</span><span>' + dur(e.dur) + ' · PEAK ' + e.peak.toFixed(1) + '%</span>' +
        (tags.length ? '<span class="tg">' + tags.join(' · ') + '</span>' : '') +
        '<span class="' + (e.clip && have.has(e.clip) ? 'ok' : 'dim') + '">' + (e.clip && have.has(e.clip) ? '▶ CLIP' : e.clip ? 'CLIP EXPIRED' : 'NO CLIP') + '</span>';
      a.onclick = () => {
        if (!(e.clip && have.has(e.clip))) { msg(e.clip ? 'THE CLIP OF THIS EVENT IS NO LONGER ON DISK' : 'NOTHING WAS RECORDED FOR THIS EVENT', 'bad'); return; }
        const rec = S.recs.find((r) => r.name === e.clip);
        H.openPlayer('/files/recordings/' + encodeURIComponent(e.clip), e.clip + ' // EVENT ' + stamp(e.t0));
        const off = rec && rec.start != null ? e.t0 - rec.start - 3 : 0;
        if (off > 1) $('pvideo').addEventListener('loadedmetadata', () => { $('pvideo').currentTime = off; }, { once: true });
      };
      box.append(a);
    }
  }
  async function loadEvents() {
    try {
      X.evs = await api('/api/intel/events?limit=2000&since=' + Math.floor(Date.now() / 1000 - X.evHours * 3600));
      renderEvents();
    } catch (e) { /* ignore */ }
  }
  $('ev-range').onclick = (e) => {
    const h = e.target.dataset && Number(e.target.dataset.h); if (!h) return;
    X.evHours = h; for (const b of $('ev-range').children) b.classList.toggle('on', Number(b.dataset.h) === h);
    loadEvents();
  };
  $('ev-objects').onchange = renderEvents;
  $('ev-region').onclick = () => { if (on()) startEdit('region', 'REGION SEARCH // DRAG A BOX ON THE FEED. EVENTS THAT PASSED THROUGH IT WILL BE LISTED.'); else msg('TURN THE CAMERA ON TO MARK A REGION', 'bad'); };
  $('ev-clear').onclick = () => { X.region = null; renderEvents(); drawWires(true); };
  HOOKS.tab.push((tab) => { if (tab === 'ev') loadEvents(); drawWires(true); });
  HOOKS.lists.push(() => { if (S.tab === 'ev') renderEvents(); });

  /* ---------------- daily report ---------------- */
  function dayStr(off) {
    const base = S.st && S.st.time ? new Date(S.st.time.replace(' ', 'T')) : new Date();     // the node's own date
    base.setDate(base.getDate() - off);
    return base.getFullYear() + '-' + pad(base.getMonth() + 1) + '-' + pad(base.getDate());
  }
  function renderReportForm() {
    const r = X.intel && X.intel.report; if (!r) return;
    if (document.activeElement !== $('rp-time')) $('rp-time').value = r.time;
    $('rp-enabled').checked = !!r.enabled;
  }
  async function loadReport() {
    try {
      const r = await api('/api/report?day=' + dayStr(X.repDay));
      const hm = (ts) => (ts ? stamp(ts).slice(6, 11) : '--:--');
      const rows = [['DAY', r.label], ['EVENTS', r.events + ' (' + r.object_events + ' OBJECT · ' + r.light_events + ' LIGHT)'],
        ['MOTION TIME', dur(r.motion_s)], ['LONGEST', dur(r.longest_s)],
        ['FIRST / LAST', hm(r.first) + ' / ' + hm(r.last)], ['PEAK HOUR', r.peak_hour == null ? '---' : pad(r.peak_hour) + ':00'],
        ['BUSIEST CELL', r.hot_cell || '---']];
      for (const id in r.tripwires) rows.push(['WIRE ' + (r.tripwire_names[id] || id), 'IN ' + (r.tripwires[id].in || 0) + ' · OUT ' + (r.tripwires[id].out || 0)]);
      rows.push(['LEDGER', r.evidence.records + ' ENTRIES · HEAD ' + r.evidence.head.slice(0, 12)]);
      $('rp-kv').innerHTML = rows.map(([k, v]) => '<dt>' + esc(k) + '</dt><dd>' + esc(v) + '</dd>').join('');
      const max = Math.max(1, ...r.by_hour), bars = $('rp-bars'); bars.textContent = '';
      r.by_hour.forEach((n, h) => {
        const b = document.createElement('i'); b.style.height = (n ? Math.max(6, n / max * 100) : 0) + '%';
        b.title = pad(h) + ':00 // ' + n + ' EVENT' + (n === 1 ? '' : 'S'); if (h === r.peak_hour && n) b.className = 'pk';
        bars.append(b);
      });
      $('rp-sub').textContent = r.events + ' EVENT' + (r.events === 1 ? '' : 'S') + ' ' + (X.repDay ? 'YESTERDAY' : 'TODAY');
    } catch (e) { /* ignore */ }
  }
  $('rp-day').onclick = (e) => {
    const d = e.target.dataset && e.target.dataset.d; if (d == null) return;
    X.repDay = Number(d); for (const b of $('rp-day').children) b.classList.toggle('on', b.dataset.d === d);
    loadReport();
  };
  $('rp-heat-reset').onclick = async () => { if (confirm("CLEAR TODAY'S HEATMAP?")) { await intelReset('heatmap', 'HEATMAP CLEARED'); loadHeat(); } };
  $('rp-save').onclick = async () => { if (await saveIntel({ report: { enabled: $('rp-enabled').checked, time: $('rp-time').value } })) flash($('rp-note'), 'SAVED', true); };
  $('rp-send').onclick = async () => {
    try { await api('/api/report/send', {}); flash($('rp-note'), 'DIGEST QUEUED FOR TELEGRAM', true); }
    catch (e) { flash($('rp-note'), e.message, false); }
  };
  $('sec-report').addEventListener('toggle', () => { if ($('sec-report').open) loadReport(); });

  /* ---------------- evidence ledger ---------------- */
  async function loadEvidence() {
    try {
      const s = await api('/api/evidence');
      $('ev-sub').textContent = s.sealed + ' SEALED · ' + s.locked + ' LOCKED';
      if (!$('evd-status').dataset.hold) {
        $('evd-status').innerHTML = 'LEDGER ' + s.records + ' ENTRIES · ' + s.sealed + ' FILES SEALED · ' + s.locked + ' LOCKED<br>HEAD ' + esc(s.head) +
          (s.damaged_line ? '<br><span class="warn">UNREADABLE LEDGER LINE ' + s.damaged_line + '</span>' : '');
      }
    } catch (e) { /* ignore */ }
  }
  $('evd-verify').onclick = async () => {
    const b = $('evd-verify'), el = $('evd-status'); b.disabled = true; el.textContent = 'VERIFYING...';
    try {
      const c = (await api('/api/evidence/verify', {})).chain;
      el.dataset.hold = '1'; setTimeout(() => { delete el.dataset.hold; }, 20000);
      el.innerHTML = c.ok
        ? '<span class="ok u">CHAIN INTACT</span> // ' + c.records + ' ENTRIES' + (c.first ? ' // ' + stamp(c.first) + ' → ' + stamp(c.last) : '') +
          (c.torn_lines && c.torn_lines.length ? ' // UNREADABLE LINE' + (c.torn_lines.length > 1 ? 'S ' : ' ') + c.torn_lines.map((n) => esc(n)).join(', ') + ' (THE NEXT RECORD LINKS OVER IT: NO RECORD MISSING)' : '') +
          '<br>HEAD ' + esc(c.head)
        : '<span class="bad u">CHAIN BROKEN</span>' +
          (c.breaks && c.breaks.length ? ' AT LEDGER LINE' + (c.breaks.length > 1 ? 'S ' : ' ') + c.breaks.map((b) => esc(b.line)).join(', ') : '') +
          (c.problems && c.problems.length ? ' // ' + c.problems.map((p) => esc(p).toUpperCase()).join(' // ') : '') +
          ' // ' + esc(c.records) + ' ENTRIES READ';
    } catch (e) { flash(el, e.message, false); }
    b.disabled = false;
  };
  HOOKS.lists.push(loadEvidence);

  /* ---------------- imaging module ---------------- */
  const RANGES = ['ev', 'gain', 'awb_r', 'awb_b', 'brightness', 'contrast', 'saturation', 'sharpness'];
  const SELECTS = ['exposure', 'lowlight', 'ae_mode', 'metering', 'flicker', 'shutter_us', 'awb', 'denoise'];
  const SHUTTERS = [500, 1000, 2000, 4000, 8000, 16666, 33333, 66666, 125000, 250000, 500000, 1000000, 2000000, 3000000];
  let imgTimer = 0;
  const imgPending = {};
  function buildImaging() {
    const c = X.caps.imaging;
    for (const k of RANGES) { const el = $('i-' + k), r = c.ranges[k]; el.min = r[0]; el.max = r[1]; el.step = r[2]; }
    const sh = $('i-shutter_us'); sh.textContent = '';
    for (const us of SHUTTERS) sh.add(new Option(shutter(us), us));
    const awb = $('i-awb'); awb.textContent = '';
    for (const m of c.choices.awb) awb.add(new Option(m.toUpperCase(), m));
    const box = $('i-presets'); box.textContent = '';
    for (const name in c.presets) {
      const b = document.createElement('button'); b.className = 'btn'; b.textContent = name;
      b.onclick = async () => {
        try { X.img = (await api('/api/imaging', { preset: name })).current; renderImaging(true); msg('IMAGING PROFILE ' + name + ' APPLIED', 'ok'); }
        catch (e) { msg(e.message, 'bad'); }
      };
      box.append(b);
    }
    const send = (k, v) => {
      imgPending[k] = v; clearTimeout(imgTimer);
      imgTimer = setTimeout(async () => {
        const body = Object.assign({}, imgPending); for (const key in imgPending) delete imgPending[key];
        try { X.img = (await api('/api/imaging', body)).current; renderImaging(false); }
        catch (e) { msg(e.message, 'bad'); loadImaging(); }
      }, 220);
    };
    for (const k of RANGES) $('i-' + k).oninput = () => { $('i-' + k + '-v').textContent = Number($('i-' + k).value).toFixed(2); send(k, Number($('i-' + k).value)); };
    for (const k of SELECTS) $('i-' + k).onchange = () => send(k, k === 'lowlight' || k === 'shutter_us' ? Number($('i-' + k).value) : $('i-' + k).value);
  }
  function renderImaging(all) {
    const im = X.img; if (!im || !X.caps) return;
    const fps = S.st ? S.st.fps_set : 15, ll = $('i-lowlight'), was = ll.value;
    ll.textContent = '';
    for (const f of X.caps.imaging.choices.lowlight) ll.add(new Option(f === 1 ? 'OFF' : f + 'X // SHUTTER UP TO ' + shutter(Math.min(3e6, f * 1e6 / fps)), f));
    ll.value = was;
    for (const k of SELECTS) { const el = $('i-' + k); if (all || document.activeElement !== el) el.value = String(im[k]); }
    if (!SHUTTERS.includes(im.shutter_us)) { const sh = $('i-shutter_us'); sh.add(new Option(shutter(im.shutter_us), im.shutter_us)); sh.value = String(im.shutter_us); }
    for (const k of RANGES) {
      const el = $('i-' + k);
      if (all || document.activeElement !== el) el.value = im[k];
      $('i-' + k + '-v').textContent = Number(im[k]).toFixed(2);
    }
    const manual = im.exposure === 'manual', mwb = im.awb === 'manual';
    for (const k of ['shutter_us', 'gain']) $('i-' + k).disabled = !manual;
    for (const k of ['lowlight', 'ae_mode', 'metering', 'flicker', 'ev']) $('i-' + k).disabled = manual;
    $('i-ae_mode').disabled = manual || im.lowlight > 1;
    for (const k of ['awb_r', 'awb_b']) $('i-' + k).disabled = !mwb;
    $('i-sub').textContent = (manual ? 'MANUAL ' + shutter(im.shutter_us) + ' X' + Number(im.gain).toFixed(1) : 'AUTO' + (im.lowlight > 1 ? ' · LOW LIGHT ' + im.lowlight + 'X' : '')) +
      (im.flicker !== 'off' ? ' · ' + im.flicker + 'HZ' : '') + (mwb ? ' · WB MANUAL' : im.awb !== 'auto' ? ' · WB ' + im.awb.toUpperCase() : '');
  }
  async function loadImaging() {
    try { X.img = (await api('/api/imaging')).current; renderImaging(false); } catch (e) { /* ignore */ }
  }

  /* ---------------- boot ---------------- */
  applyTogs();
  (async () => {
    try { X.caps = await api('/api/capabilities'); buildImaging(); } catch (e) { msg('CAPABILITIES UNAVAILABLE', 'bad'); }
    loadImaging(); loadIntel(); loadEvidence();
    if (S.heat) loadHeat();
    if (S.tab === 'ev') loadEvents();
  })();
  const vis = (fn) => () => { if (!document.hidden) fn(); };
  setInterval(vis(loadIntel), 8000);
  setInterval(vis(() => { if (S.heat) loadHeat(); }), 20000);
  setInterval(vis(() => { if (S.tab === 'ev') loadEvents(); }), 30000);
  setInterval(vis(() => { if ($('sec-report').open) loadReport(); }), 60000);
  setInterval(vis(() => { if ($('sec-img').open) loadImaging(); }), 15000);
})();
