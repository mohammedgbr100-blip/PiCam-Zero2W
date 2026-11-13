"""Tests of the owner's explicit OFF (camera hold) and the alert-pause messages, run on
picam.py itself. Run from the repository folder (on the Pi or any Linux with numpy and PIL):
    python3 tests/test_hold.py
picam.py is imported with a throwaway config and data folder. Camera start and stop are
replaced by fakes before anything can call them, so no camera is ever opened, and Telegram
sends are captured instead of sent. Without Picamera2/libcamera (not on a Pi) small stand-ins
are used; they are never called."""
import json
import os
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "app"))

try:
    import picamera2  # noqa: F401
    import libcamera  # noqa: F401
except ImportError:                       # not a Pi: stand-ins that raise if ever used
    sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))

TMP = tempfile.mkdtemp(prefix="picam-hold-")
with open(os.path.join(TMP, "config.json"), "w") as f:
    json.dump({"port": 9197, "user": "admin", "password": "test", "data_dir": TMP, "min_free_gb": 0}, f)
os.environ["PICAM_CONFIG"] = os.path.join(TMP, "config.json")
import picam  # noqa: E402

picam.apply_settings(picam.CFG, picam.load_settings())   # what main() does before serving status

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


calls, sent = [], []


def fake_start():
    calls.append("start")
    picam.CAM.want_on = picam.CAM.on = True
    return True


def fake_stop():
    calls.append("stop")
    picam.CAM.want_on = picam.CAM.on = False


picam.CAM.start = fake_start
picam.CAM.stop = fake_stop
picam.TG.ready = lambda: True
picam.TG.send_text = lambda t: sent.append(t)
picam.TG.send_photo = lambda *a, **k: sent.append("photo")


def state():
    with open(picam.STATE_PATH) as f:
        return json.load(f)


print("explicit OFF holds the camera off")
check("a fresh install holds nothing", picam.HOLD["off"] is False and picam.load_state()["held_off"] is False)
picam.auto_arm("داخل وقت الجدول")
check("automation arms a camera nobody switched off", calls == ["start"] and picam.CAM.on, str(calls))

calls.clear()
picam.set_camera(False)
check("explicit OFF: camera stopped and held", calls == ["stop"] and picam.HOLD["off"] is True, str(calls))
check("the hold is saved in state.json", state().get("held_off") is True and state().get("camera_on") is False, str(state()))

calls.clear()
sent.clear()
picam.auto_arm("داخل وقت الجدول")
check("automation does not switch a held camera on", calls == [] and not picam.CAM.on, str(calls))
check("... and tells the owner why", sent and "مطفأة يدوياً" in sent[-1], str(sent[-1:]))

st = picam.load_state()
check("the hold survives a restart (state.json read again)", st["held_off"] is True)
check("boot_camera \"on\" does not start a held camera", picam.boot_wants_camera({"boot_camera": "on"}, st) is False)
check("nor does the last state", picam.boot_wants_camera({"boot_camera": "last"}, st) is False)

calls.clear()
picam.set_camera(True)
check("explicit ON: camera started and the hold ended", calls == ["start"] and picam.HOLD["off"] is False, str(calls))
check("... saved", state().get("held_off") is False and state().get("camera_on") is True, str(state()))
check("boot restores a camera that was on", picam.boot_wants_camera({"boot_camera": "last"}, picam.load_state()) is True)
check("boot_camera \"on\" still works without a hold",
      picam.boot_wants_camera({"boot_camera": "on"}, {"camera_on": False, "held_off": False}) is True)

with open(picam.STATE_PATH, "w") as f:
    json.dump({"camera_on": False, "mode": "motion"}, f)     # a state.json from 2.2.2 or older
check("an old state.json without the key holds nothing", picam.load_state()["held_off"] is False)
with open(picam.STATE_PATH, "w") as f:
    json.dump({"camera_on": False, "mode": "motion", "held_off": "yes"}, f)
check("only a real true is a hold", picam.load_state()["held_off"] is False)

print("status and page data show the hold")
picam.HOLD["off"] = True
check("status has camera_held_off", picam.status().get("camera_held_off") is True)
check("the automation panel data has it too", picam.features_view()["automation"].get("camera_held_off") is True)
picam.HOLD["off"] = False

print("alert pause: a faked phone is visible to the owner")
sent.clear()
picam.FEATURES["auto"]["disarm_action"] = "keep_recording"
picam.auto_disarm("يوجد أحد في البيت (PHONE)")
msg = sent[-1] if sent else ""
check("alerts paused, recording not stopped", picam.ALERTS["paused"] is True and "stop" not in calls[-1:], str(calls))
check("the message names the device that was seen", "PHONE" in msg, msg)
check("... warns it may be faked and says how to resume", "منتحَلاً" in msg and "وضع التسجيل" in msg, msg)
picam.set_camera(True)
check("an explicit choice ends the pause", picam.ALERTS["paused"] is False)

print("an OFF during an arm that is under way still wins")
import threading  # noqa: E402
import time  # noqa: E402
picam.set_camera(True)
picam.CAM.stop()                                       # off, but not held: automation may arm
real_set_mode = picam.CAM.set_mode


def slow_set_mode(m):                                  # an arm that waits for the camera lock
    time.sleep(0.6)
    real_set_mode(m)


picam.CAM.set_mode = slow_set_mode
arm = threading.Thread(target=picam.auto_arm, args=("داخل وقت الجدول",))
arm.start()
time.sleep(0.2)                                        # the arm is now inside set_mode
picam.set_camera(False, "the page")                    # the owner presses OFF meanwhile
arm.join()
picam.CAM.set_mode = real_set_mode
check("OFF pressed during an arm: the camera ends off and held",
      not picam.CAM.on and picam.HOLD["off"] is True and state().get("camera_on") is False
      and state().get("held_off") is True, "%s %s" % (picam.CAM.on, state()))

print("OFF notice and state saving")
picam.set_camera(True)
sent.clear()
picam.set_camera(False, "API token bridge")
check("an OFF is announced, with who did it", sent and "API token bridge" in sent[-1], str(sent[-1:]))
sent.clear()
picam.set_camera(False, "the page")
check("an OFF of a camera already off sends nothing", sent == [], str(sent))

errors = []


def saver():
    for _ in range(300):
        try:
            picam.save_state(False, "motion")
        except Exception as e:                         # the old shared .tmp raised here
            errors.append(repr(e))


workers = [threading.Thread(target=saver) for _ in range(4)]
for w in workers:
    w.start()
for w in workers:
    w.join()
check("4 threads saving state at once: no error, a readable file", errors == [] and state().get("held_off") is True,
      "%d errors, e.g. %s" % (len(errors), errors[:1]))
leftovers = [f for f in os.listdir(TMP) if f.endswith(".tmp")]
check("no temporary files left behind", leftovers == [], str(leftovers))

with open(picam.STATE_PATH, "w") as f:
    f.write('{"camera_on": tr')                        # a damaged state.json
st = picam.load_state()
check("an unreadable state.json keeps the camera held off", st["held_off"] is True and st["unreadable"] is True
      and picam.boot_wants_camera({"boot_camera": "on"}, st) is False)

print()
print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL HOLD TESTS PASSED")
sys.stdout.flush()
os._exit(1 if FAILS else 0)          # picam started background threads; do not wait for them
