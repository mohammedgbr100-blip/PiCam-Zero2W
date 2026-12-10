#!/usr/bin/env python3
"""PiCam: surveillance camera service for Raspberry Pi (Picamera2).

What it does
- Live view: hardware MJPEG of the low-res stream at /stream.mjpg
- Recording: hardware H.264 of the main stream into fragmented MP4 files,
  either continuously (rotating segments) or only when motion is detected
  (with a few seconds of pre-roll from a circular buffer)
- Sensor: explicit readout modes (optics.py), imaging controls incl. slow-shutter low light,
  digital pan/zoom, full-resolution stills
- Intelligence (intel.py): tripwires with counters, tamper, loitering, heatmap, event index
- Evidence (evidence.py): hash-chained ledger of recordings, evidence lock
- CAM-02 (cam2.py): a second camera, a USB webcam or a network (RTSP) camera such as a Tapo,
  live at /stream2.mjpg, its own motion
  clips in the same archive; follows the main camera's on/off switch and recording mode
- Control: web HUD + JSON API (camera on/off, recording mode, snapshots)
- Retention: deletes recordings older than N days or beyond a size cap

Map of this file (search for the "# ----------" banners)
  config & settings     DEFAULTS, load_config, validate_settings, apply_settings
  event log             log_event, load_event_log (the HUD's EVENT LOG, kept across restarts)
  class Camera          everything that touches Picamera2: start/stop, timestamp overlay,
                        live controls, 5MP stills, recording, motion loop, thermal governor,
                        self-heal watchdog
  features              Telegram, motion zones, schedule/presence arming, timelapse, intel config
                        (stored in DATA_DIR/features.json)
  files & retention     listing, deleting old clips, disk limits
  health, daily report  power/clock/disk checks, Telegram digest
  telemetry / status    the JSON the HUD polls (status) and streams (telemetry, SSE 4 Hz)
  login throttling      lockout after repeated bad passwords
  class Handler         HTTP routes: do_GET (pages, stream, reads), do_POST (actions)
  main()                start-up order: settings, crash recovery, camera, background threads

Docs: docs/ARCHITECTURE.md (how the parts fit), docs/API.md (every endpoint),
docs/CONFIGURATION.md (every config key), docs/CAMERA-NOTES.md (sensor quirks).
"""
import base64
import collections
import glob
import hashlib
import http.client
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
from libcamera import Transform
from picamera2 import MappedArray, Picamera2
from picamera2.encoders import H264Encoder, MJPEGEncoder, Quality
from picamera2.outputs import CircularOutput2, FileOutput, PyavOutput
from PIL import Image, ImageDraw, ImageFont

import frames
import intel as intel_mod
import optics
import storage
import tls_transport
import cam2
from automation import Automation, norm_mac
from evidence import Evidence
from optics import FPS_CHOICES, PRESETS, ROTATIONS
from tg import Telegram, TelegramError
from tg import call as tg_call
from tg import find_chat as tg_find_chat
from timelapse import Timelapse

# Request heads are read and buffered before the login is checked. The standard library
# allows 100 header lines of 64 KB (about 6.5 MB per connection); a browser needs far less.
http.client._MAXHEADERS = 40
http.client._MAXLINE = 8192

VERSION = "2.2.4"
CONFIG_PATH = os.environ.get("PICAM_CONFIG", "/etc/picam/config.json")
APP_DIR = os.path.dirname(os.path.abspath(__file__))

# Every key can be overridden in /etc/picam/config.json (see docs/CONFIGURATION.md).
# User-facing picture settings (resolution, fps, rotation...) are NOT here: they live in
# DATA_DIR/settings.json and are changed from the web page.
DEFAULTS = {
    "port": 9000,
    "tls_enabled": False,
    "tls_cert": "",
    "tls_key": "",
    "tls_host": "localhost",
    "tls_ca": "",
    "user": "admin",
    "password": "",
    "data_dir": "/var/lib/picam",
    "width": 1280,
    "height": 960,
    "fps": 15,
    "bitrate": 1500000,
    "live_width": 640,
    "live_height": 480,
    "hflip": False,
    "vflip": False,
    "timestamp": True,
    "segment_minutes": 10,
    "pre_seconds": 5,
    "post_seconds": 10,
    "motion_pixel_threshold": 25,
    "motion_fraction": 0.012,
    "retention_days": 7,
    "max_gb": 25,
    "min_free_gb": 3,
    "thermal_hot": 78,      # deg C: the governor lowers the frame rate above this
    "thermal_cool": 70,     # deg C: and restores it below this
    "cam2_guard_c": 76.5,   # deg C: CAM-02 is switched off before the governor slows CAM-01 (0 = never)
    "max_snapshot_gb": 2,   # photos have their own cap: they can never push recordings out
    "snapshot_min_interval": 2,   # s between saved photos (SNAP, 5MP, API)
}

MODES = ("off", "motion", "continuous")
NAME_RE = re.compile(r"^[A-Za-z0-9_\-.]+\.(mp4|jpg)$")

log = logging.getLogger("picam")


def max_fps_for(key):
    """Highest frame rate offered for a preset. "max_pixel_rate" in the config (pixels per
    second) can lower it further, e.g. on a weak power supply."""
    p = PRESETS[key]
    allowed = [f for f in FPS_CHOICES if f <= p["max_fps"]]
    limit = CFG.get("max_pixel_rate")
    if limit:
        w, h = p["size"]
        allowed = [f for f in allowed if w * h * f <= limit] or [FPS_CHOICES[0]]
    return max(allowed)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        log.warning("config %s not found, using defaults", CONFIG_PATH)
    return cfg


CFG = load_config()
DATA_DIR = CFG["data_dir"]
REC_DIR = os.path.join(DATA_DIR, "recordings")
SNAP_DIR = os.path.join(DATA_DIR, "snapshots")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
EVENTLOG_PATH = os.path.join(DATA_DIR, "eventlog.jsonl")
PENDING_PATH = os.path.join(DATA_DIR, "pending.json")
REPORT_STATE_PATH = os.path.join(DATA_DIR, "report_state.json")


def _copy(o):
    return json.loads(json.dumps(o))


def unique_name(folder, suffix):
    """'YYYY-MM-DD_HH-MM-SS<suffix>', with -2, -3 ... added when that name already exists."""
    base = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    for n in range(1, 1000):
        name = base + (f"-{n}" if n > 1 else "") + suffix
        if not os.path.exists(os.path.join(folder, name)):
            return name
    raise OSError("no free file name")


def create_unique(folder, suffix, data):
    """Write data to a new file named like unique_name(); never replaces an existing file
    (a sealed photo must not be overwritten). Returns the name."""
    for _ in range(20):
        name = unique_name(folder, suffix)
        try:
            with open(os.path.join(folder, name), "xb") as f:
                f.write(data)
            return name
        except FileExistsError:
            continue
    raise OSError("no free file name")


_SNAP_GATE = {"t": 0.0}
_SNAP_LOCK = threading.Lock()


def snapshot_refusal():
    """Why a new photo may not be saved now (None = allowed). Photos are rate-limited and
    refused when the disk is low, so a flood of requests cannot fill the card and make
    retention delete recordings."""
    if shutil.disk_usage(DATA_DIR).free < CFG["min_free_gb"] * 1e9:
        return 507, "disk almost full: photo refused (recordings keep the space)"
    gap = float(CFG.get("snapshot_min_interval", 2))
    with _SNAP_LOCK:
        wait = _SNAP_GATE["t"] + gap - time.time()
        if wait > 0:
            return 429, f"one photo every {gap:g} s: try again in {wait:.1f} s"
        _SNAP_GATE["t"] = time.time()
    return None


def _write_json(path, obj, mode=None, sync=False):
    """Replace a state file in one step, never half-written: a temporary file of this writer
    only (two threads saving at once used to share one), then renamed. sync=True also flushes
    it to the card first (state.json: the owner's hold must survive a power cut); the others
    skip that, since some are written under the camera lock while a clip starts."""
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666 if mode is None else mode)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh, ensure_ascii=False)
            if sync:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def default_settings():
    res = f'{CFG["width"]}x{CFG["height"]}'
    return {
        "resolution": res if res in PRESETS else "1280x960",
        "fps": CFG["fps"] if CFG["fps"] in FPS_CHOICES else 15,
        "rotation": 0,
        "mirror": bool(CFG.get("hflip", False)),
        "quality": "standard",
        "preview": "standard",
        "imaging": dict(optics.IMAGING_DEFAULTS),
        "ptz": dict(optics.PTZ_DEFAULT),
    }


# changing any of these rebuilds the camera pipeline (a few seconds, closes the running clip);
# imaging and pan/zoom are applied live
RESTART_KEYS = ("resolution", "fps", "rotation", "mirror", "quality", "preview")


def validate_settings(patch, current=None):
    """Merge a (possibly partial) update into the current settings. Raises ValueError."""
    base = default_settings()
    cur = current or {}
    out = {k: patch[k] if k in patch else cur.get(k, base[k])
           for k in RESTART_KEYS}
    if out["resolution"] not in PRESETS:
        raise ValueError("bad resolution")
    out["fps"] = int(out["fps"])
    if out["fps"] not in FPS_CHOICES:
        raise ValueError("bad fps")
    top = max_fps_for(out["resolution"])
    if out["fps"] > top:
        raise ValueError(f"this mode tops out at {top} fps")
    out["rotation"] = int(out["rotation"])
    if out["rotation"] not in ROTATIONS:
        raise ValueError("bad rotation")
    out["mirror"] = bool(out["mirror"])
    if out["quality"] not in optics.QUALITY:
        raise ValueError("bad quality")
    if out["preview"] not in optics.PREVIEWS:
        raise ValueError("bad preview")
    img, ptz = patch.get("imaging"), patch.get("ptz")
    out["imaging"] = optics.validate_imaging(cur.get("imaging"), img if isinstance(img, dict) else None)
    out["ptz"] = optics.validate_ptz(cur.get("ptz"), ptz if isinstance(ptz, dict) else None)
    return out


def load_settings():
    try:
        with open(SETTINGS_PATH) as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            raise ValueError
    except (OSError, ValueError):
        return default_settings()
    try:
        return validate_settings(saved, saved)
    except (ValueError, TypeError, KeyError):
        pass
    try:  # e.g. a frame rate the mode no longer offers: keep the rest
        core = {k: saved[k] for k in ("resolution", "fps", "rotation", "mirror") if k in saved}
        if core.get("resolution") in PRESETS:
            fps = [f for f in FPS_CHOICES if f <= min(int(core.get("fps", 15)), max_fps_for(core["resolution"]))]
            core["fps"] = fps[-1] if fps else FPS_CHOICES[0]
        return validate_settings(core)
    except (ValueError, TypeError, KeyError):
        return default_settings()


def save_settings(s):
    _write_json(SETTINGS_PATH, s)


def apply_settings(cfg, s):
    """Derive camera parameters in cfg from the user settings."""
    p = PRESETS[s["resolution"]]
    cfg["preset"] = s["resolution"]
    cfg["width"], cfg["height"] = p["size"]
    cfg["preview"] = s.get("preview", "standard")
    cfg["live_width"], cfg["live_height"] = optics.live_size(s["resolution"], cfg["preview"])
    cfg["fps"] = s["fps"]
    cfg["rotation"] = s["rotation"]
    cfg["mirror"] = s["mirror"]
    # The sensor only ever flips horizontally (see optics.py). Rotation is applied when the
    # picture is shown or a file is finished. The old "vflip" config flag = mirror + 180.
    rot, mir = s["rotation"], bool(s["mirror"])
    if cfg.get("vflip"):
        rot, mir = (rot + 180) % 360, not mir
    cfg["eff_rotation"], cfg["eff_mirror"] = rot, mir
    cfg["quality"] = s["quality"]
    cfg["bitrate"] = optics.bitrate_for(s["resolution"], s["fps"], s["quality"])
    cfg["imaging"] = dict(s["imaging"])
    cfg["ptz"] = dict(s["ptz"])
    cfg["settings"] = _copy(s)


def load_state():
    """state.json; a missing file is a fresh install. A file that cannot be read is treated as
    held off (camera stays off, the page shows why): a hold must never be lost silently."""
    unreadable = False
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        st = {}
    except (OSError, ValueError):
        st, unreadable = {"camera_on": False}, True
    st.setdefault("camera_on", False)
    st["held_off"] = unreadable or st.get("held_off") is True
    st["unreadable"] = unreadable
    if st.get("mode") not in MODES:
        st["mode"] = "motion"
    return st


# The owner's explicit OFF (page, picamctl, an API client) is a hold: automation (schedule,
# presence) and boot_camera "on" never switch the camera on again; only an explicit ON does.
# Kept in state.json, so it survives restarts and power cuts.
HOLD = {"off": load_state()["held_off"]}
_STATE_LOCK = threading.Lock()
# One explicit on/off or automatic arm at a time, so an owner's OFF can never land between
# the hold check and the start of an arm (see set_camera, auto_arm).
_POWER_LOCK = threading.RLock()


def save_state(camera_on, mode):
    with _STATE_LOCK:
        _write_json(STATE_PATH, {"camera_on": camera_on, "mode": mode, "held_off": HOLD["off"]}, sync=True)


def boot_wants_camera(cfg, st):
    """Start the camera with the service? The last state, or boot_camera "on", but never
    a camera its owner switched off (held_off)."""
    if st.get("held_off"):
        return False
    return cfg.get("boot_camera", "last") == "on" or bool(st.get("camera_on"))


# ---------- event log (shown in the HUD, pushed over SSE, kept across restarts) ----------
EVENTS = collections.deque(maxlen=100)
EVENT_LOCK = threading.Lock()
_event_seq = 0


def log_event(kind, msg=""):
    global _event_seq
    with EVENT_LOCK:
        _event_seq += 1
        e = {"seq": _event_seq, "t": round(time.time(), 3), "kind": kind, "msg": msg}
        EVENTS.append(e)
        try:
            with open(EVENTLOG_PATH, "a") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except OSError:
            pass


def load_event_log():
    global _event_seq
    try:
        with open(EVENTLOG_PATH) as f:
            lines = f.readlines()
    except OSError:
        return
    evs = []
    for ln in lines[-300:]:
        try:
            e = json.loads(ln)
            evs.append({"seq": int(e["seq"]), "t": float(e["t"]), "kind": str(e["kind"]), "msg": str(e.get("msg", ""))})
        except (ValueError, KeyError, TypeError):
            pass
    with EVENT_LOCK:
        for e in evs[-100:]:
            EVENTS.append(e)
        if evs:
            _event_seq = max(e["seq"] for e in evs)
    if len(lines) > 600:
        try:
            tmp = EVENTLOG_PATH + ".tmp"
            with open(tmp, "w") as f:
                f.writelines(lines[-300:])
            os.replace(tmp, EVENTLOG_PATH)
        except OSError:
            pass


def events_since(seq):
    with EVENT_LOCK:
        return [e for e in EVENTS if e["seq"] > seq]


def zone_cell(bbox, cols=16, rows=12):
    """Grid cell label (same 16x12 grid as the motion zones) of a bbox centre."""
    cx = min(cols - 1, int((bbox[0] + bbox[2]) / 2 * cols))
    cy = min(rows - 1, int((bbox[1] + bbox[3]) / 2 * rows))
    return f"R{cy:02d}C{cx:02d}"


