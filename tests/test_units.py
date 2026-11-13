"""Unit tests for the camera-independent PiCam modules. Run on the Pi:
    python3 tests/test_units.py        (from the repository folder)
Uses a temporary folder; never touches the live service or its data."""
import io
import json
import os
import sys
import tempfile
import time

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import evidence  # noqa: E402
import intel  # noqa: E402
import optics  # noqa: E402
import storage  # noqa: E402
import cam2  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def raises(fn):
    try:
        fn()
    except (ValueError, TypeError):
        return True
    return False


# ------------------------------------------------------------------ optics
print("optics")
img = optics.validate_imaging(None, {"lowlight": 8, "ev": 1.5, "awb": "manual", "awb_r": 2.0, "junk": 1})
check("imaging merge + unknown keys ignored", img["lowlight"] == 8 and img["ev"] == 1.5 and "junk" not in img)
check("imaging rejects out-of-range", raises(lambda: optics.validate_imaging(None, {"ev": 9})))
check("imaging rejects bad choice", raises(lambda: optics.validate_imaging(None, {"awb": "purple"})))
c = optics.controls_for(img, 10, True)
check("slow shutter extends frame time", c["FrameDurationLimits"] == (100000, 800000), str(c["FrameDurationLimits"]))
check("slow shutter uses the custom AE profile", c["AeExposureMode"] == 3)
check("manual white balance", c["AwbEnable"] is False and c["ColourGains"] == (2.0, 1.4))
c = optics.controls_for(img, 10, False)
check("without custom tuning falls back to 'long'", c["AeExposureMode"] == 2)
c = optics.controls_for(optics.validate_imaging(None, {"lowlight": 30}), 5, True)
check("frame time capped at 3 s", c["FrameDurationLimits"][1] == optics.MAX_FRAME_US, str(c["FrameDurationLimits"]))
man = optics.validate_imaging(None, {"exposure": "manual", "shutter_us": 250000, "gain": 4})
c = optics.controls_for(man, 15, True)
check("manual exposure", c["AeEnable"] is False and c["ExposureTime"] == 250000 and c["FrameDurationLimits"][1] >= 250000)
c = optics.controls_for(optics.validate_imaging(None, {"flicker": "50"}), 15, True)
check("50 Hz anti-flicker", c["AeFlickerMode"] == 1 and c["AeFlickerPeriod"] == 10000)
for k, p in optics.PRESETS.items():
    check(f"preset {k}: every imaging preset validates", all(optics.validate_imaging(None, v) for v in optics.IMAGING_PRESETS.values()))
    break
check("fit 16:9 into the full sensor", optics.fit_crop((0, 0, 2592, 1944), 16 / 9) == (0, 243, 2592, 1458))
check("fit 4:3 into the 1080p crop", optics.fit_crop((364, 440, 1928, 1080), 4 / 3) == (608, 440, 1440, 1080))
base = (0, 0, 2592, 1944)
check("zoom 1 = whole view", optics.crop_for(base, {"zoom": 1, "x": 0.5, "y": 0.5}) == base)
check("zoom 2 centred", optics.crop_for(base, {"zoom": 2, "x": 0.5, "y": 0.5}) == (648, 486, 1296, 972))
check("zoom 2 clamped to the corner", optics.crop_for(base, {"zoom": 2, "x": 0, "y": 1}) == (0, 972, 1296, 972))
check("ptz clamps", optics.validate_ptz(None, {"zoom": 99, "x": -3, "y": 0.25}) == {"zoom": 6.0, "x": 0.0, "y": 0.25})
check("lossless zoom of the 5 MP presets", optics.lossless_zoom("1440x1080", base) == 1.8
      and optics.lossless_zoom("1920x1080w", (0, 243, 2592, 1458)) == 1.35)
check("bitrate grows with quality", optics.bitrate_for("1920x1080", 10, "max") > optics.bitrate_for("1920x1080", 10, "standard"))
check("1600x1200: full view from the 5 MP readout, 4:3",
      optics.PRESETS["1600x1200"]["sensor"] == optics.SENSOR_FULL and optics.PRESETS["1600x1200"]["fov"] == "FULL"
      and optics.fit_crop(base, 1600 / 1200) == base)
