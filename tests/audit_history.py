#!/usr/bin/env python3
"""Conservative history screening. Reports paths and rule names, never secret values."""
import re
import subprocess
import sys

def git(*args):
    return subprocess.check_output(["git", *args])

rules = {
    "private key": rb"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----",
    "GitHub token": rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b",
    "Telegram token": rb"\b[0-9]{7,12}:[A-Za-z0-9_-]{30,}\b",
    "AWS access key": rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "literal camera credentials": rb"rtsp://[A-Za-z0-9._-]+:[A-Za-z0-9._-]+@",
}
forbidden = re.compile(r"(?i)(?:^|/)(?:_private|recordings|snapshots|thumbs|reports|timelapse_frames)(?:/|$)|(?:^|/)(?:config\.json|features\.json|state\.json|settings\.json|cam2\.json|field\.conf|evidence\.log|\.env(?:\..*)?)$|\.(?:pem|key|p12|pfx|mp4|h264|mjpeg|mkv|avi|jpg|jpeg|png|webp|heic|log|jsonl)$")
seen = set()
findings = set()
commits = git("rev-list", "--all", "HEAD").decode().splitlines()
for commit in commits:
    for record in git("ls-tree", "-r", "-z", commit).split(b"\0"):
        if not record:
            continue
        meta, path_raw = record.split(b"\t", 1)
        _, kind, oid = meta.split()
        path = path_raw.decode("utf-8", "replace")
        if kind != b"blob":
            continue
        if forbidden.search(path):
            findings.add((commit[:12], path, "private/runtime file path"))
        if oid in seen:
            continue
        seen.add(oid)
        data = git("cat-file", "blob", oid.decode())
        if b"\0" in data:
            continue
        # This scanner necessarily contains its own detection patterns.
        if path == "tests/audit_history.py":
            continue
        for rule, pattern in rules.items():
            candidate = data
            if rule == "literal camera credentials" and path == "app/cam2.py":
                # Exact documented placeholder, not a general credentials exception.
                candidate = candidate.replace(b'"""rtsp://user:password@host:port/stream; secret=False leaves the login out (for showing)."""', b'')
            if re.search(pattern, candidate):
                findings.add((commit[:12], path, rule))
for commit, path, rule in sorted(findings):
    print(f"REVIEW {commit} {path!r}: {rule}")
print(f"Screened {len(commits)} commits and {len(seen)} unique blobs; {len(findings)} finding(s).")
print("Pattern screening is not proof that history contains no secrets; manual review remains required.")
sys.exit(bool(findings))