class LiveFrames(io.BufferedIOBase):
    """Receives MJPEG frames from the encoder and hands them to stream clients."""

    def __init__(self):
        self.frame = None
        self.count = 0
        self.cond = threading.Condition()

    def writable(self):
        return True

    def write(self, buf):
        with self.cond:
            self.frame = bytes(buf)
            self.count += 1
            self.cond.notify_all()
        return len(buf)

    def wake(self):
        with self.cond:
            self.cond.notify_all()


def _font(size):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def _turn(img, cw):
    """Rotate a PIL image clockwise by 0/90/180/270 degrees."""
    if cw == 90:
        return img.transpose(Image.Transpose.ROTATE_270)
    if cw == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if cw == 270:
        return img.transpose(Image.Transpose.ROTATE_90)
    return img


_TUNING = {"data": None, "slow": False, "done": False}


def camera_tuning():
    """The sensor's stock tuning plus PiCam's slow-shutter exposure profile.
    Returns (tuning or None, slow_profile_available)."""
    if not _TUNING["done"]:
        try:
            # a USB webcam (CAM-02) may be listed too; Picamera2 sorts USB cameras last
            model = next(c for c in Picamera2.global_camera_info() if "/usb" not in c.get("Id", ""))["Model"]
        except Exception:
            return None, False          # no camera yet: try again on the next start
        _TUNING["done"] = True
        try:
            t = Picamera2.load_tuning_file(model + ".json")
            if optics.slow_shutter_tuning(t):
                _TUNING["data"], _TUNING["slow"] = t, True
        except Exception as e:
            log.warning("no custom tuning (%s): slow shutter limited to the stock profile", e)
    return _TUNING["data"], _TUNING["slow"]


_CSI = {"num": None}


def csi_camera_num():
    """Picamera2's number for the Raspberry Pi camera, never a USB webcam (without a Pi camera
    that would be camera 0). Looked up ONCE, at the first start: asking libcamera for its list
    again after the camera was closed starts a new camera manager while the tuning file of the
    previous start (a temporary file) is already gone, and that manager then registers no
    camera at all ("Failed to register camera ov5647", seen 2026-11-12): CAM OFF/ON, settings
    changes and self-heal could not start the camera again until the service restarted."""
    if _CSI["num"] is None:
        num = next((i for i, cam in enumerate(Picamera2.global_camera_info())
                    if "/usb" not in cam.get("Id", "")), None)
        if num is None:
            raise RuntimeError("no Raspberry Pi camera found")
        _CSI["num"] = num
    return _CSI["num"]


