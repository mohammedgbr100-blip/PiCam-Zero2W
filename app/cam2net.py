"""Network-camera plumbing for CAM-02 (cam2.py): ONVIF (events, PTZ, profiles) and the ffmpeg
commands that turn the camera's own H.264 into what browsers and the motion code need.

Measured on a Pi Zero 2 W with a Tapo C212 (docs/CAMERA-NOTES.md, "CAM-02 network camera"):
making MJPEG from the camera's 640x360 stream costs ~30 % of one core at 5 fps (ffmpeg's MJPEG
encoder), passing its H.264 through to the browser as fragmented MP4 costs ~3 %. So the
always-on part of a network camera is only the recording stream (copied) and these ONVIF
events; MJPEG is made only while someone watches in an MJPEG quality.

ONVIF needs only the standard library: SOAP over HTTP with a WS-Security UsernameToken
(PasswordDigest). The camera account is the one from the camera's app (Tapo: Advanced
Settings > Camera Account); it is never logged.
"""
import base64
import datetime
import hashlib
import logging
import os
import re
import threading
import time
import urllib.request
from xml.sax.saxutils import escape

log = logging.getLogger("picam.cam2")

NS = ('xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:a="http://www.w3.org/2005/08/addressing" '
      'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
      'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:tev="http://www.onvif.org/ver10/events/wsdl" '
      'xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" xmlns:tt="http://www.onvif.org/ver10/schema"')
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
B64 = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"


class OnvifError(Exception):
    pass


def envelope(body, user, password, to=None, now=None, nonce=None):
    """A SOAP 1.2 envelope with a WS-Security UsernameToken (PasswordDigest). Pure: tested."""
    nonce = nonce if nonce is not None else os.urandom(16)
    created = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    head = "<a:To>%s</a:To>" % escape(to) if to else ""
    return ('<?xml version="1.0" encoding="UTF-8"?><s:Envelope %s><s:Header>%s'
            '<Security s:mustUnderstand="1" xmlns="%s"><UsernameToken><Username>%s</Username>'
            '<Password Type="%s">%s</Password><Nonce EncodingType="%s">%s</Nonce>'
            '<Created xmlns="%s">%s</Created></UsernameToken></Security></s:Header><s:Body>%s</s:Body></s:Envelope>'
            % (NS, head, WSSE, escape(user), DIGEST, digest, B64, base64.b64encode(nonce).decode(), WSU, created, body))


def items(xml):
    """SimpleItem Name/Value pairs of a message's <Data> part, whatever the attribute order."""
    data = re.search(r"<(?:\w+:)?Data>(.*?)</(?:\w+:)?Data>", xml, re.S)
    out = {}
    for it in re.findall(r"<(?:\w+:)?SimpleItem\s+([^>]*?)/?>", data.group(1) if data else ""):
        n, v = re.search(r'Name="([^"]*)"', it), re.search(r'Value="([^"]*)"', it)
        if n:
            out[n.group(1)] = v.group(1) if v else ""
    return out


def notifications(xml):
    """[(topic, {name: value})] of a PullMessages answer. Pure: tested."""
    out = []
    for m in re.findall(r"<(?:\w+:)?NotificationMessage>.*?</(?:\w+:)?NotificationMessage>", xml, re.S):
        t = re.search(r"<(?:\w+:)?Topic[^>]*>([^<]+)</", m)
        out.append((t.group(1).strip() if t else "", items(m)))
    return out


