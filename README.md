# PiCam-Zero2W

A self-hosted surveillance camera for the Raspberry Pi, with a full-screen "mission control"
web interface. One Python service, no cloud, no database, no build step.

Built and tested on a **Raspberry Pi Zero 2 W** with the **OV5647 camera (Pi Camera v1)**,
Raspberry Pi OS 13 (trixie), Picamera2 0.3.

[العربية](README.ar.md)

## Features

**Video**
- Live view in the browser (hardware MJPEG) and recording to MP4 (hardware H.264)
- Recording modes: off, motion (with 5 s pre-roll), continuous (10-minute segments)
- Six sensor modes, from 640x480 at 40 fps to 1600x1200 read from the full 5 MP sensor
  (100 % of the field of view, no crop); each mode states how much of the sensor it uses
- Quality levels, HQ live preview, 5 MP still photos (2592x1944), rotation 0/90/180/270, mirror
- SNAP and alert photos at full video size from the recording stream, with correct colour range
- RAW view: the live picture with no filters or overlays
- Imaging panel: manual or auto exposure, slow shutter for low light (up to 3 s),
  white balance, 50/60 Hz anti-flicker, tone, profiles (DAY, STARLIGHT, ACTION, INDOOR)
- Sensor zoom up to 6x with click-to-aim, live sensor readback (shutter, gain, lux, colour temperature)
- Optional second camera CAM-02: a network camera over RTSP (tested: Tapo C212, set up with
  `sudo picamctl camera2`) or a USB webcam. Its recording stream is copied without re-encoding,
  motion and person detection come from the camera, the live view is its own H.264 in the
  browser, pan/tilt from the page; clips and photos go into the same archive and evidence
  ledger. CAM-01 MAIN / CAM-02 MAIN / SWAP views, own settings and power switch per camera
  ([CONFIGURATION.md](docs/CONFIGURATION.md#second-camera-cam-02))
- Storage as a loop like a video recorder: all camera files stay under `max_gb`, oldest first

**Detection**
- Motion detection with editable zones (16x12 grid drawn on the picture)
- Tripwires: draw a line on the picture, count crossings IN and OUT
- Tamper alerts: camera moved, lens covered, sudden darkness
- Loitering alert, lights on/off log, daily motion heatmap
- Event index with region search: draw a box, get every event that passed through it

**Evidence and alerts**
- Every clip and photo is SHA-256 hashed into an append-only hash chain (append-only on disk too):
  changed files, edited or missing ledger lines, re-sealed files and a cut-short ledger show up.
  Someone with root on the Pi can still rewrite it; compare with the head hash in the daily report
- Evidence lock: locked files are skipped by retention and cannot be deleted
- Telegram: photo on motion, clip upload, daily report; queued and retried while offline
- Automatic arming by daily schedule or when no known phone is on the Wi-Fi
- Daily timelapse

**Running unattended**
- Retention by age, total size and free space
- Thermal governor (lowers fps when hot), self-heal watchdog, power/clock/disk health alerts
- Clips interrupted by a crash or power cut are finished on the next start

## Hardware and software

| Needed | Tested with |
|---|---|
| Raspberry Pi with a CSI camera | Pi Zero 2 W, OV5647 (Pi Camera v1) |
| Raspberry Pi OS with libcamera | Raspberry Pi OS 13 (trixie), 32-bit |
| Python 3.11+ | 3.13 |
| Packages | `python3-picamera2 python3-numpy python3-pil python3-piexif ffmpeg curl` |

A good 5 V power supply matters: at 1080p30 the Zero 2 W draws close to its limit.
Other camera modules should work, but [optics.py](app/optics.py) holds sensor modes measured
on the OV5647. See [docs/CAMERA-NOTES.md](docs/CAMERA-NOTES.md) before changing it.

## Install

On the Pi, first check that the camera is detected (nothing else may be using it):

```bash
rpicam-hello --list-cameras
```

Install the packages (`python3-picamera2` also brings PyAV, libcamera, numpy and PIL):

```bash
sudo apt install python3-picamera2 python3-piexif ffmpeg curl
```

Only for a USB webcam as second camera (a network camera needs nothing more):

```bash
sudo apt install v4l-utils
```

Get the code:

```bash
git clone https://github.com/mohammedgbr100-blip/PiCam-Zero2W.git && cd PiCam-Zero2W
```

```bash
sudo ./install.sh
```

The first run creates the `picam` service account, `/etc/picam/config.json` and
`/var/lib/picam`, starts the service, and prints the web login once (user `admin` and a random
password; change it with `sudo picamctl passwd`). Open `http://<pi-address>:9000/` in a browser
on the same network. `hostname -I` on the Pi shows its address.

To update later: `git pull` and `sudo ./install.sh` again. Your config, settings and recordings stay. Back up the configuration first and plan a brief service restart. For HTTPS, follow [the certificate setup guide](docs/HTTPS.md); installing the update alone does not enable TLS.

To remove PiCam (recordings in `/var/lib/picam` are kept unless you delete them yourself):

```bash
sudo systemctl disable --now picam && sudo rm -rf /opt/picam /etc/systemd/system/picam.service /usr/local/bin/picamctl /usr/local/sbin/picam-precheck
```

The evidence ledger is append-only (`chattr +a`), so deleting the data folder too needs the
flag lifted first. This deletes every recording, photo and the evidence ledger:

```bash
sudo chattr -a /var/lib/picam/evidence.log && sudo rm -rf /var/lib/picam /etc/picam
```

## Daily use

The web page does everything. From the Pi's command line:

```bash
picamctl status
```

| Command | Does |
|---|---|
| `sudo picamctl on` / `off` | camera on / off |
| `sudo picamctl mode motion` | recording mode: `off`, `motion`, `continuous` |
| `sudo picamctl snapshot` / `still` | photo / full 5 MP photo |
| `sudo picamctl zoom 2.5` / `zoom reset` | sensor zoom |
| `sudo picamctl passwd` | change the web password |
| `sudo picamctl config KEY VALUE` | change a config key and restart |

Service logs: `journalctl -u picam -f`

## Repository layout

```
app/                 the program, copied to /opt/picam
  picam.py           main service: camera, recording, HTTP(S) server and API
  tls_transport.py   TLS context and verified local client connection settings
  optics.py          sensor modes, presets, imaging controls, zoom maths
  intel.py           tripwires, tamper, loitering, heatmap, event index, daily report
  evidence.py        SHA-256 hash chain and evidence locks
  tg.py              Telegram client with an offline queue
  automation.py      arming by schedule and phone presence
  timelapse.py       daily timelapse
  frames.py          YUV to RGB for full-size photos, colour-range fix for preview pictures
  storage.py         storage policy: what goes first when the card fills
  cam2.py            CAM-02, the second camera (network camera over RTSP, or a USB webcam)
  cam2net.py         CAM-02 network parts: ONVIF events and pan/tilt, ffmpeg commands
  index.html         the web page
  static/            hud.js, hud2.js, cam2.js (page logic), hud.css, fonts
system/              picam.service (systemd), picamctl (CLI), picam-precheck,
                     picam-netmode (EXPERIMENTAL field mode, not installed)
tests/               unit tests, HTTP tests on a staging copy, live camera checks,
                     sensor and load probes (see tests/README.md)
dev/                 helpers for testing on a real Pi (authenticated API calls, login proxy)
config.example.json  starting point for /etc/picam/config.json
docs/                architecture, API, configuration, camera notes, troubleshooting
install.sh           installer and updater
```

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the parts fit together, threads, data files
- [docs/API.md](docs/API.md): every HTTP endpoint and who may call it
- [docs/CONFIGURATION.md](docs/CONFIGURATION.md): every config key
- [docs/HTTPS.md](docs/HTTPS.md): native HTTPS and certificate setup
- [docs/CAMERA-NOTES.md](docs/CAMERA-NOTES.md): sensor quirks and measured numbers (read before touching rotation)
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): common problems
- [docs/FIELD-MODE.md](docs/FIELD-MODE.md): EXPERIMENTAL design for using the Pi without a router
- [CONTRIBUTING.md](CONTRIBUTING.md): how to change the code and test it
- [CHANGELOG.md](CHANGELOG.md): versions

## Experimental features: read before use

- **LOCAL FIELD MODE (`system/picam-netmode`) is NOT field-tested.** It turns the Pi into its own
  Wi-Fi access point so it can run without the home router. It has only been checked with
  `--dry-run` and mocked NetworkManager commands, never switched on away from home. It changes
  the Pi's network: a mistake can leave the Pi unreachable until it reverts by itself (after 10
  minutes by default) or until you reach it another way. `install.sh` does not install it. Try it
  only at home, with a second way into the Pi (USB cable, keyboard and screen), as described in
  [docs/FIELD-MODE.md](docs/FIELD-MODE.md). Known gaps: no clock battery (wrong timestamps after a
  power cut without internet), alerts wait in memory only, the Pi boots back into home mode.
