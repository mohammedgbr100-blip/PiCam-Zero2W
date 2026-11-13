"""Tamper-evident ledger for PiCam recordings and photos.

Every finished clip / photo is hashed (SHA-256) and written to an append-only log in which
each line also carries the hash of the previous line. Changing a file, or editing any earlier
line of the log, breaks the chain from that point on, and verify_chain() shows every break.
Deletions (by the user or by retention), locks and unlocks are logged too, so a missing file
is explainable.

What it can and cannot prove:
- Against someone who only has the web login it is a reliable audit trail: the log cannot be
  edited through the web, and every delete, lock and unlock is recorded.
- Against someone who can write to the data folder it proves less. The chain is not keyed, so a
  whole log rewritten consistently still verifies by itself. Three things narrow that gap:
  install.sh makes evidence.log append-only (chattr +a: even the service account cannot rewrite
  or truncate it), the running service compares the log with the head it last wrote, and the
  full head hash goes out in the daily Telegram report so it can be checked from outside.
- A file sealed a second time with different content is recorded as "reseal" and reported as
  RESEALED, never silently as INTACT.

A power cut in the middle of a line leaves a torn line; on the next start a "repair" record
names it, and verification continues past it.

Locked files are skipped by retention and cannot be deleted from the web page.
"""
import hashlib
import json
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger("picam.evidence")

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


def _record(line):
    """Parse one ledger line; None when it is not a well-formed record. NaN, infinite numbers
    and deep nesting are not JSON PiCam writes: a line with them is unreadable, never a crash
    at start-up (the ledger is append-only, so only root could remove such a line)."""
    try:
        rec = json.loads(line, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rec, dict):
        return None
    try:
        if not isinstance(rec["seq"], int) or isinstance(rec["seq"], bool) or not 1 <= rec["seq"] <= 10 ** 12:
            return None
        str(rec["h"]), str(rec["prev"]), str(rec["op"])
        if not isinstance(rec.get("file"), (str, type(None))):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return rec


def _reject_constant(name):
    raise ValueError("not allowed in the ledger: " + name)


def _finite_float(text):
    v = float(text)
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("not a finite number: " + text[:20])
    return v


def _glued(line):
    """True when an unreadable line ends in a complete record: something without a newline
    was written before it, and the record (written by the service) is hidden in the line.
    Such a line is never a harmless torn line."""
    i = line.rfind(b'{"seq":')
    return i > 0 and _record(line[i:]) is not None


