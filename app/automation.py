"""Automatic arming for PiCam: a daily schedule and phone presence on the LAN.

The system is "armed" (camera on, motion recording) while ANY enabled rule
wants it: inside the schedule window, or nobody's phone is home. Actions fire
only when that combined answer changes, so manual changes from the web page
stay in effect until the next change, and a camera its owner switched OFF by
hand is never switched on by an arm (picam.set_camera / auto_arm: the hold).
A failed presence check is no sighting: it counts as "away" only after
`away_minutes`, like a phone that stopped answering.

Presence uses raw ARP requests (needs CAP_NET_RAW, given by the service unit).
Phones answer ARP even while their screen is off, but some drop Wi-Fi in deep
sleep, so a phone counts as gone only after `away_minutes` without a reply.
"""
import fcntl
import ipaddress
import logging
import re
import socket
import struct
import subprocess
import threading
import time
from datetime import datetime

log = logging.getLogger("picam.auto")
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def norm_mac(s):
    s = (s or "").strip().upper().replace("-", ":")
    return s if MAC_RE.match(s) else None


def default_iface():
    try:
        out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"\bdev (\S+)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "wlan0"


def _ioctl(ifname, code):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return fcntl.ioctl(s.fileno(), code, struct.pack("256s", ifname[:15].encode()))
    finally:
        s.close()


def iface_info(ifname):
    ip = socket.inet_ntoa(_ioctl(ifname, 0x8915)[20:24])      # SIOCGIFADDR
    mask = socket.inet_ntoa(_ioctl(ifname, 0x891B)[20:24])    # SIOCGIFNETMASK
    mac = _ioctl(ifname, 0x8927)[18:24]                       # SIOCGIFHWADDR
    return ip, mask, mac


def arp_scan(ifname, targets, timeout=2.0):
    """Send ARP who-has for each target IP; return {ip: MAC} of replies.

    Only replies addressed to this Pi (target MAC and IP are ours) whose Ethernet source is
    the MAC they claim are counted. ARP has no authentication, so presence can still be faked
    by someone on the network: it is a convenience signal, not a security control (see the
    "keep_recording" disarm action)."""
    my_ip, _, my_mac = iface_info(ifname)
    my_ip_b = socket.inet_aton(my_ip)
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
    try:
        s.bind((ifname, 0))
        s.settimeout(0.2)
        head = b"\xff" * 6 + my_mac + struct.pack("!H", 0x0806) + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
        for t in targets:
            s.send(head + my_mac + socket.inet_aton(my_ip) + b"\x00" * 6 + socket.inet_aton(t))
            time.sleep(0.004)
        want = set(targets)
        found = {}
        end = time.time() + timeout
        while time.time() < end and len(found) < len(want):
            try:
                data = s.recv(128)
            except socket.timeout:
                continue
            reply = parse_arp_reply(data, my_mac, my_ip_b)
            if reply and reply[0] in want:
                found[reply[0]] = reply[1]
        return found
    finally:
        s.close()


def parse_arp_reply(data, my_mac, my_ip_b):
    """(sender IP, sender MAC) of an ARP reply frame addressed to us, else None.
    The frame must be an ARP reply whose target is our MAC and IP, and whose Ethernet source
    is the MAC it claims (a reply sent to someone else, or forged on behalf of another
    device's hardware address, is ignored)."""
    if len(data) < 42 or data[12:14] != b"\x08\x06" or struct.unpack("!H", data[20:22])[0] != 2:
        return None
    if data[32:38] != my_mac or data[38:42] != my_ip_b or data[6:12] != data[22:28]:
        return None
    return socket.inet_ntoa(data[28:32]), ":".join(f"{b:02X}" for b in data[22:28])


def subnet_hosts(ifname):
    ip, mask, _ = iface_info(ifname)
    net = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
    if net.num_addresses > 1024:  # keep sweeps small
        net = ipaddress.IPv4Network(f"{ip}/24", strict=False)
    return [str(h) for h in net.hosts() if str(h) != ip]


def in_window(now_hm, start, end):
    """True when 'HH:MM' now_hm is inside [start, end), handling windows over midnight."""
    if start == end:
        return False
    if start < end:
        return start <= now_hm < end
    return now_hm >= start or now_hm < end


