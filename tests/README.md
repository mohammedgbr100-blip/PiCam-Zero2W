# Tests

Run commands from the repository root. Camera-free tests run on Ubuntu CI or a Linux development machine; camera probes and live tests require a separate authorized Pi. CI does not run hardware tests.

## Safe tests (do not touch the running camera)

```bash
python3 tests/test_units.py
```

Pure logic: `optics.py` (presets, imaging validation, zoom maths), `intel.py` (tripwire
crossings and counters, tamper, loiter, lights, heatmap, event index, report),
`evidence.py` (hash chain, tamper detection, locks). Uses a temporary folder.

```bash
python3 tests/test_hold.py
```

`picam.py` itself, imported with a throwaway config and data folder and with camera start/stop
and Telegram replaced by fakes (no camera is opened; on a PC without Picamera2 small stand-ins
are used): the owner's explicit OFF holds the camera against schedule, presence and
`boot_camera`, survives a restart, shows in status; the alert-pause message names the device.
Ends with `ALL HOLD TESTS PASSED`.

```bash
python3 tests/test_tg.py
```

Telegram queue with a simulated network: offline retry, order, rejected requests, queue limit.
Sends nothing.

```bash
bash tests/stage_http.sh
```

Starts a second copy of `app/picam.py` on port 9100 with its own config, temporary data folder
and throwaway password and token, with the camera off. Checks auth and token scopes,
cross-site protection, HEAD handling, every read endpoint, settings/imaging/zoom validation,
tripwire config, evidence lock/verify, state surviving a restart, and login lockout.
The live service on port 9000 is not touched. Ends with `ALL HTTP TESTS PASSED`.

## Camera probes (need the camera to themselves: `sudo systemctl stop picam` first)

```bash
sudo python3 tests/probe_quality.py /tmp/probe
```

Sensor model, readout modes with the sensor area each covers, and per candidate size: the
area really used (ScalerCrop), exposure, gain, focus measure, one frame, and `compare.jpg`
(field of view and centre detail side by side).

```bash
sudo python3 tests/probe_load.py /tmp/load 1600x1200 10 0.30 960x720 high
```

One candidate setting with recording and preview running together for 20 s: whether the
encoder accepts the size, real bitrates, frame rate, CPU, temperature, one preview frame.
Run one case per process.

Start the service again afterwards: `sudo systemctl start picam`.

## Second camera (CAM-02)

Network camera, from `cam2` in `/etc/picam/config.json` (root reads the login there):

```bash
sudo python3 tests/live_cam2.py rtsp 25
```

USB webcam:

```bash
python3 tests/live_cam2.py usb 25 640x480
```

Records a 25 s continuous clip and takes a photo into a temporary folder, and checks the frame
rate, the MP4's codec, size and length. Network camera also: the recording stream is copied (no
encoder), the pre-roll ring sees keyframes, and the camera's password does not show in the
process list. Webcam also: its formats, capture memory and encoder. Saves crops of the
top-left corner (where the time is) next to the files. A network camera serves several
clients, so that test runs next to the service (a Tapo allows 3, its app included); a webcam
can be held by a service that runs CAM-02 itself, then stop the service first. Keep it short
on a Pi Zero 2 W next to a recording CAM-01 and watch the temperature: see
[CAMERA-NOTES.md](../docs/CAMERA-NOTES.md#cam-02-network-camera-tapo-c212-on-the-pi-zero-2-w).

## Live tests (change the running camera for a few minutes)

They log in through `dev/api.sh`, which reads the web login from `/etc/picam/config.json`
with sudo and gives it to curl on stdin, so it never appears on screen or in `ps`.

```bash
bash tests/live_optics.sh
```

Sensor zoom with mirror on and off (checks that the zoomed picture is the requested part of
the full picture), then low light, manual exposure, back to auto, anti-flicker. Ends with zoom
reset and the DAY imaging profile.

```bash
bash tests/live_presets.sh
```

Every sensor mode: measured fps, CPU share of the service, temperature, throttle flags, plus
an 8-second recording in the 5 MP readout mode. Ends on 1920x1080 @10 fps, recording off.
It leaves that short test clip in the archive. Stop if `throttled` is not `0x0`.

## Native HTTPS (camera-free)

`python3 tests/test_https.py` uses temporary OpenSSL certificates, a separate port and camera stubs. It checks certificate verification, hostname validation, authentication, origin checks, plaintext rejection, and concurrent handshakes. No production configuration is read or changed.