class Onvif:
    """The few ONVIF calls CAM-02 uses. Tapo cameras serve every service on port 2020."""

    def __init__(self, host, user, password, port=2020):
        self.host, self.user, self.password, self.port = host, user, password, port
        self.url = "http://%s:%d/onvif/service" % (host, port)
        self.device = "http://%s:%d/onvif/device_service" % (host, port)
        self.ptz_profile = None
        self.lock = threading.Lock()             # one call at a time (the camera is small too)

    def call(self, body, url=None, timeout=12):
        url = url or self.url
        req = urllib.request.Request(url, envelope(body, self.user, self.password, to=url).encode(),
                                     {"Content-Type": "application/soap+xml; charset=utf-8"})
        with self.lock:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read().decode("utf-8", "replace")
            except Exception as e:
                text = ""
                if hasattr(e, "read"):
                    try:
                        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", e.read().decode("utf-8", "replace")))
                    except Exception:
                        pass
                raise OnvifError(("%s %s" % (e, text)).strip()[:200])

    def info(self):
        x = self.call("<tds:GetDeviceInformation/>", self.device)
        return {k: (re.findall(r"<(?:\w+:)?%s>([^<]*)<" % k, x) or [""])[0]
                for k in ("Manufacturer", "Model", "FirmwareVersion")}

    def profiles(self):
        """[(token, encoding, width, height, fps)] and remembers a profile with PTZ."""
        x = self.call("<trt:GetProfiles/>")
        out = []
        for block in re.findall(r"<(?:trt:)?Profiles[^>]*>.*?</(?:trt:)?Profiles>", x, re.S):
            tok = re.search(r'token="([^"]+)"', block).group(1)
            enc = (re.findall(r"<(?:tt:)?Encoding>([^<]+)<", block) or ["?"])[0]
            w = int((re.findall(r"<(?:tt:)?Width>(\d+)<", block) or [0])[0])
            h = int((re.findall(r"<(?:tt:)?Height>(\d+)<", block) or [0])[0])
            fps = int((re.findall(r"<(?:tt:)?FrameRateLimit>(\d+)<", block) or [0])[0])
            out.append((tok, enc, w, h, fps))
            if self.ptz_profile is None and "PTZConfiguration" in block:
                self.ptz_profile = tok
        return out

    # ---- PTZ (pan/tilt; Tapo C2xx have no optical zoom) ----
    def _ptz_profile(self):
        if self.ptz_profile is None:
            self.profiles()
        if self.ptz_profile is None:
            raise OnvifError("the camera has no PTZ profile")
        return self.ptz_profile

    def move(self, pan, tilt):
        """Continuous move, speeds -1..1 (the camera keeps moving until stop())."""
        pan, tilt = max(-1.0, min(1.0, float(pan))), max(-1.0, min(1.0, float(tilt)))
        self.call('<tptz:ContinuousMove><tptz:ProfileToken>%s</tptz:ProfileToken><tptz:Velocity>'
                  '<tt:PanTilt x="%.2f" y="%.2f"/></tptz:Velocity></tptz:ContinuousMove>'
                  % (escape(self._ptz_profile()), pan, tilt), timeout=6)

    def stop(self):
        self.call('<tptz:Stop><tptz:ProfileToken>%s</tptz:ProfileToken><tptz:PanTilt>true</tptz:PanTilt>'
                  '</tptz:Stop>' % escape(self._ptz_profile()), timeout=6)

    def presets(self):
        x = self.call("<tptz:GetPresets><tptz:ProfileToken>%s</tptz:ProfileToken></tptz:GetPresets>"
                      % escape(self._ptz_profile()))
        out = []
        for m in re.finditer(r'<(?:tptz:)?Preset[^>]*token="([^"]+)"[^>]*>(.*?)</(?:tptz:)?Preset>', x, re.S):
            name = re.search(r"<(?:tt:)?Name>([^<]*)<", m.group(2))
            out.append({"token": m.group(1), "name": name.group(1) if name else m.group(1)})
        return out

    def goto(self, token):
        self.call("<tptz:GotoPreset><tptz:ProfileToken>%s</tptz:ProfileToken><tptz:PresetToken>%s"
                  "</tptz:PresetToken></tptz:GotoPreset>" % (escape(self._ptz_profile()), escape(str(token))), timeout=8)

    # ---- events (pull point) ----
    def subscribe(self, seconds=120):
        x = self.call("<tev:CreatePullPointSubscription><tev:InitialTerminationTime>PT%dS"
                      "</tev:InitialTerminationTime></tev:CreatePullPointSubscription>" % seconds)
        m = re.search(r"<(?:\w+:)?Address>([^<]+)</", x)
        if not m:
            raise OnvifError("no pull point in the answer")
        return m.group(1).strip()

    def pull(self, point, wait_s=8):
        return notifications(self.call("<tev:PullMessages><tev:Timeout>PT%dS</tev:Timeout><tev:MessageLimit>40"
                                       "</tev:MessageLimit></tev:PullMessages>" % wait_s, point, timeout=wait_s + 8))

    def renew(self, point, seconds=120):
        self.call("<wsnt:Renew><wsnt:TerminationTime>PT%dS</wsnt:TerminationTime></wsnt:Renew>" % seconds, point)

    def unsubscribe(self, point):
        try:
            self.call("<wsnt:Unsubscribe/>", point, timeout=4)
        except OnvifError:
            pass