mbs = lambda s: ((s[0] + 15) // 16) * ((s[1] + 15) // 16)  # noqa: E731
check("every preset fits H.264 level 4.2 (8192 macroblocks)", all(mbs(p["size"]) <= 8192 for p in optics.PRESETS.values()))
check("every preview fits inside its video and keeps its aspect",
      all(q[0] <= p["size"][0] and q[1] <= p["size"][1] and abs(q[0] / q[1] - p["size"][0] / p["size"][1]) < 0.01
          for p in optics.PRESETS.values() for q in (p["live"], p["live_hq"])))
check("HQ preview is larger", optics.live_size("1600x1200", "hq") == (960, 720) and optics.live_size("1600x1200") == (640, 480))
check("ultra bitrate for 1600x1200 @10", optics.bitrate_for("1600x1200", 10, "ultra") == 6720000)

# ------------------------------------------------------------------ frames (colour range)
print("frames")
import frames  # noqa: E402


def yuv_frame(w, h, yv, uv, vv, stride=None):
    stride = stride or w
    y = np.full((h, stride), yv, np.uint8)
    u = np.full((h // 2, stride // 2), uv, np.uint8)
    v = np.full((h // 2, stride // 2), vv, np.uint8)
    return np.concatenate([y.ravel(), u.ravel(), v.ravel()]).tobytes()


px = lambda b, w, h, s=None: frames.yuv420_to_image(b, w, h, s or w).getpixel((w // 2, h // 2))  # noqa: E731
check("video black (Y 16) becomes RGB 0", px(yuv_frame(64, 48, 16, 128, 128), 64, 48) == (0, 0, 0))
check("video white (Y 235) becomes RGB 255", px(yuv_frame(64, 48, 235, 128, 128), 64, 48) == (255, 255, 255))
r, g, b = px(yuv_frame(64, 48, 63, 102, 240), 64, 48)                  # Rec.709 limited-range red
check("Rec.709 red decodes as red", r > 240 and g < 15 and b < 15, str((r, g, b)))
r, g, b = px(yuv_frame(64, 48, 63, 102, 240, stride=96), 64, 48, 96)
check("row padding (stride) is handled", r > 240 and g < 15 and b < 15)
big = frames.yuv420_to_image(yuv_frame(1600, 1200, 126, 128, 128), 1600, 1200, 1600)
check("full 1600x1200 frame converts in bands", big.size == (1600, 1200) and big.getpixel((1599, 1199)) == big.getpixel((0, 0)))
lv = frames.fix_levels(Image.new("RGB", (4, 4), (16, 126, 235))).getpixel((0, 0))
check("preview levels: 16 -> 0, 235 -> 255", lv[0] == 0 and lv[2] == 255 and 126 <= lv[1] <= 129, str(lv))
tpath = "/usr/share/libcamera/ipa/rpi/vc4/ov5647.json"
if os.path.exists(tpath):
    t = json.load(open(tpath))
    ok = optics.slow_shutter_tuning(t)
    agc = [a["rpi.agc"] for a in t["algorithms"] if "rpi.agc" in a][0]
    modes = [ch["exposure_modes"] for ch in agc.get("channels", [agc])]
    check("custom profile added to the real tuning file", ok and all("custom" in m and "normal" in m for m in modes))
    check("custom profile reaches 3 s", modes[0]["custom"]["shutter"][-1] == 3000000
          and len(modes[0]["custom"]["shutter"]) == len(modes[0]["custom"]["gain"]))

# ------------------------------------------------------------------ intel
print("intel")
check("crossing left->right over a top->bottom line is IN",
      intel.crossing((0.3, 0.5), (0.7, 0.5), (0.5, 0.1), (0.5, 0.9)) == "in")
check("crossing the other way is OUT", intel.crossing((0.7, 0.5), (0.3, 0.5), (0.5, 0.1), (0.5, 0.9)) == "out")
check("passing beyond the end of the line does not count",
      intel.crossing((0.3, 0.95), (0.7, 0.95), (0.5, 0.1), (0.5, 0.9)) is None)
check("moving along one side does not count", intel.crossing((0.3, 0.2), (0.3, 0.8), (0.5, 0.1), (0.5, 0.9)) is None)
cfg = intel.validate(None, {"tripwires": [{"a": [0.5, 0.1], "b": [0.5, 0.9], "name": "door<script>"}], "loiter_s": 20})
check("tripwire validated and name cleaned", cfg["tripwires"][0]["name"] == "DOORSCRIPT" and cfg["tripwires"][0]["id"] == "L1")
check("rejects a point outside the frame", raises(lambda: intel.validate(None, {"tripwires": [{"a": [0.5, 2], "b": [0.5, 0.9]}]})))
check("rejects a too short line", raises(lambda: intel.validate(None, {"tripwires": [{"a": [0.5, 0.5], "b": [0.51, 0.5]}]})))
check("rejects a bad loiter time", raises(lambda: intel.validate(None, {"loiter_s": 7})))
check("partial update keeps the rest", intel.validate(cfg, {"lights_log": False})["tripwires"] == cfg["tripwires"])
check("switches need a real true/false (\"false\", 0, null refused)",
      raises(lambda: intel.validate(None, {"tamper": {"moved": "false"}}))
      and raises(lambda: intel.validate(None, {"lights_log": 0}))
      and raises(lambda: intel.validate(None, {"report": {"enabled": None}}))
      and intel.validate(None, {"tamper": {"moved": False}})["tamper"]["moved"] is False)
check("a stored config is still read without that check",
      intel.validate({"lights_log": 1}, None)["lights_log"] == 1)

tmp = tempfile.mkdtemp(prefix="picam-test-")
emitted, thumbs = [], []
I = intel.Intel(tmp, lambda: cfg, lambda kind, msg, alert=False, data=None: emitted.append((kind, msg, alert, data)),
                lambda key: thumbs.append(key))
H, W = 90, 160
rng = np.random.default_rng(7)


def scene(seed):
    r = np.random.default_rng(seed)
    blocks = r.integers(40, 200, (9, 16))
    return np.kron(blocks, np.ones((10, 10))).astype(np.int16)


def blob(cx):
    ch = np.zeros((H, W), bool)
    x = int(cx * W)
    ch[35:55, max(0, x - 8):x + 8] = True
    return ch, (max(0, cx - 0.05), 35 / H, min(1, cx + 0.05), 55 / H)


now = time.time()
A = scene(1)
md = {"Lux": 120.0, "FocusFoM": 5000}
# 4 s of a quiet scene: light state settles, tamper reference is built
for i in range(20):
    now += 0.2
    I.feed(now, A, np.zeros((H, W), bool), 0.0, None, md, False, True, False, 0.0, False, None)
check("light state settles without an event", I.lux_state == "lit" and not emitted, str(emitted))
# a blob walks left -> right across the line while an event is active
t_ev = now
for i, cx in enumerate(np.linspace(0.15, 0.85, 15)):
    now += 0.2
    ch, bb = blob(cx)
    I.feed(now, A, ch, float(ch.mean()), bb, md, True, True, True, t_ev, False, "clip_motion.mp4")
tw = [e for e in emitted if e[0] == "TRIPWIRE"]
check("one IN crossing counted", len(tw) == 1 and tw[0][3]["dir"] == "in" and I.counters == {"L1": {"in": 1, "out": 0}}, str(I.counters))
check("tripwire alert goes out while armed", tw and tw[0][2] is True)
check("event thumbnail requested", thumbs == ["ev%d" % int(t_ev)], str(thumbs))
hm = I.heatmap()
row = np.array(hm["data"]).reshape(hm["rows"], hm["cols"])
check("heatmap follows the path", hm["max"] > 0 and row[10:14].sum() > 0 and row[:6].sum() == 0 and row[18:].sum() == 0)
# walks back: OUT
for cx in np.linspace(0.85, 0.15, 15):
    now += 0.2
    ch, bb = blob(cx)
    I.feed(now, A, ch, float(ch.mean()), bb, md, True, True, True, t_ev, False, "clip_motion.mp4")
check("one OUT crossing counted", I.counters == {"L1": {"in": 1, "out": 1}}, str(I.counters))
# keeps moving on the spot beyond the loiter time
for i in range(100):
    now += 0.2
    ch, bb = blob(0.2 + 0.01 * (i % 3))
    I.feed(now, A, ch, float(ch.mean()), bb, md, True, True, True, t_ev, False, "clip_motion.mp4")
check("loitering reported once", len([e for e in emitted if e[0] == "LOITER"]) == 1)
# event ends
for i in range(5):
    now += 0.2
    I.feed(now, A, np.zeros((H, W), bool), 0.0, None, md, False, True, False, 0.0, False, None)
evs = I.events(0)
check("event indexed", len(evs) == 1 and evs[0]["clip"] == "clip_motion.mp4" and [x[:2] for x in evs[0]["tw"]] == [["L1", "in"], ["L1", "out"]], str(evs))
cells = np.unpackbits(np.frombuffer(bytes.fromhex(evs[0]["cells"]), np.uint8)).reshape(intel.CELL_ROWS, intel.CELL_COLS)
check("visited cells stored for region search", cells[4:8].any() and not cells[:3].any() and not cells[9:].any())
check("no tamper alarm from ordinary motion", not [e for e in emitted if e[0] == "TAMPER"], str([e for e in emitted if e[0] == "TAMPER"]))
# camera gets turned: a different scene, static
B = scene(2)
for i in range(50):
    now += 0.2
    I.feed(now, B, np.zeros((H, W), bool), 0.0, None, md, False, True, False, 0.0, False, None)
tam = [e for e in emitted if e[0] == "TAMPER"]
check("MOVED raised after the scene changed", len(tam) == 1 and tam[0][3]["tamper"] == "MOVED", str(tam))
check("state shows the tamper", I.state()["tamper"] == "MOVED")
# lens covered with something translucent: still lit, focus measure collapses
I.reset("tamper")
for i in range(30):
    now += 0.2
    I.feed(now, B, np.zeros((H, W), bool), 0.0, None, md, False, True, False, 0.0, False, None)
n0 = len([e for e in emitted if e[0] == "TAMPER"])
for i in range(40):
    now += 0.2
    I.feed(now, B, np.zeros((H, W), bool), 0.0, None, {"Lux": 120.0, "FocusFoM": 600}, False, True, False, 0.0, False, None)
tam = [e for e in emitted if e[0] == "TAMPER"]
check("OBSTRUCTED raised when sharpness collapses", len(tam) == n0 + 1 and tam[-1][3]["tamper"] == "OBSTRUCTED", str(tam[n0:]))
# lights go out
dark = (B // 20).astype(np.int16)
for i in range(20):
    now += 0.2
    I.feed(now, dark, np.zeros((H, W), bool), 0.0, None, {"Lux": 0.4, "FocusFoM": 50}, False, True, False, 0.0, False, None)
check("lights-off logged", [e[1] for e in emitted if e[0] == "LIGHT"] == ["OFF // SCENE DARK"], str([e for e in emitted if e[0] == "LIGHT"]))
check("darkness is not reported as tamper", len([e for e in emitted if e[0] == "TAMPER"]) == n0 + 1)
# deliberate view change (zoom): no MOVED alarm
I.reset_scene(0.0)
n1 = len(emitted)
for i in range(50):
    now += 0.2
    I.feed(now, A, np.zeros((H, W), bool), 0.0, None, md, False, True, False, 0.0, False, None)
check("no alarm after reset_scene (only lights-on)", [e[0] for e in emitted[n1:]] == ["LIGHT"], str(emitted[n1:]))
rep = I.report(time.time() - 3600, now + 3600, "test")
check("report totals", rep["events"] == 1 and rep["tripwires"] == {"L1": {"in": 1, "out": 1}} and rep["hot_cell"], str(rep))
I.save()
I2 = intel.Intel(tmp, lambda: cfg, lambda *a, **k: None)
check("counters and heatmap survive a restart", I2.counters == I.counters and float(I2.heat.max()) > 0)
I.reset("counters")
check("counter reset", I.state()["counters"] == {})

# ------------------------------------------------------------------ evidence
print("evidence")
rec = os.path.join(tmp, "recordings")
os.makedirs(rec)
E = evidence.Evidence(tmp, {"recordings": rec, "snapshots": rec})
names = []
for i in range(3):
    n = f"2026-11-10_10-00-0{i}_motion.mp4"
    with open(os.path.join(rec, n), "wb") as f:
        f.write(os.urandom(300000 + i))
    E.seal(os.path.join(rec, n))
    names.append(n)
v = E.verify_chain()
check("chain verifies", v["ok"] and v["records"] == 3 and v["head"] == E.head)
check("file intact", E.verify_file(names[1])["state"] == "INTACT")
with open(os.path.join(rec, names[1]), "r+b") as f:
    f.seek(1000)
    f.write(b"X")
check("a changed byte is detected", E.verify_file(names[1])["state"] == "MODIFIED")
E.set_lock(names[0], True)
check("lock recorded", names[0] in E.locked and E.info(names[0])["locked"] and E.verify_chain()["records"] == 4)
os.remove(os.path.join(rec, names[2]))
E.forget(names[2], "expire")
check("expiry logged, missing file explained", E.verify_file(names[2])["state"] == "MISSING" and E.verify_chain()["records"] == 5)
E2 = evidence.Evidence(tmp, {"recordings": rec, "snapshots": rec})
check("ledger reloads", E2.head == E.head and E2.seq == 5 and names[0] in E2.locked and names[2] not in E2.sealed)
lines = open(E.path).read().splitlines()
edited = json.loads(lines[1])
edited["sha"] = "0" * 64
lines[1] = json.dumps(edited, separators=(",", ":"))
open(E.path, "w").write("\n".join(lines) + "\n")
v = E.verify_chain()
check("an edited ledger line breaks the chain there", not v["ok"] and v["broken"]["line"] == 2, str(v))
del lines[1]
open(E.path, "w").write("\n".join(lines) + "\n")
check("a removed ledger line breaks the chain", not E.verify_chain()["ok"])

# ---- 2.2 security fixes (a fresh ledger for each case)
def fresh_ledger(name):
    d = tempfile.mkdtemp(prefix="ev-" + name + "-", dir=tmp)
    r = os.path.join(d, "recordings")
    os.makedirs(r)
    return d, r, evidence.Evidence(d, {"recordings": r, "snapshots": r})


def clip(folder, name, data):
    with open(os.path.join(folder, name), "wb") as f:
        f.write(data)
    return os.path.join(folder, name)


d, r, L = fresh_ledger("torn")
clip(r, "a.mp4", b"a" * 1000)
L.seal(os.path.join(r, "a.mp4"))
with open(L.path, "a") as f:
    f.write('{"seq": 2, "t": 1, "op": "se')          # power cut in the middle of a line
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("torn last line gets a repair record", L2.damaged is None and L2.repaired == [2], str(L2.repaired))
L2.seal(clip(r, "b.mp4", b"b" * 1000))
v = L2.verify_chain()
check("verification continues past a repaired line", v["ok"] and v["repaired_lines"] == [2] and v["records"] == 3, str(v))
L3 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("a repaired line stays repaired after a restart", L3.damaged is None and L3.verify_chain()["ok"])

d, r, L = fresh_ledger("mid")
for x in "abc":
    L.seal(clip(r, x + ".mp4", x.encode() * 500))
lines = open(L.path).read().splitlines()
lines[1] = lines[1][:20]                              # damaged in the middle, no repair
open(L.path, "w").write("\n".join(lines) + "\n")
v = L.verify_chain()
check("a damaged middle line is reported and later records still checked",
      not v["ok"] and [b["line"] for b in v["breaks"]] == [2] and v["records"] == 2, str(v))

d, r, L = fresh_ledger("one-gap")
for x in "abcdef":
    L.seal(clip(r, x + ".mp4", x.encode() * 300))
lines = open(L.path).read().splitlines()
lines[1] = lines[1][:20]                              # record 2 of 6 unreadable
open(L.path, "w").write("\n".join(lines) + "\n")
v = L.verify_chain()
check("one damaged line in six records is one break, not one per later record",
      [b["line"] for b in v["breaks"]] == [2] and not v["problems"] and v["records"] == 5, str(v))

d, r, L = fresh_ledger("two-gaps")
for x in "abcdef":
    L.seal(clip(r, x + ".mp4", x.encode() * 300))
lines = open(L.path).read().splitlines()
lines[1], lines[2] = lines[1][:20], "garbage"         # records 2 and 3 unreadable
open(L.path, "w").write("\n".join(lines) + "\n")
v = L.verify_chain()
check("two damaged lines in a row are two breaks", [b["line"] for b in v["breaks"]] == [2, 3], str(v))

d, r, L = fresh_ledger("linked-over")
for x in "abc":
    L.seal(clip(r, x + ".mp4", x.encode() * 300))
lines = open(L.path).read().splitlines()
lines.insert(1, '{"seq": 2, "t": 1, "op": "se')      # a 2.1 power cut: torn line closed, no repair
open(L.path, "w").write("\n".join(lines) + "\n")
v = L.verify_chain()
check("a torn line the next record links over is harmless (no record hidden)",
      v["ok"] and v["torn_lines"] == [2] and not v["breaks"], str(v))
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("... and is no damage after a restart either", L2.damaged is None, str(L2.damaged))

d, r, L = fresh_ledger("foreign-append")
for x in "abc":
    L.seal(clip(r, x + ".mp4", x.encode() * 300))
other = evidence.Evidence(d, {"recordings": r, "snapshots": r})
other.seal(clip(r, "d.mp4", b"d" * 300))              # a valid record from another writer
v = L.verify_chain()
check("a valid record appended by another writer is still a failure",
      not v["ok"] and any("does not end" in p for p in v["problems"]), str(v))

import threading  # noqa: E402
d, r, L = fresh_ledger("seal-during-check")
L.seal(clip(r, "a.mp4", b"a" * 300))
names = [clip(r, "s%02d.mp4" % k, b"s%d" % k * 200) for k in range(30)]
sealer = threading.Thread(target=lambda: [L.seal(p) for p in names])
sealer.start()
results = []
while sealer.is_alive():
    results.append(L.verify_chain()["ok"])
sealer.join()
results.append(L.verify_chain()["ok"])
check("seals by this service during checks never fail them", all(results) and L.seq == 31, str(results.count(False)))

d, r, L = fresh_ledger("partial-line")
L.seal(clip(r, "a.mp4", b"a" * 300))
with open(L.path, "a") as f:
    f.write("x")                                       # someone writes part of a line
L.seal(clip(r, "b.mp4", b"b" * 300))
lines = open(L.path).read().splitlines()
v = L.verify_chain()
check("a record is never glued to a partial line", lines[1] == "x" and json.loads(lines[2])["seq"] == 2
      and v["ok"] and v["torn_lines"] == [2], str(lines[:3]))

d, r, L = fresh_ledger("glued")
for x in "abcd":
    L.seal(clip(r, x + ".mp4", x.encode() * 300))
lines = open(L.path).read().splitlines()
lines[3] = "x" + lines[3]                              # record 4 hidden behind a partial line
open(L.path, "w").write("\n".join(lines) + "\n")
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})   # resumes after record 3
L2.seal(clip(r, "e.mp4", b"e" * 300))                 # links straight over the glued line
v = L2.verify_chain()
check("a record hidden in a damaged line is a break, never 'torn'",
      not v["ok"] and [b["reason"] for b in v["breaks"]] == ["record hidden in a damaged line"]
      and L2.damaged == 4, str(v["breaks"]))

d, r, L = fresh_ledger("glued-tail")
L.seal(clip(r, "a.mp4", b"a" * 300))
with open(L.path, "a") as f:                           # no newline at the end: looks torn
    f.write('x{"seq":2,"t":1,"op":"seal","kind":"recordings","file":"z.mp4","size":1,"sha":"0","prev":"'
            + L.head + '","h":"0"}')
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("a glued last line is kept as damage, not repaired at start-up",
      L2.damaged == 2 and L2.repaired == [] and L2.seq == 1, "%s %s" % (L2.damaged, L2.repaired))

d, r, L = fresh_ledger("huge-seq")
L.seal(clip(r, "a.mp4", b"a" * 300))
with open(L.path, "a") as f:
    f.write('{"seq":%d,"t":1,"op":"seal","kind":"recordings","file":"z.mp4","prev":"%s","h":"0"}\n' % (10 ** 4000, L.head))
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
try:
    L2.seal(clip(r, "b.mp4", b"b" * 300))
    sealed_after = True
except Exception:
    sealed_after = False
check("an absurd seq is an unreadable line, and sealing goes on after a restart",
      L2.damaged == 2 and sealed_after and L2.seq == 2, "%s %s %s" % (L2.damaged, sealed_after, L2.seq))

for field, value in (("h", "f" * 64), ("seq", 77), ("file", "other.mp4")):
    d, r, L = fresh_ledger("altered-" + field)
    for x in "abcd":
        L.seal(clip(r, x + ".mp4", x.encode() * 300))
    lines = open(L.path).read().splitlines()
    rec = json.loads(lines[1])
    rec[field] = value                                 # one field of record 2 changed
    lines[1] = json.dumps(rec, separators=(",", ":"))
    open(L.path, "w").write("\n".join(lines) + "\n")
    v = L.verify_chain()
    check("one altered field (%s) is one break" % field,
          [(b["line"], b["reason"]) for b in v["breaks"]] == [(2, "record altered")], str(v["breaks"]))

d, r, L = fresh_ledger("infinity")
L.seal(clip(r, "a.mp4", b"a" * 300))
with open(L.path, "a") as f:
    f.write('{"seq": Infinity, "h": "x", "prev": "y", "op": "seal"}\n')
    f.write('{"seq": 3, "t": 1e999, "h": "x", "prev": "y", "op": "seal"}\n')
    f.write("[" * 5000 + "\n")                           # nested deeper than Python's recursion limit
try:
    L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
    started = True
except Exception as e:
    started, L2 = False, None
check("lines with Infinity, 1e999 or deep nesting cannot stop the service at start-up",
      started and L2.damaged == 2 and L2.seq == 1 and not L2.verify_chain()["ok"])

d, r, L = fresh_ledger("reseal")
p = clip(r, "x.jpg", b"first")
L.seal(p)
check("sealing the same content again adds nothing", L.seal(p) is None and L.seq == 1)
clip(r, "x.jpg", b"second")
L.seal(p)
check("new content under a sealed name is a reseal, not a fresh seal",
      L.verify_file("x.jpg")["state"] == "RESEALED" and json.loads(open(L.path).read().splitlines()[-1])["op"] == "reseal")
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("RESEALED survives a restart", L2.verify_file("x.jpg")["state"] == "RESEALED")

d, r, L = fresh_ledger("cut")
for x in "abcd":
    L.seal(clip(r, x + ".mp4", x.encode() * 500))
lines = open(L.path).read().splitlines()
open(L.path, "w").write("\n".join(lines[:2]) + "\n")   # tail cut off while the service runs
v = L.verify_chain()
check("a ledger cut short is detected", not v["ok"] and v["problems"], str(v))
os.remove(L.path)
v = L.verify_chain()
check("a deleted ledger is a failure, not 'ok, 0 records'", not v["ok"] and "ledger missing" in v["problems"], str(v))

d, r, L = fresh_ledger("locks")
clip(r, "keep.mp4", b"k" * 800)
L.seal(os.path.join(r, "keep.mp4"))
L.set_lock("keep.mp4", True)
os.remove(L.locks_path)                                 # locks file lost
L2 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("locks are rebuilt from the ledger when the locks file is lost", "keep.mp4" in L2.locked)
open(L.locks_path, "w").write("{not json")
L3 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("a corrupt locks file cannot unlock evidence", "keep.mp4" in L3.locked)
L3.set_lock("keep.mp4", False)
L4 = evidence.Evidence(d, {"recordings": r, "snapshots": r})
check("a real unlock still sticks", "keep.mp4" not in L4.locked)

import threading  # noqa: E402
d, r, L = fresh_ledger("race")
for i in range(12):
    clip(r, f"r{i}.mp4", bytes([i]) * 300)
errs = []


def toggler(i):
    try:
        for k in range(5):
            L.set_lock(f"r{i}.mp4", k % 2 == 0)
    except Exception as e:
        errs.append(repr(e))


ts = [threading.Thread(target=toggler, args=(i,)) for i in range(12)]
[t.start() for t in ts]
[t.join() for t in ts]
check("concurrent lock changes keep the locks file valid", not errs and isinstance(json.load(open(L.locks_path)), list), str(errs[:2]))

# ------------------------------------------------------------------ automation (presence)
print("automation")
import socket  # noqa: E402
import automation  # noqa: E402
my_mac, my_ip = bytes.fromhex("b827eb000001"), socket.inet_aton("192.0.2.20")
phone = bytes.fromhex("aabbccddeeff")


def arp_reply(eth_src, sender_mac, sender_ip, target_mac, target_ip):
    return (target_mac + eth_src + b"\x08\x06" + bytes.fromhex("0001080006040002") + sender_mac
            + socket.inet_aton(sender_ip) + target_mac + target_ip)


ok_frame = arp_reply(phone, phone, "192.0.2.30", my_mac, my_ip)
check("a genuine ARP reply to us is accepted",
      automation.parse_arp_reply(ok_frame, my_mac, my_ip) == ("192.0.2.30", "AA:BB:CC:DD:EE:FF"))
check("a reply addressed to another host is ignored",
      automation.parse_arp_reply(arp_reply(phone, phone, "192.0.2.30", bytes(6), my_ip), my_mac, my_ip) is None)
check("a reply whose Ethernet source differs from the MAC it claims is ignored",
      automation.parse_arp_reply(arp_reply(bytes.fromhex("112233445566"), phone, "192.0.2.30", my_mac, my_ip), my_mac, my_ip) is None)

armed = []
cfg = {"schedule": {"enabled": True, "start": "00:00", "end": "23:59"},
       "presence": {"enabled": True, "devices": [{"mac": "AA:BB:CC:DD:EE:FF", "name": "P"}], "away_minutes": 10}}
A = automation.Automation(lambda: cfg, lambda why: armed.append(why), lambda why: armed.append("DISARM " + why))


def broken_probe(devs):
    raise OSError("wlan0 has no IPv4 address")


A._probe = broken_probe
A.last_desired = False
A.evaluate()
check("a failed presence check: the schedule still applies (it arms here) and the error is kept",
      armed and not armed[0].startswith("DISARM") and A.probe_error, str(armed))

# a failed check is no sighting: a phone seen a minute ago keeps the house "home" until
# away_minutes have passed (one Wi-Fi drop must not arm, nor switch a camera on)
armed.clear()
cfg2 = {"schedule": {"enabled": False},
        "presence": {"enabled": True, "devices": [{"mac": "AA:BB:CC:DD:EE:FF", "name": "P"}], "away_minutes": 10}}
A2 = automation.Automation(lambda: cfg2, lambda why: armed.append(why), lambda why: armed.append("DISARM " + why))
A2._probe = broken_probe
A2.devices["AA:BB:CC:DD:EE:FF"] = {"ip": "192.0.2.30", "last_seen": time.time() - 60}
A2.last_desired = False
A2.evaluate()
check("failed check, phone seen 1 min ago: still home, nothing armed",
      A2.away is False and A2.probe_error and armed == [], str(armed))
A2.devices["AA:BB:CC:DD:EE:FF"]["last_seen"] = time.time() - 11 * 60
A2.evaluate()
check("failed checks for longer than away_minutes: armed (fail safe)",
      A2.away is True and armed and not armed[0].startswith("DISARM"), str(armed))

# "someone is home" names the device that was seen: a faked phone is visible to its owner
armed.clear()
A2._probe = lambda devs: None                         # a probe that worked
A2.devices["AA:BB:CC:DD:EE:FF"]["last_seen"] = time.time()
A2.evaluate()
check("disarm reason names the phone that was seen", armed and armed[-1].startswith("DISARM") and "(P)" in armed[-1], str(armed))

# no rule left (presence switched off while alerts were paused): the pause must be ended
called = []
cfg3 = {"schedule": {"enabled": False}, "presence": {"enabled": False, "devices": []}}
A3 = automation.Automation(lambda: cfg3, lambda why: None, lambda why: None, lambda: called.append(1))
A3.last_desired = False
A3.evaluate()
check("no rule left: the callback that ends a pause runs", called == [1] and A3.last_desired is None)

# ------------------------------------------------------------------ storage policy
print("storage")
GB = 1e9
fl = [{"name": "a_cam2.mp4", "size": 10 * GB, "mtime": 100}, {"name": "b.jpg", "size": 1 * GB, "mtime": 50},
      {"name": "c.mp4", "size": 10 * GB, "mtime": 300}, {"name": "d.mp4", "size": 10 * GB, "mtime": 200},
      {"name": "e.mp4", "size": 10 * GB, "mtime": 400}]
names = lambda p: [f["name"] for f, _ in p]                       # noqa: E731
check("under the cap: nothing goes", storage.plan(fl, 500, 0, 45 * GB, 100 * GB, 3 * GB) == [])
p = storage.plan(fl, 500, 0, 25 * GB, 100 * GB, 3 * GB)
check("over the cap: oldest first, any kind", names(p) == ["b.jpg", "a_cam2.mp4", "d.mp4"] and all(w == "space" for _, w in p), str(p))
check("locked / recording files stay", names(storage.plan(fl, 500, 0, 30 * GB, 100 * GB, 3 * GB, keep={"b.jpg", "a_cam2.mp4"}))
      == ["d.mp4", "c.mp4"])
check("no age limit with retention_days 0", storage.plan(fl, 10 ** 9, 0, 100 * GB, 100 * GB, 3 * GB) == [])
p = storage.plan(fl, 250 + 86400, 1, 100 * GB, 100 * GB, 3 * GB)
check("age limit when set", names(p) == ["b.jpg", "a_cam2.mp4", "d.mp4"] and all(w == "age" for _, w in p), str(p))
check("low free space deletes until enough is free",
      names(storage.plan(fl, 500, 0, 100 * GB, 1 * GB, 12 * GB)) == ["b.jpg", "a_cam2.mp4"])
check("policy text", "no age limit" in storage.describe(0, 40) and "7 days" in storage.describe(7, 40))

# ------------------------------------------------------------------ cam2 (CAM-02, no camera needed)
print("cam2")
LIST = """[video4linux2,v4l2 @ 0x55d0c] Compressed:       mjpeg :          Motion-JPEG : 1280x720 640x480 1920x1080 320x240
[video4linux2,v4l2 @ 0x55d0c] Raw       :     yuyv422 :           YUYV 4:2:2 : 640x480 1280x720 320x240
[video4linux2,v4l2 @ 0x55d0c] Raw       :     nv12 :      Y/UV 4:2:0 : {32-1920, 2}x{32-1080, 2}
/dev/video1: Immediate exit requested"""
fm = cam2.parse_formats(LIST)
check("format list parsed", fm.get("mjpeg") == [(1280, 720), (640, 480), (1920, 1080), (320, 240)]
      and fm.get("yuyv422") == [(640, 480), (1280, 720), (320, 240)], str(fm))
check("stepwise sizes are not misread", fm.get("nv12") == [])
check("MJPEG chosen, exact size", cam2.pick_mode(fm, 1280, 720) == ("mjpeg", (1280, 720)))
check("largest size that fits", cam2.pick_mode(fm, 1024, 768) == ("mjpeg", (640, 480)))
check("nothing fits: smallest", cam2.pick_mode({"mjpeg": [(1920, 1080)]}, 640, 480) == ("mjpeg", (1920, 1080)))
check("raw-only webcam kept at 640x480", cam2.pick_mode({"yuyv422": [(1280, 720), (640, 480)]}, 1280, 720)
      == ("yuyv422", (640, 480)))
check("format preference honoured", cam2.pick_mode(fm, 1280, 720, "yuyv") == ("yuyv422", (640, 480)))
check("no usable format", cam2.pick_mode({"h264": [(1280, 720)]}, 1280, 720) == (None, None))
check("unreadable list: just try MJPEG", cam2.pick_mode({}, 800, 600) == ("mjpeg", (800, 600)))
uc = cam2.cam2_config({"usb_camera": {"fps": 99, "width": 640, "junk": 1}})
check("config merged and clamped", uc["fps"] == 30 and uc["width"] == 640 and "junk" not in uc and uc["enabled"])
check("usb_camera: false switches it off", not cam2.cam2_config({"usb_camera": False})["enabled"])
bad = cam2.cam2_config({"usb_camera": {"fps": "fast"}})
check("a broken usb_camera value switches CAM-02 off, no crash", not bad["enabled"] and "_error" in bad)


def jpeg_bytes(w=320, h=180, shade=90):
    b = io.BytesIO()
    Image.new("RGB", (w, h), (shade, shade, shade)).save(b, "JPEG", quality=80)
    return b.getvalue()


j1, j2 = jpeg_bytes(shade=60), jpeg_bytes(shade=200)
sp = cam2.JpegSplitter()
check("two frames in one read", sp.feed(b"junk" + j1 + j2) == [j1, j2])
half = len(j1) // 2
check("frame split across reads", sp.feed(j1[:half]) == [] and sp.feed(j1[half:]) == [j1])
got = sp.feed(j2 + j1[:10])
check("next frame start held back", got == [j2] and sp.feed(j1[10:]) == [j1])
check("a cut-off frame is dropped, not glued to the next", cam2.JpegSplitter().feed(j1[:200] + j2) == [j2])
check("zero padding after a frame is removed",
      cam2.JpegSplitter().feed(j1 + b"\x00" * 50 + j2 + b"\x00" * 20) == [j1, j2])

pc = cam2.FramePacer(10)
out = []
for k in range(20):
    out += pc.push(k * 0.1 + 0.003 * (k % 3), k)       # 10 fps with a little jitter
check("pacer: same rate in and out", out == list(range(19)), str(out))
pc = cam2.FramePacer(10)
out = []
for k in range(40):
    out += pc.push(k / 30.0, k)                         # camera at 30 fps, clip at 10
check("pacer: drops extra frames", 12 <= len(out) <= 14, str(len(out)))
pc = cam2.FramePacer(10)
pc.push(0.0, "a")
check("pacer: repeats across a gap", pc.push(1.0, "b") == ["a"] * 10)
pc = cam2.FramePacer(10, max_gap_s=2)
pc.push(0.0, "a")
check("pacer: a long gap is not filled", len(pc.push(60.0, "b")) == 20 and pc.push(60.1, "c") == ["b"])

sg = cam2.small_gray(jpeg_bytes(1280, 720))
check("motion image about 160 wide", sg is not None and 150 <= sg.shape[1] <= 170 and sg.dtype == np.int16,
      str(None if sg is None else sg.shape))
check("bad JPEG gives no motion image", cam2.small_gray(b"\xff\xd8junk") is None)
cmd = " ".join(cam2.record_cmd("/x.ts", 10, "h264_v4l2m2m", 1500000, ("/f.ttf", 24, 1731312000.5)))
check("record command: timestamp from capture time, TS output",
      "%{pts\\:localtime\\:1731312000.500}" in cmd and "-f mpegts /x.ts" in cmd and "h264_v4l2m2m" in cmd
      and "scale=flags=fast_bilinear,format=yuv420p" in cmd, cmd)
check("record command: CPU encoder", "libx264" in cam2.record_cmd("/x.ts", 10, "libx264", 1500000))
cm, cr = cam2.capture_cmds("/dev/video1", "mjpeg", (1280, 720), 10), cam2.capture_cmds("/dev/video1", "yuyv422", (640, 480), 10)
check("capture: MJPEG straight from v4l2-ctl with 4 buffers",
      len(cm) == 1 and cm[0][0] == "v4l2-ctl" and "--stream-mmap=4" in cm[0] and "--stream-to=-" in cm[0]
      and "--set-fmt-video=width=1280,height=720,pixelformat=MJPG" in cm[0] and "--set-parm=10" in cm[0], str(cm))
check("capture: raw YUYV compressed by a second process",
      len(cr) == 2 and "pixelformat=YUYV" in cr[0][3] and cr[1][0] == "ffmpeg" and "640x480" in cr[1]
      and cr[1][-3:] == ["-f", "mjpeg", "pipe:1"], str(cr))


class FakeLive:
    def __init__(self):
        self.frame, self.count = None, 0

    def write(self, b):
        self.frame, self.count = b, self.count + 1

    def wake(self):
        pass


class FakeClip:
    made = []

    def __init__(self, path, name, kind, fps, cmd):
        self.path, self.name, self.kind, self.cmd = path, name, kind, cmd
        self.started, self.frames, self.dead = time.monotonic(), 0, False
        open(path, "wb").close()
        FakeClip.made.append(self)

    def push(self, t, f):
        self.frames += 1

    def alive(self):
        return not self.dead


usbdir = os.path.join(tmp, "usb")
real_clip, cam2.Clip = cam2.Clip, FakeClip
try:
    ucfg = {"pre_seconds": 5, "post_seconds": 10, "segment_minutes": 10, "motion_pixel_threshold": 25,
            "motion_fraction": 0.012, "timestamp": True, "usb_camera": {"encoder": "auto"}}
    logged = []
    U = cam2.Cam2(ucfg, FakeLive(), usbdir, usbdir, usbdir, lambda: True, lambda: "motion",
                         lambda k, m="": logged.append((k, m)))
    U.font = U.font or "/f.ttf"
    U._enc = U._encoders()
    U.on, U.size = True, (320, 180)
    t = time.monotonic()                                # CAM-02 times are monotonic
    for k in range(30):
        U._pre.append((t - 3 + k * 0.1, j1))
    U._recording_step(t, True, "motion")
    c1 = U.clip
    check("motion opens a CAM-02 clip with pre-roll", c1 is not None and c1.kind == "motion"
          and U.recording_file.endswith("_motion_cam2.mp4") and c1.frames == 30
          and os.path.exists(os.path.join(usbdir, U.recording_file + ".jpg")))
    check("first clip: hardware encoder with timestamp", "h264_v4l2m2m" in c1.cmd and any("drawtext" in a for a in c1.cmd)
          and "-num_output_buffers" in c1.cmd)
    U._motion_m = t
    U._recording_step(t + 5, False, "motion")
    check("kept open during post_seconds", U.clip is c1)
    U._recording_step(t + 11, False, "motion")
    check("closed after post_seconds, queued to finish", U.clip is None and U._fin_n == 1 and U.recording_file is None)
    U._recording_step(t + 12, False, "continuous")
    c2 = U.clip
    check("continuous opens at once", c2 is not None and c2.kind == "continuous" and c2.name != c1.name)
    U._recording_step(t + 12 + 601, False, "continuous")
    check("continuous segment rotates", U.clip is not None and U.clip is not c2 and U._fin_n == 2)
    U._recording_step(t + 700, True, "off")
    check("mode off closes", U.clip is None and U._fin_n == 3)
    seen = []
    for _ in range(3):                                  # each clip dies at once: next encoder
        U._recording_step(time.monotonic(), True, "motion")
        seen.append((U._enc[U._enc_i], U.clip.cmd))
        U.clip.dead = True
        U._recording_step(time.monotonic(), True, "motion")
    check("a failing encoder steps down: no timestamp, then libx264",
          U._enc_i == 3 and "drawtext" not in " ".join(seen[1][1]) and "libx264" in seen[2][1], str([s[0] for s in seen]))
    U._recording_step(time.monotonic(), True, "off")
    U._enc_down_at -= 2000                              # 30+ minutes later
    U._recording_step(time.monotonic(), True, "motion")
    check("the best encoder is tried again after 30 minutes",
          U._enc_i == 0 and "h264_v4l2m2m" in U.clip.cmd and any("drawtext" in a for a in U.clip.cmd))
    check("events logged as CAM2", any(k == "REC" and m.startswith("CAM2 start") for k, m in logged))
finally:
    cam2.Clip = real_clip

# ------------------------------------------------------------------ cam2: network camera (RTSP), no camera needed
print("cam2 rtsp")
rc = cam2.cam2_config({"cam2": {"host": "192.0.2.10", "user": "cam", "password": "p@ss:w/rd'x"}})
check("host set: network camera, live at 5 fps", rc["enabled"] and rc["source"] == "rtsp"
      and rc["record_stream"] == "stream1" and rc["fps"] == 5)
check("an fps from the config is kept", cam2.cam2_config({"cam2": {"host": "1.2.3.4", "fps": 8}})["fps"] == 8)
url = cam2.rtsp_url(rc, "stream1")
check("address with the login escaped", url == "rtsp://cam:p%40ss%3Aw%2Frd%27x@192.0.2.10:554/stream1", url)
check("address to show has no login", cam2.rtsp_url(rc, "stream2", secret=False) == "rtsp://192.0.2.10:554/stream2")
check("login hidden in error texts", cam2.redact(url + ": 401 Unauthorized") == "rtsp://***@192.0.2.10:554/stream1: 401 Unauthorized")
check("a bad host switches CAM-02 off", not cam2.cam2_config({"cam2": {"source": "rtsp", "host": "a b"}})["enabled"])
check("the older usb_camera key still works", cam2.cam2_config({"usb_camera": {"width": 320}})["width"] == 320
      and cam2.cam2_config({"usb_camera": {}})["source"] == "usb")
sec = os.path.join(tmp, "secret")
os.makedirs(sec)
inp = cam2.rtsp_input(url, sec)
cf = inp[inp.index("-i") + 1]
body = open(cf).read()
check("address kept in a private file, not on the command line",
      not any("rtsp://" in a for a in inp) and url in body and "option rtsp_transport tcp" in body
      and (os.stat(cf).st_mode & 0o077) == 0, str(inp))
live = cam2.rtsp_live_cmds(inp, 10)[0]
recc = cam2.rtsp_record_cmds(inp)[0]
check("live: small stream made into MJPEG", live[-3:] == ["-f", "mjpeg", "pipe:1"] and "fps=10" in live)
check("recording: the camera's H.264 copied into TS",
      "copy" in recc and recc[-1] == "pipe:1" and "mpegts" in recc and "-an" not in recc and "0:v:0" in recc)


def tsp(pid, start=False, key=False, fill=0):
    """One 188-byte TS packet; key=True sets the random access flag as ffmpeg does for keyframes."""
    h = bytes([0x47, (0x40 if start else 0) | (pid >> 8 & 0x1F), pid & 0xFF])
    if key:
        return h + bytes([0x30, 1, 0x40]) + bytes([fill]) * 182
    return h + bytes([0x10]) + bytes([fill]) * 184


PAT, PMT = tsp(0, True), tsp(cam2.TS_PMT_PID, True)
K = lambda n: tsp(cam2.TS_VIDEO_PID, True, True, n)        # noqa: E731
P = lambda n: tsp(cam2.TS_VIDEO_PID, False, False, n)      # noqa: E731
ring = cam2.TsRing(3)
check("no clip start before a keyframe", ring.feed(PAT + PMT + P(9), 0.0) and ring.head() is None)
ring.feed(K(1) + P(1) + P(1), 0.0)
ring.feed(K(2) + P(2), 2.0)
whole = K(3) + P(3)
got = ring.feed(b"\x00\x01" + whole[:100], 4.0) + ring.feed(whole[100:], 4.0)
check("packets cut whole across reads, out-of-step bytes skipped", got == whole)
check("pre-roll keeps the run that starts before keep_s", [r[0] for r in ring.runs] == [0.0, 2.0, 4.0])
ring.feed(K(4) + P(4), 6.0)
check("older runs dropped", [r[0] for r in ring.runs] == [2.0, 4.0, 6.0] and ring.keyframes == 4)
hd = ring.head()
check("clip head: PAT, PMT, then from a keyframe", hd[:376] == PAT + PMT and hd[376:564] == K(2) and len(hd) == 376 + 6 * 188)
check("next part starts at the latest keyframe", ring.head(latest=True) == PAT + PMT + K(4) + P(4))

rdir = os.path.join(tmp, "rtsp")
R = cam2.Cam2({"pre_seconds": 3, "post_seconds": 5, "segment_minutes": 10, "motion_pixel_threshold": 25,
               "motion_fraction": 0.012, "timestamp": True, "cam2": {"host": "192.0.2.10"}},
              FakeLive(), rdir, rdir, rdir, lambda: True, lambda: "motion", lambda k, m="": None)
check("network camera named and shown without login", R.source == "rtsp" and R.device == "rtsp://192.0.2.10:554/stream2"
      and R.status()["encoder"] == "copy" and R.status()["live_modes"]["MAX"]["kind"] == "h264")
R.on, R.size = True, (640, 360)
t = time.monotonic()
R._recording_step(t, True, "motion")
check("no clip until the recording stream brought a keyframe", R.clip is None)
R.feed1.cap = object()                                  # stands in for the running ffmpeg
R.feed1.ring.feed(PAT + PMT + K(7) + P(7), t)
R._motion_m = t
R._recording_step(t, True, "motion")
c1 = R.clip
check("clip opened from the stream, subscribed to it", isinstance(c1, cam2.TsClip)
      and R.recording_file.endswith("_motion_cam2.mp4") and c1 in R.feed1.subs)
for s in list(R.feed1.subs):                            # what the stream's thread does with a new chunk
    s.put(P(8))
R._recording_step(t + 11, False, "motion")
rc1, _ = c1.finish()
data = open(c1.path, "rb").read()
check("clip file: pre-roll, then what came after", R.clip is None and rc1 == 0 and data == PAT + PMT + K(7) + P(7) + P(8)
      and c1 not in R.feed1.subs)
check("a copied stream has no encoder to step down", R._enc_i == 0)
c1.put(P(9))
check("a late chunk after the clip closed is ignored", open(c1.path, "rb").read() == data)
R.feed1.cap = None

# CAM-02 settings, independent of CAM-01
s0 = cam2.validate_settings(None, {})
check("CAM-02 settings default: MAX live, follows CAM-01, camera's own detection",
      s0["live"] == "MAX" and s0["mode"] == "follow" and s0["power"] == "follow" and s0["motion"] == "camera")
check("bad CAM-02 settings refused", raises(lambda: cam2.validate_settings(None, {"live": "ULTRA"}))
      and raises(lambda: cam2.validate_settings(None, {"rotation": 45})) and raises(lambda: cam2.validate_settings(None, {"mirror": "yes"})))
su = cam2.validate_settings({"live": "MAX"}, {"motion": "camera"}, "usb")
check("a webcam: pixel motion, MJPEG live", su["motion"] == "pixels" and su["live"] == "BALANCED")
s1 = R.set_settings({"mode": "continuous", "power": "on", "rotation": 180, "junk": 1})
check("own recording mode and power", R._mode() == "continuous" and R._want() and s1["rotation"] == 180 and "junk" not in s1)
R.set_settings({"mode": "follow", "power": "follow"})
check("follow CAM-01 again", R._mode() == "motion")

# heat guard: CAM-02 goes off before the governor has to slow CAM-01 down
g = cam2.guard_reason
check("guard: cool, no governor, power fine -> stays on", g(76.5, 72.0, None, 0x50000) is None)
check("guard: at the limit -> off", (g(76.5, 76.5, None, 0) or "").startswith("CPU 76.5"))
check("guard: governor active -> off", "governor" in (g(76.5, 70.0, 10, 0) or ""))
check("guard: under-voltage now -> off", "under-voltage" in (g(76.5, 60.0, None, 0x1) or ""))
check("guard: throttled now -> off", g(76.5, 60.0, None, 0x4) is not None)
check("guard: only 'since boot' bits -> stays on", g(76.5, 60.0, None, 0x50005 & ~0x5) is None)
check("guard: no temperature reading -> no decision on heat", g(76.5, None, None, None) is None)
check("guard: 0 or false switches it off", g(0, 90.0, 10, 0x5) is None and g(False, 90.0, 10, 0x5) is None)
check("guard: a broken limit falls back to 76.5", g("hot", 77.0, None, 0) is not None and g("hot", 76.0, None, 0) is None)
R.c["enabled"] = True
R.set_settings({"power": "on"})
check("powered: enabled and power on", R.powered())
R.set_settings({"power": "off"})
check("powered: power off", not R.powered())
R.set_settings({"power": "follow"})

# network-camera plumbing (cam2net), no camera needed
import cam2net  # noqa: E402
env = cam2net.envelope("<x/>", "cam&1", "pw", to="http://h/onvif", nonce=b"\x00" * 16,
                       now=__import__("datetime").datetime(2026, 1, 2, 3, 4, 5, tzinfo=__import__("datetime").timezone.utc))
import base64, hashlib  # noqa: E402,E401
want = base64.b64encode(hashlib.sha1(b"\x00" * 16 + b"2026-01-02T03:04:05.000Z" + b"pw").digest()).decode()
check("ONVIF login: digest of nonce, time and password, name escaped", want in env and "cam&amp;1" in env
      and "<s:Body><x/></s:Body>" in env and "pw<" not in env)
TAPO = ('<wsnt:NotificationMessage><wsnt:Topic Dialect="x">tns1:RuleEngine/CellMotionDetector/Motion</wsnt:Topic>'
        '<wsnt:Message><tt:Message PropertyOperation="Initialized" UtcTime="2026-11-11T21:15:54Z"><tt:Source>'
        '<tt:SimpleItem Value="vsconf" Name="VideoSourceConfigurationToken"></tt:SimpleItem></tt:Source><tt:Data>'
        '<tt:SimpleItem Value="true" Name="IsMotion"></tt:SimpleItem></tt:Data></tt:Message></wsnt:Message>'
        '</wsnt:NotificationMessage>')
nt = cam2net.notifications(TAPO + TAPO.replace("CellMotionDetector/Motion", "PeopleDetector/People")
                           .replace("IsMotion", "IsPeople").replace('"true"', '"false"'))
check("Tapo events read (Value before Name, Source items left out)",
      nt == [("tns1:RuleEngine/CellMotionDetector/Motion", {"IsMotion": "true"}),
             ("tns1:RuleEngine/PeopleDetector/People", {"IsPeople": "false"})], str(nt))
check("event kinds", cam2net.EventWatcher.kind_of(*nt[0]) == ("motion", True) and cam2net.EventWatcher.kind_of(*nt[1]) == ("person", False)
      and cam2net.EventWatcher.kind_of("tns1:Device/Trigger", {"State": "true"}) == (None, False))
check("codec string from the SPS", cam2net.sps_codec(b"\x47\x41\x00" + b"\x00\x00\x00\x01\x67\x4d\x00\x32\xaa") == "avc1.4D0032"
      and cam2net.sps_codec(b"\x00" * 50) is None)


def sps(profile, level, w_mbs, h_mbs, crop_bottom=0):
    """A minimal H.264 SPS NAL (Main profile style) for the size test."""
    bits = []

    def u(v, n):
        bits.extend((v >> (n - 1 - i)) & 1 for i in range(n))

    def ue(v):
        v += 1
        n = v.bit_length()
        u(0, n - 1)
        u(v, n)
    ue(0); ue(0); ue(0); ue(0); ue(1); u(0, 1)               # noqa: E702 id, frame num, poc, refs
    ue(w_mbs - 1); ue(h_mbs - 1); u(1, 1); u(1, 1)           # noqa: E702 size, frame_mbs_only, direct8x8
    if crop_bottom:
        u(1, 1); ue(0); ue(0); ue(0); ue(crop_bottom)        # noqa: E702
    else:
        u(0, 1)
    u(0, 1); u(1, 1)                                         # noqa: E702 no VUI, stop bit
    while len(bits) % 8:
        bits.append(0)
    body = bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
    return b"\x00\x00\x00\x01\x67" + bytes([profile, 0, level]) + body


check("size from the SPS: Tapo 2304x1296", cam2net.sps_info(sps(77, 0x32, 144, 81)) == ("avc1.4D0032", 2304, 1296),
      str(cam2net.sps_info(sps(77, 0x32, 144, 81))))
check("size from the SPS with cropping: 1920x1080", cam2net.sps_info(sps(77, 0x28, 120, 68, crop_bottom=4))
      == ("avc1.4D0028", 1920, 1080), str(cam2net.sps_info(sps(77, 0x28, 120, 68, crop_bottom=4))))
nal = sps(77, 0x32, 144, 81)
pkts = (bytes([0x47, 0x41, 0x00, 0x10]) + b"\xaa" * (184 - 10) + nal[:10]          # the SPS starts at the end
        + bytes([0x47, 0x01, 0x00, 0x11]) + nal[10:] + b"\xaa" * (184 - len(nal) + 10))  # ... and goes on here
check("SPS split over two TS packets read whole", cam2net.sps_info(cam2net.ts_payload(pkts, 0x100))[1:] == (2304, 1296))
mp = cam2net.mp4_cmd()
check("viewer: copy into fragmented MP4", "copy" in mp and "frag_keyframe+empty_moov+default_base_moof" in mp and mp[-1] == "pipe:1")
check("MJPEG maker: from TS on stdin", cam2net.mjpeg_from_ts_cmd(2)[cam2net.mjpeg_from_ts_cmd(2).index("-i") + 1] == "pipe:0"
      and "fps=2" in cam2net.mjpeg_from_ts_cmd(2))
F = cam2.TsFeed("test", lambda: "rtsp://x", lambda: tmp, 3)
got_head = []


class Sub:
    def start(self, h):
        got_head.append(h)

    def put(self, c):
        got_head.append(c)


check("no subscriber before the stream runs", not F.subscribe(Sub()))
F.cap = object()
F.ring.feed(PAT + PMT + K(1) + P(1), 0.0)
sb = Sub()
check("a subscriber starts at the latest keyframe", F.subscribe(sb) and got_head == [PAT + PMT + K(1) + P(1)] and sb in F.subs)
F.unsubscribe(sb)
check("unsubscribe", sb not in F.subs)
F.cap = None

print()
print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL UNIT TESTS PASSED")
sys.exit(1 if FAILS else 0)
