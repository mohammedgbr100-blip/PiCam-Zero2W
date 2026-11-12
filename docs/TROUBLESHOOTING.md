# Troubleshooting

Start with these two:

```bash
systemctl status picam
```

```bash
journalctl -u picam -n 100 --no-pager
```

| Symptom | Likely cause | What to do |
|---|---|---|
| Page asks for a password you do not know | first-run password was lost | `sudo picamctl passwd` |
| `429 too many failed logins` | 8 wrong passwords from your address | wait 5 minutes |
| `429 one photo every 2 s` / `507 disk almost full` | photos are rate-limited and refused when free space is below `min_free_gb` | wait, or free space |
| Picture is red or pink | vertical flip at the sensor (see [CAMERA-NOTES.md](CAMERA-NOTES.md)) | use rotation in the page, not `vflip`/custom transforms in code |
| Camera shows OFFLINE, log says `Camera __init__ sequence did not complete` or `Device or resource busy` | another program has the camera (e.g. `rpicam-vid`) | stop that program; PiCam's watchdog retries by itself |
| Service crashes at start with SIGILL / SIGSEGV | bad page cache from the SD card | `picam-precheck` handles it; check `journalctl -t picam-precheck`, replace the card if it repeats |
| A mode is refused: `this mode tops out at N fps` | fps above the mode's limit or `max_pixel_rate` | pick a lower fps |
| Frame rate drops by itself, event log shows `THERMAL` | CPU above `thermal_hot` | improve cooling; it goes back up below `thermal_cool` |
| Telegram under-voltage alert, `power_dipped: true` in the status | under-voltage | use a better 5 V supply and cable |
| Clips play sideways in some players | player ignores the rotation flag | use a player that honours it (browsers, VLC, mpv) |
| Telegram alerts arrive late | network was down | normal: they are queued (texts/photos 30 min, clips 6 h) |
| Old clips show `UNSEALED` | made before 2.0 | nothing to do; sealing starts with 2.0 |
| Evidence check shows `RESEALED` | a file was sealed a second time with different content (the original was replaced) | treat the earlier copy as lost; the ledger keeps both hashes |
| No CAM-02 panel on the page | no USB webcam found, or the main camera is off (CAM-02 follows its switch) | `ls -l /dev/v4l/by-id/` should list the webcam; `status.cam2.error` says why |
| CAM-02 `FAULT: ... Device or resource busy` | another program streams from the webcam | stop it; PiCam retries by itself |
| CAM-02 `v4l2-ctl is missing` | `v4l-utils` not installed | `sudo apt install v4l-utils` |
| CAM-02 picture freezes or the Pi resets when it starts | the webcam draws too much from the Pi's USB port, or the size is too big for the Pi | use a powered USB hub or a better 5 V supply; keep 640x480 on a Pi Zero 2 W |
| `THERMAL` in the event log once CAM-02 records | 1280x720 webcam recording is about one CPU core on a Pi Zero 2 W | `usb_camera` back to 640x480 ([CAMERA-NOTES.md](CAMERA-NOTES.md#cam-02-usb-webcam-on-the-pi-zero-2-w)) |
| CAM-02 live but no clips, `REC: recording does not start` | this ffmpeg cannot encode (no `h264_v4l2m2m` and no `libx264`) | `journalctl -u picam -g "usb clip"` shows ffmpeg's message |
| A `..._cam2.ts` file stays in `recordings/` | its MP4 conversion failed (logged as `usb clip`) | play it with VLC or mpv; PiCam tries again at the next start, and retention deletes it after `retention_days` |

Checking the webcam by hand (stop PiCam first so it does not hold it):

```bash
sudo systemctl stop picam
```

```bash
ffmpeg -hide_banner -f v4l2 -list_formats all -i /dev/v4l/by-id/$(ls /dev/v4l/by-id | grep index0 | head -1)
```

```bash
sudo systemctl start picam
```
| Evidence check shows `MODIFIED`, `MISSING` or `ok: false` | a file or `evidence.log` was changed or removed outside PiCam | the `broken` field names the first bad record |
| `picamctl` says `run with sudo` | the config is only readable by root and the service | use `sudo` |

Diagnostics on the Pi:

```bash
vcgencmd get_throttled
```

```bash
picamctl status
```

```bash
rpicam-hello --list-cameras
```

(stop PiCam first for the last one: `sudo systemctl stop picam`)
