"""Minimal Telegram Bot API client for PiCam alerts.

Sends are queued and done by one background thread so the camera never waits
on the network. Files are streamed from disk (no full copy in RAM). The bot
token is never logged.

While the network is down nothing is thrown away at once: an alert stays queued and is
retried with a growing pause (texts and photos for 30 minutes, clips for 6 hours, they are
still on the disk). Requests Telegram itself rejects are not repeated, except rate limits.
"""
import collections
import http.client
import json
import logging
import os
import re
import ssl
import threading
import time
import uuid

log = logging.getLogger("picam.telegram")
API_HOST = "api.telegram.org"
MAX_UPLOAD = 48 * 1024 * 1024  # Bot API limit is 50 MB
MAX_QUEUE = 40
KEEP_S = {"text": 1800, "photo": 1800, "video": 6 * 3600}


class TelegramError(Exception):
    def __init__(self, msg, network=False, retry_after=None):
        super().__init__(msg)
        self.network = network
        self.retry_after = retry_after


def call(token, method, fields=None, file_field=None, file_path=None, file_bytes=None,
         filename="file", mime="application/octet-stream", timeout=60):
    """One Bot API request. Returns the 'result' field or raises TelegramError."""
    if not token:
        raise TelegramError("no bot token")
    conn = http.client.HTTPSConnection(API_HOST, timeout=timeout, context=ssl.create_default_context())
    path = f"/bot{token}/{method}"
    try:
        if file_field:
            boundary = uuid.uuid4().hex
            pre = b"".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
                for k, v in (fields or {}).items())
            pre += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                    f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n').encode("utf-8")
            post = f"\r\n--{boundary}--\r\n".encode()
            size = len(file_bytes) if file_bytes is not None else os.path.getsize(file_path)
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(len(pre) + size + len(post)))
            conn.endheaders()
            conn.send(pre)
            if file_bytes is not None:
                conn.send(file_bytes)
            else:
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(64 * 1024)
                        if not chunk:
                            break
                        conn.send(chunk)
            conn.send(post)
        else:
            body = json.dumps(fields or {}).encode("utf-8")
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise TelegramError(f"HTTP {resp.status}", network=resp.status >= 500)
        if not data.get("ok"):
            retry = (data.get("parameters") or {}).get("retry_after")
            raise TelegramError(data.get("description") or f"HTTP {resp.status}",
                                network=resp.status >= 500, retry_after=retry)
        return data.get("result")
    except (OSError, http.client.HTTPException) as e:
        raise TelegramError(f"network error: {e.__class__.__name__}", network=True) from None
    finally:
        conn.close()


def find_chat(token):
    """Return (chat_id, name, bot_username) of the latest private chat that messaged the bot."""
    me = call(token, "getMe")
    updates = call(token, "getUpdates", {"timeout": 0, "allowed_updates": ["message"]}) or []
    for u in reversed(updates):
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            name = chat.get("first_name") or chat.get("title") or chat.get("username") or ""
            return str(chat["id"]), name, me.get("username", "")
    raise TelegramError("no messages yet: send any message to @%s first" % me.get("username", "your bot"))


class Telegram:
    def __init__(self, get_cfg):
        self.get_cfg = get_cfg
        self.q = collections.deque()
        self.cond = threading.Condition()
        self.last_error = None
        self.last_ok = None
        self.dropped = 0
        threading.Thread(target=self._worker, daemon=True, name="telegram").start()

    def ready(self):
        c = self.get_cfg()
        return bool(c.get("enabled") and c.get("token") and c.get("chat_id"))

    def queued(self):
        return len(self.q)

    def _put(self, item):
        if not self.ready():
            return False
        with self.cond:
            if len(self.q) >= MAX_QUEUE:
                # make room: the oldest photo goes first, then the oldest item of any kind
                victim = next((x for x in self.q if x["kind"] == "photo"), self.q[0])
                self.q.remove(victim)
                self.dropped += 1
                log.warning("telegram queue full, dropped the oldest %s", victim["kind"])
            self.q.append(item)
            self.cond.notify()
        return True

    def send_text(self, text):
        return self._put({"kind": "text", "text": text, "t": time.time()})

    def send_photo(self, jpeg, caption):
        return self._put({"kind": "photo", "data": jpeg, "text": caption, "t": time.time()})

    def send_video(self, path, caption):
        return self._put({"kind": "video", "path": path, "text": caption, "t": time.time()})

    def _send(self, c, item):
        chat = c["chat_id"]
        kind = item["kind"]
        if kind == "text":
            call(c["token"], "sendMessage", {"chat_id": chat, "text": item["text"]})
        elif kind == "photo":
            call(c["token"], "sendPhoto", {"chat_id": chat, "caption": item["text"]},
                 "photo", file_bytes=item["data"], filename="snapshot.jpg", mime="image/jpeg")
        elif kind == "video":
            path, caption = item["path"], item["text"]
            if not os.path.exists(path):
                return
            size = os.path.getsize(path)
            if size > MAX_UPLOAD:
                call(c["token"], "sendMessage", {"chat_id": chat, "text":
                     f"{caption}\nالمقطع أكبر من حد Telegram ({size / 1e6:.0f} MB) وبقي محفوظاً على الـ Pi."})
            else:
                call(c["token"], "sendVideo", {"chat_id": chat, "caption": caption, "supports_streaming": "true"},
                     "video", file_path=path, filename=os.path.basename(path), mime="video/mp4", timeout=600)

    def _worker(self):
        pause = 0
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.q)
                item = self.q[0]
            if pause:
                time.sleep(pause)
            c = self.get_cfg()
            done, late = False, time.time() - item["t"] > KEEP_S[item["kind"]]
            if not (c.get("token") and c.get("chat_id")) or late:
                done = True
                if late:
                    self.dropped += 1
                    log.warning("telegram %s gave up after %.0f min offline", item["kind"], (time.time() - item["t"]) / 60)
            else:
                try:
                    self._send(c, item)
                    self.last_ok = time.time()
                    self.last_error = None
                    done, pause = True, 0
                except TelegramError as e:
                    # the token appears in request paths only, never in these messages
                    self.last_error = re.sub(r"\d{5,}:[A-Za-z0-9_-]{30,}", "<token>", str(e))
                    if e.retry_after:
                        pause = min(120, int(e.retry_after) + 1)
                    elif e.network:
                        pause = min(120, max(5, pause * 2))
                    else:
                        done, pause = True, 0       # rejected by Telegram: repeating will not help
                    log.warning("telegram %s failed (%s)%s", item["kind"], self.last_error,
                                "" if done else f", retry in {pause} s")
            if done:
                with self.cond:
                    if self.q and self.q[0] is item:
                        self.q.popleft()
                    elif item in self.q:
                        self.q.remove(item)
