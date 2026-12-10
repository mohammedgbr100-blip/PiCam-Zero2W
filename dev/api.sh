#!/bin/bash
# api.sh GET PATH [curl args...]
# api.sh POST PATH [JSON] [curl args...]
# Authenticated call to the live PiCam on this machine. The web login is read from the
# config with sudo and handed to curl on stdin: it is never printed or put on a command line.
# T=<seconds> sets the curl timeout (default 40).
M=$1; P=$2; shift 2
BODY="{}"
if [ "$M" != GET ] && [ $# -gt 0 ]; then BODY=$1; shift; fi
# isolated Python from /: nothing in the current folder is imported as root
TRANSPORT=$(cd / && sudo python3 -I /opt/picam/tls_transport.py /etc/picam/config.json) || exit 1
mapfile -t ENDPOINT <<< "$TRANSPORT"
API="${ENDPOINT[0]}"
CURL_TLS=(--noproxy '*')
[ -z "${ENDPOINT[1]:-}" ] || CURL_TLS+=(--connect-to "${ENDPOINT[1]}")
[ -z "${ENDPOINT[2]:-}" ] || CURL_TLS+=(--cacert "${ENDPOINT[2]}")
CONF=$(cd / && sudo python3 -I - <<'EOF'
import json
c = json.load(open('/etc/picam/config.json'))
def esc(s):
    s = str(s)
    for a, b in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        s = s.replace(a, b)
    return s
print('user = "%s:%s"' % (esc(c.get('user', 'admin')), esc(c.get('password', ''))))
EOF
) || exit 1
if [ "$M" = GET ]; then
  printf '%s\n' "$CONF" | curl -q "${CURL_TLS[@]}" -s -m "${T:-40}" -K - "$@" "$API$P"
else
  printf '%s\n' "$CONF" | curl -q "${CURL_TLS[@]}" -s -m "${T:-40}" -K - -H 'Content-Type: application/json' -d "$BODY" "$@" "$API$P"
fi
