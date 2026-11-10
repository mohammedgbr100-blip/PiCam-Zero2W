"""Sensor modes, video presets, imaging controls and digital PTZ for the OV5647 (Pi Camera v1).

Measured on this camera (2026-11-10):
  sensor modes  640x480 @58.9 (4x4 binned), 1296x972 @46.3 (2x2 binned, full field of view),
                1920x1080 @32.8 (centre crop: narrower view), 2592x1944 @15.6 (full resolution).
  exposure      up to 3.07 s per frame; the stock tuning stops auto exposure at 66 ms (120 ms "long").
  encoder       the H.264 hardware encoder accepts up to level 4.2 (8192 macroblocks):
                1600x1200 works, 1920x1440 is refused. See docs/CAMERA-NOTES.md.
  flips         with both sensor flips the 1920x1080 mode returns a wrong Bayer order (red 2-15x too
                strong); the 640x480 mode does so with any flip. The other modes are correct.
So PiCam never uses the 640x480 sensor mode, never flips vertically at the sensor, and applies
180 degree rotation at display/file level like 90 and 270. Mirror is a plain horizontal sensor flip.
"""
SENSOR_FULL = (2592, 1944)
SENSOR_BINNED = (1296, 972)
SENSOR_CROP = (1920, 1080)
MAX_FRAME_US = 3_000_000

# "size"  recorded video size (H.264, main stream)
# "live"  live-preview size (MJPEG, lores stream) for preview "standard"; "live_hq" for "hq"
# "sensor" the readout mode feeding the ISP; "bin" its pixel binning (for lossless-zoom maths)
# "fov"   share of the sensor used: FULL = 100 %, WIDE = 16:9 cut of the full readout (75 %),
#         TELE = the 1920x1080 centre crop (41 %). Only 4:3 sizes keep the whole field of view.
PRESETS = {
    "640x480": {"size": (640, 480), "live": (480, 360), "live_hq": (640, 480), "sensor": SENSOR_BINNED,
                "bin": 2, "max_fps": 40, "fov": "FULL", "label": "640x480 FAST // FULL VIEW"},
    "1280x960": {"size": (1280, 960), "live": (640, 480), "live_hq": (960, 720), "sensor": SENSOR_BINNED,
                 "bin": 2, "max_fps": 30, "fov": "FULL", "label": "1280x960 // FULL VIEW"},
    "1920x1080": {"size": (1920, 1080), "live": (640, 360), "live_hq": (960, 540), "sensor": SENSOR_CROP,
                  "bin": 1, "max_fps": 30, "fov": "TELE", "label": "1920x1080 TELE // CENTRE CROP"},
    "1920x1080w": {"size": (1920, 1080), "live": (640, 360), "live_hq": (960, 540), "sensor": SENSOR_FULL,
                   "bin": 1, "max_fps": 15, "fov": "WIDE", "label": "1920x1080 WIDE HQ // 5MP READOUT, 16:9 CUT"},
    "1440x1080": {"size": (1440, 1080), "live": (640, 480), "live_hq": (960, 720), "sensor": SENSOR_FULL,
                  "bin": 1, "max_fps": 15, "fov": "FULL", "label": "1440x1080 HQ // 5MP READOUT, FULL VIEW"},
    # largest 4:3 size the H.264 encoder accepts (level 4.2): 7500 of 8192 macroblocks
    "1600x1200": {"size": (1600, 1200), "live": (640, 480), "live_hq": (960, 720), "sensor": SENSOR_FULL,
                  "bin": 1, "max_fps": 15, "fov": "FULL", "label": "1600x1200 MAX // 5MP READOUT, FULL VIEW"},
}
FPS_CHOICES = (5, 10, 15, 20, 25, 30, 40)
ROTATIONS = (0, 90, 180, 270)           # clockwise, applied at display/file level
# Bits per pixel per frame for the H.264 bitrate target. The encoder treats it as a ceiling and
# uses less on quiet scenes (measured: about half), so the real file size is lower.
QUALITY = {"standard": 0.08, "high": 0.13, "max": 0.20, "ultra": 0.35}
# Live preview: "standard" = small, MJPEG MEDIUM (light on Wi-Fi); "hq" = larger, MJPEG HIGH
PREVIEWS = ("standard", "hq")


