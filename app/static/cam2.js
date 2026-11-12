/* PiCam HUD: CAM-02 and the dual view. hud.js keeps CAM-01 and the shared viewport; this file
   draws CAM-02 in it when this viewer makes CAM-02 the main camera (MAIN, kept in this browser
   only, never sent to the node), and fills the side panel with the camera that is not main.
   CAM-02 is a network camera (RTSP, pan/tilt, its own motion and person detection) or a USB
   webcam (MJPEG only).

   - CAM-02 main: HIGH and MAX play the camera's own H.264 through MediaSource
     (/stream2.mp4, fragmented MP4, no work for the Pi). LOW, BALANCED, a webcam, or a browser
     without MediaSource (or one that fails on the stream) get MJPEG (/stream2.mjpg).
     Rotation, mirror, NV/MONO and the digital zoom are CSS in this browser.
   - side panel: single frames (/snapshot.jpg?src=preview, /snapshot2.jpg?src=live), the next
     one asked for once the last has arrived, instead of another stream: a browser allows only
     ~6 connections per host and the main view and telemetry already hold two. CAM-02 in HIGH
     or MAX shows its small H.264 stream there instead (making MJPEG would cost the Pi more).
     A page never holds more than one long-lived CAM-02 connection.
   - everything stops while the tab is hidden, and the side panel's picture while it is off
     screen for a while.
   Same rule as hud.js: every value comes from the node; unknown is '---'. */
