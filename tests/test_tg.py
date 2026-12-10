"""Telegram queue behaviour with a simulated network (no message is sent anywhere)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import tg  # noqa: E402

calls, mode = [], {"v": "down"}


def fake_call(token, method, fields=None, *a, **k):
    calls.append((method, mode["v"]))
    if mode["v"] == "down":
        raise tg.TelegramError("network error: OSError", network=True)
    if mode["v"] == "reject":
        raise tg.TelegramError("Bad Request: chat not found")
    return {}


tg.call = fake_call
real_sleep = time.sleep
tg.time.sleep = lambda s: real_sleep(min(s, 0.05))      # compress the back-off for the test
cfg = {"enabled": True, "token": "1:x", "chat_id": "1"}
T = tg.Telegram(lambda: cfg)
ok = True


def check(name, cond, detail=""):
    global ok
    print(("  ok   " if cond else "  FAIL ") + name + (f" [{detail}]" if detail and not cond else ""))
    ok = ok and cond


T.send_text("one")
T.send_photo(b"jpeg", "two")
real_sleep(0.6)
check("offline: alerts stay queued and are retried", T.queued() == 2 and len(calls) >= 3, f"{T.queued()} queued, {len(calls)} tries")
check("offline: error is reported", (T.last_error or "").startswith("network error"))
mode["v"] = "up"
real_sleep(0.6)
sent = [c[0] for c in calls if c[1] == "up"]
check("back online: both delivered in order", T.queued() == 0 and sent == ["sendMessage", "sendPhoto"], str(sent))
check("back online: error cleared", T.last_error is None and T.last_ok is not None)
mode["v"] = "reject"
n = len(calls)
T.send_text("three")
real_sleep(0.4)
check("rejected by Telegram: dropped after one try", T.queued() == 0 and len(calls) == n + 1, f"{len(calls) - n} tries")
mode["v"] = "down"
for i in range(tg.MAX_QUEUE + 5):
    T.send_photo(b"x", str(i)) if i % 2 else T.send_text(str(i))
check("queue is bounded", T.queued() <= tg.MAX_QUEUE and T.dropped >= 5, f"{T.queued()} queued, {T.dropped} dropped")
check("when full, photos give way to texts", sum(1 for x in T.q if x["kind"] == "text") >= sum(1 for x in T.q if x["kind"] == "photo"))
cfg["enabled"] = False
check("disabled: nothing is queued", T.send_text("no") is False)
print("TELEGRAM QUEUE TESTS PASSED" if ok else "TELEGRAM QUEUE TESTS FAILED")
sys.exit(0 if ok else 1)
