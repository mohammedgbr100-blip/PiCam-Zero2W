# Changelog

## 2.2.4 (2026-12-10)

- Optional native HTTPS with TLS 1.2/1.3, certificate verification in local CLI, no plaintext listener when enabled, bounded handshakes and scheme-aware origin checks.
- Camera-free HTTPS regression tests; existing HTTP configurations remain compatible.
- Certificate provisioning and hardware deployment are operator-controlled; see docs/HTTPS.md.

## 2.2.3 (previous public source snapshot, no standalone release)

**Security / privacy**
- An explicit OFF holds the camera off. Switching the camera off by hand (page, `picamctl off`,
  an API client) is saved as a hold in `state.json`: schedule, presence and `boot_camera: "on"`
  never switch it on again, also after a restart, until an explicit ON. Automation tells the
  owner when it skipped an arm for that reason. Before, the next schedule window or an empty
  house switched on a camera the owner had switched off for privacy. Shown as HELD OFF on the
  page and as `camera_held_off` in the status.
  An explicit OFF and an automatic arm are serialised, so an OFF pressed while an arm is under
  way still wins; the watchdog re-checks the owner's choice under the camera lock. An OFF of a
  running camera is announced on Telegram, with who did it (the page or an API token).
- State files are written through a temporary file of their own, then renamed (two threads
  saving at once used to share one temporary file); `state.json` is also flushed to the card
  first, and leftovers of writes cut off by a power cut are removed at start. A `state.json` that
  cannot be read keeps the camera held off, with a warning, instead of losing the hold.
- Alert pause: the Telegram message names the device that was seen at home and says how to
  resume the alerts, so a faked phone is visible to an owner who is away; the active mode
  button now also ends a pause.
- Requests: every yes/no from a client must be a real `true` or `false` (lock, Telegram,
  schedule, presence, timelapse, mirror, zoom reset, tamper and report switches): `"false"`,
  `0` or a missing `locked` used to be read the wrong way round, for example unlocking evidence.
  A request with two `Content-Length` headers gets 400.
- Evidence ledger: a record with an absurd number (`seq` above 10^12) is an unreadable line
  instead of breaking every later seal; one changed field in a record is one break, also when
  it is the hash or the number.