class EventWatcher:
    """The camera's own motion and person detection (ONVIF events), kept as current state.
    The camera repeats its state on every pull (Tapo marks each message "Initialized"), so only
    changes are passed on: on_change(kind, active) with kind "motion" or "person"."""

    TOPICS = {"motion": ("IsMotion", "CellMotionDetector", "MotionAlarm"), "person": ("IsPeople", "PeopleDetector")}

    def __init__(self, onvif, on_change, stop_event):
        self.onvif, self.on_change, self.stop = onvif, on_change, stop_event
        self.state = {"motion": False, "person": False}
        self.ok = False                          # a pull answered within the last minute
        self.last_ok = 0.0
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="cam2-onvif")
        self.thread.start()

    @staticmethod
    def kind_of(topic, values):
        for kind, keys in EventWatcher.TOPICS.items():
            name = keys[0]
            if name in values or any(k in topic for k in keys[1:]):
                v = values.get(name, next(iter(values.values()), "false"))
                return kind, str(v).lower() in ("true", "1")
        return None, False

    def _run(self):
        point, renewed, backoff = None, 0.0, 5
        while not self.stop.is_set():
            try:
                if point is None:
                    point = self.onvif.subscribe(120)
                    renewed = time.monotonic()
                    log.info("cam2: following the camera's own motion and person events")
                if time.monotonic() - renewed > 60:
                    self.onvif.renew(point, 120)
                    renewed = time.monotonic()
                for topic, values in self.onvif.pull(point, 8):
                    kind, active = self.kind_of(topic, values)
                    if kind and active != self.state[kind]:
                        self.state[kind] = active
                        try:
                            self.on_change(kind, active)
                        except Exception:
                            log.exception("cam2 event callback")
                self.ok, self.last_ok, self.error, backoff = True, time.monotonic(), None, 5
            except OnvifError as e:
                self.ok, self.error = False, str(e)[:160]
                if point:
                    self.onvif.unsubscribe(point)
                point = None
                for k in self.state:             # do not keep a stale "moving"
                    if self.state[k]:
                        self.state[k] = False
                        try:
                            self.on_change(k, False)
                        except Exception:
                            pass
                self.stop.wait(backoff)
                backoff = min(60, backoff * 2)
        if point:
            self.onvif.unsubscribe(point)


def ts_payload(ts, pid):
    """The payload bytes of one PID's packets in MPEG-TS, joined (TS headers and adaptation
    fields removed, so a NAL unit split over packets is whole again)."""
    out = bytearray()
    for off in range(0, len(ts) - 187, 188):
        p = ts[off:off + 188]
        if p[0] != 0x47 or (((p[1] & 0x1F) << 8) | p[2]) != pid:
            continue
        afc = (p[3] >> 4) & 3
        start = 4
        if afc & 2:
            start += 1 + p[4]
        if afc & 1 and start < 188:
            out += p[start:]
    return bytes(out)


