# Architecture

PiCam is one Python process (`app/picam.py`) started by systemd. It owns the camera, serves the
web page and the JSON API, and runs a few background threads. The browser does all drawing:
the Pi only sends the raw picture, a small telemetry stream and JSON.

## The big picture

```
                 OV5647 sensor
                      |
                 libcamera ISP  (Picamera2, two output streams)
                 /                       \
     main stream (YUV420)           lores stream (YUV420, small)
     timestamp burned in            |                    |
          |                    MJPEG encoder        motion loop (5 Hz, 1/4 scale)
     H.264 encoder                  |                    |
          |                    /stream.mjpg         motion level, bbox, zones
   CircularOutput2 (pre-roll)  /snapshot.jpg             |
          |                                          intel.py: tripwires, tamper,
   recordings/*.mp4                                  loiter, lights, heatmap, events
          |                                              |
   finalize thread: ffmpeg remux for rotation,      Telegram alerts (tg.py)
   seal into evidence.log (evidence.py)
```

Browser side:

```
index.html  ->  static/hud.js   (core: status, stream, archive, settings, motion zones, tracker)
            ->  static/hud2.js  (second deck: sensor, zoom, imaging, sentinel, forensics, evidence)
            <-  GET /api/status every few seconds, SSE /api/telemetry 4x a second
```

`hud.js` exposes `window.HUD` with shared helpers and a `HOOKS` object (`layout`, `tel`, `log`,
`status`, `frame`, `tab`, `lists`). `hud2.js` registers its functions on those hooks instead of
editing `hud.js`. New panels should do the same (`cam2.js` does, for the USB webcam panel).

## CAM-02: a USB webcam (`usbcam.py`)

```
 USB webcam --v4l2-ctl, 4 buffers--> MJPEG frames --> LiveFrames --> /stream2.mjpg, /snapshot2.jpg
                                              |      \--> pre-roll (pre_seconds)
                                              |       \-> motion thread (5 Hz, decoded at 1/8 size)
                                   FramePacer (constant fps)
                                              |
                         ffmpeg MJPEG -> H.264 (h264_v4l2m2m, else libx264) -> recordings/<name>.ts
                                              |
                         finished: stream copy to .mp4, then on_clip_ready (seal, Telegram)
```

Picamera2 is not used for the webcam. `v4l2-ctl` reads it with 4 buffers (ffmpeg's V4L2 input
asks for up to 256 and ran the Pi Zero out of memory, see [CAMERA-NOTES.md](CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w)),
and because webcams send MJPEG the live view costs almost no CPU. The main camera never opens
a USB camera (`Camera._boot` skips IDs with `/usb`). CAM-02 runs while `Camera.want_on` is true (the same CAM ON/OFF and
automation), records by the same `Camera.mode`, and its files go into the same folders with a
`_cam2` suffix, so archive, tape, retention, evidence and Telegram need no second code path.
A clip is written as MPEG-TS (playable after a power cut, needs no codec header up front) and
becomes an MP4 when it closes; `.ts` files left by a crash are finished at the next start.
Zones, tripwires, intel, zoom and imaging are CSI-camera only.

## Files in app/

| File | Responsibility | Talks to |
|---|---|---|
| `picam.py` | config, `Camera` class, recording, retention, health, HTTP `Handler`, `main()` | everything |
| `optics.py` | sensor-mode presets, fps limits, bitrate, imaging controls to libcamera controls, zoom crop maths | pure functions, no camera access |
| `intel.py` | `Intel.feed()` gets every motion sample and produces tripwire crossings, tamper, loiter, lights, heatmap, event index, reports | calls back into `picam.py` through `emit` and `thumb` |
| `evidence.py` | `Evidence.seal()`, `forget()`, `verify_chain()`, locks | files only |
| `frames.py` | YUV420 (Rec.709, limited range) to RGB for full-size photos, levels fix for preview pictures | pure functions |
| `tg.py` | Telegram Bot API calls, background send queue with retry | network |
| `automation.py` | schedule window and phone presence (raw ARP); calls `arm` / `disarm` on change | network (ARP) |
| `timelapse.py` | saves one frame every N seconds, builds the video after midnight | ffmpeg |
| `usbcam.py` | CAM-02: finds a UVC webcam, captures it with ffmpeg, motion, its clips and photos | ffmpeg, calls back into `picam.py` (`log_event`, `on_clip_ready`, motion alert) |

`optics.py`, `intel.py`, `evidence.py`, `tg.py` and `usbcam.py` do not import Picamera2, so they
can be tested without a camera (see `tests/`).

## Threads

