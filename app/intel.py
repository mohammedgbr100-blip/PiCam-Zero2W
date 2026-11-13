"""PiCam intelligence layer.

Runs on the 5 Hz motion samples the camera loop already computes, so it costs a few small
numpy sums per sample and no extra image processing:
  tripwires   directional line crossing of the motion centroid, with IN/OUT counters
  loitering   motion that keeps going for longer than N seconds
  tamper      camera moved (the whole scene decorrelates from a slow reference),
              lens obstructed/defocused (the ISP focus measure collapses while the scene is lit),
              optional "blind" alarm (sudden darkness)
  lights log  scene lit / dark transitions from the sensor's lux estimate
  heatmap     where motion happened today (32x24 grid)
  event index one record per motion event (time, peak, visited cells, tripwires, clip)
              used by the forensic region search and the daily report
All coordinates are normalised 0..1 in the stream image (before display rotation).
"""
import collections
import json
import os
import threading
import time
from datetime import datetime

import numpy as np

HEAT_COLS, HEAT_ROWS = 32, 24
CELL_COLS, CELL_ROWS = 16, 12
GLOBAL_FRACTION = 0.35          # more changed pixels than this = lighting/exposure, not an object
EVENTS_KEEP_DAYS = 30

DEFAULTS = {
    "tripwires": [],            # {id, name, a: [x, y], b: [x, y], alert: both|in|out|none}
    "loiter_s": 0,              # 0 = off
    "tamper": {"moved": True, "obstructed": True, "blind": False},
    "lights_log": True,
    "report": {"enabled": False, "time": "08:00"},
}


def _copy(o):
    return json.loads(json.dumps(o))