def live_size(key, preview="standard"):
    p = PRESETS[key]
    return p["live_hq"] if preview == "hq" else p["live"]


def bitrate_for(key, fps, quality="standard"):
    w, h = PRESETS[key]["size"]
    return int(min(12_000_000, max(800_000, w * h * fps * QUALITY.get(quality, 0.08))))


# ---------------------------------------------------------------- imaging controls
AWB_MODES = {"auto": 0, "incandescent": 1, "tungsten": 2, "fluorescent": 3, "indoor": 4, "daylight": 5, "cloudy": 6}
METERING = {"centre": 0, "spot": 1, "matrix": 2}
AE_MODES = {"normal": 0, "short": 1, "long": 2}
DENOISE = {"off": 0, "fast": 1, "hq": 2}
LOWLIGHT = (1, 2, 4, 8, 15, 30)         # slow-shutter factor: longest frame = factor / fps (max 3 s)

IMAGING_DEFAULTS = {
    "exposure": "auto",      # auto | manual
    "shutter_us": 10000,     # manual exposure time
    "gain": 2.0,             # manual analogue gain
    "ev": 0.0,               # exposure compensation, stops
    "metering": "centre",
    "ae_mode": "normal",     # normal | short (freezes motion) | long
    "flicker": "off",        # off | 50 | 60 (mains frequency, removes banding under lamps)
    "lowlight": 1,           # 1 = off; N = auto slow shutter up to N frame times in the dark
    "awb": "auto",           # auto | <preset> | manual
    "awb_r": 1.6,
    "awb_b": 1.4,
    "brightness": 0.0,
    "contrast": 1.0,
    "saturation": 1.0,
    "sharpness": 1.0,
    "denoise": "fast",       # off | fast | hq (hq costs frame rate at high resolution)
}
IMAGING_RANGES = {            # (min, max, step) for the numeric controls
    "shutter_us": (100, MAX_FRAME_US, 100), "gain": (1.0, 16.0, 0.1), "ev": (-4.0, 4.0, 0.25),
    "awb_r": (0.5, 4.0, 0.05), "awb_b": (0.5, 4.0, 0.05), "brightness": (-1.0, 1.0, 0.05),
    "contrast": (0.0, 2.0, 0.05), "saturation": (0.0, 2.0, 0.05), "sharpness": (0.0, 4.0, 0.1),
}
IMAGING_CHOICES = {
    "exposure": ["auto", "manual"], "metering": list(METERING), "ae_mode": list(AE_MODES),
    "flicker": ["off", "50", "60"], "lowlight": list(LOWLIGHT),
    "awb": list(AWB_MODES) + ["manual"], "denoise": list(DENOISE),
}
IMAGING_PRESETS = {
    "DAY": dict(IMAGING_DEFAULTS),
    "STARLIGHT": {**IMAGING_DEFAULTS, "lowlight": 8, "denoise": "hq", "metering": "matrix"},
    "ACTION": {**IMAGING_DEFAULTS, "ae_mode": "short", "sharpness": 1.5},
    "INDOOR 50HZ": {**IMAGING_DEFAULTS, "flicker": "50", "awb": "indoor"},
}


def validate_imaging(current, patch):
    """Merge a partial update into the current imaging settings. Raises ValueError."""
    out = dict(IMAGING_DEFAULTS)
    out.update({k: v for k, v in (current or {}).items() if k in out})
    for k, v in (patch or {}).items():
        if k not in out:
            continue
        if k in IMAGING_RANGES:
            lo, hi, _ = IMAGING_RANGES[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} out of range {lo}..{hi}")
            out[k] = int(v) if k == "shutter_us" else round(v, 3)
        else:
            v = int(v) if k == "lowlight" else str(v)
            if v not in IMAGING_CHOICES[k]:
                raise ValueError(f"bad {k}")
            out[k] = v
    return out


