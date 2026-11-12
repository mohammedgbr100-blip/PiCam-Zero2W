# Changelog

## 2.2 (not deployed yet)

Fixes for the medium findings of the independent security audit of 2.1.

**Security**
- Local programs are never trusted by address alone. A config without `localhost_read` gave
  every program on the Pi (and everyone behind a proxy or tunnel on it) full access; a missing
  key now means metadata only, and install.sh writes the key into older configs.
- Connection ceiling (48, 16 per address), a 15 s deadline for the request head and 8 KB
  header lines: a device on the network can no longer exhaust the Pi's memory or threads
  without logging in. `TasksMax=256` in the unit as a backstop.
- Photos can no longer fill the card and make retention delete recordings: one photo every 2 s
  (`snapshot_min_interval`), refused below `min_free_gb`, their own size cap
  (`max_snapshot_gb`), and unique names that never overwrite a sealed photo. When retention
  has to delete recordings for space, an alert goes out (before, the disk alert could not fire).
- Evidence ledger: a file sealed again with different content is a `reseal` and shows as
  RESEALED; crash recovery no longer re-seals finished clips; a torn line after a power cut is
  repaired and verification continues past it; every break is reported; a missing, cut-short
  or replaced ledger fails verification; locks are rebuilt from the ledger if the locks file is
  lost or corrupt; install.sh makes the ledger append-only (`chattr +a`); the daily report
  carries the full head hash.
- Scripts run as root (`picamctl`, `install.sh`, `dev/api.sh`) start from `/` and use isolated
  Python, so a file in the current folder can never be imported as root. The first-run config
  is created 0600 from the first byte. `picamctl config user|password` is refused (use
  `passwd`), and config writes are atomic.
- Presence: only ARP replies addressed to the Pi from the hardware they name count; a failed
  presence check counts as "nobody home" and the schedule still applies; new default disarm
  action `keep_recording` (alerts pause, recording continues), so a faked phone cannot stop
  the recording.

## Unreleased (after 2.1)

**Added**
- CAM-02: a USB webcam as second camera (`app/usbcam.py`). Found by itself when plugged in,
  read with `v4l2-ctl` and 4 buffers (needs `v4l-utils`; MJPEG passed through, so the live
  view costs almost no CPU). 640x480 by default: measured on a Pi Zero 2 W, 1280x720 costs
  about one core while recording ([CAMERA-NOTES.md](docs/CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w)).
  `tests/live_usbcam.py` checks it with the real webcam, without the service. Live panel at
  the top of the page's right rail (MAX = full screen, SNAP, SRC), `/stream2.mjpg`,
  `/snapshot2.jpg`, `POST /api/snapshot {"cam": 2}`, `cam2` in status and telemetry.
  The main camera never opens a USB camera, even when the Pi camera is missing.
  Follows the main camera's on/off switch and recording mode with its own motion detection:
  clips `<time>_motion_cam2.mp4` / `_cont_cam2.mp4` with pre-roll and burned-in time
  (hardware H.264, software fallback) go into the same archive, are sealed in the evidence
  ledger and sent to Telegram like the others. Config key `usb_camera`
  ([CONFIGURATION.md](docs/CONFIGURATION.md#usb-webcam-cam-02)).

**Security**
- `picamctl` hands the web login to curl on stdin instead of the command line, where every
  local user could read it in the process list.

**Changed**
- `dev/api.sh`: GET passes curl options through (the third argument is only a body for POST).
- `tests/live_presets.sh`: plain shell arithmetic instead of `eval`.
- Stricter `.gitignore` (camera output, runtime data, secrets, helpers, backups).

## 2.1 (2026-11-10)

**Added**
- `1600x1200 MAX` mode: the largest full-view (100 % of the sensor) size the H.264 encoder
  accepts, read from the full 5 MP sensor. `1440x1080` is now labelled HQ.
- `ultra` quality (0.35 bits per pixel per frame; 6.7 Mbps ceiling at 1600x1200 @10).
- Live preview setting: `standard` (as before) or `hq` (960x720 for 4:3 modes, MJPEG HIGH).
  The motion grid stays at about 160 pixels wide, so detection behaves the same.
- RAW view button: the live stream with no colour filter, scan lines, vignette, grain or HUD
  lines on the picture. SRC opens the bare stream in a new tab. The view label shows the
  preview size.
- `tests/probe_quality.py` and `tests/probe_load.py`: sensor modes and the sensor area each
  uses, encoder limits, recording + preview load per candidate setting.

**Fixed**
- The live view looked grey and flat: the preview is limited-range video shown as full range.
  The page now corrects the levels (SVG filter `lv`), and pictures made from the preview
  (thumbnails, timelapse) are corrected on the Pi (`frames.fix_levels`).
- SNAP photos, `/snapshot.jpg` and Telegram photos were the small preview frame, compressed
  twice. They now come from the recording stream at full video size (e.g. 1600x1200),
  converted with the correct Rec.709 range. The preview is only a fallback.

## 2.0 (2026-11-10)

**Fixed**
- Red picture when rotated 180°: the OV5647 returns the wrong colour order when flipped
  vertically in the 1080p mode. Rotation is now applied at display and file level.
- Programs on the Pi could fetch the stream and photos without logging in (now metadata only).
- Other web sites could send commands through a logged-in browser (now refused).
- No limit on password guesses (now 5-minute lockout after 8).
- Telegram alerts were lost while the internet was down (now queued and retried).
- A clip being recorded at shutdown or power loss stayed without rotation (now finished on start).
- Snapshots and Telegram photos had no timestamp.
- The event log was lost on every restart.
- `HEAD` requests started endless streams; vanished browsers kept connections open.
- Tracker drawing errors in the page.

**Added**
- Five sensor modes incl. 1920x1080 WIDE and 1440x1080 MAX from the full 5 MP readout,
  640x480 up to 40 fps, 1280x960 and 1080p up to 30 fps; quality levels.
- 5 MP still photos, sensor zoom up to 6x with click-to-aim.
- IMAGING panel: manual exposure, slow shutter up to 3 s, white balance, anti-flicker, tone, profiles.
- Live sensor readback (shutter, gain, lux, colour temperature, focus measure).
- Tripwires with IN/OUT counters, tamper detection, loitering, lights log, heatmap,
  event index with region search, daily report.
- Evidence ledger (SHA-256 hash chain) with lock and verify.
- Thermal governor, self-heal watchdog, power/clock/disk health alerts.
- `picamctl still` and `picamctl zoom`.

## 1.x (2026-10-31 to 2026-11-08)

- Picamera2 service with live MJPEG, H.264 recording (motion with pre-roll, continuous),
  retention, CLI.
- Settings panel, Telegram alerts and clip upload, motion zones, schedule and phone-presence
  arming, daily timelapse.
- Full-screen HUD web interface with SSE telemetry.
- Dedicated service account, scoped API tokens, start-up pre-check.
