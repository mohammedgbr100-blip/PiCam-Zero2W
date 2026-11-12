"""Live check of CAM-02 (app/cam2.py) with the real camera, without the PiCam service.
Run on the Pi from the repository folder:
    python3 tests/live_cam2.py usb [seconds] [WxH]     USB webcam (default 25 640x480)
    sudo python3 tests/live_cam2.py rtsp [seconds]     network camera from "cam2" in
                                                        /etc/picam/config.json (root reads it)

Uses only that camera, never the Pi camera, and writes into a temporary folder, so a running
PiCam service is not touched. A USB webcam can be held by an installed service that runs
CAM-02 itself: stop the service for that test (sudo systemctl stop picam). A network camera
serves several clients, so that test runs next to the service.

On a Pi Zero 2 W next to a recording main camera, a 1280x720 webcam is heavy (about one core
while recording); the Pi reset itself once during such a test, most likely its power supply.

Checks: frames arrive at the asked rate, a continuous clip is recorded and becomes an MP4 with
the expected codec, size and length, a photo is taken. Network camera also: the recording
stream is copied (no encoder), the pre-roll ring sees keyframes, the camera's password does
not show in the process list. Crops of the top-left corner (where the time is) of clip and
photo are saved next to the files. Ends with ALL CAM2 CHECKS PASSED or a list of failures."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import cam2  # noqa: E402
from PIL import Image  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


class Live:
    """Same interface as picam.LiveFrames."""

    def __init__(self):
        self.frame, self.count, self.cond = None, 0, threading.Condition()

    def write(self, b):
        with self.cond:
            self.frame, self.count = bytes(b), self.count + 1
            self.cond.notify_all()
        return len(b)

    def wake(self):
        with self.cond:
            self.cond.notify_all()


def capture_ps():
    """Capture and recording processes: [(command name, line)]."""
    r = subprocess.run(["ps", "-C", "ffmpeg,v4l2-ctl", "-o", "comm,pid,pcpu,rss,args", "--no-headers"],
                       capture_output=True, text=True)
    return [(ln.split()[0], ln.strip()[:150]) for ln in r.stdout.splitlines() if ln.strip()]


def all_args():
    return subprocess.run(["ps", "-eo", "args", "--no-headers"], capture_output=True, text=True).stdout


def mem():
    """MemAvailable and VmallocUsed in MB (V4L2 capture buffers are vmalloc memory)."""
    m = {}
    with open("/proc/meminfo") as f:
        for ln in f:
            k, v = ln.split(":", 1)
            m[k] = int(v.split()[0]) // 1024
    return m.get("MemAvailable"), m.get("VmallocUsed")


def temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read()) / 1000
    except (OSError, ValueError):
        return None


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name,width,height,nb_frames,avg_frame_rate:format=duration",
                        "-of", "json", path], capture_output=True, text=True)
    try:
        info = json.loads(r.stdout)
        return info["streams"][0], float(info["format"]["duration"])
    except (ValueError, KeyError, IndexError):
        return {}, 0.0


def main():
    args = sys.argv[1:]
    source = args.pop(0) if args and args[0] in ("usb", "rtsp") else "usb"
    secs = int(args[0]) if args else 25
    want = tuple(int(v) for v in args[1].split("x")) if len(args) > 1 else (640, 480)
    tmp = tempfile.mkdtemp(prefix="cam2-test-")
    rec, snap, thumb = (os.path.join(tmp, d) for d in ("recordings", "snapshots", "thumbs"))
    for d in (rec, snap, thumb):
        os.makedirs(d)
    print("folder", tmp)

    cfg = {"pre_seconds": 3, "post_seconds": 5, "segment_minutes": 10, "motion_pixel_threshold": 25,
           "motion_fraction": 0.012, "timestamp": True}
    secret = None
    if source == "rtsp":
        try:
            with open("/etc/picam/config.json") as f:
                c2 = json.load(f).get("cam2") or {}
        except OSError as e:
            print("cannot read /etc/picam/config.json (run with sudo):", e)
            return 1
        check("network camera configured", c2.get("source") == "rtsp" and bool(c2.get("host")), c2.get("host"))
        if FAILS:
            return 1
        cfg["cam2"] = c2
        secret = c2.get("password") or None
    else:
        print("webcam")
        devs = cam2.find_devices()
        check("USB camera found", bool(devs), str(devs))
        if not devs:
            return 1
        fm = cam2.probe_formats(devs[0][0])
        print("  formats:", json.dumps({k: ["%dx%d" % s for s in v] for k, v in fm.items()}))
        fmt, size = cam2.pick_mode(fm, *want)
        check("usable mode", fmt is not None, f"{fmt} {size}")
        cfg["cam2"] = {"source": "usb", "width": want[0], "height": want[1]}

    mode = {"m": "continuous"}
    ready = []

    def ev(kind, msg=""):
        print(f"  event {kind} {msg}")

    U = cam2.Cam2(cfg, Live(), rec, snap, thumb, lambda: True, lambda: mode["m"], ev,
                  on_clip_ready=lambda p, k: ready.append((p, k)), settings_path=os.path.join(tmp, "cam2.json"))
    m0 = mem()
    print(f"  memory before: available {m0[0]} MB, vmalloc {m0[1]} MB")
    U.begin()
    t0 = time.monotonic()
    while not U.on and time.monotonic() - t0 < 25:
        time.sleep(0.2)
    check("frames arrive", U.on, f"after {time.monotonic() - t0:.1f} s, error {U.error}")
    if not U.on:
        U.shutdown()
        return 1
    print(f"  {U.name} {U.device} {U.fmt} {U.size}")

    print(f"recording {secs} s (continuous)")
    time.sleep(min(8, secs))
    procs = capture_ps()
    for _, p in procs:
        print("  proc:", p)
    m1 = mem()
    print(f"  memory while recording: available {m1[0]} MB, vmalloc {m1[1]} MB (+{m1[1] - m0[1]})")
    if secret:
        check("camera password not in any process list", secret not in all_args())
    time.sleep(max(0, secs - 8))
    for _, p in capture_ps():
        print("  proc:", p)
    st = U.status()
    print("  status:", json.dumps({k: st[k] for k in ("source", "fps", "fps_set", "size", "encoder", "timestamp",
                                                      "recording_file", "motion_level", "error", "rec_error")}))
    print(f"  cpu temp {temp_c()} C, load {open('/proc/loadavg').read().split()[:3]}")
    if source == "usb":                           # a network camera makes MJPEG only on demand (below)
        check("frame rate close to the asked one", st["fps"] >= 0.7 * st["fps_set"], f"{st['fps']} of {st['fps_set']}")
    check("a clip is being recorded", st["recording"], str(st["recording_file"]))
    names = [n for n, _ in procs]
    if source == "rtsp":
        check("recording stream running (1 ffmpeg, no live stream unless used)", names.count("ffmpeg") >= 1, str(names))
        check("pre-roll ring sees keyframes", U.feed1.ring.keyframes >= 1, f"{U.feed1.ring.keyframes} keyframes")
        check("recording is a stream copy", st["encoder"] == "copy")
        check("no error", not st["error"] and not st["rec_error"], f"{st['error']} / {st['rec_error']}")
        print(f"  recording stream {st['kbps']} kbps, size {st['rec_size']}, codec {st['codec']}")
        ev_st = st.get("events") or {}
        check("camera's own events followed (ONVIF)", ev_st.get("ok") is True, str(ev_st))
        try:
            pr = U.ptz({"presets": True})["presets"]
            check("pan/tilt presets read (camera not moved)", isinstance(pr, list), str(pr)[:120])
        except Exception as e:
            check("pan/tilt presets read (camera not moved)", False, str(e)[:120])
        # MAX: the full stream to a browser, shared with the recording (no new RTSP connection)
        t2 = time.monotonic()
        p, err = U.open_viewer("record")
        check("MAX viewer opened", p is not None, err or "")
        if p:
            got, start = b"", time.monotonic()
            os.set_blocking(p.proc.stdout.fileno(), False)
            while time.monotonic() - start < 6:
                try:
                    chunk = p.proc.stdout.read() or b""
                except (BlockingIOError, OSError):
                    chunk = b""
                got += chunk
                time.sleep(0.1)
            vt = time.monotonic() - start
            i = got.find(b"avcC")
            codec = "avc1.%02X%02X%02X" % tuple(got[i + 5:i + 8]) if i > 0 else None
            check("MAX viewer: fragmented MP4 with H.264", got[4:8] == b"ftyp" and b"moov" in got
                  and got.count(b"moof") >= 3, f"{len(got)} bytes, {got.count(b'moof')} fragments")
            print(f"  MAX viewer: first data after {start - t2:.1f} s, {len(got) * 8 / vt / 1000:.0f} kbps, codec {codec}")
            for _, ln in capture_ps():
                print("  proc:", ln)
            U.close_viewer(p)
        if "full" in args:                       # needs a free RTSP connection on the camera
            p, err = U.open_viewer("live")
            check("HIGH viewer opened (live stream)", p is not None, err or "")
            if p:
                time.sleep(4)
                U.close_viewer(p)
            U.touch_mjpeg()
            n0, t3 = U.live.count, time.monotonic()
            while U.live.count - n0 < 10 and time.monotonic() - t3 < 15:
                time.sleep(0.2)
                U.touch_mjpeg()
            check("MJPEG maker on demand", U.live.count - n0 >= 10, f"{U.live.count - n0} frames in {time.monotonic() - t3:.1f} s")
    else:
        check("capture (v4l2-ctl) and recording (ffmpeg) running", "v4l2-ctl" in names and "ffmpeg" in names, str(names))
        check("capture buffers stay small", m1[1] - m0[1] < 20, f"+{m1[1] - m0[1]} MB vmalloc")
        check("hardware encoder in use", st["encoder"] == "h264_v4l2m2m", f"{st['encoder']} (timestamp {st['timestamp']})")

    t1 = time.monotonic()
    name = U.snapshot()
    check("photo", bool(name), f"{name} in {time.monotonic() - t1:.1f} s")
    photo_size = None
    if name:
        img = Image.open(os.path.join(snap, name))
        photo_size = img.size
        print(f"  photo {img.size[0]}x{img.size[1]}, {os.path.getsize(os.path.join(snap, name)) // 1024} KB")
        img.crop((0, 0, int(img.width * 0.4), int(img.height * 0.1))).save(os.path.join(tmp, "stamp_photo.jpg"))

    rec_secs = U.status()["recording_seconds"]
    mode["m"] = "off"
    time.sleep(1.5)
    U.shutdown()
    U.wait_finished(90)

    print("files")
    mp4s = sorted(f for f in os.listdir(rec) if f.endswith(".mp4"))
    left = sorted(f for f in os.listdir(rec) if not f.endswith(".mp4"))
    check("one MP4, nothing left over", len(mp4s) == 1 and not left, f"mp4 {mp4s}, other {left}")
    check("clip handed on (seal, Telegram)", len(ready) == 1, str(ready))
    if mp4s:
        path = os.path.join(rec, mp4s[0])
        s, dur = probe(path)
        print(f"  {mp4s[0]}: {os.path.getsize(path) / 1e6:.2f} MB, {json.dumps(s)}, {dur:.1f} s")
        if source == "rtsp":
            check("H.264, full stream (larger than the live one)", s.get("codec_name") == "h264"
                  and (s.get("width") or 0) > (U.size or (0, 0))[0], str(s))
            check("photo at the full size", photo_size == (s.get("width"), s.get("height")), str(photo_size))
        else:
            check("H.264 at the camera size", s.get("codec_name") == "h264" and [s.get("width"), s.get("height")]
                  == list(U.size or ()), str(s))
        want_s = rec_secs + 3                     # recorded seconds plus about the pre-roll
        check("length about right", want_s - 4 <= dur <= want_s + 4, f"{dur:.1f} s for {rec_secs:.0f} s recorded")
        check("thumbnail", os.path.exists(os.path.join(thumb, mp4s[0] + ".jpg")))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "2", "-i", path, "-frames:v", "1",
                        "-vf", "crop=iw*0.4:ih*0.1:0:0", os.path.join(tmp, "stamp_clip.jpg")])
        check("corner crop of the clip saved", os.path.exists(os.path.join(tmp, "stamp_clip.jpg")))

    print()
    print("files in", tmp)
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL CAM2 CHECKS PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
