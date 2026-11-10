"""Sensor and image-quality probe: what the camera really delivers in each mode.

Needs the camera to itself, so stop the service first and start it again afterwards:
    sudo systemctl stop picam
    sudo python3 tests/probe_quality.py /tmp/probe
    sudo systemctl start picam

It reports, without changing any PiCam setting or file:
  - the sensor: model, pixel array, pixel size, every readout mode with the area of the
    sensor it covers (crop_limits) and its frame-rate range
  - for each candidate video size: the sensor area actually used (ScalerCrop), exposure,
    gain, focus measure, a detail score, and an 8 s hardware H.264 test (does the encoder
    accept the size, real bitrate, CPU use, temperature)
  - a full-resolution 5 MP still for reference
Writes report.json, one JPEG per case and compare.jpg (field of view + centre detail side
by side). Stops early if the Pi gets hot (> 80 C) or reports throttling.
"""
import json
import os
import subprocess
import sys
import time

import numpy as np
from PIL import Image, ImageDraw
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import FileOutput

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import optics  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/probe"
FPS = int(os.environ.get("PROBE_FPS", "10"))
ROT = int(os.environ.get("PROBE_ROT", "180"))       # how the camera is mounted, for the images only
os.makedirs(OUT, exist_ok=True)
FULL = optics.SENSOR_FULL

# label, output size, sensor readout, H.264 bits per pixel per frame (None = still only)
CASES = [
    ("STILL 2592x1944", (2592, 1944), FULL, None),
    ("1920x1440 FULL FOV", (1920, 1440), FULL, 0.20),
    ("1600x1200 FULL FOV", (1600, 1200), FULL, 0.20),
    ("1440x1080 FULL FOV", (1440, 1080), FULL, 0.20),
    ("1440x1080 FULL FOV HI-BITRATE", (1440, 1080), FULL, 0.40),
    ("1280x960 BINNED", (1280, 960), optics.SENSOR_BINNED, 0.20),
    ("1920x1080 WIDE 16:9", (1920, 1080), FULL, 0.20),
    ("1920x1080 TELE CROP", (1920, 1080), optics.SENSOR_CROP, 0.20),
]


def temp():
    with open("/sys/class/thermal/thermal_zone0/temp") as f:
        return int(f.read()) / 1000


def throttled():
    r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True)
    return r.stdout.strip().split("=")[-1]


def cpu_ticks():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    return sum(v), v[3] + v[4]          # total, idle + iowait


def guard():
    t, th = temp(), throttled()
    if t > 80 or th != "0x0":
        print(f"STOP: {t:.1f} C, throttled={th}", flush=True)
        return False
    return True


