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
| `port` | `9000` | HTTP port |
| `user` | `"admin"` | web login name |
| `password` | `""` | web password. Empty = only programs on the Pi can use the API. Change with `sudo picamctl passwd` |
| `localhost_read` | `true` | programs on the Pi may read status and other metadata without logging in; `false`: they must log in like everyone. Never more than metadata (before 2.2 a missing key meant full trust; install.sh now writes the key). |
| `api_tokens` | `[]` | `[{"name", "sha256", "scopes"}]`, see [API.md](API.md#token-scopes) |

### Storage

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `"/var/lib/picam"` | recordings, photos and state files |
| `retention_days` | `7` | delete clips older than this |
| `max_gb` | `25` | keep the recordings folder under this size (oldest go first) |
| `min_free_gb` | `3` | keep at least this much free disk space; below it new photos are refused (507) |
| `max_snapshot_gb` | `2` | size cap for photos (oldest unlocked go first), so photos never push recordings out |
| `snapshot_min_interval` | `2` | seconds between saved photos (SNAP, 5MP, API); faster requests get 429 |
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
| `boot_camera` | `"last"` | `"last"`: restore on/off from before. `"on"`: always start the camera with the service |

### Performance and heat

| Key | Default | Meaning |
|---|---|---|
| `thermal_hot` | `78` | CPU °C at which the governor starts lowering the frame rate |
| `thermal_cool` | `70` | CPU °C below which it raises it again |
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

## features.json (from the web page)

Holds the Telegram bot token, so it is created with mode 0600. Sections: `telegram`, `zones`
(16x12 grid of watched cells), `schedule` (`start`/`end` "HH:MM"), `presence` (phone MAC
addresses, `away_minutes`), `auto` (`disarm_action`: `keep_recording` = default since 2.2, alerts pause while someone is home and recording continues; `camera_off`; `live_only`), `timelapse` (`interval` seconds) and
`intel` (tripwires, loiter, tamper, lights log, daily report time). Defaults: `FEATURE_DEFAULTS`
in `picam.py` and `DEFAULTS` in `intel.py`.
