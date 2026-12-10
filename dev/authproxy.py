#!/usr/bin/env python3
"""Loopback helper for testing the HUD through an SSH tunnel.

Forwards 127.0.0.1:LISTEN to the PiCam port on the same machine and adds the web login from
the config file to every request, so the tester's browser never holds or shows the password.
Listens on loopback only. Temporary: stop it when the test is over.

    sudo python3 dev/authproxy.py /etc/picam/config.json 9901 9000
    # then, on your computer:  ssh -L 9901:127.0.0.1:9901 user@pi   and open http://127.0.0.1:9901/
"""
import base64
import json
import socket
import sys
import threading

conf, listen, target = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
with open(conf) as f:
    c = json.load(f)
if c.get("tls_enabled", False):
    raise SystemExit("HTTP development proxy is disabled for HTTPS; use verified HTTPS directly.")
AUTH = b"Authorization: Basic " + base64.b64encode(
    (c.get("user", "admin") + ":" + c.get("password", "")).encode()) + b"\r\n"
del c


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(cli):
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = cli.recv(65536)
            if not d or len(buf) > 65536:
                cli.close()
                return
            buf += d
        head, rest = buf.split(b"\r\n\r\n", 1)
        lines = [ln for ln in head.split(b"\r\n") if not ln.lower().startswith((b"authorization:", b"connection:"))]
        head = lines[0] + b"\r\n" + AUTH + b"Connection: close\r\n" + b"\r\n".join(lines[1:]) + b"\r\n\r\n"
        up = socket.create_connection(("127.0.0.1", target), timeout=10)
        up.settimeout(None)
        up.sendall(head + rest)
        threading.Thread(target=pipe, args=(up, cli), daemon=True).start()
        pipe(cli, up)
    except OSError:
        cli.close()


srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", listen))
srv.listen(32)
print("authproxy listening on 127.0.0.1:%d -> %d" % (listen, target), flush=True)
while True:
    s, _ = srv.accept()
    threading.Thread(target=handle, args=(s,), daemon=True).start()