class _Bits:
    def __init__(self, data):
        self.d, self.i = data, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.i >> 3] >> (7 - (self.i & 7))) & 1)
            self.i += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("bad exp-Golomb")
        return (1 << z) - 1 + self.u(z)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def sps_info(es):
    """(codec, width, height) from the first H.264 SPS in an elementary stream (or MPEG-TS
    bytes, see ts_payload); None if there is none or it cannot be read. Pure: tested.
    codec is the RFC 6381 string (avc1.PPCCLL) the browser's MediaSource asks for."""
    m = re.search(rb"\x00\x00\x01[\x27\x47\x67]", es)
    if not m:
        return None
    raw = es[m.end():m.end() + 256]
    raw = re.sub(rb"\x00\x00\x03", b"\x00\x00", raw)    # emulation prevention bytes
    if len(raw) < 4:
        return None
    codec = "avc1.%02X%02X%02X" % (raw[0], raw[1], raw[2])
    try:
        b = _Bits(raw[3:])
        b.ue()                                           # seq_parameter_set_id
        chroma = 1
        if raw[0] in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = b.ue()
            if chroma == 3:
                b.u(1)
            b.ue()
            b.ue()
            b.u(1)
            if b.u(1):                                   # scaling matrices: not used by these cameras
                return codec, None, None
        b.ue()                                           # log2_max_frame_num
        poc = b.ue()
        if poc == 0:
            b.ue()
        elif poc == 1:
            b.u(1)
            b.se()
            b.se()
            for _ in range(b.ue()):
                b.se()
        b.ue()                                           # max_num_ref_frames
        b.u(1)
        w_mbs, h_map = b.ue() + 1, b.ue() + 1
        frame_mbs_only = b.u(1)
        if not frame_mbs_only:
            b.u(1)
        b.u(1)
        w, h = w_mbs * 16, h_map * 16 * (2 - frame_mbs_only)
        if b.u(1):                                       # frame cropping
            cl, cr, ct, cb = b.ue(), b.ue(), b.ue(), b.ue()
            cx, cy = (2, 2 * (2 - frame_mbs_only)) if chroma == 1 else (1, 2 - frame_mbs_only)
            w -= (cl + cr) * cx
            h -= (ct + cb) * cy
        return codec, w, h
    except (IndexError, ValueError):
        return codec, None, None


def sps_codec(ts_bytes):
    """RFC 6381 codec string (avc1.PPCCLL) from the first H.264 SPS in MPEG-TS or elementary
    stream bytes, or None."""
    info = sps_info(ts_bytes)
    return info[0] if info else None


def thumb_cmd(mp4, out):
    """A small picture of a finished clip: its first keyframe only (decoding the frames after
    it too took ~1 s each at 2304x1296), small output, low priority."""
    return ["nice", "-n", "15", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1",
            "-skip_frame", "nokey", "-i", mp4, "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", out]


def keyframe_jpeg_cmd():
    """MPEG-TS on stdin that starts at a keyframe -> that keyframe as one full-size JPEG.
    Keyframe only: otherwise ffmpeg decodes the whole run after it (28 s on a busy Pi Zero 2 W)."""
    return ["nice", "-n", "5", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
            *SHORT_PROBE, "-skip_frame", "nokey", "-f", "mpegts", "-i", "pipe:0", "-frames:v", "1", "-q:v", "3",
            "-f", "mjpeg", "pipe:1"]


# ffmpeg probes its input for 5 s by default: a viewer saw its first picture after 11 s.
# The stream starts at a keyframe with its SPS/PPS, so half a second is plenty (3.7 s, measured).
SHORT_PROBE = ["-probesize", "500000", "-analyzeduration", "500000"]


def mp4_cmd():
    """MPEG-TS on stdin -> fragmented MP4 on stdout for one browser viewer (MediaSource):
    stream copy, short fragments so the picture is close to live."""
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *SHORT_PROBE, "-f", "mpegts", "-i", "pipe:0",
            "-map", "0:v:0", "-c:v", "copy", "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "300000",
            "-flush_packets", "1", "pipe:1"]


def mjpeg_from_ts_cmd(fps, quality=7):
    """MPEG-TS on stdin -> MJPEG frames at fps on stdout (only while someone watches in MJPEG,
    or for pixel motion detection): ~30 % of a Pi Zero 2 W core at 5 fps for 640x360."""
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", *SHORT_PROBE, "-f", "mpegts",
            "-i", "pipe:0", "-an", "-vf", "fps=%d" % fps, "-c:v", "mjpeg", "-huffman", "default",
            "-q:v", str(quality), "-f", "mjpeg", "pipe:1"]
