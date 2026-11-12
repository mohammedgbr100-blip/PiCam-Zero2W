#!/bin/bash
# Install or update PiCam on a Raspberry Pi. Run from the repository folder:
#
#     sudo ./install.sh
#
# First run:  creates the "picam" service account, /etc/picam/config.json with a random
#             web password (printed once), the data folder /var/lib/picam, and starts
#             the service.
# Later runs: only replace the program files and restart. The existing config, data
#             folder, owners and service account are never changed or moved.
#
# Where things end up:
#   /opt/picam/                    the program (app/ of this repository)
#   /etc/systemd/system/picam.service
#   /usr/local/bin/picamctl        command-line control
#   /usr/local/sbin/picam-precheck start-up check (see the comment inside it)
#   /etc/picam/config.json         config: root:picam, mode 640 (it holds the password)
#   /var/lib/picam/                recordings, snapshots, settings, logs (data_dir)
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" -eq 0 ] || { echo "run with sudo: sudo ./install.sh" >&2; exit 1; }

# ---- 1. dependencies: report what is missing, do not install anything silently
missing=()
python3 -c 'import picamera2' 2>/dev/null || missing+=(python3-picamera2)
python3 -c 'import numpy' 2>/dev/null     || missing+=(python3-numpy)
python3 -c 'import PIL' 2>/dev/null       || missing+=(python3-pil)
python3 -c 'import piexif' 2>/dev/null    || missing+=(python3-piexif)
command -v ffmpeg >/dev/null              || missing+=(ffmpeg)
command -v curl >/dev/null                || missing+=(curl)
if [ ${#missing[@]} -gt 0 ]; then
  echo "missing packages: ${missing[*]}" >&2
  echo "install them with:  sudo apt install ${missing[*]}" >&2
  exit 1
fi
# optional: a USB webcam as second camera (CAM-02) is read with v4l2-ctl
command -v v4l2-ctl >/dev/null || echo "note: for a USB webcam (CAM-02) also install v4l-utils" >&2

# ---- 2. service account: an existing service user is kept as it is
SVC=$(systemctl show -p User --value picam.service 2>/dev/null || true)
SVC=${SVC:-picam}
if ! id "$SVC" >/dev/null 2>&1; then
  useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin --user-group "$SVC"
  echo "created service account: $SVC"
fi
usermod -aG video "$SVC"

# ---- 3. program files
install -d -m 755 /opt/picam /opt/picam/static /opt/picam/static/fonts /etc/picam
install -m 644 "$SRC"/app/*.py "$SRC/app/index.html" /opt/picam/
install -m 644 "$SRC"/app/static/*.css "$SRC"/app/static/*.js /opt/picam/static/
install -m 644 "$SRC"/app/static/fonts/* /opt/picam/static/fonts/
rm -rf /opt/picam/__pycache__
install -m 755 "$SRC/system/picamctl" /usr/local/bin/picamctl
install -m 755 "$SRC/system/picam-precheck" /usr/local/sbin/picam-precheck
sed "s/^User=.*/User=$SVC/; s/^Group=.*/Group=$SVC/" "$SRC/system/picam.service" > /etc/systemd/system/picam.service
chmod 644 /etc/systemd/system/picam.service

# ---- 4. config (first run only)
if [ ! -f /etc/picam/config.json ]; then
  python3 - <<'EOF'
import json, secrets, string
pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14))
cfg = {
    "port": 9000, "user": "admin", "password": pw, "data_dir": "/var/lib/picam",
    "localhost_read": True, "boot_camera": "last",
    "retention_days": 7, "max_gb": 25, "min_free_gb": 3,
}
with open("/etc/picam/config.json", "w") as f:
    json.dump(cfg, f, indent=2)
print("\n  Web login:  admin / " + pw + "\n  (shown once; change it with: sudo picamctl passwd)\n")
EOF
fi
chown "root:$SVC" /etc/picam/config.json
chmod 640 /etc/picam/config.json

# ---- 5. data folder: create what is missing, never re-own existing data
DATA=$(python3 -c "import json;print(json.load(open('/etc/picam/config.json')).get('data_dir','/var/lib/picam'))")
for d in "$DATA" "$DATA/recordings" "$DATA/snapshots"; do
  [ -d "$d" ] || install -d -o "$SVC" -g "$SVC" -m 2770 "$d"
done

# ---- 6. start
systemctl daemon-reload
systemctl enable picam.service >/dev/null 2>&1
systemctl restart picam.service
PORT=$(python3 -c "import json;print(json.load(open('/etc/picam/config.json')).get('port',9000))")
echo "installed (service user: $SVC, data: $DATA)"
echo "open http://$(hostname -I | awk '{print $1}'):$PORT/"