class Camera:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.picam2 = None
        self.h264 = None
        self.circ = None
        self.mjpeg = None
        self.live = LiveFrames()
        self.on = False
        self.want_on = False         # what the user/rules asked for; the watchdog restores it
        self.busy = None             # STILL / RECONF / HEAL while the pipeline is rebuilt
        self.mode = "motion"
        self.recording_file = None
        self.rec_started = 0.0
        self.rec_kind = None
        self.last_motion = 0.0
        self.motion_level = 0.0
        self.started_at = 0.0
        self.error = None
        self.lores_stride = cfg["live_width"]
        self.sensor_mode = None      # (w, h) of the readout mode in use
        self.base_crop = None        # ScalerCrop of the whole view (zoom 1.0) in this mode
        self.lossless = 1.0
        self.slow_ok = False
        self.sensor = {}             # exposure, gain, lux ... of the latest analysed frame
        self.gov_fps = None          # frame rate forced by the thermal governor
        self.intel = None
        self.quiet_until = 0.0       # motion is ignored until then (after zoom, settings ...)
        self._scene_gen = 0
        self._ae_seen = False
        self._gov_at = 0.0
        self._wd_count = -1
        self._wd_at = 0.0
        self._wd_gave_up = False
        self._restarts = collections.deque(maxlen=6)
        self._retry_at = 0.0
        self._retry_n = 0
        self._settings_dirty = False
        self._stamp_sec = None
        self._stamp_imgs = {}
        self._fonts = {}
        self._snap_fonts = {}
        self._mask_rect = None  # (y0, y1, x0, x1) in the motion grid
        # The motion grid is the live frame sampled every _motion_step pixels, about 160 wide
        # whatever the preview size, so detection behaves the same with the HQ preview.
        self._motion_step = 4
        self._motion_ident = None    # thread id of the motion loop (it alone calls Picamera2 captures)
        self._grab_lock = threading.Lock()
        self._grab_waiters = []      # requests for one frame of the main stream, served by the motion loop
        self._zone_grid = None  # bool [rows, cols], True = watched; None = whole picture
        self._zone_mask = None
        self.event_active = False
        self.event_started = 0.0
        self.motion_bbox = None      # (x0, y0, x1, y1) 0..1 in stream orientation, or None
        self.on_motion_event = None  # called (outside the lock) when a motion event starts
        self.on_clip_ready = None    # called with (path, kind) when a recording file is final
        self.on_notice = None        # called with a text for the owner (self-heal, faults)
        self._fin_q = []
        self._fin_busy = False
        self._fin_cond = threading.Condition()
        self._fin_stop = threading.Event()   # shutting down: finalising is left to the next start
        self._fin_proc = None                # the remux ffmpeg running now, if any
        self._pending = {}           # clips not finalised yet: name -> {"rot", "kind"}
        self._pend_lock = threading.Lock()
        self._stop = threading.Event()
        self._motion_gen = 0
        self._motion_beat = time.time()
        self._spawn_motion()
        threading.Thread(target=self._finalize_loop, daemon=True, name="finalize").start()

    def _spawn_motion(self):
        self._motion_gen += 1
        self._motion_beat = time.time()
        threading.Thread(target=self._motion_loop, args=(self._motion_gen,), daemon=True, name="motion").start()

    @property
    def display_rotation(self):
        """Clockwise rotation applied when the picture is shown or a file is finished."""
        return self.cfg.get("eff_rotation", 0)

    def eff_fps(self):
        fps = self.cfg["fps"]
        return min(fps, self.gov_fps) if self.gov_fps else fps

    def longest_frame_s(self):
        try:
            return optics.controls_for(self.cfg["imaging"], self.eff_fps(), self.slow_ok)["FrameDurationLimits"][1] / 1e6
        except Exception:
            return 1.0

    # ---------- timestamp overlay ----------
    def _render_stamp(self, text, font):
        pad = 4
        l, t, r, b = font.getbbox(text)
        img = Image.new("L", (r - l + 2 * pad, b - t + 2 * pad), 16)
        ImageDraw.Draw(img).text((pad - l, pad - t), text, fill=235, font=font)
        img = np.asarray(img)
        # pre-rotate so the stamp reads upright once the video is rotated for display
        rot = self.display_rotation
        if rot == 90:
            img = np.rot90(img, 1)
        elif rot == 180:
            img = np.rot90(img, 2)
        elif rot == 270:
            img = np.rot90(img, -1)
        return np.ascontiguousarray(img)

    def _stamp_origin(self, stream, img):
        """Top-left of the stamp in stream coordinates, so it lands in the
        displayed top-left corner after rotation."""
        if stream == "main":
            W, H = self.cfg["width"], self.cfg["height"]
        else:
            W, H = self.cfg["live_width"], self.cfg["live_height"]
        h, w = img.shape
        m = 6
        rot = self.display_rotation
        if rot == 90:
            return H - m - h, m
        if rot == 180:
            return H - m - h, W - m - w
        if rot == 270:
            return m, W - m - w
        return m, m

    def _stamp(self, request):
        sec = int(time.time())
        if sec != self._stamp_sec:
            text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            imgs = {}
            for k, f in self._fonts.items():
                img = self._render_stamp(text, f)
                imgs[k] = (img,) + self._stamp_origin(k, img)
            self._stamp_imgs = imgs
            lo = imgs.get("lores")
            if lo:
                img, y0, x0 = lo
                h, w = img.shape
                s = self._motion_step
                self._mask_rect = (y0 // s, (y0 + h) // s + 2, x0 // s, (x0 + w) // s + 2)
            self._stamp_sec = sec
        for stream, (img, y0, x0) in self._stamp_imgs.items():
            try:
                with MappedArray(request, stream) as m:
                    h, w = img.shape
                    m.array[y0:y0 + h, x0:x0 + w] = img
            except Exception:
                pass

    def _stamp_pil(self, img):
        """Burn date and time into the top-left corner of an upright PIL image."""
        size = max(12, img.width // 40)
        font = self._snap_fonts.get(size)
        if font is None:
            font = self._snap_fonts[size] = _font(size)
        text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        l, t, r, b = font.getbbox(text)
        pad, m = 4, 6
        d = ImageDraw.Draw(img)
        d.rectangle((m, m, m + r - l + 2 * pad, m + b - t + 2 * pad), fill=(16, 16, 16))
        d.text((m + pad - l, m + pad - t), text, fill=(235, 235, 235), font=font)

    # ---------- camera on/off ----------
    def start(self):
        with self.lock:
            self.want_on = True
            if self.on:
                return True
            return self._boot()

    def _boot(self, announce=True):
        """Build the pipeline (lock held). Returns True when the camera is running."""
        c = self.cfg
        p = None
        try:
            tuning, slow = camera_tuning()
            num = csi_camera_num()
            p = Picamera2(num, tuning=tuning) if tuning is not None else Picamera2(num)
            preset = PRESETS[c["preset"]]
            # The timestamp is burned into the recording stream every frame. The live
            # stream skips it by default (the HUD shows the clock; snapshots get it when
            # they are saved); set "timestamp_live": true to burn it there too.
            self._fonts = {"main": _font(max(16, c["width"] // 45))}
            if c.get("timestamp_live", False):
                self._fonts["lores"] = _font(16)
            self._stamp_sec = None
            self._stamp_imgs = {}
            self._mask_rect = None
            conf = p.create_video_configuration(
                main={"size": preset["size"], "format": "YUV420"},
                lores={"size": (c["live_width"], c["live_height"]), "format": "YUV420"},
                sensor={"output_size": preset["sensor"], "bit_depth": 10},
                controls=optics.controls_for(c["imaging"], self.eff_fps(), slow),
                transform=Transform(hflip=int(bool(c.get("eff_mirror")))),
                buffer_count=4,
            )
            p.configure(conf)
            self.lores_stride = p.stream_configuration("lores")["stride"]
            try:
                self.sensor_mode = tuple(p.camera_configuration()["raw"]["size"])
            except Exception:
                self.sensor_mode = tuple(preset["sensor"])
            if c.get("timestamp", True):
                p.pre_callback = self._stamp
            p.start()
            self.mjpeg = MJPEGEncoder()
            p.start_encoder(self.mjpeg, FileOutput(self.live), name="lores",
                            quality=Quality.HIGH if c.get("preview") == "hq" else None)
            self.picam2 = p
            self.slow_ok = slow
            self._setup_crop(p, preset)
            self.on = True
            self.started_at = self._wd_at = time.time()
            self._ae_seen = False
            self.error = None
            self.quiet(3.0)
            self._apply_mode()
            log.info("camera started (%s %dx%d@%dfps, sensor %s, mode=%s)", c["preset"], c["width"], c["height"],
                     self.eff_fps(), "x".join(map(str, self.sensor_mode)), self.mode)
            if announce:
                log_event("CAM", f"online {c['width']}x{c['height']}@{c['fps']} {preset['fov']}")
            return True
        except Exception as e:  # camera busy, not connected, ...
            log.exception("camera start failed")
            self.error = str(e)
            self.picam2 = None
            self.on = False
            self.h264 = self.circ = self.mjpeg = None
            if p is not None:
                for fn in (p.stop_encoder, p.stop, p.close):
                    try:
                        fn()
                    except Exception:
                        pass
            return False

    def _setup_crop(self, p, preset):
        """Whole-view crop rectangle of this mode, and the saved pan/zoom on top of it."""
        w, h = preset["size"]
        base = None
        try:
            mx = p.camera_controls["ScalerCrop"][1]
            if hasattr(mx, "width"):
                mx = (mx.x, mx.y, mx.width, mx.height)
            mx = tuple(int(v) for v in mx)
            if mx[2] > 0 and mx[3] > 0:
                base = optics.fit_crop(mx, w / h)
        except Exception:
            log.exception("ScalerCrop limits")
        self.base_crop = base
        self.lossless = optics.lossless_zoom(self.cfg["preset"], base) if base else 1.0
        if base and self.cfg["ptz"]["zoom"] > 1.0:
            p.set_controls({"ScalerCrop": optics.crop_for(base, self.cfg["ptz"])})

    def _halt(self):
        """Tear the pipeline down (lock held). Leaves self.on as it is."""
        self._close_recording()
        p, self.picam2 = self.picam2, None
        if p is not None:
            try:
                p.stop_encoder()
            except Exception:
                log.exception("stop_encoder")
            try:
                p.stop()
                p.close()
            except Exception:
                log.exception("camera stop")
        self.h264 = None
        self.circ = None
        self.mjpeg = None
        self.live.frame = None
        self.motion_level = 0.0
        self.motion_bbox = None
        self.event_active = False
        self.sensor = {}

    def stop(self):
        with self.lock:
            self.want_on = False
            if not self.on:
                return
            self._halt()
            self.on = False
            self.gov_fps = None
            log.info("camera stopped")
            log_event("CAM", "offline")
        self.live.wake()

    def quiet(self, seconds=2.0):
        """Ignore motion for a moment and rebuild the scene references: the picture is
        about to change on purpose (restart, zoom, exposure settings)."""
        self.quiet_until = max(self.quiet_until, time.time() + seconds)
        self._scene_gen += 1
        if self.intel is not None:
            self.intel.reset_scene(seconds)

    # ---------- live controls (no restart) ----------
    def set_imaging(self, img):
        with self.lock:
            self.cfg["imaging"] = dict(img)
            self.cfg["settings"]["imaging"] = dict(img)
            p = self.picam2
            if self.on and p is not None:
                p.set_controls(optics.controls_for(img, self.eff_fps(), self.slow_ok))
                self.quiet(2.5)

    def set_ptz(self, ptz):
        with self.lock:
            self.cfg["ptz"] = dict(ptz)
            self.cfg["settings"]["ptz"] = dict(ptz)
            self._settings_dirty = True
            p = self.picam2
            if self.on and p is not None and self.base_crop:
                p.set_controls({"ScalerCrop": optics.crop_for(self.base_crop, ptz)})
                self.quiet(1.5)

    # ---------- full-resolution still ----------
    def capture_still(self):
        """Photo at the sensor's full resolution. The video pipeline pauses for a few
        seconds (a running recording is closed). Returns (file name, error)."""
        with self.lock:
            if not self.on:
                return None, "camera is off"
            self.busy = "STILL"
            name = unique_name(SNAP_DIR, "_5mp.jpg")      # never overwrite a sealed photo
            path = os.path.join(SNAP_DIR, name)
            err = None
            try:
                self._halt()
                self._shoot(path)
            except Exception as e:
                log.exception("still capture")
                err = str(e)
            ok = self._boot(announce=False)
            self.busy = None
            if not ok:
                log_event("CAM", "FAULT: restart after still failed")
        self.live.wake()
        if err:
            return None, err
        w, h = optics.SENSOR_FULL
        log_event("STILL", f"{name[11:19].replace('-', ':')} {w}x{h}")
        return name, None

    def _shoot(self, path):
        c = self.cfg
        tuning, slow = camera_tuning()
        p = Picamera2(tuning=tuning) if tuning is not None else Picamera2()
        try:
            ctrl = optics.controls_for(c["imaging"], 15, slow)
            ctrl["FrameDurationLimits"] = (64000, max(100000, ctrl["FrameDurationLimits"][1]))
            ctrl["NoiseReductionMode"] = optics.DENOISE["hq"]
            conf = p.create_still_configuration(
                main={"size": optics.SENSOR_FULL, "format": "YUV420"},
                transform=Transform(hflip=int(bool(c.get("eff_mirror")))),
                controls=ctrl, buffer_count=1)
            p.configure(conf)
            p.options["quality"] = 93
            p.start()
            manual = c["imaging"]["exposure"] == "manual"
            deadline = time.time() + 5.0 + ctrl["FrameDurationLimits"][1] / 1e6
            n = 0
            while time.time() < deadline:      # let exposure and white balance settle
                md = p.capture_metadata()
                n += 1
                if n >= 3 and (manual or md.get("AeState") == 2):
                    break
            os.makedirs(SNAP_DIR, exist_ok=True)
            p.capture_file(path)
        finally:
            for fn in (p.stop, p.close):
                try:
                    fn()
                except Exception:
                    pass
        rot = self.display_rotation
        if rot:  # full-size pixels stay untouched; viewers turn the photo using this tag
            try:
                import piexif
                d = piexif.load(path)
                d["0th"][piexif.ImageIFD.Orientation] = {90: 6, 180: 3, 270: 8}[rot]
                d.pop("thumbnail", None)
                piexif.insert(piexif.dump(d), path)
            except Exception:
                log.exception("orientation tag")

    # ---------- recording ----------
    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError("bad mode")
        with self.lock:
            if mode == self.mode:
                return
            self._close_recording()
            self.mode = mode
            if self.on:
                self._apply_mode()
            log.info("recording mode -> %s", mode)
            log_event("MODE", {"off": "OFF", "motion": "MOTION", "continuous": "CONT"}[mode])

    def _apply_mode(self):
        """Start/stop the H.264 encoder to match self.mode (lock held, camera on)."""
        c = self.cfg
        if self.mode == "off":
            if self.h264 is not None:
                self._close_recording()
                try:
                    self.picam2.stop_encoder(self.h264)
                except Exception:
                    log.exception("stop h264")
                self.h264 = None
                self.circ = None
            return
        if self.h264 is None:
            self.h264 = H264Encoder(bitrate=c["bitrate"], repeat=True, iperiod=c["fps"] * 2)
            self.circ = CircularOutput2(buffer_duration_ms=int(c["pre_seconds"] * 1000))
            self.picam2.start_encoder(self.h264, self.circ, name="main")
        if self.mode == "continuous" and self.recording_file is None:
            self._open_recording("continuous")

    def _open_recording(self, kind):
        os.makedirs(REC_DIR, exist_ok=True)
        name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ("_motion" if kind == "motion" else "_cont") + ".mp4"
        path = os.path.join(REC_DIR, name)
        out = PyavOutput(path, format="mp4",
                         options={"movflags": "frag_keyframe+empty_moov+default_base_moof"})
        self.circ.open_output(out)
        self.recording_file = name
        self.rec_kind = kind
        self.rec_started = time.time()
        with self._pend_lock:
            self._pending[name] = {"rot": self.display_rotation, "kind": kind}
            self._save_pending()
        self.save_thumb(name)
        log.info("recording started: %s", name)
        log_event("REC", f"start {'MOT' if kind == 'motion' else 'CONT'} {name[11:19].replace('-', ':')}")

    def _close_recording(self):
        if self.recording_file and self.circ is not None:
            try:
                self.circ.close_output()
            except Exception:
                log.exception("close_output")
            log.info("recording finished: %s (%.0fs)", self.recording_file, time.time() - self.rec_started)
            log_event("REC", f"closed {time.time() - self.rec_started:.0f}s")
            path = os.path.join(REC_DIR, self.recording_file)
            with self._fin_cond:
                self._fin_q.append((path, self.display_rotation, self.rec_kind))
                self._fin_cond.notify()
        self.recording_file = None
        self.rec_kind = None

    def _save_pending(self):
        try:
            _write_json(PENDING_PATH, self._pending)
        except OSError:
            pass

    def recover_pending(self):
        """Clips that were being written when the service last stopped or lost power:
        give them their rotation tag and seal them now."""
        try:
            with open(PENDING_PATH) as f:
                old = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(old, dict):
            old = {}
        n = 0
        for name, meta in old.items():
            path = os.path.join(REC_DIR, name)
            try:
                if not isinstance(name, str) or not NAME_RE.match(name) or os.path.getsize(path) == 0:
                    continue
            except OSError:
                continue
            # A clip that is already sealed was finished before the stop: processing it again
            # would remux and re-seal it (and a planted entry could launder an edited clip).
            if name in EVID.sealed:
                continue
            if not isinstance(meta, dict):
                meta = {}
            with self._pend_lock:
                self._pending[name] = meta
            with self._fin_cond:
                self._fin_q.append((path, int(meta.get("rot", 0)), "recovered"))
                self._fin_cond.notify()
            n += 1
        with self._pend_lock:
            self._save_pending()
        if n:
            log.info("finishing %d clip(s) left open by the last shutdown", n)

    def _remux(self, path, cw):
        """Tag a finished recording with its display rotation (stream copy, no re-encode)."""
        tmp = path[:-4] + ".rot.tmp"
        ccw = (360 - cw) % 360
        if self._fin_stop.is_set():
            return
        try:
            p = subprocess.Popen(
                ["nice", "-n", "15", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-display_rotation", str(ccw), "-i", path, "-c", "copy",
                 "-movflags", "+faststart", "-f", "mp4", tmp],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self._fin_proc = p                   # shutdown() may stop it
            try:
                _, err = p.communicate(timeout=600)
            except subprocess.TimeoutExpired:
                p.kill()
                _, err = p.communicate()
            finally:
                self._fin_proc = None
            if self._fin_stop.is_set():
                pass                             # stopped by shutdown(): the clip stays pending
            elif p.returncode == 0 and os.path.getsize(tmp) > 0:
                os.replace(tmp, path)
            else:
                log.warning("rotate %s failed: %s", os.path.basename(path), (err or "").strip()[:200])
        except Exception:
            log.exception("rotate %s", path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _finalize_loop(self):
        """Finished recordings: rotation tag, then seal / upload (on_clip_ready). While the
        service stops (_fin_stop) nothing new is started: clips still waiting keep their entry
        in pending.json and recover_pending() finishes them at the next start."""
        while True:
            with self._fin_cond:
                self._fin_cond.wait_for(lambda: self._fin_q or self._stop.is_set() or self._fin_stop.is_set(),
                                        timeout=30)
                if self._fin_stop.is_set():
                    return
                if not self._fin_q:
                    if self._stop.is_set():
                        return
                    continue
                path, cw, kind = self._fin_q.pop(0)
                self._fin_busy = True
            left = False
            try:
                time.sleep(1)
                if not self._fin_stop.is_set() and cw and os.path.exists(path) and os.path.getsize(path) > 0:
                    self._remux(path, cw)
                if self._fin_stop.is_set():
                    left = True                  # stopping: the next start finishes this clip
                elif self.on_clip_ready:
                    self.on_clip_ready(path, kind)
            except Exception:
                log.exception("finalize %s", path)
            finally:
                if not left:
                    with self._pend_lock:
                        self._pending.pop(os.path.basename(path), None)
                        self._save_pending()
                self._fin_busy = False

    # ---------- motion zones ----------
    def set_zones(self, rows):
        """rows: list of ZONE_ROWS strings of ZONE_COLS '0'/'1' (1 = watch), or None for everything."""
        grid = None
        if rows:
            grid = np.array([[ch == "1" for ch in r] for r in rows], dtype=bool)
            if grid.all():
                grid = None
        self._zone_grid = grid
        self._zone_mask = None  # rebuilt for the current motion-grid size

    def _mask_for(self, shape):
        if self._zone_grid is None:
            return None
        m = self._zone_mask
        if m is None or m.shape != shape:
            h, w = shape
            gr, gc = self._zone_grid.shape
            m = self._zone_grid[(np.arange(h) * gr) // h][:, (np.arange(w) * gc) // w]
            self._zone_mask = m
        return m

    # ---------- motion detection / segment rotation ----------
    def _motion_loop(self, gen):
        prev = None
        scene_gen = -1
        c = self.cfg
        self._motion_ident = threading.get_ident()
        while not self._stop.is_set() and gen == self._motion_gen:
            time.sleep(0.2)
            self._motion_beat = time.time()
            p = self.picam2 if self.on else None
            with self._grab_lock:
                waiters, self._grab_waiters = self._grab_waiters, []
            if p is None:
                prev = None
                self._serve_grab(waiters, None)
                continue
            try:
                bufs, md = p.capture_buffers(["lores", "main"] if waiters else ["lores"])
                buf = bufs[0]
            except Exception:
                prev = None
                self._serve_grab(waiters, None)
                continue
            if waiters:
                self._serve_grab(waiters, (p, bufs[1]))
            if gen != self._motion_gen:
                return
            w, h, stride = c["live_width"], c["live_height"], self.lores_stride
            if buf.size < stride * h:
                prev = None
                continue
            y = np.frombuffer(buf, dtype=np.uint8, count=stride * h).reshape(h, stride)[:, :w]
            step = self._motion_step = max(4, round(w / 160))
            small = y[::step, ::step].astype(np.int16)
            rect = self._mask_rect
            if rect:  # ignore the timestamp overlay, it changes every second
                small[rect[0]:rect[1], rect[2]:rect[3]] = 0
            if scene_gen != self._scene_gen:    # the view changed on purpose: start afresh
                scene_gen, prev = self._scene_gen, None
            frac = 0.0
            bbox = None
            changed = None
            if prev is not None and prev.shape == small.shape:
                changed = np.abs(small - prev) > c["motion_pixel_threshold"]
                zone = self._mask_for(changed.shape)
                if zone is None:
                    frac = float(changed.mean())
                else:  # only count pixels inside the watched zones
                    watched = int(zone.sum())
                    frac = float(changed[zone].sum()) / watched if watched else 0.0
                    changed &= zone
                # bounding box of the changed pixels for the HUD tracker (5-95 percentile
                # so single noisy pixels do not blow it up); normalized 0..1, stream orientation
                ys, xs = np.nonzero(changed)
                if ys.size >= 6:
                    gh, gw = changed.shape
                    x0, x1 = np.percentile(xs, (5, 95))
                    y0, y1 = np.percentile(ys, (5, 95))
                    bbox = (round(float(x0) / gw, 4), round(float(y0) / gh, 4),
                            round(float(x1 + 1) / gw, 4), round(float(y1 + 1) / gh, 4))
            prev = small
            now = time.time()
            if md.get("AeState") == 2 or c["imaging"]["exposure"] == "manual":
                self._ae_seen = True
            fire_event = False
            with self.lock:
                if not self.on or self.picam2 is not p or self.circ is None and self.mode != "off":
                    continue
                self.motion_bbox = bbox
                self.motion_level = frac
                self.sensor = {
                    "exp": md.get("ExposureTime"), "gain": round(float(md.get("AnalogueGain") or 0), 2),
                    "dgain": round(float(md.get("DigitalGain") or 0), 2),
                    "lux": round(float(md["Lux"]), 1) if md.get("Lux") is not None else None,
                    "cct": md.get("ColourTemperature"), "focus": md.get("FocusFoM"),
                    "fd": md.get("FrameDuration"),
                    "crop": list(md["ScalerCrop"]) if md.get("ScalerCrop") else None,   # sensor area in use
                }
                age = now - self.started_at
                # after a (re)start wait for auto exposure to converge, 12 s at most
                settled = now >= self.quiet_until and age > 3 and (self._ae_seen or age > 12)
                moving = settled and frac > c["motion_fraction"]
                if moving:
                    self.last_motion = now
                    if not self.event_active and self.mode != "off":
                        self.event_active = True
                        self.event_started = now
                        fire_event = True
                        log_event("MOTION", f"level {frac * 100:.1f}%" + (f" {zone_cell(bbox)}" if bbox else ""))
                elif self.event_active and now - self.last_motion > c["post_seconds"]:
                    self.event_active = False
                seg = c["segment_minutes"] * 60
                if self.mode == "motion":
                    if moving and self.recording_file is None:
                        self._open_recording("motion")
                    elif self.recording_file and now - self.last_motion > c["post_seconds"]:
                        self._close_recording()
                    elif self.recording_file and now - self.rec_started > seg:
                        self._close_recording()
                        self._open_recording("motion")
                elif self.mode == "continuous":
                    if self.recording_file is None:
                        self._open_recording("continuous")
                    elif now - self.rec_started > seg:
                        self._close_recording()
                        self._open_recording("continuous")
                state = (self.mode != "off", self.event_active, self.event_started, self.recording_file)
            if self.intel is not None:
                try:
                    self.intel.feed(now, small, changed, frac, bbox, md, moving, state[0], state[1], state[2],
                                    not settled, state[3])
                except Exception:
                    log.exception("intel")
            if fire_event and self.on_motion_event:
                try:
                    self.on_motion_event()
                except Exception:
                    log.exception("motion callback")

    # ---------- full-size frames from the recording stream ----------
    def _serve_grab(self, waiters, got):
        """Motion thread: hand one main-stream frame (or nothing) to the waiting callers."""
        payload = None
        if got is not None:
            p, buf = got
            try:
                st = p.stream_configuration("main")
                payload = (bytes(buf), st["size"][0], st["size"][1], st["stride"])
            except Exception:
                log.exception("main frame")
        for slot in waiters:
            slot["buf"] = payload
            slot["ev"].set()

    def grab_main(self, timeout=3.0):
        """One frame of the main (recording) stream as an upright RGB image, or None.

        Same pixels, size and field of view as the recording, burned-in timestamp included.
        The motion thread fetches the buffer, so Picamera2 is only ever driven from one
        thread; calling this from the motion thread itself would wait forever."""
        if not self.on or self.busy or threading.get_ident() == self._motion_ident:
            return None
        slot = {"ev": threading.Event(), "buf": None}
        with self._grab_lock:
            self._grab_waiters.append(slot)
        if not slot["ev"].wait(timeout) or slot["buf"] is None:
            return None
        buf, w, h, stride = slot["buf"]
        return _turn(frames.yuv420_to_image(buf, w, h, stride), self.display_rotation)

    def best_jpeg(self, quality=92):
        """Photo for SNAP, /snapshot.jpg and Telegram: the recording frame when it can be had,
        otherwise the live preview (levels corrected, time stamped)."""
        img = self.grab_main()
        if img is None:
            return self.current_jpeg(stamp=True), "preview"
        buf = io.BytesIO()               # the timestamp is already burned into the main stream
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), "main"

    # ---------- pictures from the live stream ----------
    def current_jpeg(self, stamp=False):
        """Latest live frame as JPEG, upright and with corrected levels (see frames.py);
        stamp=True burns date and time into it."""
        frame = self.live.frame
        if not self.on or not frame:
            return None
        rot = self.display_rotation
        stamp = stamp and self.cfg.get("timestamp", True) and not self.cfg.get("timestamp_live", False)
        img = frames.fix_levels(_turn(Image.open(io.BytesIO(frame)), rot))
        if stamp:
            self._stamp_pil(img)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        return buf.getvalue()

    def timelapse_frame(self):
        """Live frame for the timelapse: stream orientation (the film gets a rotation tag),
        with the time burned in so that it reads upright in the finished film."""
        frame = self.live.frame
        if not self.on or not frame:
            return None
        rot = self.display_rotation
        img = frames.fix_levels(_turn(Image.open(io.BytesIO(frame)), rot))
        if self.cfg.get("timestamp", True) and not self.cfg.get("timestamp_live", False):
            self._stamp_pil(img)
        img = _turn(img, (360 - rot) % 360)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        return buf.getvalue()

    def save_thumb(self, key, path=None):
        """Small upright JPEG of the live frame (or of an image file) in thumbs/<key>.jpg."""
        try:
            src = path or self.live.frame
            if not src:
                return False
            img = Image.open(src if path else io.BytesIO(src))
            img.draft("RGB", (320, 320))
            if not path:                 # live preview frame (a 5MP photo is already full range)
                img = frames.fix_levels(img.convert("RGB"))
            img = _turn(img, self.display_rotation)   # 5MP photos are stored unrotated + EXIF tag
            img.thumbnail((320, 320))
            os.makedirs(THUMB_DIR, exist_ok=True)
            img.save(os.path.join(THUMB_DIR, key + ".jpg"), "JPEG", quality=70)
            return True
        except Exception:
            log.exception("thumbnail %s", key)
            return False

    def snapshot(self):
        frame, src = self.best_jpeg()
        if not frame:
            return None
        os.makedirs(SNAP_DIR, exist_ok=True)
        name = create_unique(SNAP_DIR, ".jpg", frame)
        size = "%dx%d" % (self.cfg["width"], self.cfg["height"]) if src == "main" else "PREVIEW"
        log_event("SNAP", name[11:19].replace("-", ":") + " " + size)
        return name

    def reconfigure(self, settings):
        """Apply new user settings; restarts the camera if it is running."""
        with self.lock:
            was_on = self.on
            if was_on:
                self.busy = "RECONF"
                self._halt()
            apply_settings(self.cfg, settings)
            self.gov_fps = None
            log.info("settings applied: %s", {k: settings[k] for k in ("resolution", "fps", "rotation", "mirror", "quality")})
            log_event("OPTICS", f"{settings['resolution']}@{settings['fps']} ROT{settings['rotation']}"
                                + (" MIR" if settings.get("mirror") else "") + f" Q-{settings['quality'].upper()}")
            ok = True
            if was_on:
                ok = self._boot(announce=False)
                self.busy = None
        self.live.wake()
        return ok

    # ---------- housekeeping: thermal governor, self-heal ----------
    def tick(self, now):
        if self._settings_dirty:
            self._settings_dirty = False
            try:
                save_settings(self.cfg["settings"])
            except OSError:
                log.exception("save settings")
        if self.busy:
            return
        self._govern(now)
        self._watchdog(now)

    def _govern(self, now):
        """Step the frame rate down while the CPU is hot, back up when it has cooled."""
        c = self.cfg
        if not self.on or self.picam2 is None:
            return
        t = cpu_temp()
        if t is None:
            return
        new = False
        cur = self.eff_fps()
        if t >= c.get("thermal_hot", 78) and now - self._gov_at > 20:
            lower = [f for f in FPS_CHOICES if f < cur]
            if lower:
                new = lower[-1]
        elif t <= c.get("thermal_cool", 70) and self.gov_fps and now - self._gov_at > 60:
            higher = [f for f in FPS_CHOICES if self.gov_fps < f < c["fps"]]
            new = higher[0] if higher else None
        if new is False:
            return
        with self.lock:
            p = self.picam2
            if not self.on or p is None:
                return
            self.gov_fps = new
            self._gov_at = now
            fps = self.eff_fps()
            try:
                p.set_controls({"FrameDurationLimits":
                                optics.controls_for(c["imaging"], fps, self.slow_ok)["FrameDurationLimits"]})
            except Exception:
                log.exception("governor")
        log.info("thermal governor: %.1f C, frame rate %d -> %d", t, cur, fps)
        log_event("THERMAL", f"{t:.0f}C // FPS {cur}>{fps}" + ("" if new else " RESTORED"))

    def _watchdog(self, now):
        """Restart what silently died: a camera that should be on, a stalled pipeline,
        a stuck motion analyser."""
        if self.want_on and not self.on:
            if now >= self._retry_at:
                self._retry_n += 1
                self._retry_at = now + min(300, 20 * self._retry_n)
                log.warning("camera is down, restart attempt %d", self._retry_n)
                with self.lock:                  # stop() takes it too: an OFF meanwhile wins
                    started = self.want_on and self.start()
                if started:
                    self._retry_n = 0
                    log_event("HEAL", "camera restarted")
                    if self.on_notice:
                        self.on_notice("🛠 الكاميرا كانت متوقفة وأُعيد تشغيلها تلقائياً.")
            return
        if not self.on:
            return
        self._retry_n = 0
        limit = 12 + 3 * self.longest_frame_s()
        n = self.live.count
        if n != self._wd_count:
            self._wd_count, self._wd_at = n, now
            self._wd_gave_up = False
        elif now - max(self._wd_at, self.started_at) > limit:
            recent = [t for t in self._restarts if now - t < 900]
            if len(recent) >= 3:
                if not self._wd_gave_up:
                    self._wd_gave_up = True
                    log_event("HEAL", "FAULT: pipeline keeps stalling")
                    if self.on_notice:
                        self.on_notice("⚠️ صورة الكاميرا تتوقف بشكل متكرر. افحص كابل الكاميرا.")
                return
            self._restarts.append(now)
            log.warning("no frames for %.0f s: restarting the pipeline", now - self._wd_at)
            log_event("HEAL", "pipeline stalled // restarting")
            with self.lock:
                if self.on and not self.busy:
                    self.busy = "HEAL"
                    self._halt()
                    self._boot(announce=False)
                    self.busy = None
            self.live.wake()
            if self.on_notice:
                self.on_notice("🛠 توقفت صورة الكاميرا وأُعيد تشغيلها تلقائياً.")
            return
        if now - self._motion_beat > 25 + limit:
            log.warning("motion analyser stuck: starting a new one")
            log_event("HEAL", "motion analyser restarted")
            self._spawn_motion()

    def shutdown(self):
        """Stop quickly. The clip being recorded is closed (its MP4 is complete and plays), but
        its rotation tag and seal are left to recover_pending() at the next start (a recovered
        clip is not sent to Telegram): remuxing a long clip on the SD card can take minutes (a
        3-minute clip once held a stop past systemd's 90 s, a 4-minute recording gap). A remux
        already running is stopped; it only ever wrote a .rot.tmp, which the next start removes."""
        with self._fin_cond:
            self._fin_stop.set()
            self._fin_cond.notify_all()
        self.stop()
        deadline = time.time() + 10      # a remux to stop, or a seal that was already running
        while time.time() < deadline and self._fin_busy:
            p = self._fin_proc
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
            time.sleep(0.2)
        with self._pend_lock:
            if self._pending:
                log.info("left %d clip(s) for the next start: %s", len(self._pending), ", ".join(sorted(self._pending)))
            self._save_pending()
        self._stop.set()
        with self._fin_cond:
            self._fin_cond.notify_all()


CAM = Camera(CFG)


# ---------- features: alerts, zones, automation, timelapse, intelligence ----------
FEATURES_PATH = os.path.join(DATA_DIR, "features.json")
TL_DIR = os.path.join(DATA_DIR, "timelapse")
ZONE_COLS, ZONE_ROWS = 16, 12
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
CHAT_RE = re.compile(r"^-?\d{1,20}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
FEATURE_DEFAULTS = {
    "telegram": {"enabled": False, "token": "", "chat_id": "", "chat_name": "",
                 "send_photo": True, "send_clips": True, "cooldown": 60},
    "zones": None,
    "schedule": {"enabled": False, "start": "23:00", "end": "07:00"},
    "presence": {"enabled": False, "devices": [], "away_minutes": 10},
    "auto": {"disarm_action": "keep_recording"},
    "timelapse": {"enabled": False, "interval": 60},
    "intel": _copy(intel_mod.DEFAULTS),
}
FEAT_LOCK = threading.Lock()


def load_features():
    f = _copy(FEATURE_DEFAULTS)
    try:
        with open(FEATURES_PATH) as fh:
            saved = json.load(fh)
        for k, v in saved.items():
            if isinstance(f.get(k), dict) and isinstance(v, dict):
                f[k].update(v)
            else:
                f[k] = v
    except (FileNotFoundError, ValueError):
        pass
    try:
        f["intel"] = intel_mod.validate(f.get("intel"), None)
    except (ValueError, TypeError, AttributeError):
        f["intel"] = _copy(intel_mod.DEFAULTS)
    return f


def save_features():
    tmp = FEATURES_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds the bot token
    with os.fdopen(fd, "w") as fh:
        json.dump(FEATURES, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, FEATURES_PATH)


FEATURES = load_features()


def _pick(value, allowed, name):
    v = int(value)
    if v not in allowed:
        raise ValueError(f"bad {name}")
    return v


def _flag(value, name):
    """A yes/no from a client: only a real JSON true or false ("false", 0 or null would be
    read the wrong way round by bool())."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def update_features(body):
    """Validate a partial update from the web page and save it."""
    with FEAT_LOCK:
        f = _copy(FEATURES)
        if isinstance(body.get("telegram"), dict):
            t, ft = body["telegram"], f["telegram"]
            if "forget" in t and _flag(t["forget"], "forget"):  # unlink: drop token and chat
                ft.update({"enabled": False, "token": "", "chat_id": "", "chat_name": ""})
            for k in ("enabled", "send_photo", "send_clips"):
                if k in t:
                    ft[k] = _flag(t[k], k)
            if "cooldown" in t:
                ft["cooldown"] = _pick(t["cooldown"], (15, 30, 60, 120, 300, 600), "cooldown")
            if t.get("token"):
                tok = str(t["token"]).strip()
                if not TOKEN_RE.match(tok):
                    raise ValueError("invalid bot token")
                if tok != ft["token"]:
                    ft["chat_id"], ft["chat_name"] = "", ""
                ft["token"] = tok
            if t.get("chat_id"):
                cid = str(t["chat_id"]).strip()
                if not CHAT_RE.match(cid):
                    raise ValueError("bad chat id")
                ft["chat_id"] = cid
        if isinstance(body.get("schedule"), dict):
            s, fs = body["schedule"], f["schedule"]
            if "enabled" in s:
                fs["enabled"] = _flag(s["enabled"], "schedule enabled")
            for k in ("start", "end"):
                if k in s:
                    if not TIME_RE.match(str(s[k])):
                        raise ValueError("bad time")
                    fs[k] = str(s[k])
        if isinstance(body.get("presence"), dict):
            p, fp = body["presence"], f["presence"]
            if "enabled" in p:
                fp["enabled"] = _flag(p["enabled"], "presence enabled")
            if "away_minutes" in p:
                fp["away_minutes"] = _pick(p["away_minutes"], (5, 10, 15, 30, 60), "away minutes")
            if "devices" in p:
                devs = []
                for d in p["devices"][:10]:
                    mac = norm_mac(d.get("mac"))
                    if not mac:
                        raise ValueError("invalid MAC address")
                    if mac not in [x["mac"] for x in devs]:
                        devs.append({"mac": mac, "name": str(d.get("name", ""))[:30]})
                fp["devices"] = devs
        if isinstance(body.get("auto"), dict) and "disarm_action" in body["auto"]:
            if body["auto"]["disarm_action"] not in ("keep_recording", "camera_off", "live_only"):
                raise ValueError("bad disarm action")
            f["auto"]["disarm_action"] = body["auto"]["disarm_action"]
        if isinstance(body.get("timelapse"), dict):
            t, ft = body["timelapse"], f["timelapse"]
            if "enabled" in t:
                ft["enabled"] = _flag(t["enabled"], "timelapse enabled")
            if "interval" in t:
                ft["interval"] = _pick(t["interval"], (30, 60, 120, 300), "interval")
        if "zones" in body:
            z = body["zones"]
            if z is not None:
                if (not isinstance(z, list) or len(z) != ZONE_ROWS or
                        any(not isinstance(r, str) or len(r) != ZONE_COLS or set(r) - {"0", "1"} for r in z)):
                    raise ValueError("bad zones")
                if all(set(r) == {"1"} for r in z):
                    z = None
            f["zones"] = z
        if isinstance(body.get("intel"), dict):
            f["intel"] = intel_mod.validate(f.get("intel"), body["intel"])
        FEATURES.clear()
        FEATURES.update(f)
        save_features()
    CAM.set_zones(FEATURES["zones"])
    if any(k in body for k in ("schedule", "presence", "auto")):
        AUTO.kick()


def _fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else None


def features_view():
    f = _copy(FEATURES)
    f["telegram"]["token_set"] = bool(f["telegram"].pop("token", ""))
    f["telegram"]["status"] = {"ready": TG.ready(), "last_error": TG.last_error, "last_ok": _fmt_ts(TG.last_ok),
                               "queued": TG.queued()}
    f["presence"]["status"] = AUTO.device_status()
    f["automation"] = {"away": AUTO.away, "schedule_active": AUTO.schedule_active,
                       "armed_by_rules": AUTO.last_desired, "error": AUTO.last_error,
                       "alerts_paused": ALERTS["paused"], "probe_error": AUTO.probe_error,
                       "camera_held_off": HOLD["off"]}
    f["timelapse"]["status"] = {"frames_today": TL.frames_today(), "building": TL.building,
                                "last_error": TL.last_error}
    f["zone_grid"] = [ZONE_COLS, ZONE_ROWS]
    return f


TG = Telegram(lambda: FEATURES["telegram"])
EVID = Evidence(DATA_DIR, {"recordings": REC_DIR, "snapshots": SNAP_DIR})
_last_alert = 0.0
_alert_at = {}


def _stamp_now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# Alerts paused by the "keep_recording" disarm action (someone is home): recording and the
# event log go on, only Telegram messages about motion, clips and the intel detectors wait.
ALERTS = {"paused": False}


def on_motion_event():
    global _last_alert
    c = FEATURES["telegram"]
    if ALERTS["paused"] or not (TG.ready() and c.get("send_photo", True)):
        return
    now = time.time()
    if now - _last_alert < c.get("cooldown", 60):
        return
    _last_alert = now
    _photo_alert("🚶 حركة أمام الكاميرا\n" + _stamp_now())


def _photo_alert(text):
    """Send a Telegram photo of the recording frame with this caption (text only if no picture).
    Runs on its own thread: the motion thread calls the alerts, and it must keep running to
    fetch the frame (see Camera.grab_main)."""
    def work():
        jpeg, _ = CAM.best_jpeg(quality=88)
        if jpeg:
            TG.send_photo(jpeg, text)
        else:
            TG.send_text(text)
    threading.Thread(target=work, daemon=True, name="alert-photo").start()


def on_clip_ready(path, kind):
    name = os.path.basename(path)
    try:
        if os.path.getsize(path) == 0:      # camera stopped before the first frame
            os.remove(path)
            _remove_thumb(name)
            return
        EVID.seal(path, "recordings")
    except OSError:
        log.exception("seal %s", name)
    c = FEATURES["telegram"]
    if kind == "motion" and not ALERTS["paused"] and TG.ready() and c.get("send_clips", True):
        cam = " · الكاميرا 2" if cam2.SUFFIX in name else ""
        TG.send_video(path, "🎥 مقطع الحركة " + name[:19].replace("_", " ") + cam)


TAMPER_TEXT = {
    "MOVED": "⚠️ تم تحريك الكاميرا أو تغيير اتجاهها",
    "OBSTRUCTED": "⚠️ العدسة محجوبة أو فقدت الصورة وضوحها",
    "BLIND": "⚠️ انقطع الضوء عن الكاميرا فجأة",
}


def intel_emit(kind, msg, alert=False, data=None):
    """Events from the intelligence layer: always logged, sent to Telegram while armed.
    A camera moved or covered (TAMPER MOVED / OBSTRUCTED) is sent even while alerts are paused:
    the pause comes from "someone is home", which a faked phone can claim. Sudden darkness
    (BLIND) stays paused, since it is also what switching off the light looks like."""
    log_event(kind, msg)
    data = data or {}
    sabotage = kind == "TAMPER" and data.get("tamper") in ("MOVED", "OBSTRUCTED")
    if not alert or (ALERTS["paused"] and not sabotage) or not TG.ready():
        return
    key = kind + ":" + str(data.get("line") or data.get("tamper") or "")
    now = time.time()
    if now - _alert_at.get(key, 0) < 30:
        return
    _alert_at[key] = now
    if kind == "TRIPWIRE":
        text = (f"🚧 عبور الخط {data.get('name', '')}: " + ("دخول" if data.get("dir") == "in" else "خروج")
                + f"\nمجموع اليوم: دخول {data.get('in', 0)} / خروج {data.get('out', 0)}")
    elif kind == "TAMPER":
        text = TAMPER_TEXT.get(data.get("tamper"), "⚠️ عبث بالكاميرا")
    elif kind == "LOITER":
        text = f"⏱ حركة مستمرة أمام الكاميرا منذ {data.get('loiter', 0)} ثانية"
    else:
        return
    text += "\n" + _stamp_now()
    if FEATURES["telegram"].get("send_photo", True):
        _photo_alert(text)
    else:
        TG.send_text(text)


def set_camera(on, who="the page"):
    """An explicit on/off from the owner or an API client (who: shown in the OFF notice).
    OFF holds the camera off: no automation switches it on again until an explicit ON. Either
    choice ends an alert pause. Serialised with auto_arm, so an OFF cannot be undone by an arm
    that was already under way."""
    with _POWER_LOCK:
        was_on = CAM.want_on
        HOLD["off"] = not on
        ALERTS["paused"] = False
        ok = CAM.start() if on else (CAM.stop() or True)
        save_state(CAM.on, CAM.mode)
    if not on:
        log_event("CAM", "HELD OFF BY OWNER // AUTOMATION WILL NOT START IT")
        if was_on:
            # an OFF can also come from an API token: the owner should hear of it either way
            TG.send_text("⏹ أُطفئت الكاميرا يدوياً (" + who + "). لن تُشغَّل تلقائياً حتى تشغيلها يدوياً.")
    return ok


def auto_arm(reason):
    with _POWER_LOCK:
        ALERTS["paused"] = False
        held = HOLD["off"]
        if not held:
            CAM.set_mode("motion")
            ok = CAM.start()
            save_state(CAM.on, CAM.mode)
    if held:
        # privacy: a camera its owner switched off stays off, whatever the rules say
        log.info("auto arm skipped, the camera is held off by its owner: %s", reason)
        log_event("AUTO", "ARM SKIPPED // CAMERA HELD OFF BY OWNER")
        TG.send_text("⏸ حان وقت التفعيل التلقائي (" + reason + ") لكن الكاميرا مطفأة يدوياً، فلن تُشغَّل."
                     "\nشغّلها من الصفحة إذا أردت المراقبة.")
        return
    log.info("auto arm: %s", reason)
    log_event("AUTO", "ARMED")
    TG.send_text("🔒 تم تفعيل المراقبة تلقائياً: " + reason + ("" if ok else "\n⚠️ تعذّر تشغيل الكاميرا"))


def auto_disarm(reason):
    action = FEATURES["auto"].get("disarm_action")
    if action == "keep_recording":
        # Phone presence can be faked on the network, so "someone is home" never stops the
        # recording here: only the alerts pause until the next arm.
        ALERTS["paused"] = True
        log.info("auto disarm (alerts paused, recording continues): %s", reason)
        log_event("AUTO", "ALERTS PAUSED // RECORDING CONTINUES")
        TG.send_text("🔕 أُوقفت التنبيهات مؤقتاً والتسجيل مستمر: " + reason
                     + "\nإذا لم يكن هذا الجهاز في البيت فقد يكون منتحَلاً: اضغط زر وضع التسجيل (MOTION أو CONT، حتى المفعّل) في الصفحة لإعادة التنبيهات."
                     + "\nتنبيهات تحريك الكاميرا أو تغطيتها تصل في كل الأحوال.")
        return
    if action == "live_only":
        CAM.set_mode("off")
    else:
        CAM.stop()
    save_state(CAM.on, CAM.mode)
    log.info("auto disarm: %s", reason)
    log_event("AUTO", "DISARMED")
    TG.send_text("🔓 تم إيقاف المراقبة تلقائياً: " + reason)


def auto_no_rules():
    """Neither schedule nor presence is in use any more: a pause they started has nothing left
    that would end it, so it ends now."""
    if ALERTS["paused"]:
        ALERTS["paused"] = False
        log.info("alerts resumed: no automation rule left")
        log_event("AUTO", "ALERTS RESUMED // NO RULE LEFT")
        TG.send_text("🔔 عادت التنبيهات: لم تبقَ قاعدة تسليح تلقائي")


INTEL = intel_mod.Intel(DATA_DIR, lambda: FEATURES["intel"], intel_emit, CAM.save_thumb)
CAM.intel = INTEL
CAM.on_motion_event = on_motion_event
CAM.on_clip_ready = on_clip_ready
CAM.on_notice = lambda text: TG.send_text(text + "\n" + _stamp_now())
CAM.set_zones(FEATURES["zones"])
AUTO = Automation(lambda: FEATURES, auto_arm, auto_disarm, auto_no_rules)
TL = Timelapse(CAM.timelapse_frame, lambda: FEATURES["timelapse"],
               lambda: CAM.display_rotation, os.path.join(DATA_DIR, "timelapse_frames"), TL_DIR)


def on_cam2_motion():
    """CAM-02 motion event: its own photo alert, with its own cooldown."""
    c = FEATURES["telegram"]
    if ALERTS["paused"] or not (TG.ready() and c.get("send_photo", True)):
        return
    now = time.time()
    if now - _alert_at.get("cam2-motion", 0) < c.get("cooldown", 60):
        return
    _alert_at["cam2-motion"] = now
    text = "🚶 حركة أمام الكاميرا 2\n" + _stamp_now()

    def work():
        jpeg = CAM2.jpeg(quality=88)
        if jpeg:
            TG.send_photo(jpeg, text)
        else:
            TG.send_text(text)
    threading.Thread(target=work, daemon=True, name="alert-photo").start()


def on_cam2_person():
    """The network camera's own person detection: a photo alert, its own cooldown."""
    c = FEATURES["telegram"]
    if ALERTS["paused"] or not TG.ready():
        return
    now = time.time()
    if now - _alert_at.get("cam2-person", 0) < c.get("cooldown", 60):
        return
    _alert_at["cam2-person"] = now
    text = "👤 شخص أمام الكاميرا 2\n" + _stamp_now()

    def work():
        jpeg = CAM2.jpeg(quality=88) if c.get("send_photo", True) else None
        if jpeg:
            TG.send_photo(jpeg, text)
        else:
            TG.send_text(text)
    threading.Thread(target=work, daemon=True, name="alert-photo").start()


# CAM-02: a USB webcam or network camera (cam2.py). On/off and recording mode follow CAM-01
# unless its own settings (DATA_DIR/cam2.json, from the page) say otherwise.
CAM2 = cam2.Cam2(CFG, LiveFrames(), REC_DIR, SNAP_DIR, THUMB_DIR,
                 want_on=lambda: CAM.want_on, mode=lambda: CAM.mode, log_event=log_event,
                 on_motion=on_cam2_motion, on_clip_ready=on_clip_ready,
                 settings_path=os.path.join(DATA_DIR, "cam2.json"), on_person=on_cam2_person)


# ---------- files & retention ----------
_LIST_CACHE = {}


def list_files(d, ext, max_age=0):
    """Files of a folder, newest name first. max_age > 0 allows a cached answer (read-only)."""
    key = (d, ext)
    if max_age:
        hit = _LIST_CACHE.get(key)
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
    out = []
    try:
        for e in os.scandir(d):
            if e.is_file() and e.name.endswith(ext):
                st = e.stat()
                out.append({"name": e.name, "size": st.st_size, "mtime": st.st_mtime})
    except FileNotFoundError:
        pass
    out.sort(key=lambda x: x["name"], reverse=True)
    _LIST_CACHE[key] = (time.time(), out)
    return out


def _thumb_names():
    try:
        return set(os.listdir(THUMB_DIR))
    except OSError:
        return set()


def _remove_thumb(name):
    try:
        os.remove(os.path.join(THUMB_DIR, name + ".jpg"))
    except OSError:
        pass


def camera_files(max_age=0):
    """Every camera file the storage policy covers: [{name, size, mtime, kind, path}].
    Recordings of both cameras (.mp4, and CAM-02 .ts whose MP4 conversion failed), photos,
    timelapse videos. max_age > 0 allows the cached listing (read-only callers)."""
    out = []
    for d, ext, kind in ((REC_DIR, ".mp4", "recordings"), (REC_DIR, ".ts", "recordings"),
                         (SNAP_DIR, ".jpg", "snapshots"), (TL_DIR, ".mp4", "timelapse")):
        for f in list_files(d, ext, max_age):
            out.append(dict(f, kind=kind, path=os.path.join(d, f["name"])))
    return out


def retention_pass():
    """Storage policy (storage.py): over max_gb or under min_free_gb, the oldest camera files
    go first; with retention_days > 0 files older than that go too. Locked evidence and the
    files being recorded stay. Photos are first held to their own cap (max_snapshot_gb), so a
    flood of photos can take at most that much of max_gb away from recordings."""
    c = CFG
    keep = set(EVID.locked) | {n for n in (CAM.recording_file, CAM2.busy_ts()) if n}
    removed = freed = 0

    def drop(f):
        nonlocal removed, freed
        try:
            os.remove(f["path"])
        except OSError:
            return False
        removed += 1
        freed += f["size"]
        name = f["name"]
        if name.endswith(".ts"):                 # never sealed, thumbnail named after its MP4
            _remove_thumb(name[:-3] + ".mp4")
        elif f["kind"] != "timelapse":
            EVID.forget(name, "expire", f["kind"])   # the ledger knows "expire" and "delete" only
            _remove_thumb(name)
        return True

    # 1. photos: their own size cap, oldest first
    snaps = sorted((f for f in camera_files() if f["kind"] == "snapshots"), key=lambda f: f["name"])
    snap_total = sum(f["size"] for f in snaps)
    snap_cap = float(c.get("max_snapshot_gb", 2)) * 1e9
    pruned = 0
    for f in snaps:
        if snap_total <= snap_cap:
            break
        if f["name"] not in keep and drop(f):
            snap_total -= f["size"]
            pruned += 1
    if pruned:
        log_event("HEALTH", f"PHOTO CAP // {pruned} oldest photo(s) removed")

    # 2. all camera files together: age limit, max_gb, min_free_gb
    free = shutil.disk_usage(DATA_DIR).free
    short_of_disk = free < c["min_free_gb"] * 1e9
    early = 0
    for f, why in storage.plan(camera_files(), time.time(), c["retention_days"], c["max_gb"] * 1e9,
                               free, c["min_free_gb"] * 1e9, keep):
        if drop(f) and why == "space":
            early += 1
    # The owner must know when footage goes before its time. With an age limit every "space"
    # deletion is early; without one (loop recording) reaching max_gb is the normal loop, and
    # only a disk that is short of free space before max_gb is reached is worth an alert.
    loop = not (c["retention_days"] and c["retention_days"] > 0)
    if early and (short_of_disk or not loop):
        gb = shutil.disk_usage(DATA_DIR).free / 1e9
        log_event("HEALTH", f"DISK FULL // {early} file(s) deleted early, {gb:.1f} GB free")
        _health_alert("space", f"🗑️ امتلأت مساحة التخزين: حُذف {early} ملف قبل موعده. المساحة الفارغة {gb:.1f} GB")

    # event thumbnails: older than the age limit, or (no age limit) older than every recording kept
    if not loop:
        cutoff = time.time() - c["retention_days"] * 86400
    else:
        recs = [f["mtime"] for f in list_files(REC_DIR, ".mp4")]
        cutoff = min(recs) if recs else 0
    try:
        for e in os.scandir(THUMB_DIR):
            if e.name.startswith("ev") and e.stat().st_mtime < cutoff:
                os.remove(e.path)
    except OSError:
        pass
    if removed:
        log.info("retention: removed %d files, %.2f GB (%s)", removed, freed / 1e9,
                 storage.describe(c["retention_days"], c["max_gb"]))


def retention_loop():
    while True:
        try:
            retention_pass()
        except Exception:
            log.exception("retention")
        time.sleep(600)


def cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read()) / 1000, 1)
    except Exception:
        return None


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def wifi_dbm():
    """Signal level of the Wi-Fi link from /proc/net/wireless (dBm), or None."""
    for line in _read("/proc/net/wireless").splitlines()[2:]:
        parts = line.split()
        if len(parts) > 3:
            try:
                return int(float(parts[3]))
            except ValueError:
                pass
    return None


def sysinfo():
    load = _read("/proc/loadavg").split()
    up = _read("/proc/uptime").split()
    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable"):
            mem[k] = int(v.split()[0]) // 1024
    return {
        "load": float(load[0]) if load else None,
        "uptime": int(float(up[0])) if up else None,
        "mem_free_mb": mem.get("MemAvailable"),
        "mem_total_mb": mem.get("MemTotal"),
        "wifi_dbm": wifi_dbm(),
        "host": os.uname().nodename,
    }


# ---------- health: power, clock, disk ----------
HEALTH = {"throttled": None, "time_synced": None, "disk_low": False}
_health_alert_at = {}


def _health_alert(key, text):
    now = time.time()
    if now - _health_alert_at.get(key, 0) < 3600:
        return
    _health_alert_at[key] = now
    TG.send_text(text + "\n" + _stamp_now())


def cam2_guard(now):
    """Housekeeping (every 5 s): switch CAM-02 off by its own power setting (saved, no restart)
    when cam2.guard_reason() says so, before the thermal governor has to slow CAM-01 down.
    It is never switched back on here: that stays the owner's choice, from CAM-02's power
    switch on the page."""
    if not CAM2.powered():
        return
    thr = HEALTH["throttled"] if now - HEALTH.get("throttled_at", 0) < 90 else None
    why = cam2.guard_reason(CFG.get("cam2_guard_c", 76.5), cpu_temp(), CAM.gov_fps, thr)
    if not why:
        return
    try:
        CAM2.set_settings({"power": "off"})
    except (OSError, ValueError) as e:
        log.warning("cam2 guard: could not switch CAM-02 off: %s", e)
        return
    log.warning("cam2 guard: CAM-02 switched off: %s", why)
    log_event("THERMAL", "CAM-02 OFF // " + why)
    _health_alert("cam2-guard", "🌡️ أُطفئت الكاميرا 2 تلقائياً لحماية الكاميرا 1 (" + why
                  + "). شغّلها من الصفحة بعد أن يبرد الجهاز.")


def health_pass():
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
        v = int(r.stdout.strip().split("=")[1], 16)
    except Exception:
        v = None
    prev = HEALTH["throttled"] or 0
    HEALTH["throttled"] = v
    HEALTH["throttled_at"] = time.time()
    if v is not None:
        if v & 0x1 and not prev & 0x1:
            log_event("HEALTH", "UNDER-VOLTAGE // check charger and cable")
            _health_alert("power", "⚡ جهد التغذية للـ Pi منخفض. افحص الشاحن أو الكابل.")
        if v & 0x4 and not prev & 0x4:
            log_event("HEALTH", "CPU THROTTLED")
    synced = os.path.exists("/run/systemd/timesync/synchronized")
    if HEALTH["time_synced"] is None:
        if not synced:
            log_event("HEALTH", "CLOCK NOT SYNCED // timestamps may be off")
    elif synced != HEALTH["time_synced"]:
        log_event("HEALTH", "CLOCK SYNCED" if synced else "CLOCK SYNC LOST")
    HEALTH["time_synced"] = synced
    free = shutil.disk_usage(DATA_DIR).free
    low = free < 1e9
    if low and not HEALTH["disk_low"]:
        log_event("HEALTH", f"DISK LOW // {free / 1e9:.1f} GB free")
        _health_alert("disk", f"💾 مساحة التخزين على الـ Pi منخفضة: {free / 1e9:.1f} GB")
    HEALTH["disk_low"] = low


# ---------- daily report ----------
def build_report(t0, t1, label):
    rep = INTEL.report(t0, t1, label)
    names = {ln["id"]: ln["name"] for ln in FEATURES["intel"].get("tripwires", [])}
    rep["tripwire_names"] = names
    ev = EVID.summary()
    rep["evidence"] = {"records": ev["records"], "head": ev["head"], "sealed": ev["sealed"], "locked": ev["locked"]}
    return rep


def report_text(rep):
    hm = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "—"
    lines = [f"📊 تقرير الكاميرا: {rep['label']}",
             f"أحداث الحركة: {rep['events']} (أجسام {rep['object_events']}، تغيّر إضاءة {rep['light_events']})",
             f"مدة الحركة: {rep['motion_s'] // 60} دقيقة، أطول حدث {rep['longest_s']} ثانية"]
    if rep["events"]:
        lines.append(f"أول حركة {hm(rep['first'])}، آخر حركة {hm(rep['last'])}، ساعة الذروة {rep['peak_hour']:02d}:00")
    if rep.get("hot_cell"):
        lines.append(f"المنطقة الأنشط: {rep['hot_cell']}")
    for lid, c in rep["tripwires"].items():
        lines.append(f"الخط {rep['tripwire_names'].get(lid, lid)}: دخول {c.get('in', 0)} / خروج {c.get('out', 0)}")
    ev = rep["evidence"]
    # the full head hash, so the ledger can be checked later against this message
    lines.append(f"سجل الأدلة: {ev['records']} قيد، البصمة الكاملة:\n{ev['head']}")
    return "\n".join(lines)


def send_report():
    now = time.time()
    rep = build_report(now - 86400, now, "آخر 24 ساعة")
    return TG.send_text(report_text(rep))


def report_tick():
    r = FEATURES["intel"].get("report", {})
    if not r.get("enabled") or not TG.ready():
        return
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    if now.strftime("%H:%M") < r.get("time", "08:00"):
        return
    try:
        with open(REPORT_STATE_PATH) as f:
            if json.load(f).get("day") == today:
                return
    except (OSError, ValueError):
        pass
    if send_report():
        _write_json(REPORT_STATE_PATH, {"day": today})
        log_event("REPORT", "daily digest sent")


def housekeeping_loop():
    last_health = last_report = 0.0
    while True:
        time.sleep(5)
        now = time.time()
        try:
            CAM.tick(now)
            cam2_guard(now)
            if now - last_health >= 60:
                last_health = now
                health_pass()
            if now - last_report >= 30:
                last_report = now
                report_tick()
        except Exception:
            log.exception("housekeeping")


class FpsMeter:
    """Measured frame rate of the live stream (frames counted by LiveFrames)."""

    def __init__(self):
        self.t, self.n, self.fps = time.time(), 0, 0.0
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            now, n = time.time(), CAM.live.count
            if now - self.t >= 1.0:
                self.fps = (n - self.n) / (now - self.t) if CAM.on else 0.0
                self.t, self.n = now, n
            return round(self.fps, 1)


FPS = FpsMeter()


def telemetry():
    """Small, fast snapshot for the HUD's 4 Hz SSE channel. The first block of fields is
    the contract other clients rely on; everything after "fps" is additional."""
    now = time.time()
    rec_file = CAM.recording_file
    rec = rec_file is not None
    bbox = CAM.motion_bbox
    ist = INTEL.state()
    return {
        "t": round(now * 1000),
        "on": CAM.on,
        "mode": CAM.mode,
        "rec": rec,
        "rec_ms": round((now - CAM.rec_started) * 1000) if rec else 0,
        "rec_kind": CAM.rec_kind,
        "lvl": round(CAM.motion_level * 100, 2),
        "trig": round(CFG["motion_fraction"] * 100, 2),
        "moving": bool(CAM.event_active and now - CAM.last_motion < 1.5),
        "event": CAM.event_active,
        "event_s": round(now - CAM.event_started, 1) if CAM.event_active else 0,
        "bbox": bbox if CAM.on else None,
        "cell": zone_cell(bbox) if CAM.on and bbox else None,
        "fps": FPS.read(),
        "busy": CAM.busy,
        "sen": CAM.sensor if CAM.on else {},
        "zoom": CFG["ptz"]["zoom"],
        "gov": CAM.gov_fps,
        "tamper": ist["tamper"],
        "lit": ist["lights"],
        "tw": ist["counters"],
        "cam2": CAM2.telemetry(),
    }


def rec_meta(files):
    """Add start time, duration, seal and thumbnail info to recordings."""
    now = time.time()
    thumbs = _thumb_names()
    for f in files:
        info = EVID.info(f["name"])
        f["sha"] = info["sha"][:16] if info["sha"] else None
        f["locked"] = info["locked"]
        f["thumb"] = f["name"] + ".jpg" in thumbs
        try:
            start = time.mktime(time.strptime(f["name"][:19], "%Y-%m-%d_%H-%M-%S"))
        except ValueError:
            continue
        end = now if f["name"] == CAM.recording_file else f["mtime"]
        f["start"] = round(start)
        f["dur"] = max(0, round(end - start))
    return files


def snap_meta(files):
    thumbs = _thumb_names()
    for f in files:
        info = EVID.info(f["name"])
        f["sha"] = info["sha"][:16] if info["sha"] else None
        f["locked"] = info["locked"]
        f["full"] = f["name"].endswith("_5mp.jpg")
        f["thumb"] = f["name"] + ".jpg" in thumbs
    return files


def fov_pct(crop):
    """Percent of the sensor's active area covered by a ScalerCrop rectangle (x, y, w, h)."""
    if not crop:
        return None
    w, h = optics.SENSOR_FULL
    return round(100 * min(crop[2], w) * min(crop[3], h) / (w * h), 1)


def status():
    du = shutil.disk_usage(DATA_DIR)
    recs = list_files(REC_DIR, ".mp4", max_age=5)
    info = sysinfo()
    preset = PRESETS[CFG["preset"]]
    thr = HEALTH["throttled"]
    rec_file = CAM.recording_file
    return {
        **info,
        "main_size": [CFG["width"], CFG["height"]],
        "fps_set": CFG["fps"],
        "fps": FPS.read(),
        "zones_active": CAM._zone_grid is not None,
        "camera_on": CAM.on,
        "mode": CAM.mode,
        "recording": rec_file is not None,
        "recording_file": rec_file,
        "recording_seconds": int(time.time() - CAM.rec_started) if rec_file else 0,
        "motion_level": round(CAM.motion_level * 100, 2),
        "motion_trigger": round(CFG["motion_fraction"] * 100, 2),
        "last_motion": datetime.fromtimestamp(CAM.last_motion).strftime("%Y-%m-%d %H:%M:%S") if CAM.last_motion else None,
        "error": CAM.error,
        "disk_free_gb": round(du.free / 1e9, 1),
        "recordings": len(recs),
        "recordings_gb": round(sum(f["size"] for f in recs) / 1e9, 2),
        "retention_days": CFG["retention_days"],
        "max_gb": CFG["max_gb"],
        "resolution": f'{CFG["width"]}x{CFG["height"]}@{CFG["fps"]}',
        "rotation": CFG.get("rotation", 0),
        "mirror": bool(CFG.get("mirror", False)),
        "live_size": [CFG["live_width"], CFG["live_height"]],
        "bitrate_mbps": round(CFG["bitrate"] / 1e6, 1),
        "cpu_temp": cpu_temp(),
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        # --- added in 2.0 ---
        "version": VERSION,
        "preset": CFG["preset"],
        "quality": CFG["quality"],
        "fov": preset["fov"],
        "sensor_mode": list(CAM.sensor_mode or preset["sensor"]),
        "display_rotation": CAM.display_rotation,
        "zoom": CFG["ptz"]["zoom"],
        "ptz": CFG["ptz"],
        "lossless_zoom": CAM.lossless,
        "busy": CAM.busy,
        "gov_fps": CAM.gov_fps,
        "slow_shutter": CAM.slow_ok,
        "lowlight": CFG["imaging"]["lowlight"],
        # --- added in 2.1 ---
        "preview": CFG.get("preview", "standard"),
        # --- added in 2.2 ---
        "alerts_paused": ALERTS["paused"],
        "presence_error": AUTO.probe_error,
        # --- added in 2.2.3 ---
        "camera_held_off": HOLD["off"],
        # share of the sensor's active area the current frames really use (from ScalerCrop)
        "fov_pct": fov_pct(CAM.sensor.get("crop")) if CAM.on else None,
        "time_synced": HEALTH["time_synced"],
        "throttled": thr,
        "power_ok": None if thr is None else not thr & 0x1,
        "power_dipped": None if thr is None else bool(thr & 0x10000),
        # --- added after 2.1 ---
        "cam2": CAM2.status(),           # second camera (cam2.py)
        # all camera files the storage cap covers (both cameras' clips, photos, timelapse), GB
        "storage_gb": round(sum(f["size"] for f in camera_files(max_age=5)) / 1e9, 2),
    }


def capabilities():
    return {
        "version": VERSION,
        "sensor": {"full": list(optics.SENSOR_FULL), "max_exposure_s": optics.MAX_FRAME_US / 1e6,
                   "encoder_max": [1920, 1080]},
        "presets": [{"value": k, "label": v["label"], "size": list(v["size"]), "fov": v["fov"],
                     "sensor": list(v["sensor"]), "max_fps": max_fps_for(k),
                     "preview": {q: list(optics.live_size(k, q)) for q in optics.PREVIEWS}}
                    for k, v in PRESETS.items()],
        "fps": list(FPS_CHOICES), "rotation": list(ROTATIONS), "quality": list(optics.QUALITY),
        "preview": list(optics.PREVIEWS),
        "imaging": {"defaults": optics.IMAGING_DEFAULTS, "ranges": optics.IMAGING_RANGES,
                    "choices": optics.IMAGING_CHOICES, "presets": optics.IMAGING_PRESETS,
                    "slow_shutter": CAM.slow_ok or _TUNING["slow"]},
        "ptz": {"max_zoom": optics.PTZ_MAX_ZOOM, "lossless": CAM.lossless},
        "still": {"size": list(optics.SENSOR_FULL)},
        "intel": {"heat": [intel_mod.HEAT_COLS, intel_mod.HEAT_ROWS], "cells": [intel_mod.CELL_COLS, intel_mod.CELL_ROWS],
                  "max_tripwires": 4, "loiter_choices": [0, 20, 30, 60, 120, 300]},
    }


def settings_view():
    return {
        "current": CFG.get("settings", default_settings()),
        "options": {
            "resolution": [{"value": k, "label": v["label"], "max_fps": max_fps_for(k), "fov": v["fov"]}
                           for k, v in PRESETS.items()],
            "fps": list(FPS_CHOICES),
            "rotation": list(ROTATIONS),
            "quality": list(optics.QUALITY),
            "preview": list(optics.PREVIEWS),
        },
    }


# ---------- login throttling ----------
AUTH_FAILS = {}
AUTH_LOCK = threading.Lock()
AUTH_MAX, AUTH_WINDOW = 8, 300


def auth_blocked(ip):
    with AUTH_LOCK:
        fails = [t for t in AUTH_FAILS.get(ip, []) if time.time() - t < AUTH_WINDOW]
        AUTH_FAILS[ip] = fails
        return len(fails) >= AUTH_MAX


def auth_fail(ip):
    with AUTH_LOCK:
        fails = AUTH_FAILS.setdefault(ip, [])
        fails.append(time.time())
        hit = len(fails) == AUTH_MAX
        if len(AUTH_FAILS) > 200:
            AUTH_FAILS.clear()
    if hit:
        log.warning("login locked for %s after %d failures", ip, AUTH_MAX)
        log_event("SEC", f"login lockout {ip}")


# ---------- HTTP ----------
class BadBody(ValueError):
    """A POST body that cannot be used: answered with 400, nothing is done."""


def _no_constant(name):
    raise BadBody("NaN and Infinity are not allowed")


def _finite_float(text):
    v = float(text)
    if not math.isfinite(v):
        raise BadBody("number out of range: " + text[:20])
    return v


def _small_int(text):
    if len(text.lstrip("-")) > 20:
        raise BadBody("number out of range")
    return int(text)


class Handler(BaseHTTPRequestHandler):
    server_version = "PiCam/" + VERSION
    protocol_version = "HTTP/1.1"
    timeout = 60        # a silent or vanished client frees its thread after a minute
    HEAD_DEADLINE = 15  # s: the request line and headers must be complete by then

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    # The 60 s timeout is per read: a client sending one byte every few seconds would hold
    # its thread for ever. A timer closes the connection if the request head is not complete
    # within HEAD_DEADLINE (keep-alive waits for the next request count too).
    def handle_one_request(self):
        timer = threading.Timer(self.HEAD_DEADLINE, self._head_too_slow)
        timer.daemon = True
        self._head_timer = timer
        self._head_late = False
        timer.start()
        try:
            super().handle_one_request()
        finally:
            timer.cancel()

    def parse_request(self):
        ok = super().parse_request()      # reads the headers
        self._head_timer.cancel()
        if self._head_late:
            # the deadline shut the socket while the headers were being read: what arrived is
            # only part of the request, and acting on part of it could do the wrong thing
            self.close_connection = True
            return False
        return ok

    def _head_too_slow(self):
        self._head_late = True
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # Scoped API tokens (config "api_tokens": [{name, sha256, scopes}]) for other programs,
    # e.g. a home-automation bridge. A token only ever reaches metadata and arming, never
    # images, streams or files. Only the SHA-256 of the token is stored in the config.
    TOKEN_SCOPE = {
        ("GET", "/api/status"): "read", ("GET", "/api/settings"): "read",
        ("GET", "/api/events"): "read", ("GET", "/api/telemetry"): "read",
        ("HEAD", "/api/status"): "read",
        ("POST", "/api/camera"): "arm", ("POST", "/api/mode"): "arm",
        ("POST", "/api/snapshot"): "snapshot",
    }
    # Programs on this machine may read these without logging in ("localhost_read", on unless
    # set to false). Pictures, streams, files, the page and every action always need the
    # account: a reverse proxy or SSH tunnel on the Pi makes every request look local.
    LOCAL_OPEN = frozenset({"/api/status", "/api/settings", "/api/events", "/api/telemetry",
                            "/api/capabilities", "/api/imaging", "/api/intel", "/api/heatmap",
                            "/api/report", "/api/evidence"})

    def _deny(self, code, msg):
        self.close_connection = True
        # A TLS client may have sent headers and body in separate records.
        # Closing with unread body bytes can reset the TCP connection before
        # the rejection reaches the client. Discard only a small, well-framed
        # body, never parse or execute it, with a strict time limit.
        if self.server.tls_context is not None and self.command == "POST":
            lengths = self.headers.get_all("Content-Length") or []
            if (not self.headers.get("Transfer-Encoding") and len(lengths) == 1
                    and re.fullmatch(r"\d{1,5}", lengths[0].strip())
                    and int(lengths[0]) <= 65536 and not self.headers.get("Expect")):
                timer = threading.Timer(2, self._head_too_slow)
                timer.daemon = True
                timer.start()
                try:
                    self.rfile.read(int(lengths[0]))
                except OSError:
                    pass
                finally:
                    timer.cancel()
        self._send(code, {"error": msg})
        return False

    # Auth order: Bearer token (scoped) -> localhost (metadata only, see LOCAL_OPEN)
    # -> Basic auth (web UI, picamctl). Nothing is ever trusted because of its address alone.
    def _authorized(self):
        hdr = self.headers.get("Authorization", "")
        path = urlparse(self.path).path
        ip = self.client_address[0].replace("::ffff:", "")
        if hdr.startswith("Bearer "):
            digest = hashlib.sha256(hdr[7:].strip().encode()).hexdigest()
            for t in CFG.get("api_tokens") or []:
                if secrets.compare_digest(digest, str(t.get("sha256", ""))):
                    need = self.TOKEN_SCOPE.get((self.command, path))
                    if need and need in (t.get("scopes") or []):
                        self._token_name = str(t.get("name", "?"))[:40]
                        return "token"
                    return self._deny(403, "token '%s' is not allowed to %s %s" % (
                        t.get("name", "?"), self.command, path))
            return self._deny(401, "invalid token")
        if ip in ("127.0.0.1", "::1"):
            # before 2.2 a config without "localhost_read" trusted local programs fully;
            # now a missing key means metadata only, the same as true
            if CFG.get("localhost_read", True) and self.command in ("GET", "HEAD") and path in self.LOCAL_OPEN:
                return "local"
        if hdr.startswith("Basic ") and CFG.get("password"):
            if auth_blocked(ip):
                return self._deny(429, "too many failed logins, wait a few minutes")
            try:
                user, _, pw = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
            except Exception:
                user, pw = "", ""
            if secrets.compare_digest(user.encode(), CFG["user"].encode()) and \
               secrets.compare_digest(pw.encode(), CFG["password"].encode()):
                return "basic"
            auth_fail(ip)
        body = b"Authentication required"
        self.close_connection = True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="PiCam", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return False

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json_body(self):
        """The JSON object a POST sent, {} when it sent no body. BadBody for anything else (too
        large, cut short, not JSON, not an object, NaN or infinite numbers): a broken request is
        refused instead of acting as if it had asked for nothing (it used to turn the camera off)."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True           # the body would stay in the stream
            raise BadBody("chunked or encoded bodies are not supported: send Content-Length")
        if len(self.headers.get_all("Content-Length") or []) > 1:
            self.close_connection = True           # two lengths: which body is meant is unclear
            raise BadBody("more than one Content-Length")
        cl = (self.headers.get("Content-Length") or "0").strip()
        if not re.fullmatch(r"\d{1,9}", cl):
            self.close_connection = True
            raise BadBody("bad Content-Length")
        n = int(cl)
        if n == 0:
            return {}
        if n > 65536:
            self.close_connection = True
            raise BadBody("request body too large")
        data = self.rfile.read(n)
        if len(data) != n:
            self.close_connection = True
            raise BadBody("request body cut short")
        try:
            body = json.loads(data, parse_constant=_no_constant, parse_float=_finite_float, parse_int=_small_int)
        except RecursionError:
            raise BadBody("request body nested too deeply")
        except ValueError as e:
            raise BadBody("request body is not valid JSON" if not isinstance(e, BadBody) else str(e))
        if not isinstance(body, dict):
            raise BadBody("request body must be a JSON object")
        return body

    def do_GET(self):
        if not self._authorized():
            return
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)
        if path in ("/", "/index.html"):
            with open(os.path.join(APP_DIR, "index.html"), "rb") as f:
                page = f.read()
            # cache-busting version for the long-cached static assets
            ver = 0
            try:
                for e in os.scandir(os.path.join(APP_DIR, "static")):
                    if e.name.endswith((".css", ".js")):
                        ver = max(ver, int(e.stat().st_mtime))
            except OSError:
                pass
            return self._send(200, page.replace(b"__V__", str(ver).encode()), "text/html; charset=utf-8",
                              {"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})
        if path in ("/stream.mjpg", "/stream2.mjpg"):
            return self._stream(CAM2 if path == "/stream2.mjpg" else CAM)
        if path == "/stream2.mp4":
            # CAM-02 H.264 as the camera sends it, fragmented MP4 for the browser's MediaSource:
            # ?s=record (full stream, MAX) or ?s=live (small stream, HIGH)
            return self._stream_mp4("live" if q.get("s") == ["live"] else "record")
        if path == "/api/cam2/settings":
            return self._send(200, {"current": CAM2.settings(), "live_modes": cam2.LIVE,
                                    "options": {"rotation": [0, 90, 180, 270], "mode": list(cam2.MODES2),
                                                "power": ["follow", "on", "off"], "motion": ["camera", "pixels"]}})
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/telemetry":
            return self._sse()
        if path == "/api/events":
            return self._send(200, events_since(0)[-50:])
        if path == "/snapshot.jpg":
            # ?src=preview: the live preview frame (small, fast); default: the recording frame
            frame = CAM.current_jpeg(stamp=True) if q.get("src") == ["preview"] else CAM.best_jpeg()[0]
            if not frame:
                return self._send(503, {"error": "camera off"})
            return self._send(200, frame, "image/jpeg")
        if path == "/snapshot2.jpg":
            # ?src=live: the frame as the webcam sent it (cheap, the page's panel polls it);
            # default: with the time burned in
            frame = CAM2.frame() if q.get("src") == ["live"] else CAM2.jpeg()
            if not frame:
                return self._send(503, {"error": "camera 2 off"})
            return self._send(200, frame, "image/jpeg")
        if path == "/api/status":
            return self._send(200, status())
        if path == "/api/settings":
            return self._send(200, settings_view())
        if path == "/api/capabilities":
            return self._send(200, capabilities())
        if path == "/api/imaging":
            return self._send(200, {"current": CFG["imaging"], "sensor": CAM.sensor if CAM.on else {}})
        if path == "/api/intel":
            return self._send(200, {"config": FEATURES["intel"], "state": INTEL.state()})
        if path == "/api/heatmap":
            return self._send(200, INTEL.heatmap())
        if path == "/api/intel/events":
            try:
                since = float(q.get("since", ["0"])[0])
                limit = min(3000, max(1, int(q.get("limit", ["1000"])[0])))
            except ValueError:
                return self._send(400, {"error": "bad query"})
            evs = INTEL.events(since)[-limit:]
            thumbs = _thumb_names()
            for e in evs:
                e["thumb"] = e["id"] + ".jpg" in thumbs
            return self._send(200, evs)
        if path == "/api/report":
            day = q.get("day", [""])[0]
            try:
                d0 = datetime.strptime(day, "%Y-%m-%d") if day else datetime.now().replace(
                    hour=0, minute=0, second=0, microsecond=0)
            except ValueError:
                return self._send(400, {"error": "day must be YYYY-MM-DD"})
            return self._send(200, build_report(d0.timestamp(), d0.timestamp() + 86400, d0.strftime("%Y-%m-%d")))
        if path == "/api/evidence":
            return self._send(200, EVID.summary())
        if path == "/api/recordings":
            return self._send(200, rec_meta(_copy(list_files(REC_DIR, ".mp4")[:500])))
        if path == "/api/snapshots":
            return self._send(200, snap_meta(_copy(list_files(SNAP_DIR, ".jpg")[:200])))
        if path == "/api/features":
            return self._send(200, features_view())
        if path == "/api/timelapses":
            return self._send(200, list_files(TL_DIR, ".mp4")[:60])
        m = re.match(r"^/files/(recordings|snapshots|timelapse|thumbs)/(.+)$", path)
        if m:
            name = unquote(m.group(2))
            if not NAME_RE.match(name):
                return self._send(400, {"error": "bad name"})
            d = {"recordings": REC_DIR, "snapshots": SNAP_DIR, "timelapse": TL_DIR, "thumbs": THUMB_DIR}[m.group(1)]
            fpath = os.path.join(d, name)
            if not os.path.isfile(fpath):
                return self._send(404, {"error": "not found"})
            return self._send_file(fpath, "video/mp4" if name.endswith(".mp4") else "image/jpeg", name, "dl" in q)
        return self._send(404, {"error": "not found"})

    def do_HEAD(self):
        # never start an endless stream for a HEAD request
        if urlparse(self.path).path in ("/stream.mjpg", "/stream2.mjpg", "/stream2.mp4", "/api/telemetry"):
            if self._authorized():
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            return
        self.do_GET()

    def do_POST(self):
        auth = self._authorized()
        if not auth:
            return
        if auth != "token":
            # A page on another site can make the browser send a logged-in request here, but
            # only as a plain form. Demand JSON and, when the browser names the page, our own.
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            origin = self.headers.get("Origin")
            if (ctype != "application/json" or self.headers.get("Sec-Fetch-Site") == "cross-site"
                    or (origin and (urlparse(origin).netloc != self.headers.get("Host", "")
                                     or (self.server.tls_context is not None and urlparse(origin).scheme != "https")))):
                return self._deny(403, "cross-site or non-JSON request refused")
        path = urlparse(self.path).path
        try:
            body = self._json_body()
        except BadBody as e:
            return self._send(400, {"error": str(e)})
        if path == "/api/camera":
            on = body.get("on")
            if not isinstance(on, bool):        # "false", 0, a missing key: never guess
                return self._send(400, {"error": "on must be true or false"})
            who = ("API token " + getattr(self, "_token_name", "?")) if auth == "token" else "the page or picamctl"
            ok = set_camera(on, who)            # OFF is a hold, see set_camera()
            return self._send(200 if ok else 500, status())
        if path == "/api/mode":
            mode = body.get("mode")
            if mode not in MODES:
                return self._send(400, {"error": "mode must be one of " + ", ".join(MODES)})
            ALERTS["paused"] = False
            CAM.set_mode(mode)
            save_state(CAM.on, CAM.mode)
            return self._send(200, status())
        if path == "/api/settings":
            cur = CFG.get("settings", default_settings())
            try:
                if "mirror" in body:
                    _flag(body["mirror"], "mirror")     # strict here; old settings files stay readable
                s = validate_settings(body, cur)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            save_settings(s)
            ok = True
            if any(s[k] != cur.get(k) for k in RESTART_KEYS):
                ok = CAM.reconfigure(s)
            else:  # imaging / pan-zoom only: no restart
                if s["imaging"] != cur.get("imaging"):
                    CAM.set_imaging(s["imaging"])
                if s["ptz"] != cur.get("ptz"):
                    CAM.set_ptz(s["ptz"])
            return self._send(200 if ok else 500, status())
        if path == "/api/imaging":
            cur = CFG["imaging"]
            try:
                preset = body.get("preset")
                if preset is not None:
                    if preset not in optics.IMAGING_PRESETS:
                        raise ValueError("unknown imaging preset")
                    img = optics.validate_imaging(None, optics.IMAGING_PRESETS[preset])
                else:
                    img = optics.validate_imaging(cur, body)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            CAM.set_imaging(img)
            save_settings(CFG["settings"])
            if preset is not None:
                log_event("IMAGING", f"profile {preset}")
            return self._send(200, {"current": CFG["imaging"]})
        if path == "/api/ptz":
            try:
                reset = _flag(body["reset"], "reset") if "reset" in body else False
                ptz = dict(optics.PTZ_DEFAULT) if reset else optics.validate_ptz(CFG["ptz"], body)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            CAM.set_ptz(ptz)
            return self._send(200, {"ptz": CFG["ptz"], "lossless": CAM.lossless})
        if path == "/api/cam2/settings":
            try:
                s = CAM2.set_settings(body)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            except OSError as e:
                return self._send(500, {"error": "could not save: %s" % e})
            return self._send(200, {"current": s, "cam2": CAM2.status()})
        if path == "/api/cam2/ptz":
            try:
                return self._send(200, CAM2.ptz(body))
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            except cam2.cam2net.OnvifError as e:
                return self._send(502, {"error": "camera: %s" % e})
        if path == "/api/snapshot":
            two = str(body.get("cam", 1)) == "2"          # {"cam": 2}: the second camera
            cam = CAM2 if two else CAM
            if not cam.on:
                return self._send(409, {"error": "camera 2 is off" if two else "camera is off"})
            refused = snapshot_refusal()                 # one gate for both cameras
            if refused:
                return self._send(refused[0], {"error": refused[1]})
            try:
                name = cam.snapshot()
            except OSError as e:
                return self._send(500, {"error": "could not save the photo: %s" % e})
            if not name:
                return self._send(409, {"error": "camera 2 is off" if two else "camera is off"})
            try:
                EVID.seal(os.path.join(SNAP_DIR, name), "snapshots")
            except OSError:
                log.exception("seal %s", name)
            return self._send(200, {"saved": name})
        if path == "/api/still":
            if CAM.busy:
                return self._send(409, {"error": "camera is busy"})
            if not CAM.on:
                return self._send(409, {"error": "camera is off"})
            refused = snapshot_refusal()
            if refused:
                return self._send(refused[0], {"error": refused[1]})
            name, err = CAM.capture_still()
            if not name:
                return self._send(409 if err == "camera is off" else 500, {"error": err})
            fpath = os.path.join(SNAP_DIR, name)
            CAM.save_thumb(name, fpath)
            try:
                EVID.seal(fpath, "snapshots")
            except OSError:
                log.exception("seal %s", name)
            return self._send(200, {"saved": name, "size": os.path.getsize(fpath)})
        if path == "/api/delete":
            kind = body.get("type")
            name = str(body.get("name", ""))
            dirs = {"recordings": REC_DIR, "snapshots": SNAP_DIR, "timelapse": TL_DIR}
            if kind not in dirs or not NAME_RE.match(name):
                return self._send(400, {"error": "bad request"})
            if kind == "recordings" and name == CAM.recording_file:
                return self._send(409, {"error": "file is being recorded"})
            if name in EVID.locked:
                return self._send(423, {"error": "file is locked as evidence: unlock it first"})
            try:
                os.remove(os.path.join(dirs[kind], name))
            except FileNotFoundError:
                return self._send(404, {"error": "not found"})
            if kind != "timelapse":
                EVID.forget(name, "delete", kind)
                _remove_thumb(name)
            return self._send(200, {"deleted": name})
        if path == "/api/lock":
            kind = body.get("type", "recordings")
            name = str(body.get("name", ""))
            if kind not in ("recordings", "snapshots") or not NAME_RE.match(name):
                return self._send(400, {"error": "bad request"})
            locked = body.get("locked")
            if not isinstance(locked, bool):     # a missing or "false" value must never unlock evidence
                return self._send(400, {"error": "locked must be true or false"})
            try:
                EVID.set_lock(name, locked, kind)
            except FileNotFoundError:
                return self._send(404, {"error": "not found"})
            log_event("EVID", ("LOCKED " if locked else "UNLOCKED ") + name[:19])
            return self._send(200, {"name": name, "locked": name in EVID.locked})
        if path == "/api/evidence/verify":
            name = str(body.get("name") or "")
            kind = body.get("type", "recordings")
            out = {"chain": EVID.verify_chain()}
            if name:
                if kind not in ("recordings", "snapshots") or not NAME_RE.match(name):
                    return self._send(400, {"error": "bad request"})
                out["file"] = EVID.verify_file(name, kind)
            return self._send(200, out)
        if path == "/api/intel":
            try:
                update_features({"intel": body})
            except (ValueError, TypeError, KeyError, AttributeError) as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"config": FEATURES["intel"], "state": INTEL.state()})
        if path == "/api/intel/reset":
            try:
                INTEL.reset(str(body.get("what")))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"config": FEATURES["intel"], "state": INTEL.state()})
        if path == "/api/report/send":
            if not TG.ready():
                return self._send(409, {"error": "telegram is not linked or not enabled"})
            return self._send(200, {"queued": bool(send_report())})
        if path == "/api/features":
            try:
                body.pop("intel", None)
                update_features(body)
            except (ValueError, TypeError, KeyError, AttributeError) as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, features_view())
        if path == "/api/telegram/link":
            token = str(body.get("token") or "").strip() or FEATURES["telegram"].get("token", "")
            try:
                if not TOKEN_RE.match(token):
                    raise ValueError("invalid bot token")
                chat_id, name, bot = tg_find_chat(token)  # verify before saving anything
                update_features({"telegram": {"token": token, "chat_id": chat_id, "enabled": True}})
                with FEAT_LOCK:
                    FEATURES["telegram"]["chat_name"] = name
                    save_features()
                tg_call(token, "sendMessage", {"chat_id": chat_id, "text":
                        "✅ تم ربط كاميرا المراقبة بهذه المحادثة. ستصلك هنا التنبيهات والمقاطع."}, timeout=20)
            except (ValueError, TelegramError) as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"chat_name": name, "bot": bot, "features": features_view()})
        if path == "/api/telegram/test":
            t = FEATURES["telegram"]
            try:
                tg_call(t.get("token"), "sendMessage", {"chat_id": t.get("chat_id"), "text":
                        "🔔 رسالة تجربة من كاميرا المراقبة " + datetime.now().strftime("%H:%M:%S")}, timeout=20)
                jpeg, _ = CAM.best_jpeg(quality=88)
                if jpeg:
                    tg_call(t["token"], "sendPhoto", {"chat_id": t["chat_id"], "caption": "صورة الآن"},
                            "photo", file_bytes=jpeg, filename="now.jpg", mime="image/jpeg", timeout=30)
            except TelegramError as e:
                return self._send(502, {"error": str(e)})
            return self._send(200, {"sent": True})
        if path == "/api/presence/this":
            ip = self.client_address[0].replace("::ffff:", "")
            if ip.startswith("100.") or ip in ("127.0.0.1", "::1") or ":" in ip:
                return self._send(400, {"error": "open this page from the device itself while it is on the home Wi-Fi (not via Tailscale)"})
            mac = AUTO.lookup_mac(ip)
            if not mac:
                return self._send(404, {"error": "could not resolve this device on the LAN"})
            devs = [d for d in FEATURES["presence"]["devices"] if d["mac"] != mac]
            devs.append({"mac": mac, "name": str(body.get("name") or "PHONE")[:30]})
            try:
                update_features({"presence": {"devices": devs}})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"mac": mac, "features": features_view()})
        if path == "/api/timelapse/build":
            if TL.building:
                return self._send(409, {"error": "a timelapse build is already running"})
            TL.build_today_async()
            return self._send(202, {"started": True})
        return self._send(404, {"error": "not found"})

    STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                    ".woff2": "font/woff2", ".ttf": "font/ttf", ".svg": "image/svg+xml", ".png": "image/png",
                    ".txt": "text/plain"}

    def _static(self, rel):
        """HUD assets (css/js/fonts) with a one-year cache; the page links them with ?v=."""
        rel = unquote(rel)
        if ".." in rel or rel.startswith("/") or not re.match(r"^[A-Za-z0-9_\-./]+$", rel):
            return self._send(400, {"error": "bad path"})
        fpath = os.path.join(APP_DIR, "static", rel)
        ctype = self.STATIC_TYPES.get(os.path.splitext(rel)[1])
        if not ctype or not os.path.isfile(fpath):
            return self._send(404, {"error": "not found"})
        with open(fpath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    _sse_clients = 0
    _stream_clients = 0
    _sse_lock = threading.Lock()

    def _sse(self):
        """Server-Sent Events: telemetry 4x per second plus new event-log entries."""
        with Handler._sse_lock:
            if Handler._sse_clients >= 6:
                return self._send(503, {"error": "too many telemetry clients"})
            Handler._sse_clients += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            last_seq = 0
            backlog = events_since(0)[-30:]
            if backlog:
                last_seq = backlog[-1]["seq"]
                self.wfile.write(b"event: log\ndata: " + json.dumps(backlog).encode() + b"\n\n")
            self.wfile.write(b"retry: 2000\n\n")
            while True:
                self.wfile.write(b"data: " + json.dumps(telemetry()).encode() + b"\n\n")
                new = events_since(last_seq)
                if new:
                    last_seq = new[-1]["seq"]
                    self.wfile.write(b"event: log\ndata: " + json.dumps(new).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            with Handler._sse_lock:
                Handler._sse_clients -= 1

    def _stream(self, cam):
        """MJPEG to one viewer from cam.live (CAM or CAM2)."""
        if not cam.on:
            return self._send(503, {"error": "camera off"})
        with Handler._sse_lock:
            if Handler._stream_clients >= 8:
                return self._send(503, {"error": "too many live viewers"})
            Handler._stream_clients += 1
        try:
            self.send_response(200)
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            live = cam.live
            last = -1
            touch = getattr(cam, "touch_mjpeg", None)    # a network CAM-02 makes MJPEG only while watched
            while cam.on:
                if touch:
                    touch()
                with live.cond:
                    live.cond.wait_for(lambda: live.count != last or not cam.on, timeout=5)
                    frame, fresh, last = live.frame, live.count != last, live.count
                if not cam.on:
                    break
                if not frame or not fresh:
                    continue
                self.wfile.write(b"--FRAME\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            with Handler._sse_lock:
                Handler._stream_clients -= 1

    def _stream_mp4(self, which):
        """CAM-02's own H.264, remuxed to fragmented MP4 for one viewer (no decoding on the Pi)."""
        p, err = CAM2.open_viewer(which)
        if p is None:
            return self._send(503, {"error": err})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            out = p.proc.stdout
            while True:
                data = out.read1(1 << 16)
                if not data:
                    break
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError, ValueError):
            pass
        finally:
            CAM2.close_viewer(p)

    def _send_file(self, fpath, ctype, name, download):
        size = os.path.getsize(fpath)
        start, end = 0, size - 1
        code = 200
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng or "")
        if m and size > 0:
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            elif m.group(2):
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "private, max-age=3600" if "/thumbs/" in self.path else "no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(fpath, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True


class Server(ThreadingHTTPServer):
    """One thread per connection, with a ceiling: without one, any device on the network could
    open connections until the Pi runs out of memory and the camera service is killed."""
    daemon_threads = True
    allow_reuse_address = True
    MAX_CONNECTIONS = 48     # whole server (live views 8, telemetry 6, the rest short requests)
    MAX_PER_CLIENT = 16      # one address; a browser with the HUD open uses about 4-8

    def __init__(self, *args, tls_context=None, **kwargs):
        self.tls_context = tls_context
        super().__init__(*args, **kwargs)
        self._conn_lock = threading.Lock()
        self._open = {}                          # socket -> client address
        self._per_ip = collections.Counter()
        self._refused_logged = 0.0

    def verify_request(self, request, client_address):
        ip = client_address[0]
        with self._conn_lock:
            full = len(self._open) >= self.MAX_CONNECTIONS or self._per_ip[ip] >= self.MAX_PER_CLIENT
            if not full:
                self._open[request] = ip
                self._per_ip[ip] += 1
        if full and time.time() - self._refused_logged > 60:
            self._refused_logged = time.time()
            log.warning("connection limit reached (%d open, %d from %s): refusing", len(self._open), self._per_ip[ip], ip)
            log_event("SEC", f"connection limit {ip}")
        return not full

    def process_request_thread(self, request, client_address):
        if self.tls_context is None:
            return super().process_request_thread(request, client_address)
        # Reserve the connection slot before doing a bounded handshake in its worker.
        wrapped = None
        handshake_ok = False
        try:
            request.settimeout(10)
            wrapped = self.tls_context.wrap_socket(request, server_side=True,
                                                   do_handshake_on_connect=False)
            wrapped.do_handshake()
            handshake_ok = True
            self.finish_request(wrapped, client_address)
        except OSError:
            pass
        except Exception:
            self.handle_error(request, client_address)
        finally:
            if wrapped is not None:
                if handshake_ok:
                    try:
                        wrapped.settimeout(0.5)
                        raw = wrapped.unwrap()
                        raw.close()
                    except OSError:
                        pass
                wrapped.close()
            self.shutdown_request(request)  # original socket owns the accounting slot

    def shutdown_request(self, request):
        with self._conn_lock:
            ip = self._open.pop(request, None)
            if ip is not None:
                self._per_ip[ip] -= 1
                if self._per_ip[ip] <= 0:
                    del self._per_ip[ip]
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return      # the viewer went away: not worth a traceback
        log.exception("request from %s failed", client_address[0])


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("picamera2").setLevel(logging.WARNING)
    # Invalid TLS configuration is fatal, never a fallback to plaintext.
    try:
        tls_context = tls_transport.server_context(CFG)
    except (ValueError, OSError) as exc:
        raise SystemExit("Invalid HTTPS configuration: " + str(exc)) from None
    for d in (REC_DIR, SNAP_DIR, THUMB_DIR):
        os.makedirs(d, exist_ok=True)
    if not CFG.get("password"):
        log.warning("no password set in %s: the web page and all actions are locked "
                    "(set one with: sudo picamctl passwd)", CONFIG_PATH)

    # temporary files of state writes cut off by a power cut (their names carry the writer)
    for f in glob.glob(os.path.join(DATA_DIR, "*.json.*.tmp")):
        try:
            os.remove(f)
        except OSError:
            pass
    load_event_log()
    apply_settings(CFG, load_settings())
    # leftovers of an interrupted rotation pass, and empty clips left by a power cut
    for f in os.listdir(REC_DIR):
        fp = os.path.join(REC_DIR, f)
        try:
            if f.endswith(".rot.tmp") or (f.endswith(".mp4") and os.path.getsize(fp) == 0):
                os.remove(fp)
                log.info("removed leftover %s", f)
        except OSError:
            pass
    CAM.recover_pending()
    CAM2.recover()

    st = load_state()
    CAM.mode = st["mode"]
    HOLD["off"] = st["held_off"]
    # "boot_camera": "on" (always start the camera with the service) or "last" (restore state);
    # a camera held off by its owner stays off either way
    if st["unreadable"]:
        log.warning("%s cannot be read: the camera stays off until switched on", STATE_PATH)
        log_event("HEALTH", "STATE FILE UNREADABLE // CAMERA HELD OFF")
        TG.send_text("⚠️ ملف حالة الكاميرا تالف، فبقيت الكاميرا مطفأة. شغّلها من الصفحة.")
    elif st["held_off"]:
        log_event("CAM", "HELD OFF BY OWNER // NOT STARTED")
    if boot_wants_camera(CFG, st):
        def first_start():
            # the camera may not be ready right after boot: the watchdog keeps retrying.
            # Under the power lock and with the hold read again, like any other start.
            with _POWER_LOCK:
                if HOLD["off"]:
                    return
                started = CAM.start()
                if started:
                    save_state(CAM.on, CAM.mode)
            if not started:
                log_event("CAM", "FAULT: start failed, retrying")
        threading.Thread(target=first_start, daemon=True).start()

    threading.Thread(target=retention_loop, daemon=True, name="retention").start()
    threading.Thread(target=housekeeping_loop, daemon=True, name="housekeeping").start()
    CAM2.begin()

    srv = Server(("0.0.0.0", int(CFG["port"])), Handler, tls_context=tls_context)

    def on_signal(signum, frame):
        log.info("signal %s, shutting down", signum)

        def down():
            CAM2.shutdown()               # first, so its capture ending is not taken for a fault
            srv.shutdown()
        threading.Thread(target=down, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log.info("PiCam %s listening on %s port %s", VERSION, "HTTPS" if tls_context else "HTTP", CFG["port"])
    try:
        srv.serve_forever()
    finally:
        CAM2.shutdown()
        CAM.shutdown()
        CAM2.wait_finished(30)            # its last clip: MP4 + seal
        INTEL.flush()
        srv.server_close()


if __name__ == "__main__":
    main()