| Thread | Where | What |
|---|---|---|
| HTTP workers | `ThreadingHTTPServer` | one per request; streams and SSE keep theirs open |
| `motion` | `Camera._motion_loop` | reads lores frames, motion level, starts/stops motion clips, rotates continuous segments, feeds `intel` |
| `finalize` | `Camera._finalize_loop` | after a clip closes: ffmpeg remux to add the rotation flag, thumbnail, seal, Telegram upload |
| `retention` | `retention_loop` | every 10 minutes: delete clips past age/size/free-space limits (locked ones stay) |
| `housekeeping` | `housekeeping_loop` | every 5 seconds: thermal governor, watchdog, deferred settings save, health checks, daily report |
| Telegram | `tg.Telegram` | sends queued alerts one by one |
| automation, timelapse | their modules | schedule/presence checks, frame capture |
| `usbcam-sup`, `usbcam`, `usbcam-motion`, `usbcam-fin` | `UsbCamera` | start/watch/restart the webcam's ffmpeg, read its frames, motion and clip state, MP4 + seal of finished clips |
| `usbcam-rec` | `usbcam.Clip` | one per open CAM-02 clip: feeds frames to its ffmpeg |

Only the `motion` thread calls Picamera2's capture functions. When something needs a
full-size frame of the recording stream (SNAP, `/snapshot.jpg`, Telegram photo), it calls
`Camera.grab_main()`, which queues a request; the motion loop adds `"main"` to its next
`capture_buffers()` call and hands the buffer back, and the caller converts it with
`frames.yuv420_to_image()`. Alerts raised inside the motion thread therefore send their photo
from a short-lived side thread (`_photo_alert`), never from the motion thread itself.

The `Camera` object is guarded by `Camera.lock` (an `RLock`). Anything that rebuilds the
pipeline (settings change, 5 MP still, self-heal) sets `Camera.busy` to `RECONF`, `STILL` or
`HEAL` while it works, so the page can show it and other actions wait.

## Start-up order (`main()`)

1. Load the event log, then picture settings (`settings.json`), and compute the effective
   rotation, mirror and bitrate (`apply_settings`).
2. Remove leftovers of an interrupted remux and empty clips from a power cut.
3. `recover_pending()`: clips that were recording when the service died get their rotation
   and seal now.
4. Start the camera if `boot_camera` is `"on"` or it was on before.
5. Start the background threads and the HTTP server.

On SIGTERM the server stops, the current clip is closed and finalised, and intel state is saved.

## Orientation (important)

The OV5647 gives wrong colours when it is flipped vertically in some modes
([CAMERA-NOTES.md](CAMERA-NOTES.md)). So:

- the sensor only ever flips horizontally (mirror);
- 90, 180 and 270 degree rotation is applied where the picture is used: CSS in the browser
  (from `status.display_rotation`), PIL for snapshots, an ffmpeg `-display_rotation` stream copy
  for clips, EXIF orientation for 5 MP stills;
- the burned-in timestamp is pre-rotated so it reads upright after display rotation;
- motion zones, tripwires and bounding boxes are stored in **stream** coordinates (before
  rotation). The browser converts with `toStream()` / `mapPt()` in `hud.js`.

## Data files (in `data_dir`, default /var/lib/picam)

| Path | Written by | Content |
|---|---|---|
| `recordings/*.mp4` | Camera | clips, named `YYYY-MM-DD_HH-MM-SS_<kind>.mp4` |
| `snapshots/*.jpg` | Camera | photos; `_5mp.jpg` = full-resolution still |
| `thumbs/` | Camera | small previews for the archive and event search |
| `timelapse/`, `timelapse_frames/` | timelapse.py | daily videos and the frames for today |
| `state.json` | picam.py | camera on/off and recording mode, restored on start |
| `settings.json` | picam.py | picture settings from the page: resolution, fps, rotation, mirror, quality, imaging, zoom |
| `features.json` (0600) | picam.py | Telegram (incl. the bot token), zones, schedule, presence, timelapse, intel |
| `eventlog.jsonl` | picam.py | the page's EVENT LOG, kept across restarts |
| `events.jsonl`, `intel_state.json`, `reports/` | intel.py | event index, counters and heatmap, saved reports |
| `evidence.log`, `evidence_locks.json` | evidence.py | hash chain and locked files |
| `pending.json` | Camera | clips not finalised yet (crash recovery) |
| `report_state.json` | picam.py | when the last daily report was sent |

State files are written to a temporary file first and then renamed, so a power cut leaves
either the old or the new version. `evidence.log` is only ever appended to.

## Where to change things

| I want to... | Look at |
|---|---|
| add a resolution or fps | `PRESETS`, `FPS_CHOICES` in `optics.py`; test with `tests/live_presets.sh` |
| add an imaging control | `IMAGING_DEFAULTS`, `IMAGING_RANGES` / `IMAGING_CHOICES`, `controls_for()` in `optics.py`; the panel in `hud2.js` reads `/api/capabilities` |
| add an API endpoint | `Handler.do_GET` / `do_POST` in `picam.py`; add it to `TOKEN_SCOPE` / `LOCAL_OPEN` only if other programs need it; document it in [API.md](API.md) |
| change motion sensitivity | config `motion_fraction`, `motion_pixel_threshold`; logic in `Camera._motion_loop` |
| add a detector | `Intel.feed()` in `intel.py`, report through `self.emit(kind, msg, alert)` |
| change Telegram texts | `intel_emit`, `on_motion_event`, `report_text` and the link/test routes in `picam.py` (texts are Arabic) |
| add a page panel | markup in `index.html`, code in `hud2.js` registered on `HUD.HOOKS`, styles at the end of `hud.css` |
