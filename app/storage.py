"""Storage policy for camera output (recordings of both cameras, photos, timelapse videos).

Works like a video recorder (NVR): everything is kept until the camera files together reach
max_gb, or free disk space drops under min_free_gb; then the oldest files go first, whatever
their kind. retention_days > 0 also removes files older than that many days; 0 means no age
limit. Locked evidence and files being written are never removed.

Pure functions, no file access: picam.retention_pass() lists the files, calls plan() and does
the deleting. Tested in tests/test_units.py.
"""


def plan(files, now, retention_days, cap_bytes, free_bytes, min_free_bytes, keep=()):
    """files: dicts with at least "name", "size" and "mtime" (seconds), one per camera file.
    keep: names that must stay. Returns [(file, reason)] to delete, oldest first; reason is
    "age" (older than retention_days) or "space" (over cap_bytes or under min_free_bytes)."""
    keep = set(keep)
    total = sum(f["size"] for f in files)
    candidates = sorted((f for f in files if f["name"] not in keep), key=lambda f: (f["mtime"], f["name"]))
    out, gone = [], set()
    if retention_days and retention_days > 0:
        cutoff = now - retention_days * 86400
        for i, f in enumerate(candidates):
            if f["mtime"] < cutoff:
                out.append((f, "age"))
                gone.add(i)
                total -= f["size"]
                free_bytes += f["size"]
    for i, f in enumerate(candidates):
        if total <= cap_bytes and free_bytes >= min_free_bytes:
            break
        if i in gone:
            continue
        out.append((f, "space"))
        total -= f["size"]
        free_bytes += f["size"]
    return out


def describe(retention_days, max_gb):
    """Short policy text for logs and the page."""
    if retention_days and retention_days > 0:
        return "%d days or %g GB, oldest first" % (retention_days, max_gb)
    return "%g GB, oldest first (no age limit)" % max_gb