def _flag(value, name):
    """A yes/no from the page or API: only a real JSON true or false."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def validate(current, patch):
    """Merge a partial config update. Raises ValueError."""
    out = _copy(DEFAULTS)
    for k, v in (current or {}).items():
        if k in out:
            if isinstance(out[k], dict) and isinstance(v, dict):
                out[k].update(v)
            else:
                out[k] = v
    p = patch or {}
    if "tripwires" in p:
        lines = []
        for i, ln in enumerate(list(p["tripwires"])[:4]):
            a, b = ln.get("a"), ln.get("b")
            pts = []
            for pt in (a, b):
                if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                    raise ValueError("tripwire needs two points")
                x, y = float(pt[0]), float(pt[1])
                if not (0 <= x <= 1 and 0 <= y <= 1):
                    raise ValueError("tripwire point outside the frame")
                pts.append([round(x, 4), round(y, 4)])
            if abs(pts[0][0] - pts[1][0]) + abs(pts[0][1] - pts[1][1]) < 0.05:
                raise ValueError("tripwire too short")
            alert = str(ln.get("alert", "both"))
            if alert not in ("both", "in", "out", "none"):
                raise ValueError("bad tripwire alert")
            lid = str(ln.get("id") or f"L{i + 1}")[:8]
            name = "".join(ch for ch in str(ln.get("name") or lid) if ch.isalnum() or ch in " -_")[:16] or lid
            lines.append({"id": lid, "name": name.upper(), "a": pts[0], "b": pts[1], "alert": alert})
        if len({ln["id"] for ln in lines}) != len(lines):
            raise ValueError("duplicate tripwire id")
        out["tripwires"] = lines
    if "loiter_s" in p:
        v = int(p["loiter_s"])
        if v not in (0, 20, 30, 60, 120, 300):
            raise ValueError("bad loiter time")
        out["loiter_s"] = v
    if isinstance(p.get("tamper"), dict):
        for k in ("moved", "obstructed", "blind"):
            if k in p["tamper"]:
                out["tamper"][k] = _flag(p["tamper"][k], "tamper " + k)
    if "lights_log" in p:
        out["lights_log"] = _flag(p["lights_log"], "lights_log")
    if isinstance(p.get("report"), dict):
        r = p["report"]
        if "enabled" in r:
            out["report"]["enabled"] = _flag(r["enabled"], "report enabled")
        if "time" in r:
            t = str(r["time"])
            if len(t) != 5 or t[2] != ":" or not (t[:2] + t[3:]).isdigit() or int(t[:2]) > 23 or int(t[3:]) > 59:
                raise ValueError("bad report time")
            out["report"]["time"] = t
    return out


def _side(a, b, p):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def crossing(p, q, a, b):
    """'in' / 'out' when the move p->q crosses segment a-b, else None.
    'in' = from the positive side of a->b to the negative side."""
    s1, s2 = _side(a, b, p), _side(a, b, q)
    if s1 == 0 or s2 == 0 or (s1 > 0) == (s2 > 0):
        return None
    t1, t2 = _side(p, q, a), _side(p, q, b)
    if (t1 > 0) == (t2 > 0):
        return None
    return "in" if s1 > 0 else "out"


def block_decorrelation(cur, ref, rows=4, cols=6):
    """(bad, textured): how many textured blocks of the reference no longer match the current frame."""
    h, w = cur.shape
    bh, bw = h // rows, w // cols
    if bh < 4 or bw < 4:
        return 0, 0
    a = cur[:bh * rows, :bw * cols].reshape(rows, bh, cols, bw).swapaxes(1, 2).reshape(rows * cols, bh * bw)
    b = ref[:bh * rows, :bw * cols].reshape(rows, bh, cols, bw).swapaxes(1, 2).reshape(rows * cols, bh * bw)
    am, bm = a.mean(axis=1, keepdims=True), b.mean(axis=1, keepdims=True)
    sa, sb = a.std(axis=1), b.std(axis=1)
    ncc = ((a - am) * (b - bm)).mean(axis=1) / (sa * sb + 1e-6)
    textured = sb > 4.0
    return int(np.count_nonzero(textured & (ncc < 0.5))), int(np.count_nonzero(textured))


def _today():
    return datetime.now().strftime("%Y-%m-%d")


class Intel:
    def __init__(self, data_dir, get_cfg, emit, thumb=None):
        """emit(kind, msg, alert=False, data=None); thumb(key) saves a thumbnail of the live frame."""
        self.dir = data_dir
        self.get_cfg = get_cfg
        self.emit = emit
        self.thumb = thumb
        self.lock = threading.Lock()
        self.events_path = os.path.join(data_dir, "events.jsonl")
        self.state_path = os.path.join(data_dir, "intel_state.json")
        self.reports_dir = os.path.join(data_dir, "reports")
        self.heat = np.zeros((HEAT_ROWS, HEAT_COLS), np.float32)
        self.day = _today()
        self.counters = {}
        self.track = collections.deque(maxlen=60)       # (t, x, y) of the motion centroid
        self.sides = {}                                 # tripwire id -> (x, y, side) last seen
        self.last_cross = {}
        self.ev = None
        self.loiter_fired = False
        self.last_moving = 0.0
        self.ref = None
        self.moved_since = None
        self.diff_since = None
        self.fom_base = None
        self.fom_low_since = None
        self.lux_hist = collections.deque(maxlen=8)
        self.lux_state = None
        self._lux_cand = None
        self._lux_since = 0.0
        self.tamper = None
        self.tamper_until = 0.0
        self.cooldown = {}
        self.quiet_until = 0.0
        self.stats = {}
        self._bounds = {}
        self._last_tamper = 0.0
        self._last_save = time.time()
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self):
        try:
            with open(self.state_path) as f:
                st = json.load(f)
            if st.get("day") == self.day:
                heat = np.array(st.get("heat", []), np.float32)
                if heat.shape == self.heat.shape:
                    self.heat = heat
                self.counters = {k: {"in": int(v.get("in", 0)), "out": int(v.get("out", 0))}
                                 for k, v in (st.get("counters") or {}).items()}
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        with self.lock:
            st = {"day": self.day, "heat": np.rint(self.heat).astype(int).tolist(), "counters": self.counters}
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass
        self._last_save = time.time()

    def _rollover(self):
        day = _today()
        if day == self.day:
            return
        try:
            os.makedirs(self.reports_dir, exist_ok=True)
            with open(os.path.join(self.reports_dir, self.day + ".json"), "w") as f:
                json.dump({"day": self.day, "counters": self.counters,
                           "heat": np.rint(self.heat).astype(int).tolist()}, f)
        except OSError:
            pass
        with self.lock:
            self.day = day
            self.heat[:] = 0
            self.counters = {}
        self._prune_events()
        self.save()

    def _prune_events(self):
        cutoff = time.time() - EVENTS_KEEP_DAYS * 86400
        try:
            with open(self.events_path) as f:
                lines = f.readlines()
            keep = []
            for ln in lines:
                try:
                    if json.loads(ln).get("t0", 0) >= cutoff:
                        keep.append(ln)
                except ValueError:
                    pass
            if len(keep) != len(lines):
                tmp = self.events_path + ".tmp"
                with open(tmp, "w") as f:
                    f.writelines(keep)
                os.replace(tmp, self.events_path)
        except OSError:
            pass

    # ------------------------------------------------------------ helpers
    def _blocks(self, mask, rows, cols):
        key = (mask.shape, rows, cols)
        b = self._bounds.get(key)
        if b is None:
            h, w = mask.shape
            b = (np.linspace(0, h, rows, endpoint=False).astype(int),
                 np.linspace(0, w, cols, endpoint=False).astype(int))
            self._bounds[key] = b
        return np.add.reduceat(np.add.reduceat(mask.astype(np.float32), b[0], axis=0), b[1], axis=1)

    def reset_scene(self, quiet_s=3.0):
        """Call after anything that changes the picture on purpose (restart, zoom, settings)."""
        self.ref = None
        self.moved_since = None
        self.diff_since = None
        self.fom_base = None
        self.fom_low_since = None
        self.lux_hist.clear()
        self.track.clear()
        self.sides.clear()
        self.quiet_until = time.time() + quiet_s

    def _raise(self, now, kind, detail, armed):
        self.tamper = kind
        self.tamper_until = now + 60
        self.cooldown[kind] = now + 120
        self.emit("TAMPER", f"{kind} // {detail}", alert=armed, data={"tamper": kind})

    # ------------------------------------------------------------ main entry (5 Hz)
    def feed(self, now, small, changed, frac, bbox, md, moving, armed, event_active, event_started, quiet, clip):
        cfg = self.get_cfg()
        self._rollover()
        if moving:
            self.last_moving = now
        if quiet or now < self.quiet_until:
            self.track.clear()
            self._event(now, None, 0.0, None, event_active, event_started, clip, armed, cfg)
            return
        lux, fom = md.get("Lux"), md.get("FocusFoM")
        is_global = frac >= GLOBAL_FRACTION
        if changed is not None and 0.0 < frac and not is_global:
            with self.lock:
                self.heat += self._blocks(changed, HEAT_ROWS, HEAT_COLS)
        self._event(now, changed if not is_global else None, frac, bbox, event_active, event_started, clip, armed, cfg)
        if bbox is not None and moving and not is_global:
            self._track(now, bbox, cfg, armed)
        self._lights(now, lux, cfg)
        if now - self._last_tamper >= 1.0:
            self._last_tamper = now
            self._tamper(now, small, lux, fom, moving, event_active, armed, cfg)
        if now - self._last_save > 300:
            self.save()

    # ------------------------------------------------------------ motion events
    def _event(self, now, changed, frac, bbox, event_active, event_started, clip, armed, cfg):
        if event_active and self.ev is None:
            self.ev = {"t0": event_started or now, "peak": frac, "cells": np.zeros((CELL_ROWS, CELL_COLS), bool),
                       "bbox": list(bbox) if bbox else None, "tw": [], "clip": clip, "global": False}
            self.loiter_fired = False
            if self.thumb:
                self.thumb("ev%d" % int(self.ev["t0"]))
        e = self.ev
        if e is None:
            return
        if not event_active:
            self._finish_event()
            return
        e["peak"] = max(e["peak"], frac)
        e["clip"] = e["clip"] or clip
        if frac >= GLOBAL_FRACTION:
            e["global"] = True
        if changed is not None:
            e["cells"] |= self._blocks(changed, CELL_ROWS, CELL_COLS) > 0
        if bbox:
            b = e["bbox"]
            e["bbox"] = list(bbox) if b is None else [min(b[0], bbox[0]), min(b[1], bbox[1]),
                                                      max(b[2], bbox[2]), max(b[3], bbox[3])]
        n = cfg.get("loiter_s", 0)
        if n and not self.loiter_fired and now - e["t0"] >= n and now - self.last_moving < 3:
            self.loiter_fired = True
            self.emit("LOITER", f"{int(now - e['t0'])}S CONTINUOUS", alert=armed, data={"loiter": int(now - e["t0"])})

    def _finish_event(self):
        e, self.ev = self.ev, None
        t1 = max(self.last_moving, e["t0"])
        rec = {"id": "ev%d" % int(e["t0"]), "t0": round(e["t0"], 1), "t1": round(t1, 1),
               "dur": round(t1 - e["t0"], 1), "peak": round(e["peak"] * 100, 2),
               "cells": np.packbits(e["cells"]).tobytes().hex(),
               "bbox": [round(v, 3) for v in e["bbox"]] if e["bbox"] else None,
               "tw": e["tw"], "clip": e["clip"], "global": e["global"]}
        try:
            with open(self.events_path, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def flush(self):
        """Close a running event and save state (service shutdown)."""
        if self.ev is not None:
            self._finish_event()
        self.save()

    # ------------------------------------------------------------ tripwires
    def _track(self, now, bbox, cfg, armed):
        cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        if not (self.track and now - self.track[-1][0] <= 1.5):
            self.track.clear()          # a new object: forget which side the last one was on
            self.sides.clear()
        self.track.append((now, cx, cy))
        for ln in cfg.get("tripwires", []):
            # Compare with the last point that was clearly on one side of this line, so a
            # sample landing exactly on the line cannot hide a crossing.
            s = _side(ln["a"], ln["b"], (cx, cy))
            if s == 0:
                continue
            last = self.sides.get(ln["id"])
            self.sides[ln["id"]] = (cx, cy, s)
            if last is None or (last[2] > 0) == (s > 0) or abs(cx - last[0]) + abs(cy - last[1]) > 0.6:
                continue
            d = crossing((last[0], last[1]), (cx, cy), ln["a"], ln["b"])
            if not d or now - self.last_cross.get(ln["id"], 0) < 1.5:
                continue
            self.last_cross[ln["id"]] = now
            with self.lock:
                c = self.counters.setdefault(ln["id"], {"in": 0, "out": 0})
                c[d] += 1
                n_in, n_out = c["in"], c["out"]
            if self.ev is not None:
                self.ev["tw"].append([ln["id"], d, round(now - self.ev["t0"], 1)])
            self.emit("TRIPWIRE", f"{ln['name']} {d.upper()} // IN {n_in} OUT {n_out}",
                      alert=armed and ln["alert"] in ("both", d),
                      data={"line": ln["id"], "name": ln["name"], "dir": d, "in": n_in, "out": n_out})

    # ------------------------------------------------------------ lights log
    def _lights(self, now, lux, cfg):
        if lux is None:
            return
        self.lux_hist.append((now, float(lux)))
        target = "dark" if lux < 3.0 else "lit" if lux > 8.0 else None
        if target is None or target == self.lux_state:
            self._lux_cand = None
            return
        if self._lux_cand != target:
            self._lux_cand, self._lux_since = target, now
            return
        if now - self._lux_since >= 2.0:
            first = self.lux_state is None
            self.lux_state = target
            self._lux_cand = None
            self.ref = None             # the reference scene has to be rebuilt in the new light
            self.fom_base = None
            self.moved_since = self.diff_since = self.fom_low_since = None
            if not first and cfg.get("lights_log", True):
                self.emit("LIGHT", "OFF // SCENE DARK" if target == "dark" else "ON // SCENE LIT",
                          data={"light": target})

    # ------------------------------------------------------------ tamper (1 Hz)
    def _tamper(self, now, small, lux, fom, moving, event_active, armed, cfg):
        t = cfg.get("tamper", {})
        g = small[::2, ::2].astype(np.float32)
        luma, tex = float(g.mean()), float(g.std())
        lit = luma > 25 and tex > 6 and self.lux_state != "dark"
        self.stats.update({"luma": round(luma, 1), "lux": round(float(lux), 1) if lux is not None else None})

        # blind: the light collapses within a few seconds (covered lens; also lights switched off)
        if t.get("blind") and lux is not None and len(self.lux_hist) >= 4 and now > self.cooldown.get("BLIND", 0):
            peak = max(v for _, v in self.lux_hist)
            if peak > 20 and lux < 0.1 * peak and luma < 20:
                self._raise(now, "BLIND", f"light fell from {peak:.0f} to {lux:.1f} lux", armed)

        # obstructed / defocused: sharpness collapses although the scene is still lit
        if fom is not None and lit:
            fom = float(fom)
            if self.fom_base is None:
                self.fom_base = fom
            ratio = fom / max(1.0, self.fom_base)
            self.stats.update({"focus": int(fom), "focus_pct": int(ratio * 100)})
            if ratio < 0.35:
                self.fom_low_since = self.fom_low_since or now
                if now - self.fom_low_since >= 4:
                    if t.get("obstructed") and now > self.cooldown.get("OBSTRUCTED", 0):
                        self._raise(now, "OBSTRUCTED", f"focus at {ratio * 100:.0f}% of normal", armed)
                    if now - self.fom_low_since >= 60:      # adopt the new normal eventually
                        self.fom_base, self.fom_low_since = fom, None
            else:
                self.fom_low_since = None
                self.fom_base += (fom - self.fom_base) * 0.02
        else:
            self.fom_low_since = None

        # moved: nearly every textured block of the reference scene stopped matching
        if not lit:
            self.moved_since = self.diff_since = None
            return
        if self.ref is None or self.ref.shape != g.shape:
            self.ref = g.copy()
            self.moved_since = self.diff_since = None
            return
        bad, textured = block_decorrelation(g, self.ref)
        frac_bad = bad / textured if textured >= 6 else 0.0
        self.stats["scene_match"] = int((1 - frac_bad) * 100)
        if frac_bad < 0.4:
            self.moved_since = self.diff_since = None
            if not event_active:
                self.ref += (g - self.ref) * 0.05           # follow slow light drift
            return
        self.diff_since = self.diff_since or now
        if frac_bad >= 0.75 and not moving:
            self.moved_since = self.moved_since or now
            if now - self.moved_since >= 6:
                if t.get("moved") and now > self.cooldown.get("MOVED", 0):
                    self._raise(now, "MOVED", f"{frac_bad * 100:.0f}% of the scene changed", armed)
                self.ref, self.moved_since, self.diff_since = g.copy(), None, None
                return
        else:
            self.moved_since = None
        if now - self.diff_since >= 120:                    # big but partial change that stayed: accept it
            self.ref, self.diff_since, self.moved_since = g.copy(), None, None

    # ------------------------------------------------------------ views
    def state(self):
        now = time.time()
        with self.lock:
            counters = _copy(self.counters)
        return {"day": self.day, "counters": counters,
                "tamper": self.tamper if now < self.tamper_until else None,
                "lights": self.lux_state, "stats": dict(self.stats)}

    def reset(self, what):
        with self.lock:
            if what == "counters":
                self.counters = {}
            elif what == "heatmap":
                self.heat[:] = 0
            elif what == "tamper":
                self.tamper, self.tamper_until = None, 0.0
                self.ref = None
            else:
                raise ValueError("bad reset target")
        self.save()

    def heatmap(self):
        with self.lock:
            h = self.heat.copy()
        mx = float(h.max())
        data = np.rint(h / mx * 255).astype(int).ravel().tolist() if mx > 0 else [0] * h.size
        return {"cols": HEAT_COLS, "rows": HEAT_ROWS, "max": int(mx), "day": self.day, "data": data}

    def events(self, since):
        out = []
        try:
            with open(self.events_path) as f:
                for ln in f:
                    try:
                        e = json.loads(ln)
                    except ValueError:
                        continue
                    if e.get("t0", 0) >= since:
                        out.append(e)
        except OSError:
            pass
        return out

    def report(self, t0, t1, label):
        evs = [e for e in self.events(t0) if e["t0"] < t1]
        by_hour = [0] * 24
        cells = np.zeros(CELL_ROWS * CELL_COLS, np.int32)
        tw = {}
        for e in evs:
            by_hour[datetime.fromtimestamp(e["t0"]).hour] += 1
            try:
                cells += np.unpackbits(np.frombuffer(bytes.fromhex(e["cells"]), np.uint8))[:cells.size]
            except (ValueError, KeyError):
                pass
            for lid, d, _ in e.get("tw", []):
                c = tw.setdefault(lid, {"in": 0, "out": 0})
                c[d] = c.get(d, 0) + 1
        local = [e for e in evs if not e.get("global")]
        peak_hour = max(range(24), key=lambda h: by_hour[h]) if evs else None
        hot = int(cells.argmax()) if cells.any() else None
        return {
            "label": label, "from": round(t0), "to": round(t1),
            "events": len(evs), "object_events": len(local), "light_events": len(evs) - len(local),
            "motion_s": round(sum(e.get("dur", 0) for e in evs)),
            "longest_s": round(max((e.get("dur", 0) for e in evs), default=0)),
            "by_hour": by_hour, "peak_hour": peak_hour,
            "first": round(min(e["t0"] for e in evs)) if evs else None,
            "last": round(max(e["t0"] for e in evs)) if evs else None,
            "tripwires": tw,
            "hot_cell": f"R{hot // CELL_COLS:02d}C{hot % CELL_COLS:02d}" if hot is not None else None,
        }