- SECURITY.md: what a faked phone can still do, and that the service account can append
  records that verify after a restart (the daily report's head hash is the outside check).
- `tests/test_hold.py`: these behaviours on `picam.py` itself, without a camera;
  `tests/stubs/`: stand-ins for Picamera2 and libcamera, so the camera-free tests also run on
  a PC.

## 2.2.2 (2026-11-12)

Fixes from the independent review of the 2.2 security changes, and preparation for a public
repository.

**Security**
- Presence: a failed phone check no longer counts as "nobody home" at once. It counts as no
  sighting, so the house is empty only after `away_minutes` without one (a long outage or
  jamming still arms). Before, every short Wi-Fi drop armed and disarmed again and could switch
  on a camera the owner had switched off.
- Alert pause: it ends when no schedule or presence rule is left (it could last until someone
  pressed a button); the page shows ALERTS PAUSED; a camera moved or covered is alerted even
  during a pause (sudden darkness stays paused: switching off the light looks the same).
- Requests: a POST body that cannot be used (not JSON, not an object, cut short, too large,
  chunked, NaN or infinite numbers, very long integers, deep nesting) is answered 400 and
  nothing is done; a request whose head was cut off by the 15 s deadline never runs;
  `/api/camera` needs a real `true` or `false` (a missing or broken body used to turn the
  camera off).
- Evidence ledger: one damaged line is one break (it was reported as a break for every later
  record); every damaged line is reported; an unreadable line that the next record links
  straight over hid nothing and shows as a torn line, not a break (lines torn under 2.1 no
  longer fail every check); a record is never written onto a partial line, and a record hidden
  in a damaged line is always a break; verification holds the ledger lock, so a seal during a
  check cannot fail it while records appended by anyone else still do; a line with NaN,
  infinite numbers or deep nesting can no longer stop the service at start-up.

**Changed**
- Example addresses in code, docs and tests are documentation addresses (192.0.2.0/24); no
  address of a real network is built in. `picam-netmode` reads the network in use at setup and
  keeps everything in `/etc/picam/field.conf`; its return timer runs the script itself and it
  refuses to switch when the timer cannot be set.
- SECURITY.md: threat model, where secrets are kept, known limitations; README: field mode and
  USB webcam marked experimental.
- Fonts: Share Tech Mono is shipped as the unmodified original (`ShareTechMono-Regular.ttf`, from
  Google Fonts) instead of a subset, because its name 'Share' is a Reserved Font Name that a
  modified version may not use; the full SIL Open Font License text of both fonts is included
  (`app/static/fonts/OFL-*.txt`).

## 2.2.1 (2026-11-12)

**Added**
- CAM-02 heat guard: before the thermal governor has to slow CAM-01 down, CAM-02 is switched
  off by its own power setting (no restart): at `cam2_guard_c` (76.5 °C by default, `0` = never),
  when the governor is already active, or on under-voltage or throttling right now. It shows as
  `THERMAL CAM-02 OFF` in the event log and as a Telegram health message, and it never switches
  CAM-02 back on by itself: that is the owner's choice, from the page.

**Fixed**
- A restart no longer waits for the last clip to be finished. Rotation tag and seal of the clip
  that was recording are left to the next start (`recover_pending`), and a remux that
  is running is stopped. Before, finishing a 3-minute clip on the SD card held the stop past
  systemd's 90 s and left CAM-01 without recording for 4 minutes. A motion clip finished this way
  is sealed at the next start but not sent to Telegram (like any clip recovered after a crash).

## 2.2 (2026-11-12)

A second camera (CAM-02), storage as a loop like a video recorder, and fixes for the medium
findings of the independent security audit of 2.1.

**Added**
- CAM-02, a second camera (`app/cam2.py`, `app/cam2net.py`, page code `app/static/cam2.js`),
  a network camera over RTSP or a USB webcam. Config key `cam2`
  ([CONFIGURATION.md](docs/CONFIGURATION.md#second-camera-cam-02)); the older `usb_camera`
  key is still read.
  - Network camera (tested with a Tapo C212, `sudo picamctl camera2` sets the address and
    login): the full stream is recorded as it comes (stream copy, about 3 % of a core), with
    pre-roll from a keyframe ring. The live view passes the camera's own H.264 to the browser
    (`/stream2.mp4`, MediaSource; ManagedMediaSource on iPhone), or MJPEG made only while
    someone watches (`/stream2.mjpg`). Motion and person detection come from the camera over
    ONVIF; pan/tilt from the page (`/api/cam2/ptz`); photos at full size from the recording
    stream's keyframes. The login never shows in process lists or logs (ffmpeg reads the
    address from a 0600 file, error texts are redacted). At most 3 H.264 viewers: a Tapo
    allows 3 local clients, its app included.
  - USB webcam: read with `v4l2-ctl` and 4 buffers (needs `v4l-utils`; ffmpeg's own V4L2
    input ran the Pi Zero out of memory), 640x480 by default. On the Pi Zero 2 W the webcam
    reset the Pi during tests (USB power), so a network camera is the recommended CAM-02.
  - Clips `<time>_motion_cam2.mp4` / `_cont_cam2.mp4` and photos `<time>_cam2.jpg` go into the
    same archive, are sealed in the evidence ledger and sent to Telegram like CAM-01's.
  - Its own settings from the page (`/api/cam2/settings`, saved in `<data_dir>/cam2.json`):
    live quality LOW / BALANCED / HIGH / MAX, rotation, mirror, recording mode and power
    (follow CAM-01, or its own), motion source (the camera's or pixel difference).
  - `tests/live_cam2.py`: a short check with the real camera, without the service.
- Page: CAM-01 MAIN / CAM-02 MAIN / SWAP, a power switch per camera, CAM-02 telemetry and
  settings; controls a camera does not have (zones, zoom, imaging on CAM-02) are hidden.
- Storage like a video recorder (`app/storage.py`): all camera files together (both cameras'
  clips, photos, timelapse) stay under `max_gb`, the oldest go first whatever their kind;
  `retention_days 0` means no age limit. In that loop mode reaching `max_gb` is normal and
  sends no alert; the space alert comes only when files go early.
- Field mode, designed and not installed: `system/picam-netmode` (the Pi as its own Wi-Fi
  access point, with a timed undo) and [FIELD-MODE.md](docs/FIELD-MODE.md).

**Fixed**
- CAM OFF/ON and the camera self-heal failed with "Failed to register camera ov5647" in the
  CAM-02 test build installed on 2026-11-11: it asked libcamera for the camera list before
  every start. The Pi camera is now looked up once (`csi_camera_num()`).

**Security**
- The alert pause (`keep_recording`) also silences CAM-02's motion, person and clip alerts,
  and the photo limits (one photo every `snapshot_min_interval`, refused below
  `min_free_gb`, names that never overwrite a sealed photo) cover both cameras.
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