- **A USB webcam as CAM-02** works, but on a Pi Zero 2 W it reset the Pi during tests (USB power);
  a network camera is the tested CAM-02.

## Security

- The web page, stream, photos, files and every action always need the login, also from the Pi itself.
- Programs on the Pi may read status and other metadata without logging in (`localhost_read`,
  on by default). A reverse proxy or SSH tunnel on the Pi makes every request look local, so
  everyone behind it gets that metadata: keep `localhost_read` false if you run one.
- Other programs can get scoped API tokens that never reach images or files.
- After 8 wrong passwords in 5 minutes an address is refused until those attempts are 5 minutes old;
  cross-site requests are refused.
- At most 48 connections (16 per address); a request head must arrive within 15 s.
- Native HTTPS (TLS 1.2/1.3) is available with a trusted certificate; see [HTTPS setup](docs/HTTPS.md).
  HTTP remains the default for existing deployments. Keep the camera on your own network or VPN;
  do not forward port 9000 to the internet.

See [SECURITY.md](SECURITY.md) to report a problem.

## Privacy

Recordings, photos and logs stay on the Pi. If you enable Telegram alerts, photos and motion
clips are sent to Telegram's servers and to the chat you link. Recording people may be
regulated where you live (signs, consent, retention limits); check the rules before you
point the camera at shared or public spaces.

## License

[MIT](LICENSE). Bundled fonts: SIL Open Font License, see [app/static/fonts/LICENSE.txt](app/static/fonts/LICENSE.txt).