def controls_for(img, fps, slow_profile=True):
    """libcamera controls for the imaging settings at a frame rate."""
    frame = int(1_000_000 / fps)
    longest = min(MAX_FRAME_US, frame * int(img["lowlight"]))
    c = {}
    if img["exposure"] == "manual":
        sh = int(img["shutter_us"])
        longest = min(MAX_FRAME_US, max(longest, sh + 500))
        c.update({"AeEnable": False, "ExposureTime": sh, "AnalogueGain": float(img["gain"])})
    else:
        if int(img["lowlight"]) > 1:
            # 3 = the "custom" slow-shutter profile PiCam adds to the tuning; without it the
            # stock "long" profile is the best there is (stops at 120 ms)
            ae_mode = 3 if slow_profile else AE_MODES["long"]
        else:
            ae_mode = AE_MODES[img["ae_mode"]]
        c.update({"AeEnable": True, "ExposureValue": float(img["ev"]),
                  "AeMeteringMode": METERING[img["metering"]], "AeExposureMode": ae_mode})
        if img["flicker"] in ("50", "60"):
            c.update({"AeFlickerMode": 1, "AeFlickerPeriod": 10000 if img["flicker"] == "50" else 8333})
        else:
            c["AeFlickerMode"] = 0
    c["FrameDurationLimits"] = (frame, max(frame, longest))
    if img["awb"] == "manual":
        c.update({"AwbEnable": False, "ColourGains": (float(img["awb_r"]), float(img["awb_b"]))})
    else:
        c.update({"AwbEnable": True, "AwbMode": AWB_MODES[img["awb"]]})
    c.update({"Brightness": float(img["brightness"]), "Contrast": float(img["contrast"]),
              "Saturation": float(img["saturation"]), "Sharpness": float(img["sharpness"])})
    c["NoiseReductionMode"] = DENOISE.get(img["denoise"], 1)
    return c


def slow_shutter_tuning(tuning):
    """Add a 'custom' auto-exposure profile that keeps extending the shutter (up to 3 s)
    once gain is at 8x. Returns True when the tuning was changed."""
    try:
        for algo in tuning["algorithms"]:
            agc = algo.get("rpi.agc")
            if agc is None:
                continue
            for ch in agc.get("channels", [agc]):
                ch.setdefault("exposure_modes", {})["custom"] = {
                    "shutter": [100, 10000, 30000, 66666, 66666, 125000, 250000, 500000, 1000000, 3000000],
                    "gain": [1.0, 2.0, 4.0, 6.0, 8.0, 8.0, 8.0, 8.0, 10.0, 12.0],
                }
            return True
    except (KeyError, TypeError, AttributeError):
        pass
    return False


# ---------------------------------------------------------------- digital PTZ (ScalerCrop)
PTZ_DEFAULT = {"zoom": 1.0, "x": 0.5, "y": 0.5}
PTZ_MAX_ZOOM = 6.0


def validate_ptz(current, patch):
    out = dict(PTZ_DEFAULT)
    out.update({k: v for k, v in (current or {}).items() if k in out})
    for k in out:
        if k in (patch or {}):
            out[k] = float(patch[k])
    out["zoom"] = round(min(PTZ_MAX_ZOOM, max(1.0, out["zoom"])), 2)
    out["x"] = round(min(1.0, max(0.0, out["x"])), 4)
    out["y"] = round(min(1.0, max(0.0, out["y"])), 4)
    return out


def fit_crop(maxrect, aspect):
    """Largest centred rectangle of the given aspect (w/h) inside maxrect (x, y, w, h)."""
    x, y, w, h = maxrect
    if w / h > aspect:
        nw, nh = int(round(h * aspect)), h
    else:
        nw, nh = w, int(round(w / aspect))
    return (x + (w - nw) // 2, y + (h - nh) // 2, nw, nh)


def crop_for(base, ptz):
    """ScalerCrop rectangle for a zoom factor and a view centre (0..1 inside the base view)."""
    bx, by, bw, bh = base
    z = max(1.0, float(ptz["zoom"]))
    w, h = bw / z, bh / z
    x = bx + min(max(float(ptz["x"]) * bw - w / 2, 0), bw - w)
    y = by + min(max(float(ptz["y"]) * bh - h / 2, 0), bh - h)
    return (int(round(x)), int(round(y)), max(64, int(round(w))), max(64, int(round(h))))


def lossless_zoom(preset_key, base):
    """Zoom factor up to which every output pixel still comes from a real sensor pixel."""
    p = PRESETS[preset_key]
    return round(max(1.0, (base[2] / p["bin"]) / p["size"][0]), 2)
