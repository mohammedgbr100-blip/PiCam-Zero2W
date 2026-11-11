"""Unit tests for the camera-independent PiCam modules. Run on the Pi:
    python3 tests/test_units.py        (from the repository folder)
Uses a temporary folder; never touches the live service or its data."""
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
my_mac, my_ip = bytes.fromhex("b827eb000001"), socket.inet_aton("192.168.1.10")
phone = bytes.fromhex("aabbccddeeff")


def arp_reply(eth_src, sender_mac, sender_ip, target_mac, target_ip):
    return (target_mac + eth_src + b"\x08\x06" + bytes.fromhex("0001080006040002") + sender_mac
            + socket.inet_aton(sender_ip) + target_mac + target_ip)


ok_frame = arp_reply(phone, phone, "192.168.1.20", my_mac, my_ip)
check("a genuine ARP reply to us is accepted",
      automation.parse_arp_reply(ok_frame, my_mac, my_ip) == ("192.168.1.20", "AA:BB:CC:DD:EE:FF"))
check("a reply addressed to another host is ignored",
      automation.parse_arp_reply(arp_reply(phone, phone, "192.168.1.20", bytes(6), my_ip), my_mac, my_ip) is None)
check("a reply whose Ethernet source differs from the MAC it claims is ignored",
      automation.parse_arp_reply(arp_reply(bytes.fromhex("112233445566"), phone, "192.168.1.20", my_mac, my_ip), my_mac, my_ip) is None)

armed = []
cfg = {"schedule": {"enabled": True, "start": "00:00", "end": "23:59"},
       "presence": {"enabled": True, "devices": [{"mac": "AA:BB:CC:DD:EE:FF", "name": "P"}], "away_minutes": 10}}
A = automation.Automation(lambda: cfg, lambda why: armed.append(why), lambda why: armed.append("DISARM " + why))


def broken_probe(devs):
    raise OSError("wlan0 has no IPv4 address")


A._probe = broken_probe
A.last_desired = False
A.evaluate()
check("a failed presence check still arms (fail safe) and keeps the schedule",
      armed and not armed[0].startswith("DISARM") and A.away is True and A.probe_error, str(armed))

print()
print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL UNIT TESTS PASSED")
sys.exit(1 if FAILS else 0)