'use strict';
(() => {
  const H = window.HUD;
  if (!H) return;
  const { S, HOOKS, $, api, esc, msg, clamp, dur } = H;
  const MS = window.ManagedMediaSource || window.MediaSource || null;
  const C = {
    main: null, side: null,          // players: { key, el, state, why, played, stop() }
    fail: {},                        // H.264 stream -> { why, until }: MJPEG / frames instead
    z: { z: 1, cx: 0.5, cy: 0.5 },   // CAM-02 digital zoom (display coordinates), this viewer only
    presets: null,                   // pan/tilt presets, asked for once (null = not yet)
    sideOn: true,                    // the side panel is on screen (or was, lately)
    dirty: false,                    // the CAM-02 settings form was edited, not applied yet
    geoKey: '', flagHtml: '', noMsTold: false,
  };
  const MODES = { off: 'OFF', motion: 'MOTION', continuous: 'CONT', follow: 'FOLLOW CAM-01' };
  const up = (s) => String(s == null ? '' : s).toUpperCase();
  const cam = () => (H.has2() ? S.st.cam2 : null);   // status.cam2, while there is a CAM-02
  const two = () => H.mainCam() === 2;                // CAM-02 fills the viewport
  const sideCam = () => (two() ? 1 : 2);              // the camera in the side panel
  const visible = () => !document.hidden;
  const sets = () => { const c = cam(); return (c && c.settings) || {}; };
  const rot2 = () => Number(sets().rotation) || 0;    // clockwise
  const mir2 = () => !!sets().mirror;
  const kbps = (k) => (k >= 1000 ? (k / 1000).toFixed(2) + ' MBPS' : Math.round(k) + ' KBPS');

  // CAM-02's live view as set on the node: H.264 (HIGH, MAX) or MJPEG (LOW, BALANCED, a webcam)
  function liveMode(c) {
    const name = c.settings && c.settings.live;
    const m = c.source === 'rtsp' && c.live_modes ? c.live_modes[name] : null;
    if (!m) return { name: c.source === 'usb' ? 'MJPEG' : up(name || '---'), kind: 'mjpeg', fps: c.live_fps || 5 };
    return { name: up(name), kind: m.kind, stream: m.stream, fps: m.fps || c.live_fps || 5 };
  }
  // why this browser shows MJPEG / frames instead of an H.264 stream, or null
  function failed(stream) {
    const f = C.fail[stream];
    if (f && f.until && performance.now() > f.until) { delete C.fail[stream]; return null; }
    return f || null;
  }
  const h264 = (stream) => !!MS && !failed(stream);
  const srcUrl = (c) => (liveMode(c).kind === 'h264' ? '/stream2.mp4?s=record' : '/stream2.mjpg');

  /* ---------------- fragmented MP4: init segment and codec ---------------- */
  function cat(list) {
    if (list.length === 1) return list[0];
    let n = 0; for (const u of list) n += u.length;
    const o = new Uint8Array(n);
    let i = 0; for (const u of list) { o.set(u, i); i += u.length; }
    return o;
  }
  const u32 = (u, i) => ((u[i] << 24) >>> 0) + (u[i + 1] << 16) + (u[i + 2] << 8) + u[i + 3];
  // end of the init segment (ftyp + moov), -1 while it is incomplete, -2 when this is no MP4
  function initEnd(u) {
    let i = 0;
    while (i + 8 <= u.length) {
      let n = u32(u, i);
      const type = String.fromCharCode(u[i + 4], u[i + 5], u[i + 6], u[i + 7]);
      if (n === 1) { if (i + 16 > u.length) return -1; n = u32(u, i + 8) * 4294967296 + u32(u, i + 12); }
      if (n < 8 || !/^[a-z0-9 ]{4}$/i.test(type)) return -2;
      if (i + n > u.length) return -1;
      i += n;
      if (type === 'moov') return i;
    }
    return -1;
  }
  // RFC 6381 codec from the avcC box: 'avc1.' + profile, compatibility, level (after its version byte)
  function avcCodec(u) {
    const hex = (b) => b.toString(16).padStart(2, '0').toUpperCase();
    for (let i = 4; i + 8 <= u.length; i++) {
      if (u[i] === 0x61 && u[i + 1] === 0x76 && u[i + 2] === 0x63 && u[i + 3] === 0x43 && u[i + 4] === 1) {
        return 'avc1.' + hex(u[i + 5]) + hex(u[i + 6]) + hex(u[i + 7]);
      }
    }
    return null;
  }

  /* ---------------- players: { el, state, why, played, stop() }; cb(p) on every change ---------------- */
  // single frames, the next one asked for when the last has arrived: a slow link just gets fewer
  function pollPlayer(url, everyMs, label, active, cb) {
    const img = new Image();
    img.alt = label; img.decoding = 'async';
    const p = { el: img, state: 'connecting', why: '', played: false };
    let timer = 0, fails = 0, dead = false;
    const next = (ms) => { clearTimeout(timer); timer = setTimeout(load, ms); };
    function load() {
      if (dead) return;
      if (!active()) return next(1000);
      img.src = url + (url.includes('?') ? '&' : '?') + 't=' + Date.now();
    }
    img.onload = () => {
      fails = 0;
      if (!p.played) { p.played = true; p.state = 'live'; cb(p); }
      next(everyMs());
    };
    img.onerror = () => { fails++; next(Math.min(5000, 1000 * fails)); };   // 503 while the node starts its MJPEG
    p.stop = () => { dead = true; clearTimeout(timer); img.onload = img.onerror = null; img.removeAttribute('src'); };
    load();
    return p;
  }
  function mjpegPlayer(url, label, cb) {
    const img = new Image();
    img.alt = label; img.decoding = 'async';
    const p = { el: img, state: 'live', why: '', played: false };
    let timer = 0, dead = false;
    const open = () => { if (!dead) img.src = url + '?t=' + Date.now(); };
    img.onload = () => { if (!p.played) { p.played = true; cb(p); } };
    img.onerror = () => { clearTimeout(timer); timer = setTimeout(open, 2000); };
    p.stop = () => { dead = true; clearTimeout(timer); img.onload = img.onerror = null; img.src = ''; };
    open();
    return p;
  }
  // CAM-02's H.264 as the camera sends it, fragmented MP4 through MediaSource.
  // state: connecting, live, retry (network trouble: reconnects, waiting longer each time),
  // tap (autoplay refused), failed (this browser cannot play it: the caller shows MJPEG).
  function msePlayer(url, codec0, label, cb) {
    const v = document.createElement('video');
    v.muted = true; v.defaultMuted = true; v.autoplay = true; v.playsInline = true;
    v.disableRemotePlayback = true;               // ManagedMediaSource (iOS Safari) plays only with this
    v.setAttribute('muted', ''); v.setAttribute('playsinline', ''); v.setAttribute('aria-label', label);
    const p = { el: v, state: 'connecting', why: '', played: false };
    let ms = null, sb = null, ac = null, queue = [], qlen = 0, dead = false, ran = false;
    let retryT = 0, dog = 0, tries = 0, stalls = 0, lastT = -1, lastF = -1, movedAt = 0, dataAt = 0, startAt = 0;
    const set = (state, why) => {
      why = why || '';
      if (state === p.state && why === p.why) return;
      p.state = state; p.why = why; cb(p);
    };
    const frames = () => {
      try {
        if (v.getVideoPlaybackQuality) return v.getVideoPlaybackQuality().totalVideoFrames;
        if (v.webkitDecodedFrameCount != null) return v.webkitDecodedFrameCount;
      } catch (e) { /* not available */ }
      return -1;
    };
    function teardown() {
      if (ac) { ac.abort(); ac = null; }        // stops the download on the node as well
      clearInterval(dog); dog = 0;
      queue = []; qlen = 0; sb = null;
      if (ms) { ms = null; v.removeAttribute('src'); try { v.load(); } catch (e) { /* ignore */ } }
    }
    function again(why) {
      if (dead) return;
      teardown();
      if (ran) tries = 0;                  // it was playing: try again at once; failing to start backs off
      const s = Math.min(30, 2 ** Math.min(tries++, 5));
      set('retry', why + ' // RETRY IN ' + s + ' S');
      clearTimeout(retryT); retryT = setTimeout(start, s * 1000);
    }
    function fail(why) {
      if (dead) return;
      dead = true; clearTimeout(retryT); teardown();
      set('failed', why);
    }
    function start() {
      if (dead) return;
      try { ms = new MS(); } catch (e) { fail('NO MEDIASOURCE'); return; }
      const m = ms, src = URL.createObjectURL(m);
      m.addEventListener('sourceopen', () => { URL.revokeObjectURL(src); if (ms === m) feed(m); }, { once: true });
      v.src = src;
      lastT = -1; lastF = -1; ran = false;
      movedAt = dataAt = startAt = performance.now();
      clearInterval(dog); dog = setInterval(watch, 1000);
      set('connecting');
    }
    async function feed(m) {
      const a = new AbortController();
      ac = a;
      const mine = () => ac === a && !dead;
      let r;
      try { r = await fetch(url, { signal: a.signal, cache: 'no-store' }); }
      catch (e) { if (mine()) again('NO CONNECTION'); return; }
      if (!mine()) return;
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        if (!mine()) return;
        const why = up(j.error || 'HTTP ' + r.status);
        if (r.status === 503 && /too many/i.test(j.error || '')) fail(why);     // the node's viewer limit
        else again(why);
        return;
      }
      if (!r.body || !r.body.getReader) { fail('NO STREAMING FETCH IN THIS BROWSER'); return; }
      const rd = r.body.getReader();
      let head = [], hlen = 0;
      try {
        for (;;) {
          const { done, value } = await rd.read();
          if (!mine()) return;
          if (done) { again('STREAM ENDED'); return; }
          dataAt = performance.now();
          if (sb) { push(value); continue; }
          head.push(value); hlen += value.length;
          const u = cat(head); head = [u];
          const end = initEnd(u);
          if (end === -2 || (end === -1 && hlen > (4 << 20))) { fail('NOT AN MP4 STREAM'); return; }
          if (end === -1) continue;
          const codec = avcCodec(u.subarray(0, end)) || codec0;
          const type = 'video/mp4; codecs="' + codec + '"';
          if (!codec || !MS.isTypeSupported(type)) { fail('H.264 ' + (codec || '') + ' NOT PLAYABLE HERE'); return; }
          try { sb = m.addSourceBuffer(type); } catch (e) { fail('H.264 NOT PLAYABLE HERE'); return; }
          sb.addEventListener('updateend', () => { chase(); pump(); });
          sb.addEventListener('error', () => { if (mine()) fail('DECODER ERROR'); });
          push(u);
        }
      } catch (e) { if (mine()) again('CONNECTION LOST'); }
    }
    function push(u) {
      queue.push(u); qlen += u.length;
      if (qlen > (12 << 20)) { again('FALLING BEHIND'); return; }     // this device cannot keep up
      pump();
    }
    function pump() {
      if (!sb || sb.updating || !ms || ms.readyState !== 'open') return;
      const b = sb.buffered, t = v.currentTime;
      if (b.length && t - b.start(0) > 15) {         // keep ~10 s behind the play head: bounded memory
        try { sb.remove(0, t - 10); return; } catch (e) { /* busy: next time */ }
      }
      if (!queue.length) return;
      const u = cat(queue);
      queue = []; qlen = 0;
      try { sb.appendBuffer(u); }
      catch (e) {
        if (e.name === 'QuotaExceededError' && b.length && t - b.start(0) > 2) {
          queue = [u]; qlen = u.length;
          try { sb.remove(0, t - 1); } catch (e2) { again('BUFFER FULL'); }
          return;
        }
        again(e.name === 'QuotaExceededError' ? 'BUFFER FULL' : 'APPEND FAILED');
      }
    }
    // stay near live: when more than 1.5 s behind (or outside what is buffered), jump to the end
    function chase() {
      if (!sb || !ms || ms.readyState !== 'open') return;
      const b = sb.buffered;
      if (!b.length) return;
      const end = b.end(b.length - 1), t = v.currentTime;
      let inside = false;
      for (let i = 0; i < b.length; i++) if (t >= b.start(i) - 0.05 && t <= b.end(i) + 0.1) inside = true;
      if (!inside || end - t > 1.5) { try { v.currentTime = Math.max(b.start(b.length - 1), end - 0.3); } catch (e) { /* ignore */ } }
      if (v.paused) play();
    }
    function play() {
      const pr = v.play();
      if (pr && pr.catch) pr.catch((e) => { if (!dead && e && e.name === 'NotAllowedError') set('tap', 'TAP THE PICTURE TO PLAY'); });
    }
    function watch() {
      const now = performance.now(), t = v.currentTime, f = frames();
      const moved = f >= 0 ? lastF >= 0 && f > lastF : lastT >= 0 && t !== lastT && !v.seeking;
      lastF = f; lastT = t;
      if (moved && !v.paused) {
        movedAt = now; ran = true;
        if (p.state !== 'live') { p.played = true; set('live'); }
        if (now - startAt > 10000) { tries = 0; stalls = 0; }     // steady: the next trouble retries quickly
      }
      if (p.state === 'tap' || document.hidden) return;
      if (v.paused && sb && ran) { movedAt = now; play(); }     // paused by the browser (off screen): not a stall
      // the node may wait up to 8 s for the camera's next keyframe before it answers: more time to start
      const grace = ran ? 8000 : 15000;
      if (now - dataAt > grace) { again('NO DATA FOR ' + grace / 1000 + ' S'); return; }
      if (now - movedAt > grace) {
        stalls++;
        if (stalls >= 3 && !p.played) fail('THE PICTURE DOES NOT PLAY HERE');
        else again('PICTURE STALLED');
      }
    }
    v.addEventListener('error', () => {
      if (dead || !ms) return;
      const code = v.error ? v.error.code : 0;
      if (code === 3 || code === 4) fail('DECODER ERROR'); else again('PLAYBACK ERROR');
    });
    v.addEventListener('loadedmetadata', () => cb(p));     // the picture size is known now
    v.addEventListener('timeupdate', () => {                // playing: no need to wait for the watchdog
      if (p.state === 'live' || !sb || v.paused || v.seeking || frames() === 0) return;
      ran = true; p.played = true; movedAt = performance.now();
      set('live');
    });
    p.play = play;
    p.stop = () => { dead = true; clearTimeout(retryT); teardown(); };
    if (MS) start(); else { dead = true; p.state = 'failed'; p.why = 'NO MEDIASOURCE IN THIS BROWSER'; }
    return p;
  }
  function drop(p) { if (p) { p.stop(); p.el.remove(); } }

  // the real picture size, or null while unknown; full = the recording stream (MAX) is shown
  function picSize(c, p, full) {
    const e = p && p.el;
    if (e && e.videoWidth) return [e.videoWidth, e.videoHeight];
    if (e && e.naturalWidth) return [e.naturalWidth, e.naturalHeight];
    return (full ? c.rec_size || c.size : c.size || c.rec_size) || null;
  }
  const fullMain = (c) => (C.main ? C.main.key === 'mse:record' : liveMode(c).stream === 'record');
  function geo2() {
    const c = cam(), sz = c ? picSize(c, C.main, fullMain(c)) : null;
    return { size: sz || [16, 9], src: sz, rot: rot2() };
  }
  H.geo2 = () => { const g = geo2(); C.geoKey = JSON.stringify(g); return g; };   // hud.js layout()

  function onPlayer(p) {
    if (p !== C.main && p !== C.side) return;
    if (p.state === 'failed') {
      const stream = p.key.slice(4);
      C.fail[stream] = { why: p.why, until: /TOO MANY/.test(p.why) ? performance.now() + 120000 : 0 };
      msg('CAM-02 H.264 // ' + p.why + ' // ' + (p === C.main ? 'MJPEG' : 'SINGLE FRAMES') + ' INSTEAD');
    }
    update();
  }

  /* ---------------- CAM-02 in the big viewport ---------------- */
  function mainKey(c) {
    if (!two() || !c || !c.on || !visible()) return '';
    const m = liveMode(c);
    return m.kind === 'h264' && h264(m.stream) ? 'mse:' + m.stream : 'mjpeg';
  }
  function makeMain(c, key) {
    if (key === 'mjpeg' && liveMode(c).kind === 'h264' && !MS && !C.noMsTold) {
      C.noMsTold = true;
      msg('THIS BROWSER HAS NO MEDIASOURCE // CAM-02 SHOWN AS MJPEG');
    }
    const p = key === 'mjpeg' ? mjpegPlayer('/stream2.mjpg', 'Camera 2 live feed', onPlayer)
      : msePlayer('/stream2.mp4?s=' + key.slice(4), (c.codec || {})[key.slice(4)], 'Camera 2 live feed', onPlayer);
    p.key = key;
    $('stage2').append(p.el);
    return p;
  }
  function transport(c, p) {
    const m = liveMode(c);
    if (!p || p.key === 'mjpeg') return m.kind === 'h264' ? (p ? 'MJPEG // H.264 FALLBACK' : 'H.264') : 'MJPEG';
    return 'H.264 ' + ({ connecting: '// CONNECTING', retry: '// RETRY', tap: '// TAP TO PLAY', live: 'PASS-THROUGH' }[p.state] || '');
  }
  // VIEW (hud.js) applies to the camera in the viewport: NV/MONO on CAM-02 too, never the levels fix
  function applyView2() {
    const c = cam(), p = C.main;
    if (p) p.el.className = (H.viewClass() + (mir2() ? ' mir' : '')).trim();
    if (!c || !two()) return;
    const m = liveMode(c), s = c.settings || {};
    const sz = picSize(c, p, fullMain(c));
    const fps = p && p.key === 'mjpeg' ? (c.fps > 0 ? c.fps.toFixed(1) : '---') : c.fps_set;
    $('v2-label').textContent = 'CAM-02 · ' + up(c.name || c.source).slice(0, 24) +
      (sz ? ' · ' + sz[0] + 'X' + sz[1] + (fps != null ? '@' + fps : '') : '') + ' · ' + m.name +
      (s.rotation ? ' · ROT ' + s.rotation : '') + (s.mirror ? ' · MIR' : '');
    $('v2-mode').textContent = H.viewLabel() + ' · ' + transport(c, p);
    const off = !c.on, wait = !off && !!p && p.key !== 'mjpeg' && p.state !== 'live';
    $('nosig2').hidden = !(off || wait);
    $('nosig2-sub').textContent = off ? (c.error ? 'CAM-02 FAULT' : c.power_on === false ? 'CAM-02 ' + offWhy() : 'CAM-02 OFFLINE')
      : p && p.state === 'tap' ? 'TAP TO PLAY' : 'CONNECTING // H.264';
    $('nosig2-err').textContent = off ? c.error || '' : wait ? p.why : '';
  }
  // rotation, then this viewer's digital zoom, as one transform on #stage2 (like hud.js stageTransform)
  function place2() {
    const g = geo2(), [w, h] = g.size, q = g.rot % 180 !== 0, st = $('stage2');
    st.style.width = q ? (100 * w / h).toFixed(3) + '%' : '100%';
    st.style.height = q ? (100 * h / w).toFixed(3) + '%' : '100%';
    zoom2();
  }
  function zoom2() {
    const vp = $('viewport'), z = C.z, r = rot2();
    const zoom = z.z > 1.001
      ? 'translate(' + ((0.5 - z.cx) * z.z * vp.clientWidth).toFixed(1) + 'px,' + ((0.5 - z.cy) * z.z * vp.clientHeight).toFixed(1) + 'px) scale(' + z.z.toFixed(3) + ') '
      : '';
    $('stage2').style.transform = 'translate(-50%, -50%) ' + zoom + (r ? 'rotate(' + r + 'deg)' : '');
    const zoomed = z.z > 1.001;
    $('c2-zreset').textContent = z.z.toFixed(2) + 'X';
    $('c2-zreset').disabled = !zoomed; $('c2-zout').disabled = !zoomed; $('c2-zin').disabled = z.z >= 3.999;
    $('v2-zoom').hidden = !zoomed;
    $('v2-zoom').textContent = 'D-ZOOM ' + z.z.toFixed(2) + 'X // THIS SCREEN ONLY';
    vp.classList.toggle('dz', two() && zoomed);
  }
  function setZ(z, cx, cy) {
    z = clamp(z, 1, 4);
    C.z = z <= 1.001 ? { z: 1, cx: 0.5, cy: 0.5 } : { z, cx: clamp(cx, 0.5 / z, 1 - 0.5 / z), cy: clamp(cy, 0.5 / z, 1 - 0.5 / z) };
    zoom2();
  }
  $('c2-zin').onclick = () => setZ(C.z.z * 1.25, C.z.cx, C.z.cy);
  $('c2-zout').onclick = () => setZ(C.z.z / 1.25, C.z.cx, C.z.cy);
  $('c2-zreset').onclick = () => setZ(1);
  // zoomed in: drag the picture to look around, click to centre that spot
  const vp = $('viewport');
  let drag = null;
  vp.addEventListener('pointerdown', (e) => {
    if (!two() || C.z.z <= 1.001 || e.button !== 0) return;
    drag = { x: e.clientX, y: e.clientY, cx: C.z.cx, cy: C.z.cy, moved: false };
    try { vp.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
    vp.classList.add('dragging');
  });
  vp.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const r = vp.getBoundingClientRect(), z = C.z.z, dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
    if (drag.moved) setZ(z, drag.cx - dx / r.width / z, drag.cy - dy / r.height / z);
  });
  const endDrag = (e) => {
    if (!drag) return;
    if (!drag.moved && e.type === 'pointerup') {
      const r = vp.getBoundingClientRect(), z = C.z.z;
      setZ(z, C.z.cx + ((e.clientX - r.left) / r.width - 0.5) / z, C.z.cy + ((e.clientY - r.top) / r.height - 0.5) / z);
    }
    drag = null; vp.classList.remove('dragging');
  };
  vp.addEventListener('pointerup', endDrag);
  vp.addEventListener('pointercancel', endDrag);
  vp.addEventListener('click', () => { if (two() && C.main && C.main.state === 'tap') C.main.play(); });

  /* ---------------- pan/tilt (network camera) ---------------- */
  // in order, one at a time: a stop never overtakes the nudge before it
  let chain = Promise.resolve();
  function ptz(body) { const pr = chain.catch(() => {}).then(() => api('/api/cam2/ptz', body)); chain = pr; return pr; }
  const P = { timer: 0, busy: false, held: false };
  function nudge(dir) {         // moves ~400 ms, then the node stops it by itself
    if (P.busy) return;
    P.busy = true;
    ptz({ move: dir, ms: 400, speed: 0.5 })
      .catch((e) => { stopHold(false); msg('CAM-02 PAN/TILT // ' + up(e.message), 'bad'); })
      .then(() => { P.busy = false; });
  }
  function stopHold(send) {
    clearInterval(P.timer); P.timer = 0;
    if (send && P.held) ptz({ stop: true }).catch(() => {});
    P.held = false;
  }
  for (const b of $('c2-pad').children) {
    b.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || b.disabled) return;
      e.preventDefault();
      stopHold(false);
      const dir = b.dataset.move;
      nudge(dir);
      P.timer = setInterval(() => { P.held = true; nudge(dir); }, 350);    // held: keep moving
      try { b.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
    });
    for (const t of ['pointerup', 'pointercancel', 'lostpointercapture']) b.addEventListener(t, () => { if (P.timer) stopHold(true); });
    b.addEventListener('click', (e) => { if (e.detail === 0) nudge(b.dataset.move); });    // keyboard
    b.addEventListener('contextmenu', (e) => e.preventDefault());                          // long press on a phone
  }
  async function loadPresets() {
    C.presets = [];
    try { const r = await ptz({ presets: true }); C.presets = Array.isArray(r.presets) ? r.presets : []; }
    catch (e) { C.presets = []; }
    const sel = $('c2-preset');
    sel.textContent = '';
    sel.add(new Option('PRESET', ''));
    for (const p of C.presets) sel.add(new Option(up(p.name || p.token), p.token));
    sel.hidden = !C.presets.length;
  }
  $('c2-preset').onchange = async () => {
    const sel = $('c2-preset'), token = sel.value, name = sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : token;
    sel.value = '';
    if (!token) return;
    try { await ptz({ preset: token }); msg('CAM-02 // TURNING TO ' + name, 'ok'); }
    catch (e) { msg('CAM-02 PAN/TILT // ' + up(e.message), 'bad'); }
  };

  /* ---------------- CAM-02 power: on / off on its own, or FOLLOW CAM-01 (saved on the node) ---------------- */
  // power_on = whether CAM-02 should run now; settings.power = the choice behind it
  let pwrBusy = false;
  const offWhy = () => (sets().power === 'follow' ? 'OFF // FOLLOWS CAM-01' : 'SWITCHED OFF');
  async function power2(v) {
    pwrBusy = true; powerCtl(cam());
    try {
      const r = await api('/api/cam2/settings', { power: v });
      if (S.st && r.cam2) S.st.cam2 = r.cam2;
      $('c2s-power').value = v;                 // the settings form shows it even while edited
      msg('CAM-02 POWER ' + (v === 'follow' ? 'FOLLOWS CAM-01' : up(v) + ' // WHATEVER CAM-01 DOES'), 'ok');
    } catch (e) { msg('CAM-02 // ' + up(e.message), 'bad'); }
    pwrBusy = false;
    status2();
  }
  function powerCtl(c) {
    if (!c) return;
    const set = sets().power || 'follow', run = !!c.power_on;
    for (const [b, f] of [[$('c2-power'), $('c2-follow')], [$('sd-power'), $('sd-follow')]]) {
      b.textContent = run ? 'CAM-02 OFF' : 'CAM-02 ON';
      b.classList.toggle('btn-danger', run); b.classList.toggle('btn-pri', !run);
      b.disabled = pwrBusy;
      f.classList.toggle('on', set === 'follow');
      f.disabled = pwrBusy;
    }
    $('sd-pwr-st').textContent = 'POWER ' + (set === 'follow' ? 'FOLLOWS CAM-01' : 'OWN') + ' // ' + (run ? 'ON' : 'OFF');
  }
  for (const id of ['c2-power', 'sd-power']) $(id).onclick = () => { const c = cam(); if (c) power2(c.power_on ? 'off' : 'on'); };
  for (const id of ['c2-follow', 'sd-follow']) $(id).onclick = () => { if (sets().power !== 'follow') power2('follow'); };

  /* ---------------- side panel: the camera that is not main ---------------- */
  const sideActive = () => visible() && C.sideOn;
  function sideKey() {
    const c = cam();
    if (!c || !sideActive()) return '';
    if (sideCam() === 1) return S.st.camera_on ? 'poll1' : '';
    if (!c.on) return '';
    return liveMode(c).kind === 'h264' && h264('live') ? 'mse:live' : 'poll2';
  }
  function makeSide(c, key) {
    const every2 = () => { const k = cam(); return k ? 1000 / Math.max(1, Math.min(k.live_fps || 5, liveMode(k).fps)) : 1000; };
    const p = key === 'poll1' ? pollPlayer('/snapshot.jpg?src=preview', () => 500, 'Camera 1 preview', sideActive, onSide)
      : key === 'poll2' ? pollPlayer('/snapshot2.jpg?src=live', every2, 'Camera 2 live feed', sideActive, onSide)
        : msePlayer('/stream2.mp4?s=live', (c.codec || {}).live, 'Camera 2 live feed', onPlayer);
    p.key = key;
    $('sd-pic').append(p.el);
    return p;
  }
  function onSide(p) { if (p === C.side) sideView(); }
  function sideView() {
    const c = cam();
    if (!c) return;
    const one = sideCam() === 1, st = S.st, p = C.side;
    let sz, r = 0, on, sub, label;
    const note = [];
    if (one) {
      // the preview frame comes upright and with corrected levels from the node: no CSS here
      const ls = st.live_size || null, ms = st.main_size;
      sz = ls ? (H.quarter() ? [ls[1], ls[0]] : ls) : null;
      on = !!st.camera_on;
      sub = ls ? 'PREVIEW ' + sz[0] + 'X' + sz[1] : '---';
      label = 'CAM-01' + (ms ? ' · ' + ms[0] + 'X' + ms[1] + '@' + st.fps_set : '');
      if (st.error && !on) note.push('FAULT: ' + st.error);
      $('sd-nosig-sub').textContent = st.error && !on ? 'CAM FAULT' : 'CAM OFFLINE';
    } else {
      sz = picSize(c, p, false); r = rot2(); on = !!c.on;
      sub = up(c.name || c.source).slice(0, 28);
      label = 'CAM-02' + (sz ? ' · ' + sz[0] + 'X' + sz[1] + '@' + c.fps_set : '') + (p && p.key === 'mse:live' ? ' · H.264' : '') +
        (c.format && c.format !== 'mjpeg' && c.source === 'usb' ? ' · RAW' : '');
      if (c.error && !on) note.push('FAULT: ' + c.error);
      if (c.rec_error) note.push('REC: ' + c.rec_error);
      if (on && c.record === false) note.push('LIVE ONLY // RECORDING OFF IN CONFIG');
      if (p && p.state === 'retry') note.push('H.264: ' + p.why);
      $('sd-nosig-sub').textContent = c.error && !on ? 'CAM FAULT' : c.power_on === false ? offWhy() : 'CAM OFFLINE';
    }
    $('sd-pwr').hidden = one;                   // CAM-01's own switch is CAM-01 ON/OFF in the controls
    $('sd-title').textContent = one ? 'CAM-01' : 'CAM-02';
    $('sd-sub').textContent = sub;
    $('sd-label').textContent = label;
    const wait = on && !!p && p.key === 'mse:live' && p.state !== 'live';
    if (wait) $('sd-nosig-sub').textContent = p.state === 'tap' ? 'TAP TO PLAY' : 'CONNECTING';
    $('sd-nosig').hidden = on && !wait;
    $('sd-note').textContent = up(note.join(' · '));
    $('sd-snap').disabled = !on;
    $('sd-src').href = one ? '/stream.mjpg' : srcUrl(c);
    $('sd-max').title = 'Make ' + (one ? 'CAM-01' : 'CAM-02') + ' the big view';
    // CAM-02's frames come as the camera sends them: rotation and mirror are CSS
    const [w, h] = sz || (one ? [4, 3] : [16, 9]), q = r % 180 !== 0, pic = $('sd-pic');
    $('sd-view').style.aspectRatio = q ? h + ' / ' + w : w + ' / ' + h;
    pic.style.width = q ? (100 * w / h).toFixed(3) + '%' : '100%';
    pic.style.height = q ? (100 * h / w).toFixed(3) + '%' : '100%';
    pic.style.transform = 'translate(-50%, -50%)' + (r ? ' rotate(' + r + 'deg)' : '');
    if (p) p.el.className = !one && mir2() ? 'mir' : '';
  }
  async function snap(n, btn) {
    btn.disabled = true;
    try {
      const r = await api('/api/snapshot', n === 2 ? { cam: 2 } : {});
      msg((n === 2 ? 'CAM-02 ' : '') + 'STILL SAVED ' + r.saved, 'ok');
      H.loadLists();
    } catch (e) { msg(e.message, 'bad'); }
    btn.disabled = false;
  }
  $('sd-snap').onclick = () => snap(sideCam(), $('sd-snap'));
  $('c2-snap').onclick = () => snap(2, $('c2-snap'));
  $('sd-max').onclick = () => H.setMain(sideCam());
  $('sd-view').addEventListener('click', () => { if (C.side && C.side.state === 'tap') C.side.play(); });
  if ('IntersectionObserver' in window) {
    let away = 0;
    new IntersectionObserver((es) => {
      const seen = es.some((e) => e.isIntersecting);
      clearTimeout(away);
      if (seen && !C.sideOn) { C.sideOn = true; update(); }
      else if (!seen) away = setTimeout(() => { C.sideOn = false; update(); }, 15000);   // scrolled away: let it go
    }).observe($('sd-view'));
  }

  /* ---------------- main / side choice (this viewer only: nothing goes to the node) ---------------- */
  $('mains').onclick = (e) => { const n = Number(e.target.dataset && e.target.dataset.main); if (n) H.setMain(n); };
  $('b-swap').onclick = () => H.setMain(two() ? 1 : 2);
  function segs() { for (const b of $('mains').children) b.classList.toggle('on', Number(b.dataset.main) === H.mainCam()); }

  /* ---------------- FULL: the viewport full screen, either camera ---------------- */
  const wrap = $('vwrap');
  const fsEl = () => document.fullscreenElement || document.webkitFullscreenElement || null;
  const canFs = !!(wrap.requestFullscreen || wrap.webkitRequestFullscreen);
  // an iPhone has no full screen for page elements, only for a <video> (CAM-02 in H.264)
  const fullOk = () => canFs || !!(two() && C.main && C.main.el.webkitEnterFullscreen);
  $('b-full').onclick = () => {
    if (fsEl()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
    if (wrap.requestFullscreen) {
      const pr = wrap.requestFullscreen();
      if (pr && pr.catch) pr.catch(() => msg('FULL SCREEN REFUSED BY THE BROWSER', 'bad'));
    } else if (wrap.webkitRequestFullscreen) wrap.webkitRequestFullscreen();
    else if (C.main && C.main.el.webkitEnterFullscreen) C.main.el.webkitEnterFullscreen();
  };
  for (const ev of ['fullscreenchange', 'webkitfullscreenchange']) {
    document.addEventListener(ev, () => { $('b-full').classList.toggle('on', !!fsEl()); H.layout(); });
  }

  /* ---------------- CAM-02 settings (shared by every viewer, saved on the node) ---------------- */
  for (const ev of ['input', 'change']) $('sec-cam2').addEventListener(ev, (e) => { if (e.target.matches('input,select')) C.dirty = true; });
  function renderForm(c) {
    const s = c.settings || {}, lm = c.live_modes || {}, rtsp = c.source === 'rtsp', live = $('c2s-live');
    const key = JSON.stringify(lm);
    if (live.dataset.k !== key) {
      live.textContent = '';
      for (const k in lm) live.add(new Option(k + ' // ' + up(lm[k].label) + (lm[k].cpu ? ' // CPU ' + up(lm[k].cpu) : ''), k));
      live.dataset.k = key;
    }
    const hasLive = rtsp && Object.keys(lm).length > 0;
    $('c2s-live-f').hidden = !hasLive;
    $('c2s-note').hidden = !hasLive;
    $('c2s-motion-f').hidden = !rtsp;          // a webcam has no detection of its own
    if (!C.dirty) {
      if (hasLive) live.value = s.live;
      $('c2s-rot').value = String(s.rotation || 0);
      $('c2s-mirror').checked = !!s.mirror;
      $('c2s-mode').value = s.mode || 'follow';
      $('c2s-power').value = s.power || 'follow';
      $('c2s-motion').value = s.motion || 'camera';
    }
    $('c2s-sub').textContent = (hasLive ? up(s.live) : 'USB') + ' · ROT ' + (s.rotation || 0) + (s.mirror ? ' · MIR' : '') +
      ' · REC ' + (s.mode === 'follow' ? 'FOLLOW' : MODES[s.mode] || up(s.mode)) + ' · PWR ' + up(s.power || '---');
  }
  $('c2s-save').onclick = async () => {
    const c = cam();
    if (!c) return;
    const body = { rotation: Number($('c2s-rot').value), mirror: $('c2s-mirror').checked, mode: $('c2s-mode').value, power: $('c2s-power').value };
    if (!$('c2s-live-f').hidden) body.live = $('c2s-live').value;
    if (!$('c2s-motion-f').hidden) body.motion = $('c2s-motion').value;
    const btn = $('c2s-save');
    btn.disabled = true;
    try {
      const r = await api('/api/cam2/settings', body);
      C.dirty = false;
      if (S.st && r.cam2) S.st.cam2 = r.cam2;
      msg('CAM-02 SETTINGS APPLIED', 'ok');
      status2();
      H.layout();
    } catch (e) { msg('CAM-02 // ' + up(e.message), 'bad'); }
    btn.disabled = false;
  };

  /* ---------------- TELEMETRY pane: CAM-02 rows ---------------- */
  const linkHtml = (s) => (s == null ? '---' : s > 5 ? '<span class="bad">' + s.toFixed(1) + ' S</span>' : s.toFixed(1) + ' S');
  function renderTele(c) {
    const s = c.settings || {}, m = liveMode(c);
    $('k2-state').innerHTML = c.error && !c.on ? '<span class="bad">FAULT</span>' : c.on ? 'ONLINE' : '<span class="dim">OFFLINE</span>';
    $('k2-pwr').textContent = (s.power === 'follow' ? 'FOLLOW CAM-01' : s.power ? 'OWN ' + up(s.power) : '---') + ' · ' +
      (c.power_on == null ? '---' : c.power_on ? 'NOW ON' : 'NOW OFF');
    $('k2-src').textContent = up(c.source || '---') + (c.rec_size ? ' · ' + c.rec_size[0] + 'X' + c.rec_size[1] : '');
    $('k2-live').textContent = m.name + ' · ' + (c.fps > 0 ? c.fps.toFixed(1) + ' FPS' : '---');
    $('k2-bit').textContent = c.kbps != null ? kbps(c.kbps) + (c.live_kbps ? ' · LIVE ' + kbps(c.live_kbps) : '')
      : c.source === 'usb' && c.bitrate_mbps != null ? c.bitrate_mbps.toFixed(1) + ' MBPS' : '---';
    $('k2-rec').innerHTML = esc(MODES[c.mode] || up(c.mode || '---')) + (s.mode === 'follow' ? ' (FOLLOW)' : '') + ' · ' +
      (c.recording ? '<span class="bad">REC ' + dur(c.recording_seconds) + '</span>' : 'IDLE');
    const det = !c.on ? '---' : c.person ? '<span class="warn">PERSON</span>' : c.camera_motion ? '<span class="bad">MOTION</span>'
      : 'LVL ' + Number(c.motion_level || 0).toFixed(2) + '%';
    $('k2-mot').innerHTML = esc(up(s.motion || '---')) + ' · ' + det +
      (c.events && c.events.ok === false && s.motion === 'camera' ? ' · <span class="warn">EVENTS DOWN</span>' : '');
    $('k2-mot').title = c.events && c.events.error ? 'Camera events: ' + c.events.error : '';
    $('k2-link').innerHTML = linkHtml(c.link_age_s);
    $('k2-view').textContent = c.viewers != null ? c.viewers + ' / ' + (c.max_viewers != null ? c.max_viewers : '---') + ' H.264' + (c.mjpeg_on ? ' · MJPEG ON' : '') : '---';
  }

  /* ---------------- status (3 s), telemetry (4 Hz), view, layout ---------------- */
  function controls(c) {
    const on = !!c.on;
    $('g-ptz').hidden = !c.ptz;
    for (const b of $('c2-pad').children) b.disabled = !on;
    $('c2-preset').disabled = !on;
    if (two() && c.ptz && on && C.presets === null) loadPresets();
    $('c2-snap').disabled = !on;
    $('c2-src').href = srcUrl(c);
    powerCtl(c);
    zoom2();
  }
  // bring players, labels and the layout in line with the status and this viewer's choice
  function update() {
    const c = cam();
    $('b-full').hidden = !fullOk();
    if (!c) { drop(C.main); drop(C.side); C.main = C.side = null; return; }
    // close what is no longer wanted before opening anything: never two CAM-02 streams at once
    const mk = mainKey(c), sk = sideKey();
    if (C.main && C.main.key !== mk) { drop(C.main); C.main = null; }
    if (C.side && C.side.key !== sk) { drop(C.side); C.side = null; }
    if (!C.main && mk) C.main = makeMain(c, mk);
    if (!C.side && sk) C.side = makeSide(c, sk);
    applyView2(); sideView(); controls(c);
    if (two() && JSON.stringify(geo2()) !== C.geoKey) H.layout();      // picture size or rotation changed
  }
  function status2() {
    const c = cam();
    for (const id of ['g-main', 'side', 'tele2', 'sec-cam2']) $(id).hidden = !c;
    if (c) { segs(); renderTele(c); renderForm(c); }
    update();
  }
  HOOKS.status.push(status2);
  HOOKS.main.push(() => { C.z = { z: 1, cx: 0.5, cy: 0.5 }; $('viewport').classList.remove('rec2'); C.flagHtml = ''; $('v2-flags').textContent = ''; segs(); update(); });
  HOOKS.view.push(applyView2);
  HOOKS.layout.push(() => { if (two()) place2(); });
  HOOKS.tel.push((t) => {
    const s = cam();
    if (!s) return;
    const c = t.cam2, src = sideCam() === 1 ? t : c;          // side panel: CAM-01 telemetry or CAM-02's
    if (src) {
      $('sd-rec').hidden = !src.rec;
      $('sd-lvl').textContent = src.on ? 'LVL ' + Number(src.lvl || 0).toFixed(2) + '%' + (src.fps > 0 ? ' · ' + src.fps.toFixed(1) + ' FPS' : '') : 'LVL --.--%';
      $('sd-view').classList.toggle('moving', !!(src.on && src.moving));
    }
    if (!c) return;
    $('k2-link').innerHTML = linkHtml(c.on ? c.link : s.link_age_s);
    if (!two()) return;
    $('v2-rec').hidden = !c.rec;
    $('viewport').classList.toggle('rec2', !!c.rec);
    const f = [];
    if (c.on && c.moving) f.push('<span class="mot">MOTION</span>');
    if (c.on && c.person) f.push('<span class="per">PERSON</span>');
    if (c.on ? c.link != null && c.link > 5 : s.power_on) f.push('<span class="lost">LINK LOST' + (c.on ? ' ' + Math.round(c.link) + ' S' : '') + '</span>');
    const html = f.join('');
    if (html !== C.flagHtml) { $('v2-flags').innerHTML = html; C.flagHtml = html; }
  });
  // the page drops its streams while hidden (hud.js too); the status refresh on return restarts them
  document.addEventListener('visibilitychange', () => { if (document.hidden) update(); });
  window.addEventListener('pagehide', () => { drop(C.main); drop(C.side); C.main = C.side = null; });
  $('b-full').hidden = !fullOk();
})();
