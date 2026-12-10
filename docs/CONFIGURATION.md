# Configuration

PiCam has three layers of settings. Knowing which is which saves a lot of searching.

| Layer | File | Changed from | Holds |
|---|---|---|---|
| System config | `/etc/picam/config.json` (root:picam, 640) | `sudo picamctl config KEY VALUE` or an editor, then restart | port, login, data folder, limits, tokens |
| Picture settings | `<data_dir>/settings.json` | the web page (OPTICS, IMAGING, zoom) | resolution, fps, rotation, mirror, quality, imaging, zoom |
| Features | `<data_dir>/features.json` (0600) | the web page (ALERTS, SENTINEL, ...) | Telegram, zones, schedule, presence, timelapse, detectors |

Missing keys fall back to the defaults in `DEFAULTS` ([app/picam.py](../app/picam.py)),
`optics.IMAGING_DEFAULTS` and `intel.DEFAULTS`. A starting point is in
[config.example.json](../config.example.json).

The config can also be loaded from another path with the `PICAM_CONFIG` environment variable
(the HTTP tests use this).

## /etc/picam/config.json

### Access

| Key | Default | Meaning |
|---|---|---|
| `port` | `9000` | HTTP or HTTPS port (only one protocol per listener) |
| `tls_enabled` | `false` | Enable native HTTPS; invalid certificates prevent startup |
| `tls_cert` | `""` | Absolute PEM server certificate/full-chain path |
| `tls_key` | `""` | Absolute PEM private-key path, readable by service only |
| `tls_host` | `"localhost"` | DNS name or IPv4 address in certificate SAN, used by local CLI |
| `tls_ca` | `""` | Absolute CA certificate path for local CLI; empty uses system trust store |
| `user` | `"admin"` | web login name |
| `password` | `""` | web password. Empty = nobody can log in (the page and every action are refused); programs on the Pi can still read metadata (`localhost_read`) and API tokens keep their scopes. install.sh sets a random one. Change with `sudo picamctl passwd` |
| `localhost_read` | `true` | programs on the Pi may read status and other metadata without logging in; `false`: they must log in like everyone. Never more than metadata (before 2.2 a missing key meant full trust; install.sh now writes the key). |
| `api_tokens` | `[]` | `[{"name", "sha256", "scopes"}]`, see [API.md](API.md#token-scopes) |

### Storage

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `"/var/lib/picam"` | recordings, photos and state files |
| `retention_days` | `7` | also delete camera files older than this; `0` = no age limit (keep everything until `max_gb`, like a video recorder) |
| `max_gb` | `25` | all camera files together (both cameras' clips, photos, timelapse) stay under this size: the oldest go first, whatever their kind |
| `min_free_gb` | `3` | keep at least this much free disk space (oldest camera files go first); below it new photos are refused (507) |
| `max_snapshot_gb` | `2` | size cap for photos (oldest unlocked go first). Photos count towards `max_gb`, but a flood of photos can never take more than this from the recordings |
| `snapshot_min_interval` | `2` | seconds between saved photos (SNAP, 5MP, API, both cameras together); faster requests get 429 |

Loop recording, e.g. 40 GB and no age limit: `sudo picamctl config max_gb 40`, then
`sudo picamctl config retention_days 0`. In this mode reaching `max_gb` is the normal loop and
sends no alert; the `DISK FULL` event and the Telegram space alert come only when files go early:
before `retention_days` (with an age limit), or because free space is below `min_free_gb`.
The rules are in [app/storage.py](../app/storage.py) and `retention_pass()` in [app/picam.py](../app/picam.py).
| `segment_minutes` | `10` | length of continuous-recording files |

Locked evidence files are never deleted by retention.

### Recording and motion

| Key | Default | Meaning |
|---|---|---|
| `pre_seconds` | `5` | video kept from before the motion started |
| `post_seconds` | `10` | keep recording this long after motion stops |
| `motion_pixel_threshold` | `25` | brightness change (0-255) for a pixel to count as changed |
| `motion_fraction` | `0.012` | share of watched pixels that must change to trigger (1.2 %) |
| `timestamp` | `true` | burn date and time into recordings |
| `timestamp_live` | `false` | also burn it into the live stream (the page already shows a clock; snapshots get a stamp anyway) |
| `boot_camera` | `"last"` | `"last"`: restore on/off from before. `"on"`: always start the camera with the service, except when its owner switched it off by hand (the hold stays until an explicit ON) |

### Second camera (CAM-02)

`cam2` is an object with any of the keys below, or `false` to switch CAM-02 off (the older name
`usb_camera` is still read when `cam2` is missing). A network camera is set up with
`sudo picamctl camera2` (asks for the address, the camera account and a name; the password is
typed without echo and stored only in this file, which root and the service can read).
`"enabled": false` inside `cam2` switches it off and keeps the login; for a pause from the
page use CAM-02's own power switch instead.

By default CAM-02 follows the main camera's on/off switch and recording mode; the page can
give it its own (see [`cam2.json`](#cam2json-from-the-web-page) below). It uses the
`pre_seconds`, `post_seconds`, `segment_minutes`, `motion_*` and `timestamp` keys above.
Code: [app/cam2.py](../app/cam2.py), network parts in [app/cam2net.py](../app/cam2net.py).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | use the camera whenever there is one |
| `source` | `"auto"` | `"rtsp"` (network camera), `"usb"` (webcam), or auto: `rtsp` when `host` is set |
| `name` | `""` | shown on the page; default the webcam's own name or `RTSP <host>` |
| `record` | `true` | `false`: live view and photos only |
| `motion` | `true` | detect motion on CAM-02 at all (starts its clips in MOTION mode, sends its alerts); which detector is a page setting |
| `live_fps` | `5` | frames a second the small CAM-02 panel fetches when it shows single pictures |

Network camera (RTSP):

| Key | Default | Meaning |
|---|---|---|
| `host` | `""` | the camera's address; give it a fixed one in the router (DHCP reservation) |
| `port` | `554` | RTSP port |
| `user`, `password` | `""` | the camera account (Tapo app: Advanced Settings > Camera Account), not the cloud login |
| `record_stream` | `"stream1"` | full stream: recordings (copied as it is) and the MAX live view (Tapo C212: 2304x1296 @15) |
| `live_stream` | `"stream2"` | small stream: HIGH, BALANCED and LOW live views, pixel motion (Tapo: 640x360 @15) |
| `onvif_port` | `2020` | ONVIF for motion and person events and pan/tilt (Tapo: 2020) |
| `fps` | `5` | frame rate of MJPEG made here from the small stream (BALANCED); recordings keep the camera's own rate |

A Tapo allows 3 local viewers at once, its own app included, so PiCam keeps one connection per
stream however many use it and allows at most 3 H.264 viewers on the page. Measured load on a
Pi Zero 2 W: [CAMERA-NOTES.md](CAMERA-NOTES.md#cam-02-network-camera-tapo-c212-on-the-pi-zero-2-w).

USB webcam:

| Key | Default | Meaning |
|---|---|---|
| `device` | `"auto"` | the first UVC camera found, or a path such as `/dev/video1` or `/dev/v4l/by-id/usb-...-video-index0` |
| `width`, `height` | `640`, `480` | size asked from the webcam; if it does not offer it, the largest size that fits. On a Pi Zero 2 W keep 640x480: see [CAMERA-NOTES.md](CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w) |
| `fps` | `10` | frame rate of the live view and the clips (1-30) |
| `format` | `"auto"` | `"mjpeg"` (passed through, almost no CPU), `"yuyv"` (raw, compressed on the Pi, kept at 640x480 or less), or auto: MJPEG when offered |
| `encoder` | `"auto"` | `"h264_v4l2m2m"` (hardware), `"libx264"` (CPU), or auto: hardware, and CPU if a clip fails to start |
| `bitrate` | `1500000` | H.264 bitrate of the clips |

A webcam needs `v4l-utils` (`sudo apt install v4l-utils`): it is read with `v4l2-ctl`. On the
Pi Zero 2 W the webcam reset the Pi during tests (it draws its power from the Pi's USB port):
use a powered USB hub, or a network camera.

Measured with a Logitech C922: MJPEG frames are about 66 KB at 640x480 and 178 KB at 1280x720,
so the panel at 5 fps needs about 2.6 Mbps of Wi-Fi at 640x480 (7 Mbps at 1280x720) and the
full stream at 10 fps twice that. Lower `live_fps` if the page stutters.

### Performance and heat

| Key | Default | Meaning |
|---|---|---|
| `thermal_hot` | `78` | CPU °C at which the governor starts lowering the frame rate |
| `thermal_cool` | `70` | CPU °C below which it raises it again |
| `cam2_guard_c` | `76.5` | CPU °C at which CAM-02 is switched off (its power setting, no restart), so the governor need not slow CAM-01; also on an active governor or under-voltage. Never switched back on by itself. `0` = no guard |
| `max_pixel_rate` | *(none)* | optional cap in pixels per second (width × height × fps). Lowers the fps offered for each mode, e.g. `21000000` on a weak power supply |

### Legacy keys

These came from 1.x and are still read, but the web page settings win:

| Key | Now |
|---|---|
| `width`, `height`, `fps` | only used to pick the first resolution when no `settings.json` exists |
| `hflip` | starting value of mirror |
| `vflip` | adds 180° to the rotation and flips the mirror (old installs used it to turn the picture) |
| `bitrate`, `live_width`, `live_height` | computed from the preset and quality; values in the file are overwritten |

## settings.json (from the web page)

```json
{
  "resolution": "1920x1080", "fps": 10, "rotation": 180, "mirror": false, "quality": "standard",
  "imaging": {"exposure": "auto", "lowlight": 1, "flicker": "off", "...": "..."},
  "ptz": {"zoom": 1.0, "x": 0.5, "y": 0.5}
}
```

| Key | Values |
|---|---|
| `resolution` | `640x480` (≤40 fps), `1280x960` (≤30), `1920x1080` (≤30, centre crop, 41 % of the sensor), `1920x1080w` (≤15, 16:9 from 5 MP, 75 %), `1440x1080` (≤15, full view from 5 MP), `1600x1200` (≤15, full view from 5 MP, largest the encoder accepts) |
| `fps` | 5, 10, 15, 20, 25, 30, 40 (up to the mode's limit) |
| `rotation` | 0, 90, 180, 270 (clockwise) |
| `quality` | `standard`, `high`, `max`, `ultra` (0.08 / 0.13 / 0.20 / 0.35 bits per pixel per frame, 0.8 to 12 Mbps). This is the encoder's ceiling; real files are smaller |
| `preview` | `standard` (640x480 for 4:3 modes, MJPEG MEDIUM) or `hq` (960x720, MJPEG HIGH, about 2 Mbps per viewer). Only the live view; recordings and SNAP photos are full size either way |
| `imaging` | see `IMAGING_DEFAULTS` and `IMAGING_RANGES` in [app/optics.py](../app/optics.py) |

A broken or outdated file is repaired on start: what can be kept is kept, the rest goes back to defaults.

## cam2.json (from the web page)

CAM-02's own settings, from the CAM-02 panel (`POST /api/cam2/settings`), independent of CAM-01's:

```json
{"live": "MAX", "rotation": 0, "mirror": false, "mode": "follow", "power": "follow", "motion": "camera"}
```

| Key | Values |
|---|---|
| `live` | live view of a network camera, see below |
| `rotation` | 0, 90, 180, 270 (clockwise): shown by the page, tagged on clips, applied to photos |
| `mirror` | `true` / `false` |
| `mode` | recording mode: `follow` (CAM-01's), or `off`, `motion`, `continuous` |
| `power` | `follow` (CAM-01's switch), or `on`, `off` |
| `motion` | network camera: `camera` (its own motion and person detection over ONVIF, almost no CPU) or `pixels` (picture difference here, needs MJPEG all the time). A webcam always uses `pixels` |

| `live` | What the browser gets | CPU on a Pi Zero 2 W |
|---|---|---|
| `LOW` | MJPEG 640x360 @2 | about 15 % |
| `BALANCED` | MJPEG 640x360 @5 | about 30 % |
| `HIGH` | the camera's own H.264 640x360 @15 | about 3 % |
| `MAX` | the camera's own H.264 2304x1296 @15 (the recording stream) | about 3 % |

H.264 needs MediaSource in the browser (ManagedMediaSource on iPhone); without it the page
falls back to MJPEG. MJPEG is made only while someone watches it, and stops 15 s after.

## features.json (from the web page)

Holds the Telegram bot token, so it is created with mode 0600. Sections: `telegram`, `zones`
(16x12 grid of watched cells), `schedule` (`start`/`end` "HH:MM"), `presence` (phone MAC
addresses, `away_minutes`), `auto` (`disarm_action`: `keep_recording` = default since 2.2, alerts pause while someone is home and recording continues; `camera_off`; `live_only`), `timelapse` (`interval` seconds) and
`intel` (tripwires, loiter, tamper, lights log, daily report time). Defaults: `FEATURE_DEFAULTS`
in `picam.py` and `DEFAULTS` in `intel.py`.