class Evidence:
    def __init__(self, data_dir, dirs):
        """dirs: {"recordings": path, "snapshots": path}"""
        self.dirs = dirs
        self.path = os.path.join(data_dir, "evidence.log")
        self.locks_path = os.path.join(data_dir, "evidence_locks.json")
        self.lock = threading.RLock()
        self.seq = 0
        self.head = GENESIS
        self.sealed = {}            # name -> {"sha", "size", "t", "seq", "kind", "resealed"}
        self.locked = set()
        self.damaged = None         # line number of the first unreadable line nothing repaired
        self.repaired = []          # torn lines that a repair record accounts for
        self._load()

    # ------------------------------------------------------------ storage
    def _load(self):
        try:
            with open(self.path, "rb") as f:
                raw = f.read()
        except OSError:
            raw = b""
        lines = raw.split(b"\n")
        torn = None                 # a last line without newline that is not a record
        bad = []
        since_good = []             # unreadable lines after the last good record
        harmless = set()            # unreadable lines the next record links straight over
        ledger_locks = {}
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            rec = _record(line)
            if rec is None:
                bad.append(n)
                glued = _glued(line)
                if not glued:                 # a line hiding a record is damage, always
                    since_good.append(n)
                if n == len(lines) and not raw.endswith(b"\n") and not glued:
                    torn = n                  # a real torn line gets a repair record below
                continue
            if since_good and rec["prev"] == self.head and rec["seq"] == self.seq + 1:
                harmless.update(since_good)   # they hid no record (a line torn by a power cut)
            since_good = []
            op, name = rec["op"], rec.get("file")
            self.seq, self.head = int(rec["seq"]), str(rec["h"])
            if op == "repair":
                if rec.get("damaged_line") in bad:
                    self.repaired.append(rec["damaged_line"])
            elif op in ("seal", "reseal"):
                old = self.sealed.get(name) or {}
                self.sealed[name] = {"sha": rec.get("sha"), "size": rec.get("size"), "t": rec.get("t"),
                                     "seq": int(rec["seq"]), "kind": rec.get("kind", "recordings"),
                                     "resealed": op == "reseal" or bool(old.get("resealed"))}
            elif op in ("delete", "expire"):
                self.sealed.pop(name, None)
                ledger_locks.pop(name, None)
            elif op in ("lock", "unlock"):
                ledger_locks[name] = op == "lock"
        if raw and not raw.endswith(b"\n"):     # power cut in the middle of a line
            try:
                with open(self.path, "ab") as f:
                    f.write(b"\n")
                if torn:
                    self._append("repair", None, None, extra={"damaged_line": torn})
                    self.repaired.append(torn)
            except OSError:
                pass
        unrepaired = [n for n in bad if n not in self.repaired and n not in harmless]
        self.damaged = unrepaired[0] if unrepaired else None
        # locks: the file, plus every lock the ledger says is still on (so a lost or edited
        # locks file can never quietly unlock evidence)
        try:
            with open(self.locks_path) as f:
                saved = json.load(f)
            self.locked = {str(x) for x in saved} if isinstance(saved, list) else set()
        except (OSError, ValueError, TypeError):
            self.locked = set()
        from_ledger = {name for name, on in ledger_locks.items() if on and name}
        if from_ledger - self.locked:
            self.locked |= from_ledger
            try:
                self._save_locks()
            except OSError:
                pass

    def _append(self, op, name, kind, size=None, sha=None, extra=None):
        with self.lock:
            rec = {"seq": self.seq + 1, "t": round(time.time(), 3), "op": op, "kind": kind, "file": name,
                   "size": size, "sha": sha, "prev": self.head}
            rec.update(extra or {})
            rec["h"] = _digest(rec)
            line = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
            with open(self.path, "a+b") as f:   # append-only (chattr +a) allows this
                f.seek(0, os.SEEK_END)
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        # someone else wrote part of a line: start ours on a line of its own,
                        # so it can never be glued to that and hidden
                        log.warning("evidence: the ledger did not end with a newline before record %d", rec["seq"])
                        line = b"\n" + line
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            self.seq, self.head = rec["seq"], rec["h"]
            return rec

    def _save_locks(self):
        with self.lock:
            fd, tmp = tempfile.mkstemp(prefix=".locks-", dir=os.path.dirname(self.locks_path))
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(sorted(self.locked), f)
                os.replace(tmp, self.locks_path)
            except BaseException:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise

    # ------------------------------------------------------------ operations
    def seal(self, path, kind="recordings"):
        """Seal a finished file. Sealing the same content again does nothing; different content
        under a name that is already sealed is recorded as "reseal" (and reported, see
        verify_file), never as a fresh seal."""
        name = os.path.basename(path)
        size = os.path.getsize(path)
        sha = file_sha256(path)
        with self.lock:
            old = self.sealed.get(name)
            if old and old.get("sha") == sha:
                return None
            if old:
                rec = self._append("reseal", name, kind, size, sha, extra={"old_sha": old.get("sha")})
            else:
                rec = self._append("seal", name, kind, size, sha)
            self.sealed[name] = {"sha": sha, "size": size, "t": rec["t"], "seq": rec["seq"], "kind": kind,
                                 "resealed": bool(old)}
            return rec

    def forget(self, name, op, kind="recordings"):
        """Log that a file was removed (op: delete = by the user, expire = by retention)."""
        with self.lock:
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
        with self.lock:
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
        with self.lock:
            return {"records": self.seq, "head": self.head, "sealed": len(self.sealed),
                    "locked": len(self.locked), "damaged_line": self.damaged, "repaired_lines": list(self.repaired)}

    def verify_chain(self):
        """Recompute every link and report every break (not only the first). The chain must
        also end where this service last wrote it: a log that is missing, shorter, or ends in
        another hash than the one in memory was replaced or cut while PiCam ran. Records that
        another writer appended after this service's last one are therefore a failure too.
        The scan holds the lock: a seal from this service waits for it (the file is small and
        read once) instead of making the end check fail."""
        with self.lock:
            return self._verify_chain_locked()

    def _verify_chain_locked(self):
        want_seq, want_head = self.seq, self.head
        # prev / seq_now: hash and seq of the last readable record; count: readable records
        prev, seq_now, count, first, last = GENESIS, 0, 0, None, None
        breaks, repaired, torn, pending = [], [], [], []
        prev_alt = None         # recomputed hash of the last record when it failed its own
        missing = False
        try:
            with open(self.path, "rb") as f:
                for i, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    rec = _record(line)
                    if rec is None:
                        pending.append((i, _glued(line)))  # unreadable: what follows tells
                        continue
                    seq = rec["seq"]
                    if prev_alt is not None:
                        # after a record that failed its own hash (already one break): link to
                        # its stored or its recomputed hash, whatever field was changed
                        linked = rec["prev"] in (prev, prev_alt)
                    else:
                        linked = rec["prev"] == prev and seq == seq_now + 1
                    selfok = rec["h"] == _digest(rec)
                    after_gap = False
                    if pending:
                        if linked and selfok and not any(g for _, g in pending):
                            # the next record links straight to the last good one, so these
                            # lines hid no record (torn by a power cut; 2.2 also writes a repair
                            # record that names the line it closed)
                            for p, _ in pending:
                                named = rec["op"] == "repair" and rec.get("damaged_line") == p
                                (repaired if named else torn).append(p)
                        else:
                            # the record after unreadable lines cannot link across them, or a
                            # record is hidden in one of them: one break per line, the link
                            # itself not counted again
                            breaks.extend({"line": p, "reason": "record hidden in a damaged line" if g
                                           else "unreadable"} for p, g in pending)
                            after_gap = not linked
                        pending = []
                    if not selfok:
                        breaks.append({"line": i, "seq": seq, "reason": "record altered"})
                    elif not linked and not after_gap:
                        breaks.append({"line": i, "seq": seq, "reason": "chain link"})
                    # resync on the record's own number: one gap is one break, not a break for
                    # every record after it
                    prev, seq_now = rec["h"], seq
                    prev_alt = None if selfok else _digest(rec)
                    count += 1
                    first = first or rec.get("t")
                    last = rec.get("t")
            # unreadable lines at the very end: no record follows to show they hid nothing (a
            # line torn by a power cut gets its repair record at the next start)
            breaks.extend({"line": p, "reason": "record hidden in a damaged line" if g else "unreadable"}
                          for p, g in pending)
        except OSError:
            missing = True
        problems = []
        if missing and want_seq:
            problems.append("ledger missing")
        elif seq_now < want_seq:
            problems.append(f"ledger shorter than written ({seq_now} of {want_seq} records)")
        elif want_seq and prev != want_head:
            # also when valid records follow: they were not written by this service
            problems.append("ledger does not end with the last record this service wrote")
        ok = not breaks and not problems
        return {"ok": ok, "records": count, "last_seq": seq_now, "head": prev,
                "broken": breaks[0] if breaks else None, "breaks": breaks,
                "repaired_lines": repaired, "torn_lines": torn, "problems": problems,
                "first": first, "last": last}

    def verify_file(self, name, kind="recordings"):
        path = os.path.join(self.dirs[kind], name)
        s = self.sealed.get(name)
        if not os.path.isfile(path):
            return {"name": name, "state": "MISSING", "sealed": bool(s)}
        if not s:
            return {"name": name, "state": "UNSEALED"}
        sha = file_sha256(path, pause=0.002)
        state = "MODIFIED" if sha != s["sha"] else "RESEALED" if s.get("resealed") else "INTACT"
        return {"name": name, "state": state, "sha": sha, "sealed_sha": s["sha"], "sealed_at": s["t"],
                "seq": s["seq"]}
