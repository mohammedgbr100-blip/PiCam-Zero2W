# HTTP API

Base URL: `http://<pi>:9000` or `https://<certificate-host>:9000` when native TLS is enabled (see [HTTPS](HTTPS.md)). Requests and answers are JSON unless noted. Errors come back as
`{"error": "text"}` with a 4xx/5xx status. All routes are in `Handler.do_GET` / `do_POST` in
[app/picam.py](../app/picam.py).

## Who may call what

The server checks, in this order:

1. **Bearer token** (`Authorization: Bearer <token>`): only the routes in `Handler.TOKEN_SCOPE`,
   and only if the token has that scope. Everything else answers 403.
2. **Localhost**: programs on the Pi may `GET`/`HEAD` the metadata routes in `Handler.LOCAL_OPEN`
   without logging in (`localhost_read`, true when missing since 2.2; before 2.2 a missing key
   meant full trust). Those routes are marked *local* below; nothing else is ever granted by address.
3. **Basic auth** with the web account (`user` / `password` in the config): everything.
   8 wrong passwords from one address within 5 minutes: that address gets 429 until the oldest
   of them is 5 minutes old.

At most 48 connections are served at once, 16 per address; more are closed at once. The request
line and headers must arrive within 15 s, and header lines are limited to 8 KB (431 otherwise).

Every `POST` that is not made with a token must have `Content-Type: application/json`, and must
not come from another site (`Origin` must match `Host`, `Sec-Fetch-Site` must not be
`cross-site`). This blocks other web pages from sending commands through your browser.

### Token scopes

| Scope | Routes |
|---|---|
| `read` | `GET /api/status`, `/api/settings`, `/api/events`, `/api/telemetry`, `HEAD /api/status` |
| `arm` | `POST /api/camera`, `/api/mode` |
| `snapshot` | `POST /api/snapshot` |

To add a token, put its SHA-256 (never the token itself) into the config:

```bash
TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))'); echo "$TOKEN"
```

```bash
printf %s "$TOKEN" | sha256sum
```

```json
"api_tokens": [{"name": "my-bridge", "sha256": "<hex from above>", "scopes": ["read", "arm"]}]
```

Then `sudo systemctl restart picam`.

## Pages, pictures, streams