def yuv420_to_rgb(a, w, h):
    """Picamera2 YUV420 buffer (Rec.709, limited range) -> RGB uint8."""
    stride = a.shape[1]
    y = a[:h, :w].astype(np.float32) - 16
    u = a[h:h + h // 4].reshape(h // 2, stride // 2)[:, :w // 2].astype(np.float32) - 128
    v = a[h + h // 4:h + h // 2].reshape(h // 2, stride // 2)[:, :w // 2].astype(np.float32) - 128
    u = u.repeat(2, 0).repeat(2, 1)
    v = v.repeat(2, 0).repeat(2, 1)
    r = 1.164 * y + 1.793 * v
    g = 1.164 * y - 0.213 * u - 0.533 * v
    b = 1.164 * y + 2.112 * u
    return np.clip(np.dstack([r, g, b]), 0, 255).astype(np.uint8)


def detail(img, crop):
    """Detail score of the centre of the scene: the same sensor area in every case
    (a quarter of the full sensor width), resampled to one size, mean gradient energy."""
    cx0, cy0, cw, ch = crop
    W, H = img.size
    sx0, sy0 = FULL[0] * 3 / 8, FULL[1] * 3 / 8            # centre quarter of the sensor
    sw, sh = FULL[0] / 4, FULL[1] / 4
    box = ((sx0 - cx0) * W / cw, (sy0 - cy0) * H / ch, (sx0 + sw - cx0) * W / cw, (sy0 + sh - cy0) * H / ch)
    patch = img.crop(tuple(round(b) for b in box)).resize((648, 486), Image.LANCZOS)
    g = np.asarray(patch.convert("L"), np.float32)
    gx, gy = np.diff(g, axis=1), np.diff(g, axis=0)
    return patch, float((gx[:-1, :] ** 2 + gy[:, :-1] ** 2).mean())


def upright(img):
    return img.rotate(ROT, expand=True) if ROT else img


def main():
    report = {"fps": FPS, "rotation_for_images": ROT, "cases": []}
    cam = Picamera2()
    props = cam.camera_properties
    report["sensor"] = {k: props.get(k) for k in ("Model", "PixelArraySize", "PixelArrayActiveAreas",
                                                  "UnitCellSize", "ColorFilterArrangement", "Location", "Rotation")}
    report["sensor_modes"] = [{"size": m["size"], "bit_depth": m["bit_depth"], "max_fps": round(m["fps"], 1),
                               "crop_limits": m["crop_limits"], "exposure_limits": m.get("exposure_limits")}
                              for m in cam.sensor_modes]
    print("sensor", json.dumps(report["sensor"]), flush=True)
    for m in report["sensor_modes"]:
        print("mode", m, flush=True)
    report["scaler_crop_limits"] = [list(x) for x in cam.camera_controls.get("ScalerCrop", ())]

    tiles = []
    for label, size, sensor, bpp in CASES:
        if not guard():
            break
        row = {"label": label, "size": size, "sensor": sensor}
        try:
            if bpp is None:
                conf = cam.create_still_configuration(main={"size": size, "format": "RGB888"},
                                                      sensor={"output_size": sensor, "bit_depth": 10}, buffer_count=1)
            else:
                ctl = optics.controls_for(dict(optics.IMAGING_DEFAULTS), FPS, False)
                conf = cam.create_video_configuration(main={"size": size, "format": "YUV420"},
                                                      sensor={"output_size": sensor, "bit_depth": 10},
                                                      controls=ctl, buffer_count=4)
            cam.configure(conf)
            row["raw_mode"] = list(cam.camera_configuration()["raw"]["size"])
            cam.start()
            time.sleep(3.5)                                   # auto exposure / white balance settle
            if bpp is None:
                req = cam.capture_request()
                img, md = req.make_image("main"), req.get_metadata()
                req.release()
            else:
                (buf,), md = cam.capture_buffers(["main"])
                st = cam.stream_configuration("main")
                img = Image.fromarray(yuv420_to_rgb(buf.reshape(st["size"][1] * 3 // 2, st["stride"]), *size))
            crop = md.get("ScalerCrop")
            row.update({"scaler_crop": list(crop), "full_fov": crop[2] >= FULL[0] - 32 and crop[3] >= FULL[1] - 32,
                        "fov_share_pct": round(100 * crop[2] * crop[3] / (FULL[0] * FULL[1]), 1),
                        "exposure_us": md.get("ExposureTime"), "gain": round(md.get("AnalogueGain", 0), 2),
                        "lux": round(md.get("Lux", 0), 1), "focus_fom": md.get("FocusFoM"),
                        "colour_temp": md.get("ColourTemperature")})
            patch, row["detail"] = detail(img, crop)
            name = "".join(c if c.isalnum() else "_" for c in label).lower()
            upright(img).save(os.path.join(OUT, name + ".jpg"), quality=92)
            if bpp is not None:
                bitrate = int(size[0] * size[1] * FPS * bpp)
                clip = os.path.join(OUT, name + ".h264")
                t0, i0 = cpu_ticks()
                c0 = time.time()
                try:
                    cam.start_encoder(H264Encoder(bitrate=bitrate, repeat=True, iperiod=FPS * 2), FileOutput(clip), name="main")
                    time.sleep(8)
                    cam.stop_encoder()
                    secs = time.time() - c0
                    t1, i1 = cpu_ticks()
                    frames = subprocess.run(["ffprobe", "-v", "error", "-f", "h264", "-count_frames", "-select_streams", "v:0",
                                             "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", clip],
                                            capture_output=True, text=True).stdout.strip()
                    row["encode"] = {"ok": True, "target_mbps": round(bitrate / 1e6, 2),
                                     "real_mbps": round(os.path.getsize(clip) * 8 / secs / 1e6, 2),
                                     "frames": int(frames or 0), "fps": round(int(frames or 0) / secs, 1),
                                     "cpu_pct": round(100 * (1 - (i1 - i0) / max(1, t1 - t0)), 1), "temp": temp()}
                except Exception as e:
                    row["encode"] = {"ok": False, "error": str(e)[:200]}
                    try:
                        cam.stop_encoder()
                    except Exception:
                        pass
            cam.stop()
            tiles.append((label, upright(img), upright(patch), row))
        except Exception as e:
            row["error"] = str(e)[:300]
            try:
                cam.stop()
            except Exception:
                pass
        report["cases"].append(row)
        print("case", json.dumps(row), flush=True)
    cam.close()
    report["throttled_end"], report["temp_end"] = throttled(), temp()

    # compare.jpg: per case, where its picture sits on the full sensor + the centre at equal size
    tw, th, pw = 324, 243, 648
    sheet = Image.new("RGB", (tw + pw + 30, len(tiles) * (486 + 40) + 10), (12, 12, 12))
    d = ImageDraw.Draw(sheet)
    for i, (label, img, patch, row) in enumerate(tiles):
        y = 10 + i * (486 + 40)
        d.text((10, y), f"{label}   sensor area {row['fov_share_pct']}%   detail {row['detail']:.0f}", fill=(230, 230, 230))
        frame = Image.new("RGB", (tw, th), (40, 0, 0))     # red = sensor area this mode does not use
        x0, y0, cw, ch = row["scaler_crop"]
        if ROT == 180:
            x0, y0 = FULL[0] - x0 - cw, FULL[1] - y0 - ch
        box = (round(x0 * tw / FULL[0]), round(y0 * th / FULL[1]), round((x0 + cw) * tw / FULL[0]), round((y0 + ch) * th / FULL[1]))
        frame.paste(img.resize((box[2] - box[0], box[3] - box[1])), box[:2])
        sheet.paste(frame, (10, y + 20))
        sheet.paste(patch, (tw + 20, y + 20))
    sheet.save(os.path.join(OUT, "compare.jpg"), quality=90)
    with open(os.path.join(OUT, "report.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    print("DONE", report["throttled_end"], report["temp_end"], flush=True)


if __name__ == "__main__":
    main()
