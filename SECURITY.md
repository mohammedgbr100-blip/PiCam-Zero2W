# Security

## Supported versions

Security fixes go into the latest release only (2.2.x). Update with `git pull` and
`sudo ./install.sh`.

## Threat model

PiCam is meant for a home or small-office network that you control. It protects the recordings
and the camera against other devices on that network and against web pages in your browser;
it does not try to resist someone who already has root on the Pi.

- By default the web server speaks **plain HTTP** with one account (Basic auth). Anyone who can
  watch unencrypted network traffic can read the login and pictures. Native HTTPS is available
  from 2.2.4 with a certificate trusted by clients ([setup](docs/HTTPS.md)); when enabled,
  the configured port accepts TLS only (minimum TLS 1.2), and invalid TLS configuration is fatal.
  It does not encrypt the separate RTSP/ONVIF camera connection. Do not expose port 9000 to the
  internet; use a VPN (for example WireGuard or Tailscale) to watch from outside.
- Do not put a reverse proxy (`tailscale serve`, nginx, an SSH port forward) on the Pi in front
  of PiCam without setting `"localhost_read": false`: through a proxy every visitor looks like a
  program on the Pi.
- Phone presence (auto-arm) can be faked by anyone on the Wi-Fi. With the default disarm action
  `keep_recording` a faked phone can only pause alerts, never stop the recording. When the pause
  starts it is announced on Telegram with the name of the device that was seen, so an owner who
  is away can spot a fake then. A fake that takes over just as the real phone leaves (the pause
  already set while the owner was home) sends no new message: the pause then shows only on the
  page (ALERTS PAUSED). Alerts for a camera that is moved or covered go out during a pause, and
  any explicit choice on the page (a mode button, the active one too) ends it.
- A camera its owner switched off by hand (page, `picamctl off`, an API client) is held off:
  schedule, presence and `boot_camera` never switch it on again until an explicit ON. Every OFF
  of a running camera is announced on Telegram with who did it (the page or an API token).
- The evidence ledger (SHA-256 hash chain, append-only) shows changes made through the web
  login or by other users; root on the Pi can rewrite it. The chain has no key: the PiCam service
  account (a compromised PiCam process, say) can append records that link correctly. While the
  service runs, verification reports them (the ledger no longer ends where the service wrote it);
  after a restart they verify. The full head hash in the daily Telegram report is the outside
  record to compare against.

What is protected, and how, is described in [docs/API.md](docs/API.md#who-may-call-what).

## Where secrets are kept

| Secret | Where | Who can read it |
|---|---|---|
| web login, API token hashes, CAM-02 camera account | `/etc/picam/config.json` | root and the service (mode 640, `root:picam`) |
| Telegram bot token | `<data_dir>/features.json` | the service (mode 600) |
| CAM-02 camera address with login, for ffmpeg | a 0600 file in the service's private temp folder | the service; never on a command line or in logs |
| field-mode Wi-Fi settings | `/etc/picam/field.conf` (only if you set up field mode) | root (mode 600) |

Never commit a real `config.json`, `features.json` or anything from `/var/lib/picam`;
`.gitignore` blocks them, but check `git status` before every commit.

## Experimental features

- **LOCAL FIELD MODE (`system/picam-netmode`) is not field-tested.** It changes the Pi's Wi-Fi
  into an access point. It schedules its own return to the home network before it switches,
  but it has only been checked with `--dry-run` and mocked NetworkManager commands. Use it only
  with a second way into the Pi; see [docs/FIELD-MODE.md](docs/FIELD-MODE.md). While it creates
  the access point, the Wi-Fi password is briefly an `nmcli` argument, visible to other local
  users in the process list.

## Known limitations

These are accepted for the home-network threat model above and documented rather than fixed:

- **Connection slots.** At most 48 connections, 16 per address. A device with three addresses
  (or three devices) on the network can hold every slot and keep the page and the API
  unreachable; recording and Telegram alerts go on.
- **Login lockout.** 8 wrong passwords lock an address out for 5 minutes; the table is cleared
  when it reaches 200 addresses, so an attacker with very many addresses gets more guesses. The
  installer sets a random 14-character password.
- **Port 9000 while PiCam restarts.** Another local program could take the port during a
  restart and receive the web login from a browser or from `picamctl`. PiCam is meant for a Pi
  without other untrusted users.
- **One photo turn for everyone.** The photo rate limit (`snapshot_min_interval`) is shared by
  the page and API tokens with the `snapshot` scope.
- **Very large numbers** in a request (`1e999`) end that request with an error; nothing is
  changed.
- **Network camera (CAM-02) traffic is not encrypted.** RTSP and ONVIF are plain text on the
  network (a camera limitation). A device that takes over the camera's address could ask for its
  password. Use a separate camera account (Tapo: Advanced Settings > Camera Account) and, where
  possible, a separate network for cameras.
- **Evidence check and seals.** VERIFY reads the whole ledger while holding its lock (about
  0.23 ms per record on a Pi Zero 2 W: 0.2 s for 1,000 records, 2.3 s for 10,000). New seals,
  photo answers and deletions wait that long; nothing is lost. The ledger only grows.
- **Installer and symlinks.** `install.sh` makes the ledger append-only while the old service may
  still run; a compromised service account could, in theory, swap in a symlink first (denial of
  service only).

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's
"Report a vulnerability" button on the repository's Security tab, with steps to reproduce.