| Method, path | Auth | Answer |
|---|---|---|
| `GET /` | login | the web page |
| `GET /static/<file>` | login | CSS, JS, fonts (cached for a year; the page adds `?v=` on change) |
| `GET /stream.mjpg` | login | live MJPEG stream (max 8 viewers, both cameras together) |
| `GET /snapshot.jpg` | login | current frame of the recording stream (full video size, timestamp, upright); `?src=preview` for the small preview frame; 503 when the camera is off |
| `GET /stream2.mjpg` | login | CAM-02 live MJPEG (a webcam's own frames; a network camera makes them from its small stream only while this or `/snapshot2.jpg?src=live` is asked for, and stops 15 s after); 503 when it is off |
| `GET /stream2.mp4?s=record\|live` | login | CAM-02 network camera: its own H.264 passed through as fragmented MP4 for MediaSource (`record` = full stream, shared with the recording; `live` = small stream). Max 3 at once; 503 `{error}` when off or full |
| `GET /snapshot2.jpg` | login | CAM-02's current picture, upright (a network camera: full size from the recording stream with the camera's own time; a webcam: time burned in); `?src=live` for the live frame as it is (no re-encoding, what the page's panel polls); 503 when it is off |
| `GET /files/<recordings\|snapshots\|timelapse\|thumbs>/<name>` | login | the file; add `?dl=1` to download. Supports `Range` |
| `HEAD` on the stream or telemetry | as GET | 200 with no body (never starts a stream) |

## Read

| Path | Auth | Answer |
|---|---|---|
| `/api/status` | token read, local | camera state, recording, disk, CPU temperature, Wi-Fi, fps, version, preset, rotation, zoom, power flags. Keys up to `time` are the stable contract; keys after it were added in 2.0. `cam2` (added in 2.2): the second camera, `{enabled, source, on, seen, device, name, format, size, fps_set, fps, live_fps, record, recording, recording_file, recording_seconds, motion, motion_level, last_motion, encoder, timestamp, bitrate_mbps, error, rec_error}`; for a network camera also `settings, power_on, mode, live_modes, rec_size, codec, kbps, live_kbps, mjpeg_on, viewers, max_viewers, events, person, camera_motion, ptz, link_age_s` |
| `/api/telemetry` | token read, local | Server-Sent Events, 4 per second: `t, on, mode, rec, rec_ms, rec_kind, lvl, trig, moving, event, event_s, bbox, cell, fps` (stable), then `busy, sen, zoom, gov, tamper, lit, tw, cam2` (`cam2`: `{on, rec, rec_ms, rec_kind, lvl, moving, event, fps, person, kbps, link}`). Also `event: log` messages for the event log. Max 6 clients |
| `/api/events` | token read, local | last 50 event-log lines `{seq, t, kind, msg}` |
| `/api/settings` | token read, local | `{current: {...}, options: {...}}` picture settings and allowed values |
| `/api/capabilities` | local | presets with real fps limits, imaging ranges and profiles, zoom limits, still size |
| `/api/imaging` | local | current imaging settings and the live sensor readback |
| `/api/intel` | local | tripwires and detector config, counters and state |
| `/api/intel/events?since=<unix>&limit=<n>` | login | event index records, newest last |
| `/api/heatmap` | local | today's motion heatmap (32x24) |
| `/api/report?day=YYYY-MM-DD` | local | daily report (today if no day) |
| `/api/evidence` | local | hash-chain summary: records, head hash, locked files |
| `/api/recordings` | login | clips: name, size, mtime, start, dur, sha, locked, thumb |
| `/api/snapshots` | login | photos: same plus `full` for 5 MP stills |
| `/api/timelapses` | login | timelapse videos |
| `/api/features` | login | Telegram (token hidden), zones, schedule, presence, timelapse |

## Actions (POST, JSON body)

| Path | Auth | Body | Does |
|---|---|---|---|
| `/api/camera` | token arm | `{"on": true}` or `{"on": false}` (a real boolean, else 400) | camera on/off. OFF is a hold: schedule, presence and `boot_camera: "on"` never switch the camera on again until an explicit ON; `camera_held_off` in the status shows it |
| `/api/mode` | token arm | `{"mode": "off\|motion\|continuous"}` | recording mode |
| `/api/snapshot` | token snapshot | `{}`, or `{"cam": 2}` for CAM-02 | save a photo, returns `{"saved": name}` (`<time>_cam2.jpg` for CAM-02; full size from a network camera). 429 within `snapshot_min_interval` of the last photo (one limit for both cameras), 507 when free space is below `min_free_gb`, 409 when that camera is off |
| `/api/cam2/settings` | login | any of `live` (LOW/BALANCED/HIGH/MAX), `rotation`, `mirror`, `mode` (follow/off/motion/continuous), `power` (follow/on/off), `motion` (camera/pixels) | CAM-02's own settings, applied at once, saved in `<data_dir>/cam2.json`; `GET` returns them with the live modes |
| `/api/cam2/ptz` | login | `{"move": "left\|right\|up\|down", "ms": 400}`, `{"stop": true}`, `{"presets": true}`, `{"preset": token}` | pan/tilt over ONVIF; a move stops by itself after `ms` |
| `/api/still` | login | `{}` | full 5 MP photo; the video pauses about 4 s. 409 if busy or off; 429 / 507 as for snapshots |
| `/api/settings` | login | any of `resolution, fps, rotation, mirror, quality, preview, imaging, ptz` | partial update; restarts the camera only when one of the first six changes (`RESTART_KEYS`) |
| `/api/imaging` | login | imaging keys, or `{"preset": "STARLIGHT"}` | live, no restart |
| `/api/ptz` | login | `{"zoom": 2.5, "x": 0.3, "y": 0.6}` or `{"reset": true}` | sensor zoom, centre in 0..1 stream coordinates |
| `/api/delete` | login | `{"type": "recordings", "name": "..."}` | delete a file (423 if locked, 409 if recording) |
| `/api/lock` | login | `{"type": "recordings", "name": "...", "locked": true}` | evidence lock |
| `/api/evidence/verify` | login | `{}` or `{"name": "...", "type": "recordings"}` | check the chain, and optionally one file |
| `/api/intel` | login | `{"tripwires": [...], "loiter_s": 60, "tamper": {...}, "lights_log": true, "report": {...}}` | detector config |
| `/api/intel/reset` | login | `{"what": "counters\|heatmap\|tamper"}` | reset |
| `/api/report/send` | login | `{}` | send today's report to Telegram now |
| `/api/features` | login | parts of `telegram, zones, schedule, presence, auto, timelapse` | feature config |
| `/api/telegram/link` | login | `{"token": "<bot token>"}` | find the chat that messaged the bot, save, send a confirmation |
| `/api/telegram/test` | login | `{}` | send a test text and photo |
| `/api/presence/this` | login | `{"name": "PHONE"}` | add the calling device (by its MAC on the LAN) as a presence device |
| `/api/timelapse/build` | login | `{}` | build today's timelapse now (202) |

Tripwire format: `{"name": "DOOR", "a": [x, y], "b": [x, y], "alert": "both|in|out|none"}`,
points in 0..1 stream coordinates (x right, y down, before display rotation), at most 4.
"IN" means moving from the right-hand side of the line (looking from A towards B) to the
left-hand side; "OUT" is the opposite. Swap A and B to swap the meaning.

## Examples

```bash
curl -u admin:PASSWORD http://pi:9000/api/status
```

```bash
curl -u admin:PASSWORD -H 'Content-Type: application/json' -d '{"mode":"motion"}' http://pi:9000/api/mode
```

```bash
curl -N -H "Authorization: Bearer $TOKEN" http://pi:9000/api/telemetry
```
