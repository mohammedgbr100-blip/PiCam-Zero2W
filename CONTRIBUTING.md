# Working on PiCam

This page is for anyone changing the code, including the original author months from now.

## Before you start

1. Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (10 minutes). It says which file does what
   and has a "where to change things" table.
2. If your change touches rotation, sensor modes or frame rates, read
   [docs/CAMERA-NOTES.md](docs/CAMERA-NOTES.md) first. The obvious approach (flip the sensor)
   produces a red picture.

## Edit, copy, test

There is no build step. You edit files, copy them to the Pi, and run the installer.

```bash
rsync -a --exclude .git --exclude _private ./ user@pi:~/picam-src/
```

```bash
ssh user@pi 'cd ~/picam-src && sudo ./install.sh'
```

Editing on Windows: keep line endings LF. `.gitattributes` makes Git do this; if you copy
files by hand, a CRLF in `install.sh` or `picamctl` breaks them (`bad interpreter`).
Windows also drops the executable bit: Git keeps it for the scripts already in the repository;
for a new script run `git update-index --chmod=+x path/to/script`, and after copying files
without Git run `chmod +x install.sh system/picamctl system/picam-precheck tests/*.sh dev/*.sh`.

Never commit camera output, real configs or anything from a real installation:
`.gitignore` blocks recordings, photos, runtime JSON/logs, configs, keys and `_private/`,
but check `git status` before every commit anyway.

## Tests

All tests run **on the Pi** (they need Picamera2, numpy, PIL). See [tests/README.md](tests/README.md).

| Test | Touches the live camera? | When |
|---|---|---|
| `python3 tests/test_units.py` | no | every change to optics, intel, evidence |
| `python3 tests/test_tg.py` | no (fake network) | changes to tg.py |
| `bash tests/stage_http.sh` | no: own copy on port 9100, temporary data, camera never started | every change to picam.py or the API |
| `bash tests/live_optics.sh` | **yes** (zoom, mirror, imaging) | changes to zoom or imaging |
| `bash tests/live_presets.sh` | **yes** (every mode, short recording) | changes to presets or fps limits |

The live tests change the running camera's settings for a few minutes and put them back at the end.

To try the web page without typing the password into a test browser, see `dev/authproxy.py`.

## Rules the code follows

- **No fake data in the page.** Every number, graph and label comes from the Pi. If a value is
  unknown, show `---` or `N/C`, never a made-up one.
- **The browser draws, the Pi streams.** Overlays, filters, night-vision look, heatmap drawing,
  tracker boxes: all in `hud.js` / `hud2.js`. The Pi sends the untouched picture plus JSON.
- **Page text is English, upper case, left-to-right.** Telegram messages are Arabic (they are
  for the owner); keep them together with the code that sends them.
- **Stable API contract.** Keys in `/api/status` up to `time`, and in telemetry up to `fps`, are
  used by other programs. Add new keys after them; do not rename or remove old ones.
- **Never lose data on a crash.** State files are written to `.tmp` and renamed. Clips being
  recorded are listed in `pending.json` and finished on the next start.
- **Secrets stay secret.** The config (password, token hashes) is mode 640; `features.json`
  (Telegram token) is 600. Never log the password or bot token, never put them in a URL.
- **No automatic reboots.** PiCam restarts its own pipeline or its own service, never the Pi.
- Coordinates for zones, tripwires and boxes are 0..1 in the **stream** image (before display
  rotation). Convert in the browser.

## Style

- Python: standard library + numpy + PIL + Picamera2 only. 4-space indent, lines up to ~120.
  Short comments that say *why*, not what.
- JavaScript: plain browser JS, no framework, no bundler. New features go into `hud2.js` (or a
  new file) and register on `HUD.HOOKS` instead of growing `hud.js`.
- CSS: the HUD look is 1px lines, chamfered corners, monospace fonts, no rounded corners or soft
  shadows. Colours are the variables at the top of `hud.css`.

## Releasing

1. Bump `VERSION` in `app/picam.py`.
2. Add an entry to [CHANGELOG.md](CHANGELOG.md).
3. Run the unit and HTTP tests on the Pi.
4. Tag: `git tag v2.1 && git push --tags`.
