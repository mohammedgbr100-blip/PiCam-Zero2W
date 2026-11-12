r"""CAM-02: a second camera, either a USB webcam (UVC) or a network camera with RTSP (Tapo ...).

A USB webcam's MJPEG frames go to LiveFrames all the time; a network camera makes MJPEG only
while someone watches it in an MJPEG quality (or motion is set to "pixels"), see below.
The live view (/stream2.mjpg), photos and motion detection read LiveFrames the same way.
Recording differs.

USB webcam ("source": "usb"). Read with v4l2-ctl and 4 capture buffers (see capture_cmds for
why not ffmpeg). Webcams compress to MJPEG themselves, so the live view is a stream copy.
Clips are encoded from those frames:

  v4l2-ctl --stream-mmap=4 --MJPEG--> JpegSplitter --> LiveFrames --> /stream2.mjpg, photos
                                                   \-> pre-roll (pre_seconds of frames)
                                                   \-> motion thread (5 Hz, JPEG decoded at 1/8 size)
  recording: frames --FramePacer (constant fps)--> ffmpeg (MJPEG in, H.264 out) --> <name>.ts

Network camera ("source": "rtsp"). The camera sends H.264 twice: a full stream (recordings,
copied as it is: no decoding, no encoding, almost no CPU) and a small one. Each runs through
a TsFeed (one RTSP connection however many use it); the full one is always on and is the
heartbeat, the small one only while it is used. TsRing keeps the last pre_seconds from a
keyframe on, so a motion clip starts before the motion. Motion and person events come from
the camera itself over ONVIF (cam2net.EventWatcher) unless motion is set to "pixels":

  ffmpeg rtsp .../stream1 -c copy -> MPEG-TS -> TsFeed "record" -> TsRing (pre-roll) -> TsClip -> <name>.ts
                                                            \-> Pipe: fragmented MP4 -> /stream2.mp4?s=record
                                                            \-> keyframe JPEG for photos and Telegram
  ffmpeg rtsp .../stream2 -c copy -> MPEG-TS -> TsFeed "live" -> Pipe: fragmented MP4 -> /stream2.mp4?s=live
                     (only while used)                      \-> Pipe: MJPEG -> JpegSplitter -> LiveFrames
  ONVIF (port 2020): PullPoint events IsMotion / IsPeople -> clips and alerts; PTZ -> /api/cam2/ptz

Either way the finished clip is a stream copy .ts -> .mp4, then on_clip_ready (seal,
Telegram). MPEG-TS first because it plays up to its last frame after a power cut and needs
no codec header up front. A .ts left by a crash is finished on the next start (recover).
The archive only lists .mp4, so a clip shows up there once it is finished.

By default CAM-02 follows the main camera: the same on/off switch (Camera.want_on) and
recording mode; its own settings (SETTINGS, saved in <data_dir>/cam2.json from the page) can
give it its own power and mode, live quality, rotation, mirror and motion source. Pre/post
seconds, segment length and motion thresholds come from the main config. Files are named
<time>_motion_cam2.mp4, <time>_cont_cam2.mp4 and <time>_cam2.jpg.

The camera's password stays out of process lists and logs: ffmpeg gets the RTSP address from
a 0600 file (concat demuxer), and error texts are passed through redact().

No Picamera2 here: the pure parts (format list, frame splitting, pacing, mode choice, TS
pre-roll) are tested in tests/test_units.py.
"""
import collections
import glob
import io
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import cam2net

log = logging.getLogger("picam.cam2")

# Live view of a network camera, chosen on the page (OPTICS > CAM-02 LIVE). Measured on a Pi
# Zero 2 W next to a recording CAM-01 (docs/CAMERA-NOTES.md): MJPEG is made here and costs CPU,
# H.264 is the camera's own stream passed through (the browser decodes it, MediaSource).
LIVE = {
    "LOW": {"kind": "mjpeg", "fps": 2, "label": "MJPEG 640x360 @2", "cpu": "~15 %"},
    "BALANCED": {"kind": "mjpeg", "fps": 5, "label": "MJPEG 640x360 @5", "cpu": "~30 %"},
    "HIGH": {"kind": "h264", "stream": "live", "label": "H.264 640x360 @15", "cpu": "~3 %"},
    "MAX": {"kind": "h264", "stream": "record", "label": "H.264 2304x1296 @15", "cpu": "~3 %"},
}
MAX_VIEWERS = 3                 # H.264 viewers at once (each is one ffmpeg remuxing, ~3 %)
MJPEG_IDLE_S = 15               # the MJPEG maker stops this long after the last MJPEG viewer
# CAM-02's own settings (DATA_DIR/cam2.json, changed from the page), independent of CAM-01
SETTINGS = {
    "live": "MAX",              # one of LIVE
    "rotation": 0,              # clockwise, shown by the page, tagged on clips, applied to photos
    "mirror": False,
    "mode": "follow",           # recording mode: follow CAM-01, or off / motion / continuous
    "power": "follow",          # on/off: follow CAM-01, or on / off
    "motion": "camera",         # network camera: "camera" (its own detection, ONVIF events) or "pixels"
}
MODES2 = ("follow", "off", "motion", "continuous")

# config.json "cam2": {...} (any of these keys), or false to switch CAM-02 off.
# ("usb_camera", its name before network cameras, is still read when "cam2" is absent.)
DEFAULTS = {
    "enabled": True,          # use the camera whenever there is one
    "source": "auto",         # "usb", "rtsp", or auto: rtsp when "host" is set, else usb
    "name": "",               # shown on the page; default: the webcam's name or "RTSP <host>"
    # --- network camera (rtsp) ---
    "host": "",               # e.g. 192.0.2.10: give the camera a fixed address in the router
    "port": 554,
    "user": "",               # the camera account (Tapo app: Advanced Settings > Camera Account)
    "password": "",           # set with: sudo picamctl camera2
    "live_stream": "stream2",   # small stream: live view, motion (Tapo: 640x360)
    "record_stream": "stream1",  # full stream: recordings, copied as it is
    "onvif_port": 2020,         # events (motion, person), pan/tilt; Tapo: 2020
    # --- USB webcam ---
    "device": "auto",         # or a path: /dev/video1, /dev/v4l/by-id/usb-...-video-index0
    # 640x480: recording costs ~35 % of one core on a Pi Zero 2 W next to the main camera;
    # 1280x720 costs ~90 % (MJPEG decoding is software only) and heats it to the governor
    "width": 640,
    "height": 480,
    "fps": 10,
    "format": "auto",         # "mjpeg", "yuyv", or auto (MJPEG when the camera offers it)
    "encoder": "auto",        # "h264_v4l2m2m" (hardware), "libx264" (CPU), auto = hardware, then CPU
    "bitrate": 1500000,
    "record": True,           # false: live view and photos only
    "motion": True,           # its own motion detection (starts its clips, sends its alerts)
    "live_fps": 5,            # frame rate of the small CAM-02 panel on the page (MAX/SRC get all)
}
INPUTS = {"mjpeg": "mjpeg", "yuyv": "yuyv422"}
RAW_MAX = (640, 480)          # software MJPEG costs CPU: raw-only webcams stay small
STALL_S = 10                  # no frame for this long: restart the capture
SUFFIX = "_cam2"
FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def cam2_config(cfg):
    """DEFAULTS merged with config.json "cam2" (or the older "usb_camera"). A broken value
    switches CAM-02 off (reason in "_error") instead of stopping the whole service."""
    c = dict(DEFAULTS)
    raw = cfg.get("cam2", cfg.get("usb_camera", {}))
    if raw is False:
        c["enabled"] = False
        return c
    if isinstance(raw, dict):
        c.update({k: v for k, v in raw.items() if k in DEFAULTS})
    try:
        c["width"] = max(160, int(c["width"]))
        c["height"] = max(120, int(c["height"]))
        c["fps"] = max(1, min(30, int(c["fps"])))
        c["live_fps"] = max(1, min(30, int(c["live_fps"])))
        c["bitrate"] = max(200000, int(c["bitrate"]))
        c["port"] = int(c["port"])
        c["onvif_port"] = int(c["onvif_port"])
        for k in ("host", "user", "password", "live_stream", "record_stream", "name"):
            c[k] = str(c[k] or "")
        if c["source"] not in ("auto", "usb", "rtsp"):
            raise ValueError("source must be auto, usb or rtsp")
        if c["source"] == "auto":
            c["source"] = "rtsp" if c["host"] else "usb"
        if c["source"] == "rtsp" and not (isinstance(raw, dict) and "fps" in raw):
            # the live picture is decoded and made into JPEG here: ~30 % of a Pi Zero 2 W core
            # at 5 fps, ~70 % at 10 (ffmpeg's MJPEG encoder, measured). Recordings keep the
            # camera's own frame rate either way.
            c["fps"] = 5
        if c["source"] == "rtsp" and not re.match(r"^[A-Za-z0-9.\-]+$", c["host"]):
            raise ValueError("rtsp needs a host (IP address or name)")
        for k in ("live_stream", "record_stream"):
            if not re.match(r"^[A-Za-z0-9_\-./]+$", c[k]):
                raise ValueError(k + " is not a stream path")
    except (TypeError, ValueError) as e:
        c = dict(DEFAULTS, enabled=False, source="usb", _error="bad cam2 config: %s" % e)
    return c


