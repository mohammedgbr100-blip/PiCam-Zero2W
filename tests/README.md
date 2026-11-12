# Tests

Run everything from the repository folder **on the Pi**.

## Safe tests (do not touch the running camera)

```bash
python3 tests/test_units.py
```

Pure logic: `optics.py` (presets, imaging validation, zoom maths), `intel.py` (tripwire
crossings and counters, tamper, loiter, lights, heatmap, event index, report),
`evidence.py` (hash chain, tamper detection, locks). Uses a temporary folder.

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

## USB webcam (CAM-02)

```bash
python3 tests/live_usbcam.py 25 640x480
```

Finds the webcam, lists its formats, records a 25 s clip and takes a photo into a temporary
folder, and checks frame rate, capture memory, encoder, MP4 codec, size and length. Uses only
the webcam, so the service can keep running, unless the installed service runs CAM-02 itself
(then stop it first). Saves crops of the burned-in time next to the files. On a Pi Zero 2 W
stay at 640x480: see [CAMERA-NOTES.md](../docs/CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w).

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
