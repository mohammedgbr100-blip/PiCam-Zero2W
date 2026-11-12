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
editing `hud.js`. New panels should do the same (`cam2.js` does, for the CAM-02 panel and the
CAM-01 MAIN / CAM-02 MAIN / SWAP views, through `HOOKS.view` and `HOOKS.main`).

## CAM-02: a second camera (`cam2.py`, `cam2net.py`)

CAM-02 is a network camera over RTSP (the tested one: Tapo C212) or a USB webcam. Picamera2 is
not used for it. The main camera never opens a USB camera: `csi_camera_num()` picks the first
camera whose ID has no `/usb`, once per process (asking libcamera again before each start made
CAM OFF/ON fail with "Failed to register camera").

Network camera. Everything that runs all the time is cheap: the full stream is copied, not
decoded, and motion comes from the camera itself.

```
 stream1 (H.264, full size) --ffmpeg -c copy--> MPEG-TS --> TsFeed "record" --> TsRing (pre-roll from a keyframe)
                                                                  |--> TsClip --> recordings/<name>.ts
                                                                  |--> Pipe (ffmpeg, fragmented MP4) --> /stream2.mp4?s=record
                                                                  \--> one keyframe to JPEG --> photos, Telegram
 stream2 (H.264, 640x360), only while used --> TsFeed "live" --> Pipe (fragmented MP4) --> /stream2.mp4?s=live
                                                                  \--> Pipe (ffmpeg, MJPEG) --> LiveFrames --> /stream2.mjpg
 ONVIF (2020): EventWatcher, PullPoint IsMotion / IsPeople --> motion clips, alerts;  PTZ --> /api/cam2/ptz
```

A `TsFeed` is one RTSP connection however many use it (a Tapo allows only 3 local viewers, its
app included); every subscriber gets the chunks from the newest keyframe on, and one that falls
behind is cut off instead of holding the others up. The live view's quality (`live` in
`cam2.json`) chooses H.264 passed through to the browser's MediaSource (HIGH, MAX: about 3 % CPU)
or MJPEG made here (LOW, BALANCED: 15 to 30 %), and the MJPEG maker stops 15 s after its last
viewer. The camera's password reaches ffmpeg in a 0600 file (concat demuxer), never on the
command line, and is removed from error texts (`redact`).

USB webcam:

```
 USB webcam --v4l2-ctl, 4 buffers--> MJPEG frames --> LiveFrames --> /stream2.mjpg, /snapshot2.jpg
                                              |      \--> pre-roll (pre_seconds)
                                              |       \-> motion thread (5 Hz, decoded at 1/8 size)
                                   FramePacer (constant fps)
                                              |
                         ffmpeg MJPEG -> H.264 (h264_v4l2m2m, else libx264) -> recordings/<name>.ts
```

`v4l2-ctl` reads it with 4 buffers (ffmpeg's V4L2 input asks for up to 256 and ran the Pi Zero
out of memory, see [CAMERA-NOTES.md](CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w)).

Both kinds: by default CAM-02 runs while `Camera.want_on` is true (the same CAM ON/OFF and
automation) and records by the same `Camera.mode`; its own settings in `cam2.json` can give it
its own power and mode. Its files go into the same folders with a `_cam2` suffix, so archive,
tape, retention, evidence and Telegram need no second code path. A clip is written as MPEG-TS
(playable after a power cut, needs no codec header up front) and becomes an MP4 by stream copy
when it closes, then `on_clip_ready` seals it and sends it; `.ts` files left by a crash are
finished at the next start (`Cam2.recover`). Zones, tripwires, intel, zoom and imaging are
CSI-camera only.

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
| `cam2.py` | CAM-02: network camera or USB webcam; capture, live views, motion, its clips and photos, its own settings | ffmpeg, `v4l2-ctl`, calls back into `picam.py` (`log_event`, `on_clip_ready`, motion and person alerts) |
| `cam2net.py` | CAM-02 network parts: ONVIF (events, PTZ, profiles), H.264 SPS reading, the ffmpeg commands for MP4, MJPEG and photos | the camera over HTTP; pure functions otherwise |
| `storage.py` | storage policy: which camera files to delete (age, `max_gb`, `min_free_gb`), oldest first | pure functions |

