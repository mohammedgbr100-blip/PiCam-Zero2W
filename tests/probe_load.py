"""Recording + preview load test for one candidate setting, the way PiCam runs it:
hardware H.264 on the main stream and hardware MJPEG (the live preview) on the lores
stream at the same time, for 20 seconds. Needs the camera to itself (stop picam first).
Run each case in its own process: a size the encoder refuses can leave it unusable
until the process exits.

    sudo python3 tests/probe_load.py OUT_DIR WxH FPS BPP PREVIEW_WxH PREVIEW_QUALITY
    e.g. sudo python3 tests/probe_load.py /tmp/load 1440x1080 10 0.20 640x480 medium

Prints one JSON line: encoder accepted?, real recording and preview bitrates, frames,
whole-system CPU %, temperature. Saves one preview JPEG (what the browser gets).
"""
import json
import os
import subprocess
import sys
import time

from picamera2 import Picamera2
from picamera2.encoders import H264Encoder, MJPEGEncoder, Quality
from picamera2.outputs import FileOutput

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import optics  # noqa: E402

out, size, fps, bpp, psize, pq = sys.argv[1:7]
W, H = map(int, size.split("x"))
PW, PH = map(int, psize.split("x"))
fps, bpp = int(fps), float(bpp)
SECS = 20
os.makedirs(out, exist_ok=True)
tag = f"{W}x{H}_{fps}fps_{bpp}_{PW}x{PH}_{pq}"


def ticks():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    return sum(v), v[3] + v[4]


def temp():
    with open("/sys/class/thermal/thermal_zone0/temp") as f:
        return int(f.read()) / 1000


res = {"case": tag, "size": [W, H], "fps": fps, "bpp": bpp, "preview": [PW, PH], "preview_quality": pq}
cam = Picamera2()
try:
    conf = cam.create_video_configuration(main={"size": (W, H), "format": "YUV420"},
                                          lores={"size": (PW, PH), "format": "YUV420"},
                                          sensor={"output_size": optics.SENSOR_FULL, "bit_depth": 10},
                                          controls=optics.controls_for(dict(optics.IMAGING_DEFAULTS), fps, False),
                                          buffer_count=4)
    cam.configure(conf)
    cam.start()
    time.sleep(3)
    rec, prev = os.path.join(out, tag + ".h264"), os.path.join(out, tag + ".mjpeg")
    bitrate = int(W * H * fps * bpp)
    res["target_mbps"] = round(bitrate / 1e6, 2)
    h264 = H264Encoder(bitrate=bitrate, repeat=True, iperiod=fps * 2)
    mj = MJPEGEncoder()
    t0, i0, c0 = *ticks(), time.time()
    cam.start_encoder(mj, FileOutput(prev), name="lores", quality=getattr(Quality, pq.upper()))
    cam.start_encoder(h264, FileOutput(rec), name="main")
    time.sleep(SECS)
    cam.stop_encoder()
    secs = time.time() - c0
    t1, i1 = ticks()
    frames = subprocess.run(["ffprobe", "-v", "error", "-f", "h264", "-count_frames", "-select_streams", "v:0",
                             "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", rec],
                            capture_output=True, text=True).stdout.strip() or "0"
    data = open(prev, "rb").read()
    njpeg = data.count(b"\xff\xd8\xff")
    a = data.find(b"\xff\xd8", len(data) // 2)
    b = data.find(b"\xff\xd9", a)
    if a >= 0 and b > a:
        with open(os.path.join(out, tag + "_preview.jpg"), "wb") as f:
            f.write(data[a:b + 2])
    res.update({"ok": True, "rec_mbps": round(os.path.getsize(rec) * 8 / secs / 1e6, 2), "rec_frames": int(frames),
                "rec_fps": round(int(frames) / secs, 1), "preview_mbps": round(len(data) * 8 / secs / 1e6, 2),
                "preview_kb_per_frame": round(len(data) / max(1, njpeg) / 1024, 1),
                "cpu_pct": round(100 * (1 - (i1 - i0) / max(1, t1 - t0)), 1), "temp": temp()})
    for p in (rec, prev):
        os.remove(p)
except Exception as e:
    res.update({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]})
finally:
    try:
        cam.stop()
    except Exception:
        pass
    cam.close()
print("RESULT " + json.dumps(res), flush=True)
