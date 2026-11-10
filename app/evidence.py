"""Tamper-evident ledger for PiCam recordings and photos.

Every finished clip / photo is hashed (SHA-256) and written to an append-only log in which
each line also carries the hash of the previous line. Changing or removing a file, or editing
any earlier line of the log, breaks the chain from that point on, and verify() shows where.
Deletions (by the user or by retention) are logged too, so a missing file is explainable.
The newest chain hash ("head") can be noted somewhere else (PiCam puts it in the daily
Telegram report); a log that was rewritten as a whole would no longer end in that hash.

Locked files are skipped by retention and cannot be deleted from the web page.
"""
import hashlib
import json
import os
import threading
import time

GENESIS = "0" * 64


def _digest(rec):
    body = json.dumps({k: v for k, v in rec.items() if k != "h"}, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def file_sha256(path, pause=0.004):
    """SHA-256 of a file, read in 1 MB pieces with a short pause so the camera keeps its CPU."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            if pause:
                time.sleep(pause)
    return h.hexdigest()


class Evidence:
    def __init__(self, data_dir, dirs):
        """dirs: {"recordings": path, "snapshots": path}"""
        self.dirs = dirs
        self.path = os.path.join(data_dir, "evidence.log")
        self.locks_path = os.path.join(data_dir, "evidence_locks.json")
        self.lock = threading.Lock()
        self.seq = 0
        self.head = GENESIS
        self.sealed = {}            # name -> {"sha", "size", "t", "seq", "kind"}
        self.locked = set()
        self.damaged = None         # line number of the first unreadable log line
        self._load()

    # ------------------------------------------------------------ storage
    def _load(self):
        try:
            with open(self.path, "rb") as f:
                raw = f.read()
        except OSError:
            raw = b""
        for n, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                seq, h, op, name = int(rec["seq"]), str(rec["h"]), rec["op"], rec["file"]
            except (ValueError, KeyError, TypeError):
                self.damaged = self.damaged or n
                continue
            self.seq, self.head = seq, h
            if op == "seal":
                self.sealed[name] = {"sha": rec.get("sha"), "size": rec.get("size"), "t": rec.get("t"),
                                     "seq": seq, "kind": rec.get("kind", "recordings")}
            elif op in ("delete", "expire"):
                self.sealed.pop(name, None)
        if raw and not raw.endswith(b"\n"):     # power cut in the middle of a line
            try:
                with open(self.path, "ab") as f:
                    f.write(b"\n")
            except OSError:
                pass
        try:
            with open(self.locks_path) as f:
                self.locked = {str(x) for x in json.load(f)}
        except (OSError, ValueError, TypeError):
            self.locked = set()

    def _append(self, op, name, kind, size=None, sha=None):
        with self.lock:
            rec = {"seq": self.seq + 1, "t": round(time.time(), 3), "op": op, "kind": kind, "file": name,
                   "size": size, "sha": sha, "prev": self.head}
            rec["h"] = _digest(rec)
            with open(self.path, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
            self.seq, self.head = rec["seq"], rec["h"]
            return rec

    def _save_locks(self):
        tmp = self.locks_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted(self.locked), f)
        os.replace(tmp, self.locks_path)

    # ------------------------------------------------------------ operations
    def seal(self, path, kind="recordings"):
        name = os.path.basename(path)
        size = os.path.getsize(path)
        sha = file_sha256(path)
        rec = self._append("seal", name, kind, size, sha)
        self.sealed[name] = {"sha": sha, "size": size, "t": rec["t"], "seq": rec["seq"], "kind": kind}
        return rec

    def forget(self, name, op, kind="recordings"):
        """Log that a file was removed (op: delete = by the user, expire = by retention)."""
        known = self.sealed.pop(name, None)
        try:
            self._append(op, name, kind, known and known.get("size"), known and known.get("sha"))
        except OSError:
            pass
        if name in self.locked:
            self.locked.discard(name)
            try:
                self._save_locks()
            except OSError:
                pass

    def set_lock(self, name, on, kind="recordings"):
        if not os.path.isfile(os.path.join(self.dirs[kind], name)):
            raise FileNotFoundError(name)
        if on == (name in self.locked):
            return
        if on:
            self.locked.add(name)
        else:
            self.locked.discard(name)
        self._save_locks()
        known = self.sealed.get(name) or {}
        self._append("lock" if on else "unlock", name, kind, known.get("size"), known.get("sha"))

    # ------------------------------------------------------------ views
    def info(self, name):
        s = self.sealed.get(name)
        return {"sha": s["sha"] if s else None, "locked": name in self.locked}

    def summary(self):
        return {"records": self.seq, "head": self.head, "sealed": len(self.sealed),
                "locked": len(self.locked), "damaged_line": self.damaged}

    def verify_chain(self):
        """Recompute every link. Returns where the chain first breaks, if it does."""
        prev, n, first, last, broken = GENESIS, 0, None, None, None
        try:
            with open(self.path, "rb") as f:
                for i, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                        ok = rec["prev"] == prev and rec["h"] == _digest(rec) and int(rec["seq"]) == n + 1
                    except (ValueError, KeyError, TypeError):
                        rec, ok = None, False
                    if not ok:
                        broken = {"line": i, "seq": rec.get("seq") if isinstance(rec, dict) else None}
                        break
                    prev, n = rec["h"], n + 1
                    first = first or rec["t"]
                    last = rec["t"]
        except OSError:
            pass
        return {"ok": broken is None, "records": n, "head": prev, "broken": broken, "first": first, "last": last}

    def verify_file(self, name, kind="recordings"):
        path = os.path.join(self.dirs[kind], name)
        s = self.sealed.get(name)
        if not os.path.isfile(path):
            return {"name": name, "state": "MISSING", "sealed": bool(s)}
        if not s:
            return {"name": name, "state": "UNSEALED"}
        sha = file_sha256(path, pause=0.002)
        return {"name": name, "state": "INTACT" if sha == s["sha"] else "MODIFIED",
                "sha": sha, "sealed_sha": s["sha"], "sealed_at": s["t"], "seq": s["seq"]}