def guard_reason(limit, temp, gov_fps, throttled):
    """Why CAM-02 must be switched off now, or None. CAM-01 is the main camera: before the
    thermal governor has to slow it down, CAM-02 goes off (picam.cam2_guard). Reasons: the CPU
    at or above limit (config cam2_guard_c; 0 or false = never), the governor already active,
    or under-voltage / throttling right now (bits 0 and 2 of get_throttled; the high bits only
    say it happened since boot). Pure: tested."""
    try:
        limit = float(limit or 0)
    except (TypeError, ValueError):
        limit = 76.5
    if limit <= 0:
        return None
    if temp is not None and temp >= limit:
        return "CPU %.1f C" % temp
    if gov_fps:
        return "thermal governor active (CAM-01 at %s fps)" % gov_fps
    if throttled is not None and throttled & 0x5:
        return "under-voltage or throttling now"
    return None


def validate_settings(cur, patch, source="rtsp"):
    """CAM-02 settings from the page: a copy of cur with the valid keys of patch; ValueError
    for a bad value. Pure: tested."""
    s = dict(SETTINGS)
    s.update({k: v for k, v in (cur or {}).items() if k in SETTINGS})
    for k, v in (patch or {}).items():
        if k not in SETTINGS:
            continue
        if k == "live" and v not in LIVE:
            raise ValueError("live must be one of " + ", ".join(LIVE))
        if k == "rotation" and v not in (0, 90, 180, 270):
            raise ValueError("rotation must be 0, 90, 180 or 270")
        if k == "mirror" and not isinstance(v, bool):
            raise ValueError("mirror must be true or false")
        if k == "mode" and v not in MODES2:
            raise ValueError("mode must be one of " + ", ".join(MODES2))
        if k == "power" and v not in ("follow", "on", "off"):
            raise ValueError("power must be follow, on or off")
        if k == "motion" and v not in ("camera", "pixels"):
            raise ValueError("motion must be camera or pixels")
        s[k] = v
    if source == "usb":
        s["motion"] = "pixels"                  # a webcam has no detection of its own
        if LIVE[s["live"]]["kind"] == "h264":
            s["live"] = "BALANCED"              # its picture is MJPEG already
    return s


def rtsp_url(c, stream, secret=True):
    """rtsp://user:password@host:port/stream; secret=False leaves the login out (for showing)."""
    login = ""
    if secret and c["user"]:
        login = urllib.parse.quote(c["user"], safe="")
        if c["password"]:
            login += ":" + urllib.parse.quote(c["password"], safe="")
        login += "@"
    return "rtsp://%s%s:%d/%s" % (login, c["host"], c["port"], stream.lstrip("/"))


_LOGIN_RE = re.compile(r"(rtsps?://)[^@/\s]*@")


def redact(text):
    """Error texts from ffmpeg may repeat the address with the login: hide it."""
    return _LOGIN_RE.sub(r"\1***@", text or "")


def rtsp_input(url, secret_dir):
    """ffmpeg input options for an RTSP address without putting it on the command line (every
    local user can read command lines): a 0600 ffconcat file with the address, read by the
    concat demuxer, which opens it over TCP. Returns the options (the file is reused)."""
    path = os.path.join(secret_dir, "%08x.ffconcat" % (hash(url) & 0xffffffff))
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("ffconcat version 1.0\nfile '%s'\noption rtsp_transport tcp\n" % url.replace("'", "'\\''"))
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist", "file,rtsp,rtp,tcp,udp", "-i", path]


def rtsp_live_cmds(inp, fps):
    """Small stream -> MJPEG frames at fps. Decoding 640x360 H.264 is cheap (~11 % of a core
    at 15 fps); the JPEG encoding is what costs (about 50 ms a frame on a Pi Zero 2 W)."""
    return [["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", *inp,
             "-an", "-vf", "fps=%d" % fps, "-c:v", "mjpeg", "-huffman", "default", "-q:v", "7",
             "-f", "mjpeg", "pipe:1"]]


TS_PKT = 188
TS_PMT_PID = 0x1000           # ffmpeg's defaults, given explicitly so TsRing can rely on them
TS_VIDEO_PID = 0x100


def rtsp_record_cmds(inp):
    """Full stream, video only, copied into MPEG-TS on stdout (keyframes are marked with the
    random access flag, which TsRing looks for)."""
    return [["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *inp, "-map", "0:v:0", "-c:v", "copy",
             "-f", "mpegts", "-mpegts_pmt_start_pid", str(TS_PMT_PID), "-mpegts_start_pid", str(TS_VIDEO_PID),
             "pipe:1"]]


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _node_num(path):
    m = re.search(r"(\d+)$", path)
    return int(m.group(1)) if m else 0


def find_devices():
    """USB (UVC) cameras as [(path, name)], stable /dev/v4l/by-id links first.
    A UVC camera has two nodes: index 0 is the picture, index 1 is metadata."""
    out, seen = [], set()
    for link in sorted(glob.glob("/dev/v4l/by-id/*-video-index0")):
        real = os.path.realpath(link)
        if real not in seen:
            seen.add(real)
            out.append((link, _read("/sys/class/video4linux/%s/name" % os.path.basename(real))
                        or os.path.basename(link)))
    for node in sorted(glob.glob("/sys/class/video4linux/video*"), key=_node_num):
        dev = "/dev/" + os.path.basename(node)
        if dev in seen:
            continue
        driver = os.path.basename(os.path.realpath(os.path.join(node, "device", "driver")))
        if driver == "uvcvideo" and _read(os.path.join(node, "index")) in ("0", None):
            seen.add(dev)
            out.append((dev, _read(os.path.join(node, "name")) or dev))
    return out


_FMT_RE = re.compile(r"\b(Raw|Compressed)\s*:\s*(\S+)\s*:(.*)$")
_WH_RE = re.compile(r"^(\d{2,5})x(\d{2,5})$")


def parse_formats(text):
    """Formats and frame sizes from `ffmpeg -f v4l2 -list_formats all -i DEV` (its stderr):
    {"mjpeg": [(1280, 720), ...], "yuyv422": [...]}. An empty list means the camera takes a
    range of sizes that is not listed one by one."""
    out = {}
    for line in text.splitlines():
        m = _FMT_RE.search(line)
        if not m:
            continue
        sizes = out.setdefault(m.group(2), [])
        for tok in m.group(3).split():
            s = _WH_RE.match(tok)
            if s and (int(s.group(1)), int(s.group(2))) not in sizes:
                sizes.append((int(s.group(1)), int(s.group(2))))
    return out


def best_size(sizes, want_w, want_h):
    """The wanted size if offered, else the largest one that fits in it, else the smallest."""
    if not sizes or (want_w, want_h) in sizes:
        return (want_w, want_h)
    fit = [s for s in sizes if s[0] <= want_w and s[1] <= want_h]
    if fit:
        return max(fit, key=lambda s: s[0] * s[1])
    return min(sizes, key=lambda s: s[0] * s[1])


def pick_mode(formats, want_w, want_h, prefer="auto"):
    """(ffmpeg input format, (w, h)) to ask the webcam for, or (None, None) if it offers
    nothing usable. MJPEG goes through untouched; raw YUYV is compressed here."""
    order = [INPUTS[prefer]] if prefer in INPUTS else ["mjpeg", "yuyv422"]
    if not formats:                       # the list could not be read: just try
        return order[0], (want_w, want_h)
    for name in order:
        if name in formats:
            if name != "mjpeg":
                want_w, want_h = min(want_w, RAW_MAX[0]), min(want_h, RAW_MAX[1])
            return name, best_size(formats[name], want_w, want_h)
    return None, None


def probe_formats(dev, timeout=10):
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-f", "v4l2", "-list_formats", "all", "-i", dev],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return parse_formats(r.stderr)


BUFFERS = 4                   # V4L2 capture buffers (see capture_cmds)


def capture_cmds(dev, fmt, size, fps):
    """The capture pipeline, as a list of commands piped into each other; the last one writes
    MJPEG to stdout. v4l2-ctl reads the webcam with BUFFERS buffers. Not ffmpeg's V4L2 input:
    it asks the driver for up to 256, each one a whole raw frame of kernel memory that cannot
    be swapped (1.8 MB at 1280x720). On a 512 MB Pi Zero 2 W that brought the OOM killer,
    which killed PiCam. MJPEG goes out as the camera made it; raw YUYV is compressed by ffmpeg."""
    w, h = size
    v4l = ["v4l2-ctl", "-d", dev, "--set-fmt-video=width=%d,height=%d,pixelformat=%s"
           % (w, h, "MJPG" if fmt == "mjpeg" else "YUYV"),
           "--set-parm=%d" % fps, "--stream-mmap=%d" % BUFFERS, "--stream-to=-"]
    if fmt == "mjpeg":
        return [v4l]
    return [v4l, ["ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
                  "-f", "rawvideo", "-pix_fmt", "yuyv422", "-video_size", "%dx%d" % (w, h),
                  "-framerate", str(fps), "-i", "pipe:0", "-c:v", "mjpeg", "-q:v", "5", "-f", "mjpeg", "pipe:1"]]