class Automation:
    def __init__(self, get_cfg, on_arm, on_disarm, on_no_rules=None):
        self.get_cfg = get_cfg
        self.on_arm = on_arm
        self.on_disarm = on_disarm
        self.on_no_rules = on_no_rules   # called while neither schedule nor presence is in use
        self.iface = default_iface()
        self.devices = {}       # MAC -> {"ip": str|None, "last_seen": float}
        self.away = None
        self.schedule_active = None
        self.last_desired = None
        self.last_sweep = 0.0
        self.last_error = None
        self.probe_error = None     # why the last presence check failed (None = it worked)
        self._lock = threading.Lock()
        self._kick = threading.Event()
        self._fresh_config = False
        threading.Thread(target=self._loop, daemon=True, name="automation").start()

    def kick(self):
        """Re-evaluate now after the user saved rules. If the rules already want
        the camera armed, arm it right away (but never disarm on save)."""
        self._fresh_config = True
        self.last_desired = None
        self._kick.set()

    def lookup_mac(self, ip):
        try:
            return arp_scan(self.iface, [ip], 1.5).get(ip)
        except Exception as e:
            log.warning("arp lookup failed: %s", e)
            return None

    def device_status(self):
        cfg = self.get_cfg()
        away_s = cfg["presence"].get("away_minutes", 10) * 60
        out = []
        now = time.time()
        with self._lock:
            for d in cfg["presence"].get("devices", []):
                st = self.devices.get(d["mac"], {})
                seen = st.get("last_seen", 0)
                out.append({
                    "mac": d["mac"], "name": d.get("name", ""), "ip": st.get("ip"),
                    "present": bool(seen and now - seen < away_s),
                    "last_seen": datetime.fromtimestamp(seen).strftime("%Y-%m-%d %H:%M") if seen else None,
                })
        return out

    def _probe(self, devs):
        now = time.time()
        with self._lock:
            for d in devs:  # new devices count as present until proven otherwise
                self.devices.setdefault(d["mac"], {"ip": None, "last_seen": now})
            known = {d["mac"]: self.devices[d["mac"]]["ip"] for d in devs}
        targets = [ip for ip in known.values() if ip]
        found = arp_scan(self.iface, targets, 2.0) if targets else {}
        seen_macs = {mac for mac in found.values()}
        missing = [mac for mac in known if mac not in seen_macs]
        # full sweep (about 1 s of traffic) when a phone is missing or its IP is unknown
        if missing and time.time() - self.last_sweep > 120:
            self.last_sweep = time.time()
            found.update(arp_scan(self.iface, subnet_hosts(self.iface), 3.0))
        by_mac = {}
        for ip, mac in found.items():
            by_mac[mac] = ip
        with self._lock:
            for mac in known:
                if mac in by_mac:
                    self.devices[mac]["ip"] = by_mac[mac]
                    self.devices[mac]["last_seen"] = time.time()

    def evaluate(self):
        cfg = self.get_cfg()
        sched, pres = cfg["schedule"], cfg["presence"]
        arm_why, disarm_why = [], []
        signals = []
        if sched.get("enabled"):
            self.schedule_active = in_window(datetime.now().strftime("%H:%M"), sched["start"], sched["end"])
            signals.append(self.schedule_active)
            (arm_why if self.schedule_active else disarm_why).append(
                "داخل وقت الجدول" if self.schedule_active else "خارج وقت الجدول")
        else:
            self.schedule_active = None
        devs = pres.get("devices") or []
        if pres.get("enabled") and devs:
            away_s = pres.get("away_minutes", 10) * 60
            try:
                self._probe(devs)
                self.probe_error = None
            except Exception as e:
                # Fail safe with the same grace as a phone that stops answering: a failed check
                # (Wi-Fi down, jammed, interface without address) is no sighting, so once no
                # phone has been seen for away_minutes the house counts as empty (and the
                # schedule still applies). One failed check used to arm at once: every short
                # Wi-Fi drop armed and disarmed again, and could switch on a camera the owner
                # had switched off.
                self.probe_error = str(e)
                log.warning("presence check failed (%s): phones count as away after %d min unseen",
                            e, away_s // 60)
            now = time.time()
            with self._lock:
                seen = [d.get("name") or d["mac"] for d in devs
                        if now - self.devices.get(d["mac"], {}).get("last_seen", 0) < away_s]
            self.away = not seen
            if self.away:
                arm_why.append("تعذّر فحص وجود الهواتف" if self.probe_error else "لا أحد في البيت")
            else:
                # named, so an owner who is not at home sees at once that a phone is being faked
                disarm_why.append("يوجد أحد في البيت (" + "، ".join(seen) + ")")
            signals.append(self.away)
        else:
            self.away = None
            self.probe_error = None      # presence is not in use: an old failure means nothing
        fresh, self._fresh_config = self._fresh_config, False
        if not signals:
            # no rule left: nothing will arm again, so whatever a rule started (an alert pause)
            # must end here, or it would last until someone happened to press a button
            self.last_desired = None
            if self.on_no_rules:
                self.on_no_rules()
            return
        desired = any(signals)
        if self.last_desired is None:
            # first look after a restart: keep whatever state the camera was left in;
            # right after the user saved rules: arm now if they already apply
            self.last_desired = desired
            if fresh and desired:
                self.on_arm(" و".join(arm_why))
            return
        if desired != self.last_desired:
            self.last_desired = desired
            if desired:
                self.on_arm(" و".join(arm_why))
            else:
                self.on_disarm(" و".join(disarm_why))

    def _loop(self):
        self._kick.wait(20)
        self._kick.clear()
        while True:
            try:
                self.evaluate()
                self.last_error = None
            except Exception as e:
                self.last_error = str(e)
                log.exception("automation")
            self._kick.wait(30)
            self._kick.clear()
