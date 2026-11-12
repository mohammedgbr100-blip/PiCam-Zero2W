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
PORT=$(cd / && sudo python3 -I -c "import json;print(json.load(open('/etc/picam/config.json')).get('port',9000))")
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
)
if [ "$M" = GET ]; then
  printf '%s\n' "$CONF" | curl -s -m "${T:-40}" -K - "$@" "http://127.0.0.1:$PORT$P"
else
  printf '%s\n' "$CONF" | curl -s -m "${T:-40}" -K - -H 'Content-Type: application/json' -d "$BODY" "$@" "http://127.0.0.1:$PORT$P"
fi