class Capture:
    """The running capture pipeline (capture_cmds). .stdout gives MJPEG; the last lines the
    processes print on stderr are kept for the error message."""

    def __init__(self, cmds):
        self.procs = []
        self.tail = collections.deque(maxlen=8)
        prev = None
        try:
            for cmd in cmds:
                p = subprocess.Popen(cmd, stdin=prev.stdout if prev else subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if prev is not None:
                    prev.stdout.close()          # the next process owns that pipe now
                self.procs.append(p)
                threading.Thread(target=self._drain, args=(p.stderr,), daemon=True, name="cam2-err").start()
                prev = p
        except OSError:
            self.stop()
            raise
        self.stdout = prev.stdout

    def _drain(self, f):
        try:
            for line in iter(f.readline, b""):
                s = line.decode("utf-8", "replace").strip()
                if s:
                    self.tail.append(s[:200])
        except (OSError, ValueError):
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass

    def error(self):
        return self.tail[-1] if self.tail else None

    def stop(self, timeout=3):
        """End every process (they may have ended already). Returns the first non-zero exit code."""
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        rc = 0
        for p in self.procs:
            try:
                r = p.wait(timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                r = p.wait()
            if r and not rc:
                rc = r
        if self.procs:
            try:
                self.procs[-1].stdout.close()
            except (OSError, ValueError):
                pass
        return rc


def record_cmd(path, fps, encoder, bitrate, stamp=None):
    """ffmpeg: MJPEG frames on stdin -> H.264 in MPEG-TS. stamp = (font file, font size, t0):
    burn in the local time of each frame, t0 = capture time of the first frame (the frames
    arrive at a constant rate, see FramePacer, so frame n was taken at t0 + n / fps)."""
    vf = []
    if stamp:
        font, size, t0 = stamp
        vf.append("drawtext=fontfile=%s:text='%%{pts\\:localtime\\:%.3f}':x=%d:y=%d:fontsize=%d"
                  ":fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=%d"
                  % (font, t0, size // 2, size // 2, size, max(2, size // 6)))
    # webcam MJPEG is 4:2:2; the encoder takes 4:2:0. The default (bicubic) conversion cost
    # 4x the JPEG decoding on a Pi Zero 2 W (6.0 against 1.6 s of CPU for 50 frames at 720p);
    # fast_bilinear halves the whole chain and the colours measure the same
    vf.append("scale=flags=fast_bilinear,format=yuv420p")
    # one decoder and one filter thread: 10 fps needs no more, and each thread costs memory
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-filter_threads", "1",
           "-f", "mjpeg", "-framerate", str(fps), "-i", "pipe:0", "-an", "-vf", ",".join(vf)]
    if encoder == "libx264":
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-maxrate", str(bitrate), "-bufsize", str(bitrate * 2)]
    elif encoder == "h264_v4l2m2m":
        # 4 input buffers instead of 16: less of the memory the main camera's pipeline needs too
        cmd += ["-c:v", encoder, "-b:v", str(bitrate), "-num_output_buffers", "4"]
    else:
        cmd += ["-c:v", encoder, "-b:v", str(bitrate)]
    return cmd + ["-g", str(fps * 2), "-f", "mpegts", path]


def small_gray(jpeg, width=160):
    """A JPEG frame as a small grey int16 image (about `width` pixels wide) for motion
    detection. The JPEG decoder scales while it decodes (1/2 to 1/8), so this is cheap."""
    try:
        img = Image.open(io.BytesIO(jpeg))
        w, h = img.size
        img.draft("L", (width, max(1, h * width // max(1, w))))
        a = np.asarray(img.convert("L")).astype(np.int16)
    except Exception:
        return None
    step = max(1, round(a.shape[1] / width))
    return a[::step, ::step]


class JpegSplitter:
    """Cuts the MJPEG byte stream from ffmpeg into whole JPEG frames. A frame runs from one
    start marker (FF D8 FF) to the next; zero padding after its end marker is removed, and a
    frame cut off by the camera (no end marker FF D9, e.g. in low light) is dropped."""
    MAX = 8 << 20
    SOI = b"\xff\xd8\xff"

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        b = self.buf
        b += data
        out = []
        s = b.find(self.SOI)
        if s < 0:
            del b[:max(0, len(b) - 2)]           # keep 2 bytes: they may begin a start marker
            return out
        if s:
            del b[:s]
        while True:
            e = b.find(self.SOI, 3)              # start of the next frame
            if e < 0:
                tail = bytes(b).rstrip(b"\x00")
                if len(tail) > 4 and tail.endswith(b"\xff\xd9"):
                    out.append(tail)             # a whole frame and nothing after it yet
                    b.clear()
                elif len(b) > self.MAX:
                    b.clear()                    # garbage: start again at the next frame
                return out
            piece = bytes(b[:e]).rstrip(b"\x00")
            if piece.endswith(b"\xff\xd9"):
                out.append(piece)
            del b[:e]


class FramePacer:
    """Frames with capture times in, a constant frame rate out: a frame is repeated across
    gaps and extra frames are dropped. Clip length and burned-in time stay right when the
    webcam slows down in the dark (most do) or sends faster than asked."""

    def __init__(self, fps, max_gap_s=15.0):
        self.step = 1.0 / fps
        self.max_rep = int(max_gap_s * fps)
        self.next = None
        self.last = None

    def push(self, t, frame):
        """Returns the frames to write now: the previous frame, once for every slot boundary
        passed. Boundaries sit half a frame after the slots, so a camera at the clip's own
        rate with a little timing jitter gives exactly one frame per slot."""
        out = []
        if self.next is None:
            self.next = t + self.step / 2
        else:
            n = 0
            while self.next < t and n < self.max_rep:
                out.append(self.last)
                self.next += self.step
                n += 1
            if self.next < t:                    # a very long gap: do not fill all of it
                self.next = t + self.step / 2    # (the burned-in time runs behind after it)
        self.last = frame
        return out

    def flush(self):
        return [self.last] if self.last is not None else []


class Clip:
    """One recording: paced frames go through a queue to its own ffmpeg, so a slow encoder
    never holds up the live view. Frame times are time.monotonic()."""

    def __init__(self, path, name, kind, fps, cmd):
        self.path, self.name, self.kind = path, name, kind
        self.started = time.monotonic()
        self.pacer = FramePacer(fps)
        self.q = queue.Queue(maxsize=fps * 10)  # 10 s of backlog at most (memory)
        self.written = 0
        self.dropped = 0
        self.fps = fps
        self.closing = False
        self.err = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.err)
        except OSError:
            self.err.close()
            raise
        self.thread = threading.Thread(target=self._write, daemon=True, name="cam2-rec")
        self.thread.start()

    def push(self, t, frame):
        for f in self.pacer.push(t, frame):
            try:
                self.q.put_nowait(f)
            except queue.Full:
                self.dropped += 1

    def _write(self):
        try:
            while True:
                try:
                    f = self.q.get(timeout=1)
                except queue.Empty:
                    if self.closing:             # everything queued is written: end of input
                        break
                    continue
                self.proc.stdin.write(f)
                self.written += 1
        except (OSError, ValueError):
            pass                                 # ffmpeg is gone: alive() says so
        finally:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass

    def alive(self):
        return self.proc.poll() is None

    def finish(self, timeout=30):
        """Last frame, end of input, wait for ffmpeg. Returns (exit code, its error text).
        A backlog (an encoder that fell behind) is written out first, with time for it."""
        for f in self.pacer.flush():
            try:
                self.q.put_nowait(f)
            except queue.Full:
                self.dropped += 1
        self.closing = True                      # the writer stops once the queue is empty
        self.thread.join(timeout + 2 * self.q.qsize() / self.fps)
        if self.thread.is_alive():               # ffmpeg stopped reading: give up on it
            self.proc.kill()
            self.thread.join(5)
        try:
            rc = self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            rc = self.proc.wait()
        try:                                     # read only now: ffmpeg shares the file offset
            self.err.seek(0)
            text = self.err.read()[-600:].decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            text = ""
        finally:
            self.err.close()
        return rc, text


class TsRing:
    """MPEG-TS from ffmpeg (rtsp_record_cmds) cut into whole 188-byte packets and grouped into
    runs that each start at a video keyframe. Keeps enough runs for the pre-roll: the oldest
    run kept starts at or before keep_s seconds ago. Also keeps the latest PAT and PMT, which a
    clip needs in front."""

    def __init__(self, keep_s):
        self.keep_s = keep_s
        self.reset()

    def reset(self):
        self.buf = bytearray()
        self.runs = collections.deque()       # [start time, bytearray] each from a keyframe
        self.pat = self.pmt = b""
        self.keyframes = 0

    def feed(self, data, t):
        """Add what ffmpeg wrote; returns the whole packets of it (for a clip being written)."""
        b = self.buf
        b += data
        if b and b[0] != 0x47:                 # out of step: find the next sync byte
            i = b.find(b"\x47")
            del b[:i if i >= 0 else len(b)]
        n = len(b) - len(b) % TS_PKT
        if n <= 0:
            return b""
        chunk = bytes(b[:n])
        del b[:n]
        runs = self.runs
        for off in range(0, n, TS_PKT):
            if chunk[off] != 0x47:
                continue
            pid = ((chunk[off + 1] & 0x1F) << 8) | chunk[off + 2]
            if pid == 0:
                self.pat = chunk[off:off + TS_PKT]
            elif pid == TS_PMT_PID:
                self.pmt = chunk[off:off + TS_PKT]
            elif (pid == TS_VIDEO_PID and chunk[off + 1] & 0x40 and chunk[off + 3] & 0x20
                  and chunk[off + 4] > 0 and chunk[off + 5] & 0x40):
                # payload start + adaptation field with the random access flag: a keyframe
                self.keyframes += 1
                runs.append([t, bytearray()])
                while len(runs) > 2 and runs[1][0] <= t - self.keep_s:
                    runs.popleft()
            if runs:
                runs[-1][1] += chunk[off:off + TS_PKT]
        return chunk

    def head(self, latest=False):
        """The start of a clip: PAT, PMT, then the kept runs (latest=True: only the last run,
        for the next part of a continuous recording). None until a keyframe has come."""
        if not self.runs or not self.pmt:
            return None
        runs = [self.runs[-1]] if latest else self.runs
        return self.pat + self.pmt + b"".join(bytes(r[1]) for r in runs)


class TsClip:
    """A clip from the network camera: its own H.264, copied into the file as it comes. A
    TsFeed subscriber: start(head) writes the pre-roll, put(chunk) the rest."""

    def __init__(self, path, name, kind, head=None):
        self.path, self.name, self.kind = path, name, kind
        self.started = time.monotonic()
        self.written = self.dropped = 0
        self.ok = True
        self.closed = False
        self.f = open(path, "wb")
        if head:
            self.write(head)

    def push(self, t, frame):
        pass                                     # MJPEG live frames are not recorded

    def start(self, head):
        self.write(head)

    def put(self, chunk):
        self.write(chunk)

    def write(self, data):
        if not self.ok or self.closed:
            return
        try:
            self.f.write(data)
            self.written += len(data)
        except (OSError, ValueError) as e:       # ValueError: closed by finish() meanwhile
            if not self.closed:
                log.warning("cam2 clip %s: %s", self.name, e)
                self.ok = False

    def alive(self):
        return self.ok

    def abort(self):
        self.closed = True
        try:
            self.f.close()
        except OSError:
            pass
        _remove(self.path)

    def finish(self, timeout=30):
        self.closed = True
        try:
            self.f.close()
            return (0 if self.ok else 1), ""
        except OSError as e:
            return 1, str(e)


class TsFeed:
    """One RTSP stream of the network camera, copied into MPEG-TS by ffmpeg (no decoding):
    a TsRing (pre-roll, latest keyframe) and subscribers that get every chunk after the head
    they started with: the clip being recorded, browser viewers, the MJPEG maker. One RTSP
    connection however many use it (a Tapo allows 3 local viewers, its app included)."""

    def __init__(self, name, url, secrets, keep_s, on_chunk=None, on_down=None):
        self.name = name
        self.url, self.secrets = url, secrets    # callables: address with login, private folder
        self.ring = TsRing(keep_s)
        self.lock = threading.Lock()
        self.subs = set()
        self.cap = None
        self.gen = 0
        self.started = self.last = 0.0
        self.bytes = 0
        self.rate = (time.monotonic(), 0, 0.0)  # (since, bytes then, kbps)
        self.error = None
        self.on_chunk = on_chunk                 # (chunk, now), outside the lock
        self.on_down = on_down                   # (error) when ffmpeg ended by itself

    def running(self):
        return self.cap is not None

    def start(self):
        if self.cap is not None:
            return True
        try:
            cap = Capture(rtsp_record_cmds(rtsp_input(self.url(), self.secrets())))
        except OSError as e:
            self.error = "%s: %s" % (self.name, e)
            return False
        with self.lock:
            self.gen += 1
            gen = self.gen
            self.cap = cap
            self.ring.reset()
            self.started, self.last = time.monotonic(), 0.0
        threading.Thread(target=self._read, args=(cap, gen), daemon=True, name="cam2-" + self.name).start()
        return True

    def stop(self):
        with self.lock:
            cap, self.cap = self.cap, None
            self.gen += 1
            subs, self.subs = self.subs, set()
            self.ring.reset()
        for s in subs:
            if hasattr(s, "ended"):
                s.ended()
        if cap is not None:
            return cap.stop()
        return 0

    def stalled(self, now):
        return self.cap is not None and now - max(self.last, self.started) > STALL_S

    def kbps(self):
        t0, b0, k = self.rate
        now = time.monotonic()
        if now - t0 >= 3:
            k = (self.bytes - b0) * 8 / (now - t0) / 1000
            self.rate = (now, self.bytes, k)
        return round(k) if self.cap is not None else 0

    def subscribe(self, sub, latest=True):
        """Add a subscriber, starting it at a keyframe (latest=True: the newest; False: the whole
        pre-roll). False if no keyframe has come yet."""
        with self.lock:
            head = self.ring.head(latest=latest)
            if head is None or self.cap is None:
                return False
            sub.start(head)
            self.subs.add(sub)
            return True

    def unsubscribe(self, sub):
        with self.lock:
            self.subs.discard(sub)

    def head(self):
        with self.lock:
            return self.ring.head(latest=True)

    def _read(self, cap, gen):
        try:
            while gen == self.gen:
                data = cap.stdout.read1(1 << 16)
                if not data:
                    break
                now = time.monotonic()
                with self.lock:
                    if gen != self.gen:
                        break
                    pk = self.ring.feed(data, now)
                    subs = list(self.subs)
                    self.last = now
                    self.bytes += len(data)
                if pk:
                    for s in subs:               # outside the lock: a slow one only hurts itself
                        s.put(pk)
                    if self.on_chunk:
                        self.on_chunk(pk, now)
        except (OSError, ValueError):
            pass
        except Exception:
            log.exception("cam2 %s", self.name)
        rc = cap.stop()
        time.sleep(0.2)
        with self.lock:
            if gen != self.gen:
                return                           # stopped on purpose
            self.cap = None
            self.gen += 1
            subs, self.subs = self.subs, set()
            self.ring.reset()
            self.error = redact(cap.error() or "%s ended (exit %s)" % (self.name, rc))[:160]
        for s in subs:
            if hasattr(s, "ended"):
                s.ended()
        if self.on_down:
            self.on_down(self.error)


class Pipe:
    """An ffmpeg fed with a TsFeed's chunks on stdin, starting at a keyframe: a browser viewer
    (fragmented MP4 out) or the MJPEG maker (frames out). The owner reads proc.stdout. A
    subscriber that falls more than maxq chunks behind is cut off (broken)."""

    def __init__(self, feed, cmd, maxq=48):
        self.feed = feed
        self.q = queue.Queue(maxsize=maxq)
        self.broken = False
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        threading.Thread(target=self._write, daemon=True, name="cam2-pipe").start()

    def start(self, head):
        self.q.put_nowait(head)

    def put(self, chunk):
        if self.broken:
            return
        try:
            self.q.put_nowait(chunk)
        except queue.Full:
            self.broken = True
            self.feed.unsubscribe(self)
            try:
                self.q.put_nowait(None)
            except queue.Full:
                pass

    def ended(self):
        self.broken = True
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def _write(self):
        try:
            while True:
                c = self.q.get()
                if c is None:
                    break
                self.proc.stdin.write(c)
                self.proc.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass

    def close(self):
        self.feed.unsubscribe(self)
        self.ended()
        try:
            self.proc.terminate()
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        except OSError:
            pass
        try:
            self.proc.stdout.close()
        except (OSError, ValueError):
            pass


class Cam2:
    """CAM-02. Threads: supervisor (starts, watches and restarts the capture), reader (one per
    capture process), motion (detection and the recording state machine, 5 Hz), finalize;
    network cameras also a TS reader for the recording stream.

    Timing uses time.monotonic(): the Pi has no clock battery and NTP may step the clock at
    boot. Wall time is only used for names, the event log, last_motion and burned-in time."""

    def __init__(self, cfg, live, rec_dir, snap_dir, thumb_dir, want_on, mode, log_event,
                 on_motion=None, on_clip_ready=None, settings_path=None, on_person=None):
        self.cfg = cfg                  # the whole PiCam config: pre/post seconds, thresholds ...
        self.c = cam2_config(cfg)
        self.source = self.c["source"]  # "usb" or "rtsp"
        self.live = live                # LiveFrames of picam.py: /stream2.mjpg reads it
        self.rec_dir, self.snap_dir, self.thumb_dir = rec_dir, snap_dir, thumb_dir
        self.want_on = want_on          # callable: the main camera's on/off switch
        self.mode = mode                # callable: the main camera's recording mode
        self.log_event = log_event
        self.on_motion = on_motion      # called (outside the lock) when a motion event starts
        self.on_clip_ready = on_clip_ready
        self.lock = threading.RLock()
        self.on = False                 # frames are arriving
        self.seen = False               # a webcam was found since the service started
        self.device = self.name = self.fmt = self.size = None
        self.error = self.c.pop("_error", None)
        if self.error:
            log.warning("CAM-02 off: %s", self.error)
        self.rec_error = None
        self.started_at = 0.0           # monotonic: capture start, then first frame
        self.fps = 0.0
        self.motion_level = 0.0
        self.last_motion = 0.0          # wall time, for the page
        self._motion_m = 0.0            # the same, monotonic
        self.event_active = False
        self.clip = None
        self.recording_file = None
        self.rec_kind = None
        self.rec_started = 0.0          # monotonic
        self.font = next((p for p in FONTS if os.path.exists(p)), None)
        self._fonts = {}
        self._proc = None
        self._gen = 0                   # bumped when a capture is replaced: its reader exits quietly
        self._last_frame = 0.0
        self._last_kept = 0.0
        self._retry_at = 0.0
        self._retry_n = 0
        self._pre = collections.deque()
        self._enc = self._encoders()
        self._enc_i = 0
        self._enc_down_at = 0.0
        self._rec_retry_at = 0.0
        self._fin_q = queue.Queue()
        self._fin_n = 0
        self._fin_cv = threading.Condition()
        self._stop = threading.Event()
        self._begun = False
        self.on_person = on_person      # called (outside the lock) when the camera sees a person
        self.settings_path = settings_path
        self.s = validate_settings(self._load_settings(), {}, self.source)
        self._secret_dir = None
        # network camera: the recording stream runs whenever CAM-02 is on (cheap: copied); the
        # live stream only while something uses it (HIGH viewers, the MJPEG maker)
        self.feed1 = self.feed2 = None
        self._onvif = self._events = self._ev_stop = None
        self._cam_motion = self._person = False
        self._maker = None
        self._maker_fps = 0
        self._mjpeg_until = 0.0
        self._live_until = 0.0
        self._feed2_retry = 0.0
        self._viewers = set()
        self._probe_at = 0.0
        self._ptz_timer = None
        self.rec_size = None
        self.codec = {}
        if self.source == "rtsp":
            self.device = rtsp_url(self.c, self.c["live_stream"], secret=False)
            self.name = self.c["name"] or "RTSP " + self.c["host"]
            keep = float(cfg.get("pre_seconds", 5)) + 0.5
            self.feed1 = TsFeed("recording stream", lambda: rtsp_url(self.c, self.c["record_stream"]), self._secrets,
                                keep, on_chunk=self._ts_chunk, on_down=self._ts_down)
            self.feed2 = TsFeed("live stream", lambda: rtsp_url(self.c, self.c["live_stream"]), self._secrets, 2.5)
            self._onvif = cam2net.Onvif(self.c["host"], self.c["user"], self.c["password"], self.c["onvif_port"])

    # ---------- CAM-02's own settings (cam2.json) ----------
    def _load_settings(self):
        try:
            with open(self.settings_path) as f:
                return json.load(f)
        except (OSError, TypeError, ValueError):
            return {}

    def settings(self):
        return dict(self.s)

    def set_settings(self, patch):
        """Validate, apply at once (no restart), save. Returns the new settings; ValueError."""
        s = validate_settings(self.s, patch, self.source)
        with self.lock:
            changed = {k for k in s if s[k] != self.s.get(k)}
            self.s = s
        if self.settings_path:
            tmp = self.settings_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(s, f, indent=1)
            os.replace(tmp, self.settings_path)
        if changed:
            log.info("cam2 settings: %s", {k: s[k] for k in changed})
            self.log_event("CAM2", " ".join("%s %s" % (k.upper(), str(s[k]).upper()) for k in sorted(changed)))
        return dict(s)

    def _want(self):
        """CAM-02 on/off: its own, or CAM-01's switch."""
        p = self.s["power"]
        return p == "on" or (p == "follow" and self.want_on())

    def powered(self):
        """True while CAM-02 is enabled and its power setting (or CAM-01's switch) wants it on."""
        return bool(self.c["enabled"]) and self._want()

    def _mode(self):
        """CAM-02 recording mode: its own, or CAM-01's."""
        m = self.s["mode"]
        return self.mode() if m == "follow" else m

    def _secrets(self):
        """Private folder for the ffconcat files that hold the camera's address with its login
        (the service has its own /tmp: PrivateTmp)."""
        if self._secret_dir is None or not os.path.isdir(self._secret_dir):
            self._secret_dir = tempfile.mkdtemp(prefix="picam-cam2-")
        return self._secret_dir

    def _encoders(self):
        """Ways to record, best first: hardware H.264, then CPU; each with the timestamp, then
        without (in case this ffmpeg cannot draw text). A clip that fails at once moves down."""
        e = self.c["encoder"]
        encs = ["h264_v4l2m2m", "libx264"] if e == "auto" else [e]
        stamp = bool(self.cfg.get("timestamp", True)) and self.font is not None
        out = []
        for enc in encs:
            if stamp:
                out.append((enc, True))
            out.append((enc, False))
        return out

    def begin(self):
        if self._begun:
            return
        self._begun = True
        threading.Thread(target=self._finalize_loop, daemon=True, name="cam2-fin").start()
        if self.c["enabled"]:
            threading.Thread(target=self._supervise, daemon=True, name="cam2-sup").start()
            threading.Thread(target=self._motion_loop, daemon=True, name="cam2-motion").start()

    # ---------- capture process ----------
    def _pick_device(self):
        want = self.c["device"]
        if want and want != "auto":
            if not os.path.exists(want):
                return None, None
            node = os.path.basename(os.path.realpath(want))
            return want, _read("/sys/class/video4linux/%s/name" % node) or want
        devs = find_devices()
        return devs[0] if devs else (None, None)

    def _supervise(self):
        while not self._stop.is_set():
            try:
                self._supervise_once(time.monotonic())
            except Exception:
                log.exception("cam2 supervisor")
            self._stop.wait(1.0)

    def _supervise_once(self, now):
        if not self._want():
            if self._proc is not None:
                if self._kill():
                    self.log_event("CAM2", "offline")
            self._retry_n, self._retry_at = 0, 0.0
            return
        if self._proc is None:
            if now >= self._retry_at:
                self._launch(now)
            return
        if now - max(self._last_frame, self.started_at) > STALL_S:
            log.warning("cam2: no data for %.0f s, restarting", now - max(self._last_frame, self.started_at))
            self.error = "no frames from the camera"
            self.log_event("CAM2", "FAULT: no frames // restarting")
            self._kill()
            self._backoff(now)
            return
        if self.source == "rtsp":
            self._supervise_rtsp(now)

    # ---------- network camera ----------
    def _supervise_rtsp(self, now):
        """The live stream and the MJPEG maker run only while used; the camera's own events
        while CAM-02 is on and set to them; the size of the recording read once."""
        want_mjpeg = self.on and (self.s["motion"] == "pixels" or now < self._mjpeg_until)
        need2 = want_mjpeg or now < self._live_until or any(v.feed is self.feed2 for v in list(self._viewers))
        f2 = self.feed2
        if f2.stalled(now):
            log.warning("cam2: live stream stalled, restarting it")
            self._stop_maker()
            f2.stop()
        if need2 and not f2.running() and now >= self._feed2_retry:
            if not f2.start():
                self._feed2_retry = now + 30
        elif not need2 and f2.running():
            self._stop_maker()
            f2.stop()
        live = LIVE[self.s["live"]]
        fps = live["fps"] if live["kind"] == "mjpeg" else LIVE["BALANCED"]["fps"]  # an H.264 page without MediaSource
        if want_mjpeg and f2.running():
            m = self._maker
            if m is None or m.broken or m.proc.poll() is not None or self._maker_fps != fps:
                self._stop_maker()
                self._start_maker(fps)
        elif self._maker is not None:
            self._stop_maker()
        if self.on and self.s["motion"] == "camera":
            if self._events is None:
                self._ev_stop = threading.Event()
                self._events = cam2net.EventWatcher(self._onvif, self._on_event, self._ev_stop)
        elif self._events is not None:
            self._stop_events()
        if self.on and self.rec_size is None and now >= self._probe_at:
            self._probe_at = now + 30
            threading.Thread(target=self._probe, daemon=True, name="cam2-probe").start()

    def _launch_rtsp(self, now):
        """Network camera: the recording stream is the heartbeat (cheap: copied, not decoded)."""
        if not self.feed1.start():
            self.error = self.feed1.error
            self._backoff(now)
            return
        with self.lock:
            self._gen += 1
            self._proc = self.feed1
            self.fmt = "rtsp"
            self.seen = True
            self.started_at = time.monotonic()
            self._last_frame = 0.0
        log.info("cam2: %s, recording stream %s", self.name, rtsp_url(self.c, self.c["record_stream"], secret=False))

    def _ts_chunk(self, chunk, now):
        """Every chunk of the recording stream (TsFeed thread, no feed lock held)."""
        self._last_frame = now
        if self.on:
            return
        with self.lock:
            if self._proc is not self.feed1 or self.on or not self.feed1.ring.keyframes:
                return
            self.on = True
            self.error = None
            self._retry_n = 0
            self.started_at = now
        log.info("cam2 online")
        self.log_event("CAM2", "online RTSP " + self.c["host"])

    def _ts_down(self, error):
        """The recording stream's ffmpeg ended by itself: the camera is gone (or refused us)."""
        with self.lock:
            if self._proc is not self.feed1 or self._stop.is_set():
                return
            self._proc = None
            self._gen += 1
            self._went_offline()
            self.error = error
            self._backoff(time.monotonic())
        self._stop_extras()
        log.warning("cam2 stopped: %s", error)
        self.log_event("CAM2", "FAULT: " + (error or "")[:60])

    def _start_maker(self, fps):
        p = Pipe(self.feed2, cam2net.mjpeg_from_ts_cmd(fps))
        if not self.feed2.subscribe(p, latest=True):
            p.close()                            # no keyframe yet: the next tick tries again
            return
        self._maker, self._maker_fps = p, fps
        threading.Thread(target=self._read_maker, args=(p,), daemon=True, name="cam2-mjpeg").start()

    def _stop_maker(self):
        m, self._maker = self._maker, None
        if m is not None:
            m.close()

    def _read_maker(self, p):
        split = JpegSplitter()
        try:
            while self._maker is p:
                data = p.proc.stdout.read1(1 << 16)
                if not data:
                    break
                for frame in split.feed(data):
                    self._frame(frame, self._gen)
        except (OSError, ValueError):
            pass

    def touch_mjpeg(self):
        """Someone watches CAM-02 as MJPEG (stream, panel picture): keep the maker running."""
        self._mjpeg_until = time.monotonic() + MJPEG_IDLE_S

    def _stop_events(self):
        if self._ev_stop is not None:
            self._ev_stop.set()
        self._events = self._ev_stop = None
        self._cam_motion = self._person = False

    def _on_event(self, kind, active):
        """The camera's own detection (EventWatcher thread)."""
        if kind == "motion":
            self._cam_motion = active
        elif kind == "person":
            self._person = active
            if active:
                self.log_event("PERSON", "CAM2")
                if self.on_person and self._mode() != "off":
                    self.on_person()

    def _stop_extras(self):
        """Everything of a network camera except its recording stream."""
        if self.source != "rtsp":
            return
        self._stop_maker()
        self._stop_events()
        for v in list(self._viewers):
            v.close()
        self._viewers.clear()
        self.feed2.stop()

    def _probe(self):
        """Size and codec of the recording stream, read from its SPS (no decoding)."""
        head = self.feed1.head()
        if not head:
            return
        info = cam2net.sps_info(cam2net.ts_payload(head, TS_VIDEO_PID))
        if info:
            self.codec["record"] = info[0]
            if info[1]:
                self.rec_size = (info[1], info[2])

    # ---------- browser viewers (H.264 passed through, fragmented MP4) ----------
    def open_viewer(self, which):
        """which: "record" (full stream, shares the recording connection) or "live" (small
        stream). Returns (Pipe, None) or (None, reason). The caller reads pipe.proc.stdout."""
        if self.source != "rtsp":
            return None, "only a network camera sends H.264"
        if not self.on:
            return None, "camera 2 is off"
        if len(self._viewers) >= MAX_VIEWERS:
            return None, "too many H.264 viewers (%d)" % MAX_VIEWERS
        feed = self.feed1 if which == "record" else self.feed2
        if feed is self.feed2:
            self._live_until = time.monotonic() + 15     # keeps the supervisor from stopping it meanwhile
            if not feed.running():
                feed.start()
        deadline = time.monotonic() + 8
        while feed.head() is None and time.monotonic() < deadline:
            time.sleep(0.25)                     # wait for a keyframe (the camera sends one every 1.7 s)
        p = Pipe(feed, cam2net.mp4_cmd(), maxq=96)
        if not feed.subscribe(p, latest=True):
            p.close()
            return None, "no picture from the camera yet"
        self._viewers.add(p)
        if which == "live" and "live" not in self.codec:
            info = cam2net.sps_info(cam2net.ts_payload(feed.head() or b"", TS_VIDEO_PID))
            if info:
                self.codec["live"] = info[0]
        return p, None

    def close_viewer(self, p):
        self._viewers.discard(p)
        p.close()

    # ---------- pan / tilt (ONVIF) ----------
    def ptz(self, body):
        """{"move": "left|right|up|down", "ms": 400} (a nudge: moves, then stops by itself),
        {"stop": true}, {"preset": token}, {"presets": true}. Returns a dict; ValueError, OnvifError."""
        if self.source != "rtsp":
            raise ValueError("pan/tilt needs a network camera")
        o = self._onvif
        if body.get("presets"):
            return {"presets": o.presets()}
        if body.get("stop"):
            o.stop()
            return {"stopped": True}
        if "preset" in body:
            o.goto(str(body["preset"]))
            return {"preset": str(body["preset"])}
        d = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1)}.get(body.get("move"))
        if d is None:
            raise ValueError("move must be left, right, up or down")
        speed = max(0.1, min(1.0, float(body.get("speed", 0.5))))
        ms = max(100, min(2000, int(body.get("ms", 400))))
        o.move(d[0] * speed, d[1] * speed)
        if self._ptz_timer is not None:
            self._ptz_timer.cancel()
        self._ptz_timer = threading.Timer(ms / 1000, self._ptz_stop)   # never left moving
        self._ptz_timer.daemon = True
        self._ptz_timer.start()
        return {"moving": body["move"], "ms": ms}

    def _ptz_stop(self):
        try:
            self._onvif.stop()
        except cam2net.OnvifError as e:
            log.warning("cam2 pan/tilt stop: %s", e)

    def _launch(self, now):
        if self.source == "rtsp":
            return self._launch_rtsp(now)
        dev, name = self._pick_device()
        if dev is None:
            self.device = None
            self.error = "no USB camera found"
            self._retry_at = now + 10            # plug it in any time: checked every 10 s
            return
        formats = probe_formats(dev)
        fmt, size = pick_mode(formats, self.c["width"], self.c["height"], self.c["format"])
        if fmt is None:
            self.device, self.name = dev, name
            self.error = "the camera offers no MJPEG or YUYV picture (%s)" % ", ".join(sorted(formats))
            self._retry_at = now + 60
            return
        if not shutil.which("v4l2-ctl"):
            self.device, self.name = dev, name
            self.error = "v4l2-ctl is missing: sudo apt install v4l-utils"
            self._retry_at = now + 60
            return
        try:
            cap = Capture(capture_cmds(dev, fmt, size, self.c["fps"]))
        except OSError as e:
            self.error = "capture: %s" % e
            self._backoff(now)
            return
        with self.lock:
            self._gen += 1
            gen = self._gen
            self._proc = cap
            self.device, self.name, self.fmt, self.size = dev, name, fmt, size
            self.seen = True
            self.started_at = time.monotonic()   # not `now`: the format probe may have taken seconds
            self._last_frame = 0.0
        log.info("cam2: %s (%s) %s %dx%d@%d", name, dev, fmt, size[0], size[1], self.c["fps"])
        threading.Thread(target=self._read, args=(cap, gen), daemon=True, name="cam2").start()

    def _backoff(self, now):
        self._retry_n += 1
        self._retry_at = now + min(60, 5 * self._retry_n)

    def _kill(self):
        """Stop the capture on purpose. Returns True if the camera was delivering frames."""
        self._stop_extras()
        with self.lock:
            cap, self._proc = self._proc, None
            self._gen += 1
            was_on = self._went_offline()
        if cap is not None:
            cap.stop()
        return was_on

    def _went_offline(self):
        """Lock held: no more frames. Closes the clip (it keeps what it has)."""
        was_on = self.on
        self.on = False
        self._close_recording()
        self._pre.clear()
        self.live.frame = None
        self.motion_level = 0.0
        self.event_active = False
        self.fps = 0.0
        self.live.wake()
        return was_on

    def _read(self, cap, gen):
        split = JpegSplitter()
        try:
            while gen == self._gen:
                data = cap.stdout.read1(1 << 16)
                if not data:
                    break
                for frame in split.feed(data):
                    self._frame(frame, gen)
        except (OSError, ValueError):
            pass
        except Exception:
            log.exception("cam2 reader")
        rc = cap.stop()
        time.sleep(0.2)                          # let the stderr readers take the last lines
        with self.lock:
            if gen != self._gen or self._stop.is_set():
                return                           # stopped on purpose
            self._proc = None
            self._gen += 1
            self._went_offline()
            self.error = redact(cap.error() or "capture ended (exit %s)" % rc)[:160]
            self._backoff(time.monotonic())      # before the supervisor can see _proc is None
        log.warning("cam2 stopped: %s", self.error)
        self.log_event("CAM2", "FAULT: " + self.error[:60])

    def _frame(self, frame, gen):
        if self.source == "rtsp":                # from the MJPEG maker: only the live picture
            if self.size is None:
                try:
                    self.size = Image.open(io.BytesIO(frame)).size   # header only, cheap
                except Exception:
                    pass
            self.live.write(frame)
            return
        now = time.monotonic()
        self._last_frame = now
        if self.source == "usb" and now - self._last_kept < 0.7 / self.c["fps"]:
            return                               # the webcam sends more than asked: drop
            # (not for a network camera: ffmpeg sets its rate, and frames late under load
            # arrive in bursts that this would thin out)
        self._last_kept = now
        with self.lock:
            if gen != self._gen:
                return
            first = not self.on
            if first:
                self.on = True
                self.error = None
                self._retry_n = 0
                self.started_at = now
                if self.source == "rtsp":
                    try:
                        self.size = Image.open(io.BytesIO(frame)).size   # header only, cheap
                    except Exception:
                        self.size = None
            if self.c["record"] and self.source == "usb":    # a network camera's pre-roll is TsRing
                pre = self._pre
                pre.append((now, frame))
                keep = float(self.cfg.get("pre_seconds", 5)) + 0.5
                while pre and now - pre[0][0] > keep:
                    pre.popleft()
            if self.clip is not None:
                self.clip.push(now, frame)
        self.live.write(frame)
        if first:
            w, h = self.size or (0, 0)
            log.info("cam2 online")
            self.log_event("CAM2", "online %dx%d@%d %s" % (w, h, self.c["fps"], {"mjpeg": "MJPEG", "rtsp": "RTSP"}
                                                           .get(self.fmt, "RAW")))

    # ---------- motion detection, recording state ----------
    def _motion_loop(self):
        prev = prev_mean = None
        seen = -1
        fps_t, fps_n = time.monotonic(), self.live.count
        c = self.cfg
        while not self._stop.is_set():
            time.sleep(0.2)
            now = time.monotonic()
            n = self.live.count
            if now - fps_t >= 2.0:
                self.fps = round((n - fps_n) / (now - fps_t), 1) if self.on else 0.0
                fps_t, fps_n = now, n
            if not self.on:
                prev = prev_mean = None
                continue
            frac = self.motion_level
            frame = self.live.frame
            if self.source == "rtsp" and self.s["motion"] == "camera":
                frac = 1.0 if self._cam_motion else 0.0          # the camera's own detection
            elif self.c["motion"] and frame and n != seen:
                seen = n
                small = small_gray(frame)
                if small is not None:
                    mean = float(small.mean())
                    if prev is not None and prev.shape == small.shape:
                        if abs(mean - prev_mean) > max(12.0, 0.25 * prev_mean):
                            frac = 0.0           # the light changed (lamp, exposure): new reference
                        else:
                            frac = float((np.abs(small - prev) > c["motion_pixel_threshold"]).mean())
                    prev, prev_mean = small, mean
            mode = self._mode()
            fire = False
            try:
                with self.lock:
                    if not self.on:
                        continue
                    self.motion_level = frac
                    moving = now - self.started_at > 4 and frac > c["motion_fraction"]   # 4 s: exposure settles
                    if moving:
                        self._motion_m, self.last_motion = now, time.time()
                        if not self.event_active and mode != "off":
                            self.event_active = True
                            fire = True
                            self.log_event("MOTION", "CAM2 camera detection" if self.source == "rtsp" and
                                           self.s["motion"] == "camera" else "CAM2 level %.1f%%" % (frac * 100))
                    elif self.event_active and now - self._motion_m > c["post_seconds"]:
                        self.event_active = False
                    self._recording_step(now, moving, mode if self.c["record"] else "off")
            except Exception:
                log.exception("cam2 motion")
            if fire and self.on_motion:
                try:
                    self.on_motion()
                except Exception:
                    log.exception("cam2 motion callback")

    def _recording_step(self, now, moving, mode):
        """Lock held: open, keep, rotate or close the clip, same rules as the main camera.
        now is time.monotonic()."""
        clip = self.clip
        if clip is not None and not clip.alive():
            self._clip_died(now, clip)
            clip = None
        if clip is not None and now - clip.started > 6:
            self.rec_error = None
        want = None
        if mode == "continuous":
            want = "continuous"
        elif mode == "motion" and (moving or (clip is not None and clip.kind == "motion"
                                              and now - self._motion_m <= self.cfg["post_seconds"])):
            want = "motion"
        rotation = False
        if clip is not None and (want != clip.kind or now - self.rec_started > self.cfg["segment_minutes"] * 60):
            rotation = want == clip.kind         # the next part of the same recording
            self._close_recording()
            clip = None
        if want and clip is None and now >= self._rec_retry_at:
            self._open_recording(want, rotation)

    def _clip_died(self, now, clip):
        early = now - clip.started < 6
        self._close_recording()                  # keeps what was written; finalize logs ffmpeg's reason
        if not early or isinstance(clip, TsClip):   # a copied stream has no encoder to change
            return
        self._enc_down_at = now
        if self._enc_i + 1 < len(self._enc):
            self._enc_i += 1
            enc, stamp = self._enc[self._enc_i]
            log.warning("cam2 recording failed at once: trying %s%s", enc, " with timestamp" if stamp else " without timestamp")
        else:
            self.rec_error = "recording does not start: see the service log"
            self._rec_retry_at = now + 60
            self.log_event("CAM2", "FAULT: recording does not start")

    def _ts(self, name):
        return os.path.join(self.rec_dir, name[:-4] + ".ts")

    def _open_recording(self, kind, rotation=False):
        """Lock held. rotation: the next part of a recording, so a network camera's clip starts
        at the latest keyframe instead of repeating the pre-roll."""
        if self.source == "rtsp" and (not self.feed1.running() or self.feed1.head() is None):
            return                               # no keyframe yet: the next tick tries again
        os.makedirs(self.rec_dir, exist_ok=True)
        base = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ("_motion" if kind == "motion" else "_cont") + SUFFIX
        name, i = base + ".mp4", 1
        while os.path.exists(os.path.join(self.rec_dir, name)) or os.path.exists(self._ts(name)):
            name, i = "%s-%d.mp4" % (base, i), i + 1
        mono = time.monotonic()
        if self.source == "rtsp":
            try:
                clip = TsClip(self._ts(name), name, kind)
            except OSError as e:
                self.rec_error = "clip: %s" % e
                self._rec_retry_at = mono + 60
                return
            # head (pre-roll, or for the next part only the latest keyframe on) and every chunk
            # after it, from the stream's own thread
            if not self.feed1.subscribe(clip, latest=rotation):
                clip.abort()
                return
            self.clip = clip
            self.recording_file = name
            self.rec_kind = kind
            self.rec_started = mono
            if self.live.frame:
                self._thumb(name, self.live.frame)
            # else the thumbnail is made from the finished MP4 (_make_mp4): decoding a
            # 2304x1296 keyframe here, next to everything else starting, cost too much memory
            log.info("cam2 recording started: %s (stream copy%s)", name, ", next part" if rotation else "")
            self.log_event("REC", "CAM2 start %s %s" % ("MOT" if kind == "motion" else "CONT",
                                                         name[11:19].replace("-", ":")))
            return
        if self._enc_i and mono - self._enc_down_at > 1800:
            # the failure may have been passing (disk full, memory, the main camera restarting):
            # try the best way again rather than staying on the slow one until a restart
            self._enc_i = 0
            log.info("cam2 recording: trying %s again", self._enc[0][0])
        enc, stamp = self._enc[self._enc_i]
        fps = self.c["fps"]
        pre = list(self._pre)
        # the burned-in time needs the wall time of the first frame (frame times are monotonic)
        t0 = time.time() - (mono - pre[0][0]) if pre else time.time()
        fsize = max(14, (self.size[1] if self.size else 480) // 30)
        cmd = record_cmd(self._ts(name), fps, enc, self.c["bitrate"], (self.font, fsize, t0) if stamp else None)
        try:
            clip = Clip(self._ts(name), name, kind, fps, cmd)
        except OSError as e:
            self.rec_error = "ffmpeg: %s" % e
            self._rec_retry_at = mono + 60
            return
        for t, f in pre:
            clip.push(t, f)
        self.clip = clip
        self.recording_file = name
        self.rec_kind = kind
        self.rec_started = mono
        self._thumb(name, pre[-1][1] if pre else self.live.frame)
        log.info("cam2 recording started: %s (%s)", name, enc)
        self.log_event("REC", "CAM2 start %s %s" % ("MOT" if kind == "motion" else "CONT", name[11:19].replace("-", ":")))

    def _close_recording(self):
        """Lock held. The clip is finished on the finalize thread."""
        clip, self.clip = self.clip, None
        self.recording_file = None
        self.rec_kind = None
        if clip is None:
            return
        if isinstance(clip, TsClip) and self.feed1 is not None:
            self.feed1.unsubscribe(clip)
        secs = time.monotonic() - self.rec_started
        log.info("cam2 recording finished: %s (%.0fs)", clip.name, secs)
        self.log_event("REC", "CAM2 closed %.0fs" % secs)
        self._queue_finish(clip, clip.name, clip.kind)

    # ---------- finished clips ----------
    def _queue_finish(self, clip, name, kind):
        with self._fin_cv:
            self._fin_n += 1
        self._fin_q.put((clip, name, kind))

    def recover(self):
        """Clips left open by a crash or power cut (.ts): finish them now like any clip."""
        try:
            names = sorted(os.listdir(self.rec_dir))
        except OSError:
            return
        n = 0
        for f in names:
            if f.endswith(".remux.tmp"):
                _remove(os.path.join(self.rec_dir, f))
            elif f.endswith(".ts") and SUFFIX in f:
                self._queue_finish(None, f[:-3] + ".mp4", "recovered")
                n += 1
        if n:
            log.info("finishing %d CAM-02 clip(s) left open by the last shutdown", n)

    def _finalize_loop(self):
        while True:
            item = self._fin_q.get()
            if item is None:
                return
            clip, name, kind = item
            try:
                if clip is not None:
                    rc, text = clip.finish()
                    if rc != 0 or clip.dropped:
                        log.warning("cam2 clip %s: ffmpeg exit %s, %d frames written, %d dropped%s", name, rc,
                                    clip.written, clip.dropped, (": " + text[-300:]) if text else "")
                self._make_mp4(name, kind)
            except Exception:
                log.exception("finish cam2 clip %s", name)
            finally:
                with self._fin_cv:
                    self._fin_n -= 1
                    self._fin_cv.notify_all()

    def _make_mp4(self, name, kind):
        ts = self._ts(name)
        mp4 = os.path.join(self.rec_dir, name)
        tmp = mp4[:-4] + ".remux.tmp"
        size = _size(ts)
        if not os.path.exists(ts):
            return
        ok = False
        # CAM-02's rotation and mirror become display tags (stream copy, nothing re-encoded),
        # like CAM-01's rotation; players and browsers turn the picture when they show it
        tag = []
        if self.s["rotation"]:
            tag += ["-display_rotation", str((360 - self.s["rotation"]) % 360)]
        if self.s["mirror"]:
            tag += ["-display_hflip"]
        if size > 0:
            try:
                r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                                    "-y", *tag, "-i", ts, "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp],
                                   capture_output=True, text=True, timeout=900)
                ok = r.returncode == 0 and _size(tmp) > 0
                if not ok:
                    log.warning("cam2 clip %s: MP4 conversion failed: %s", name, r.stderr.strip()[-300:])
            except (OSError, subprocess.TimeoutExpired) as e:
                log.warning("cam2 clip %s: MP4 conversion failed: %s", name, e)
        if not ok:
            _remove(tmp)
            if size < 65536:                     # nothing worth keeping: the encoder never ran
                _remove(ts)
                _remove(os.path.join(self.thumb_dir, name + ".jpg"))
            return                               # otherwise the .ts stays (VLC plays it) until retention
        os.replace(tmp, mp4)
        _remove(ts)
        thumb = os.path.join(self.thumb_dir, name + ".jpg")
        if not os.path.exists(thumb):            # network camera without a live picture at the start
            try:
                os.makedirs(self.thumb_dir, exist_ok=True)
                subprocess.run(cam2net.thumb_cmd(mp4, thumb), capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if self.on_clip_ready:
            self.on_clip_ready(mp4, kind)

    def shutdown(self):
        """Stop the capture and close the clip (it is finished in the background)."""
        self._stop.set()
        self._kill()
        if self._secret_dir:
            shutil.rmtree(self._secret_dir, ignore_errors=True)

    def wait_finished(self, timeout):
        deadline = time.monotonic() + timeout
        with self._fin_cv:
            while self._fin_n > 0 and time.monotonic() < deadline:
                self._fin_cv.wait(0.5)

    # ---------- pictures ----------
    def _font(self, size):
        f = self._fonts.get(size)
        if f is None:
            f = self._fonts[size] = ImageFont.truetype(self.font, size) if self.font else ImageFont.load_default()
        return f

    def _stamp(self, img):
        size = max(14, img.height // 30)
        font = self._font(size)
        text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        d = ImageDraw.Draw(img)
        x = y = size // 2
        box = d.textbbox((x, y), text, font=font)
        pad = max(2, size // 6)
        d.rectangle((box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad), fill=(0, 0, 0))
        d.text((x, y), text, font=font, fill=(255, 255, 255))

    _decode_lock = threading.Lock()

    @classmethod
    def _decode(cls, ts):
        """One JPEG from MPEG-TS bytes that start at a keyframe (~1 s of one core and ~30 MB
        for 2304x1296): one at a time, whoever asks (photo, Telegram, /snapshot2.jpg)."""
        with cls._decode_lock:
            try:
                r = subprocess.run(cam2net.keyframe_jpeg_cmd(), input=ts, capture_output=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                return None
        return r.stdout if r.returncode == 0 and r.stdout[:2] == b"\xff\xd8" else None

    def _full_frame(self):
        """Network camera: one full-size picture from the latest keyframe of the recording
        stream (no extra connection to the camera), or None."""
        head = self.feed1.head() if self.feed1 is not None and self.feed1.running() else None
        return self._decode(head) if head else None

    def _orient(self, img):
        """CAM-02's mirror and rotation (clockwise) on a PIL image."""
        if self.s["mirror"]:
            img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        r = self.s["rotation"]
        if r:
            img = img.transpose({90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                                 270: Image.Transpose.ROTATE_90}[r])
        return img

    def jpeg(self, quality=90):
        """Latest picture as JPEG for photos and Telegram, or None. USB webcam: the live frame
        with date and time burned in. Network camera: full size from the recording stream
        (the camera burns in its own time), else the live frame. Upright as set."""
        if not self.on:
            return None
        if self.source == "rtsp":
            jpg = self._full_frame() or self.live.frame
            if not jpg or not (self.s["rotation"] or self.s["mirror"]):
                return jpg
            stamp = False
        else:
            jpg = self.live.frame
            if not jpg:
                return None
            stamp = bool(self.cfg.get("timestamp", True))
            if not stamp and not (self.s["rotation"] or self.s["mirror"]):
                return jpg
        try:
            img = self._orient(Image.open(io.BytesIO(jpg)).convert("RGB"))
            if stamp:
                self._stamp(img)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality)
            return buf.getvalue()
        except Exception:
            log.exception("cam2 photo")
            return jpg

    def frame(self):
        """Latest live frame as sent (the page's panel polls it), or None. For a network
        camera this asks for the MJPEG maker, which starts within a few seconds."""
        if self.source == "rtsp":
            self.touch_mjpeg()
        return self.live.frame if self.on else None

    def busy_ts(self):
        """File name of the .ts being written now, or None (retention must leave it)."""
        clip = self.clip
        return os.path.basename(clip.path) if clip is not None else None

    def snapshot(self):
        """Save a photo as snapshots/<time>_cam2.jpg (<time>-2_cam2.jpg ... when that name is
        taken: a sealed photo is never overwritten). Returns the file name, or None."""
        jpg = self.jpeg(quality=92)
        if not jpg:
            return None
        os.makedirs(self.snap_dir, exist_ok=True)
        base = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        for n in range(1, 100):
            name = base + ("-%d" % n if n > 1 else "") + SUFFIX + ".jpg"
            try:
                with open(os.path.join(self.snap_dir, name), "xb") as f:
                    f.write(jpg)
                break
            except FileExistsError:
                continue
        else:
            raise OSError("no free file name")
        try:
            size = Image.open(io.BytesIO(jpg)).size
        except Exception:
            size = self.size or (0, 0)
        self.log_event("SNAP", "CAM2 " + name[11:19].replace("-", ":") + " %dx%d" % tuple(size))
        return name

    def _thumb(self, name, frame):
        if not frame:
            return
        try:
            img = Image.open(io.BytesIO(frame))
            img.draft("RGB", (320, 320))
            img = self._orient(img.convert("RGB"))
            img.thumbnail((320, 320))
            os.makedirs(self.thumb_dir, exist_ok=True)
            img.save(os.path.join(self.thumb_dir, name + ".jpg"), "JPEG", quality=70)
        except Exception:
            log.exception("cam2 thumbnail %s", name)

    # ---------- for the page ----------
    def status(self):
        now = time.monotonic()
        rec = self.recording_file
        enc, stamp = self._enc[self._enc_i]
        if self.source == "rtsp":
            enc, stamp = "copy", "camera"        # the camera's own H.264 and time stamp
        return {
            "enabled": self.c["enabled"],
            "source": self.source,
            "on": self.on,
            "seen": self.seen,
            "device": self.device,
            "name": self.name,
            "format": self.fmt,
            "size": list(self.size) if self.size else None,
            "fps_set": self.c["fps"],
            "fps": self.fps,
            "live_fps": self.c["live_fps"],
            "record": self.c["record"],
            "recording": rec is not None,
            "recording_file": rec,
            "recording_seconds": int(now - self.rec_started) if rec else 0,
            "motion": self.c["motion"],
            "motion_level": round(self.motion_level * 100, 2),
            "last_motion": datetime.fromtimestamp(self.last_motion).strftime("%Y-%m-%d %H:%M:%S")
            if self.last_motion else None,
            "encoder": enc,
            "timestamp": stamp,
            "bitrate_mbps": round(self.c["bitrate"] / 1e6, 1),
            "error": self.error,
            "rec_error": self.rec_error,
            # --- CAM-02's own settings and the network camera (added with the dual view) ---
            "settings": dict(self.s),
            "power_on": self._want(),
            "mode": self._mode(),
            "live_modes": {k: dict(v) for k, v in LIVE.items()} if self.source == "rtsp" else {},
            "rec_size": list(self.rec_size) if self.rec_size else (list(self.size) if self.size and self.source == "usb" else None),
            "codec": dict(self.codec),
            "kbps": self.feed1.kbps() if self.feed1 is not None else None,
            "live_kbps": self.feed2.kbps() if self.feed2 is not None else None,
            "mjpeg_on": self._maker is not None if self.source == "rtsp" else self.on,
            "viewers": len(self._viewers),
            "max_viewers": MAX_VIEWERS,
            "events": None if self._events is None else {"ok": self._events.ok, "error": self._events.error},
            "person": self._person,
            "camera_motion": self._cam_motion,
            "ptz": self.source == "rtsp",
            "link_age_s": round(now - self._last_frame, 1) if self._last_frame else None,
        }

    def telemetry(self):
        now = time.monotonic()
        rec = self.recording_file is not None
        return {
            "on": self.on,
            "rec": rec,
            "rec_ms": round((now - self.rec_started) * 1000) if rec else 0,
            "rec_kind": self.rec_kind,
            "lvl": round(self.motion_level * 100, 2),
            "moving": bool(self.event_active and now - self._motion_m < 1.5),
            "event": self.event_active,
            "fps": self.fps,
            "person": self._person,
            "kbps": self.feed1.kbps() if self.feed1 is not None else None,
            "link": round(now - self._last_frame, 1) if self._last_frame and self.on else None,
        }