`optics.py`, `intel.py`, `evidence.py`, `tg.py`, `storage.py`, `cam2.py` and `cam2net.py` do not
import Picamera2, so they can be tested without a camera (see `tests/`).

## Threads

| Thread | Where | What |
|---|---|---|
| HTTP workers | `ThreadingHTTPServer` | one per request; streams and SSE keep theirs open |
| `motion` | `Camera._motion_loop` | reads lores frames, motion level, starts/stops motion clips, rotates continuous segments, feeds `intel` |
| `finalize` | `Camera._finalize_loop` | after a clip closes: ffmpeg remux to add the rotation flag, thumbnail, seal, Telegram upload |
| `retention` | `retention_loop` | every 10 minutes: photos over `max_snapshot_gb`, then all camera files past the age, `max_gb` or free-space limits, oldest first (`storage.plan`; locked ones and the files being written stay) |
| `housekeeping` | `housekeeping_loop` | every 5 seconds: thermal governor, CAM-02 heat guard (`cam2_guard`), watchdog, deferred settings save, health checks, daily report |
| Telegram | `tg.Telegram` | sends queued alerts one by one |
| automation, timelapse | their modules | schedule/presence checks, frame capture |
| `cam2-sup`, `cam2-motion`, `cam2-fin` | `cam2.Cam2` | start/watch/restart the capture, motion and clip state (5 Hz), MP4 + seal of finished clips |
| `cam2`, `cam2-err` | `cam2.Cam2`, `cam2.Capture` | USB webcam: read its frames, and the capture's error output |
| `cam2-recording stream`, `cam2-live stream`, `cam2-pipe` | `cam2.TsFeed`, `cam2.Pipe` | network camera: read one RTSP stream; feed one viewer's or the MJPEG maker's ffmpeg |
| `cam2-mjpeg`, `cam2-probe` | `cam2.Cam2` | MJPEG frames from the small stream (only while watched), read the recording size once |
| `cam2-onvif` | `cam2net.EventWatcher` | network camera: ONVIF motion and person events |
| `cam2-rec` | `cam2.Clip` | USB webcam: one per open clip, feeds frames to its ffmpeg |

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
   and seal now; `CAM2.recover()` finishes CAM-02 `.ts` clips left the same way.
4. Start the camera if `boot_camera` is `"on"` or it was on before.
5. Start the background threads, CAM-02 (`CAM2.begin()`: it starts by itself when its power
   setting and the main camera say so) and the HTTP server.

On SIGTERM CAM-02 stops first (so the end of its capture is not taken for a fault), then the
server stops, the current clip is closed (its MP4 is complete) and intel state is saved. The
clip's rotation tag and seal are left to `recover_pending()` at the next start, so a long clip
cannot hold the stop past systemd's timeout.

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
| `recordings/*.mp4` | Camera, CAM-02 | clips, named `YYYY-MM-DD_HH-MM-SS_<kind>.mp4` (`_<kind>_cam2.mp4` for CAM-02; a `.ts` while it records) |
| `snapshots/*.jpg` | Camera, CAM-02 | photos; `_5mp.jpg` = full-resolution still, `_cam2.jpg` = CAM-02 |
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
| `cam2.json` | picam.py (CAM-02) | CAM-02's own settings from the page: live quality, rotation, mirror, mode, power, motion source |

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
| change CAM-02 (network camera, webcam) | `cam2.py` (`LIVE` qualities, `SETTINGS`, `DEFAULTS`), `cam2net.py` (ONVIF, ffmpeg commands), page code in `static/cam2.js`; check on the Pi with `tests/live_cam2.py` |
| change what is deleted when the card fills | `plan()` in `storage.py` (tested in `tests/test_units.py`), called by `retention_pass()` in `picam.py` |
