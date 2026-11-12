# Security

PiCam is meant for a home or small-office network. The web server speaks plain HTTP and has
one account. Do not expose port 9000 to the internet; use a VPN (for example WireGuard or
Tailscale) to watch from outside. Do not put a reverse proxy (`tailscale serve`, nginx, an SSH
port forward) on the Pi in front of PiCam without setting `"localhost_read": false`: through a
proxy every visitor looks like a program on the Pi.

Phone presence (auto-arm) can be faked by anyone on the Wi-Fi. With the default disarm action
`keep_recording` a faked phone can only pause alerts, never stop the recording.

What is protected, and how, is described in [docs/API.md](docs/API.md#who-may-call-what).

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's
"Report a vulnerability" button on the repository's Security tab, with steps to reproduce.
