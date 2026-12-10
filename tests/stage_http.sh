#!/bin/bash
# HTTP-layer test of a staging copy of PiCam: own port (9100), own temporary data folder,
# camera never started. The live service on port 9000 is not touched.
# Credentials are generated here for this run only and are not printed.
SRC="$(cd "$(dirname "$0")/.." && pwd)"
ST="$(mktemp -d /tmp/picam-stage.XXXXXX)"
mkdir -p "$ST/data/recordings"
PW="$(python3 -c 'import secrets;print(secrets.token_urlsafe(12))')"
TOK="$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
SHA="$(printf %s "$TOK" | sha256sum | cut -d" " -f1)"
cat > "$ST/config.json" <<EOF
{"port": 9100, "user": "admin", "password": "$PW", "data_dir": "$ST/data", "localhost_read": true, "min_free_gb": 0,
 "api_tokens": [{"name": "stage", "sha256": "$SHA", "scopes": ["read", "arm", "snapshot"]}]}
EOF
echo '{"resolution": "1920x1080", "fps": 10, "rotation": 180, "mirror": false}' > "$ST/data/settings.json"
echo '{"camera_on": false, "mode": "off"}' > "$ST/data/state.json"
head -c 200000 /dev/urandom > "$ST/data/recordings/2026-11-10_10-00-00_motion.mp4"
API=http://127.0.0.1:9100
FAIL=0

# On a PC without Picamera2 the server runs on the stand-ins in tests/stubs (it never opens a camera here)
python3 -c "import picamera2, libcamera" 2>/dev/null || export PYTHONPATH="$SRC/tests/stubs"
start() { PICAM_CONFIG="$ST/config.json" python3 "$SRC/app/picam.py" > "$ST/log.txt" 2>&1 & PID=$!
  for i in $(seq 1 40); do curl -s -o /dev/null -m 2 $API/api/status && return 0; sleep 0.5; done
  echo "STAGING DID NOT START"; tail -20 "$ST/log.txt"; exit 1; }
stop() { kill -TERM $PID 2>/dev/null; wait $PID 2>/dev/null; }
trap 'stop; rm -rf "$ST"' EXIT

# code METHOD PATH [curl args...]
code() { local m=$1 p=$2; shift 2; curl -s -o "$ST/out" -w '%{http_code}' -m 8 -X "$m" "$@" "$API$p"; }
expect() { local name=$1 want=$2 got=$3; if [ "$want" = "$got" ]; then echo "  ok   $name"; else echo "  FAIL $name (want $want, got $got) $(head -c 160 "$ST/out" 2>/dev/null)"; FAIL=1; fi; }
has() { local name=$1 pat=$2; if grep -q -- "$pat" "$ST/out"; then echo "  ok   $name"; else echo "  FAIL $name: $(head -c 200 "$ST/out")"; FAIL=1; fi; }
J='Content-Type: application/json'
B=(-u "admin:$PW")

start
echo "auth and scopes"
expect "local status without login"            200 "$(code GET /api/status)"
has    "old settings file migrated (rot 180)"  '"display_rotation": 180'
has    "version 2.2.4 reported"                '"version": "2.2.4"'
has    "old settings file gets the standard preview" '"preview": "standard"'
expect "page needs login"                      401 "$(code GET /)"
expect "snapshot needs login"                  401 "$(code GET /snapshot.jpg)"
expect "stream needs login"                    401 "$(code GET /stream.mjpg)"
expect "file list needs login"                 401 "$(code GET /api/recordings)"
expect "local POST needs login"                401 "$(code POST /api/mode -H "$J" -d '{"mode":"motion"}')"
expect "page with login"                       200 "$(code GET / "${B[@]}")"
has    "static assets carry a version"         'hud.js?v=[0-9]\{6,\}'
has    "page preloads the original Share Tech Mono" 'ShareTechMono-Regular.ttf'
curl -s -m 5 "${B[@]}" -o /dev/null -w '%{http_code} %{content_type}\n' $API/static/fonts/ShareTechMono-Regular.ttf > "$ST/out"
has    "the font is served as font/ttf"        '^200 font/ttf'
expect "the font's license text is served"     200 "$(code GET /static/fonts/OFL-ShareTechMono.txt "${B[@]}")"
has    "... with the reserved font name"       "Reserved Font Name 'Share'"
expect "token reads status"                    200 "$(code GET /api/status -H "Authorization: Bearer $TOK")"
expect "token reads settings"                  200 "$(code GET /api/settings -H "Authorization: Bearer $TOK")"
expect "token cannot list files"               403 "$(code GET /api/recordings -H "Authorization: Bearer $TOK")"
expect "token cannot fetch the page"           403 "$(code GET / -H "Authorization: Bearer $TOK")"
expect "token sets the mode"                   200 "$(code POST /api/mode -H "Authorization: Bearer $TOK" -H "$J" -d '{"mode":"motion"}')"
expect "token cannot take a 5MP still"         403 "$(code POST /api/still -H "Authorization: Bearer $TOK" -H "$J" -d '{}')"
expect "token cannot change imaging"           403 "$(code POST /api/imaging -H "Authorization: Bearer $TOK" -H "$J" -d '{"ev":1}')"
expect "wrong token refused"                   401 "$(code GET /api/status -H "Authorization: Bearer nope")"

echo "cross-site protection"
expect "JSON POST with login"                  200 "$(code POST /api/mode "${B[@]}" -H "$J" -d '{"mode":"off"}')"
expect "form POST refused"                     403 "$(code POST /api/mode "${B[@]}" -H 'Content-Type: text/plain' -d '{"mode":"motion"}')"
expect "foreign Origin refused"                403 "$(code POST /api/mode "${B[@]}" -H "$J" -H 'Origin: http://evil.example' -d '{"mode":"motion"}')"
expect "cross-site fetch refused"              403 "$(code POST /api/mode "${B[@]}" -H "$J" -H 'Sec-Fetch-Site: cross-site' -d '{"mode":"motion"}')"
expect "own Origin accepted"                   200 "$(code POST /api/mode "${B[@]}" -H "$J" -H 'Origin: http://127.0.0.1:9100' -d '{"mode":"off"}')"
curl -s -m 5 $API/api/status > "$ST/out"; has "mode unchanged by the refused requests" '"mode": "off"'

echo "HEAD never streams"
T0=$(date +%s%N); expect "HEAD stream"         200 "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -I "${B[@]}" $API/stream.mjpg)"
expect "HEAD telemetry"                        200 "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -I "${B[@]}" $API/api/telemetry)"
T1=$(date +%s%N); [ $(( (T1 - T0) / 1000000 )) -lt 3000 ] && echo "  ok   both answered at once" || { echo "  FAIL HEAD took too long"; FAIL=1; }

echo "new read endpoints"
for p in /api/capabilities /api/imaging /api/intel /api/heatmap /api/report /api/evidence "/api/intel/events?since=0"; do
  expect "GET $p" 200 "$(code GET "$p" "${B[@]}")"; done
curl -s -m 5 "${B[@]}" $API/api/capabilities > "$ST/out"
has "five presets incl. the 5MP readout modes" '"value": "1440x1080"'
has "slow shutter range advertised"            '"max_exposure_s": 3.0'
expect "bad report day"                        400 "$(code GET '/api/report?day=yesterday' "${B[@]}")"
curl -s -m 2 -N $API/api/telemetry > "$ST/out" 2>/dev/null; has "telemetry stream has the new fields" '"sen": {'
has "telemetry keeps the old fields" '"lvl": 0'

echo "imaging, pan/zoom, settings"
expect "imaging patch"                         200 "$(code POST /api/imaging "${B[@]}" -H "$J" -d '{"lowlight":8,"denoise":"hq"}')"
has    "imaging answer"                        '"lowlight": 8'
expect "imaging out of range"                  400 "$(code POST /api/imaging "${B[@]}" -H "$J" -d '{"ev":40}')"
expect "imaging profile"                       200 "$(code POST /api/imaging "${B[@]}" -H "$J" -d '{"preset":"INDOOR 50HZ"}')"
has    "profile applied"                       '"flicker": "50"'
expect "unknown profile"                       400 "$(code POST /api/imaging "${B[@]}" -H "$J" -d '{"preset":"NOPE"}')"
expect "pan/zoom"                              200 "$(code POST /api/ptz "${B[@]}" -H "$J" -d '{"zoom":2.5,"x":0.3,"y":0.6}')"
has    "zoom stored"                           '"zoom": 2.5'
expect "old 4-key settings POST"               200 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"resolution":"1280x960","fps":15,"rotation":90,"mirror":true}')"
curl -s -m 5 "${B[@]}" $API/api/settings > "$ST/out"
has    "...keeps the imaging profile"          '"flicker": "50"'
has    "...and the zoom"                       '"zoom": 2.5'
expect "5MP readout capped at 15 fps"          400 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"resolution":"1920x1080w","fps":30}')"
has    "clear error text"                      'tops out at 15'
expect "1600x1200 refused above 15 fps"        400 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"resolution":"1600x1200","fps":20}')"
expect "bad preview refused"                   400 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"preview":"huge"}')"
expect "1600x1200 @10 ultra + HQ preview"      200 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"resolution":"1600x1200","fps":10,"quality":"ultra","preview":"hq"}')"
has    "status: 1600x1200 main size"           '"main_size": \[1600, 1200\]'
has    "status: HQ preview 960x720"            '"live_size": \[960, 720\]'
has    "status: full field of view"            '"fov": "FULL"'
has    "status: ultra bitrate 6.7 Mbps"        '"bitrate_mbps": 6.7'
has    "status: rotation kept (90 from above)" '"display_rotation": 90'
curl -s -m 5 "${B[@]}" $API/api/capabilities > "$ST/out"
has    "capabilities list 1600x1200"           '"value": "1600x1200"'
expect "5MP readout preset accepted"           200 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"resolution":"1440x1080","fps":15,"quality":"max","rotation":180,"mirror":false}')"
has    "status reports the mode"               '"sensor_mode": \[2592, 1944\]'
has    "preview setting kept by a partial update" '"preview": "hq"'
expect "ptz reset"                             200 "$(code POST /api/ptz "${B[@]}" -H "$J" -d '{"reset":true}')"
expect "still while camera off"                409 "$(code POST /api/still "${B[@]}" -H "$J" -d '{}')"
expect "snapshot while camera off"             409 "$(code POST /api/snapshot "${B[@]}" -H "$J" -d '{}')"

echo "broken requests are refused, nothing is done"
expect "camera: no body"                       400 "$(code POST /api/camera "${B[@]}" -H "$J")"
expect "camera: on as a string"                400 "$(code POST /api/camera "${B[@]}" -H "$J" -d '{"on":"false"}')"
has    "camera: says why"                      'on must be true or false'
expect "camera: not JSON"                      400 "$(code POST /api/camera "${B[@]}" -H "$J" -d 'on=true')"
expect "camera: JSON array"                    400 "$(code POST /api/camera "${B[@]}" -H "$J" -d '[true]')"
expect "ptz: NaN refused"                      400 "$(code POST /api/ptz "${B[@]}" -H "$J" -d '{"zoom":NaN}')"
has    "ptz: says why"                         'NaN and Infinity are not allowed'
expect "negative Content-Length refused"       400 "$(code POST /api/camera "${B[@]}" -H "$J" -H 'Content-Length: -5' -d '{"on":true}')"
expect "chunked body refused"                  400 "$(code POST /api/camera "${B[@]}" -H "$J" -H 'Transfer-Encoding: chunked' -d '{"on":true}')"
expect "deeply nested body refused"            400 "$(code POST /api/ptz "${B[@]}" -H "$J" -d "$(printf '[%.0s' $(seq 1 3000))")"
expect "ptz: 1e999 refused"                    400 "$(code POST /api/ptz "${B[@]}" -H "$J" -d '{"zoom":1e999}')"
expect "ptz: 400-digit integer refused"        400 "$(code POST /api/ptz "${B[@]}" -H "$J" -d "{\"zoom\":$(printf '9%.0s' $(seq 1 400))}")"
# a body shorter than its Content-Length (the client stopped sending): 400, not "{}"
CUT=$(PW="$PW" python3 -I - <<'EOF'
import base64, os, socket
s = socket.create_connection(("127.0.0.1", 9100), 5)
auth = base64.b64encode(("admin:" + os.environ["PW"]).encode()).decode()
s.sendall(("POST /api/camera HTTP/1.1\r\nHost: 127.0.0.1:9100\r\nAuthorization: Basic " + auth +
           "\r\nContent-Type: application/json\r\nContent-Length: 40\r\n\r\n{\"on\": true").encode())
s.shutdown(socket.SHUT_WR)
s.settimeout(10)
print(s.recv(300).decode(errors="replace").split("\r\n")[0])
EOF
)
case "$CUT" in *" 400 "*) echo "  ok   camera: body cut short refused";; *) echo "  FAIL camera: body cut short: $CUT"; FAIL=1;; esac
# two Content-Length headers: which body is meant is unclear, so nothing is done
DUP=$(PW="$PW" python3 -I - <<'PYEOF'
import base64, os, socket
s = socket.create_connection(("127.0.0.1", 9100), 5)
auth = base64.b64encode(("admin:" + os.environ["PW"]).encode()).decode()
body = '{"on": false}'
s.sendall(("POST /api/camera HTTP/1.1\r\nHost: 127.0.0.1:9100\r\nAuthorization: Basic " + auth +
           "\r\nContent-Type: application/json\r\nContent-Length: %d\r\nContent-Length: 2\r\n\r\n%s" % (len(body), body)).encode())
s.settimeout(10)
print(s.recv(300).decode(errors="replace").split("\r\n")[0])
PYEOF
)
case "$DUP" in *" 400 "*) echo "  ok   two Content-Length headers refused";; *) echo "  FAIL two Content-Length headers: $DUP"; FAIL=1;; esac
REC=2026-11-10_10-00-00_motion.mp4
expect "lock: no locked value refused"         400 "$(code POST /api/lock "${B[@]}" -H "$J" -d "{\"type\":\"recordings\",\"name\":\"$REC\"}")"
expect "lock: \"false\" refused"                400 "$(code POST /api/lock "${B[@]}" -H "$J" -d "{\"type\":\"recordings\",\"name\":\"$REC\",\"locked\":\"false\"}")"
expect "features: presence \"false\" refused"   400 "$(code POST /api/features "${B[@]}" -H "$J" -d '{"presence":{"enabled":"false"}}')"
expect "features: telegram forget \"false\" refused" 400 "$(code POST /api/features "${B[@]}" -H "$J" -d '{"telegram":{"forget":"false"}}')"
expect "settings: mirror \"false\" refused"     400 "$(code POST /api/settings "${B[@]}" -H "$J" -d '{"mirror":"false"}')"
expect "ptz: reset \"false\" refused"           400 "$(code POST /api/ptz "${B[@]}" -H "$J" -d '{"reset":"false"}')"
expect "intel: tamper \"false\" refused"        400 "$(code POST /api/intel "${B[@]}" -H "$J" -d '{"tamper":{"moved":"false"}}')"

echo "CAM-02 (USB webcam), camera off"
expect "stream2 needs login"                   401 "$(code GET /stream2.mjpg)"
expect "stream2 while off"                     503 "$(code GET /stream2.mjpg "${B[@]}")"
expect "snapshot2 while off"                   503 "$(code GET /snapshot2.jpg "${B[@]}")"
expect "snapshot2 live frame while off"        503 "$(code GET '/snapshot2.jpg?src=live' "${B[@]}")"
expect "HEAD stream2 never streams"            200 "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -I "${B[@]}" $API/stream2.mjpg)"
expect "CAM-02 snapshot while off"             409 "$(code POST /api/snapshot "${B[@]}" -H "$J" -d '{"cam":2}')"
has    "clear error text"                      'camera 2 is off'
curl -s -m 5 $API/api/status > "$ST/out"
has    "status has cam2"                       '"cam2": {"enabled"'
has    "cam2 off with the main camera"         '"on": false, "seen"'
curl -s -m 2 -N $API/api/telemetry > "$ST/out" 2>/dev/null; has "telemetry has cam2" '"cam2": {"on": false'
expect "H.264 stream needs login"              401 "$(code GET /stream2.mp4)"
expect "H.264 stream while off"                503 "$(code GET /stream2.mp4 "${B[@]}")"
expect "HEAD H.264 stream never streams"       200 "$(curl -s -o /dev/null -w '%{http_code}' -m 5 -I "${B[@]}" $API/stream2.mp4)"
expect "CAM-02 settings read"                  200 "$(code GET /api/cam2/settings "${B[@]}")"
has    "...with the live modes"                '"MAX": {"kind": "h264"'
expect "CAM-02 settings: bad value refused"    400 "$(code POST /api/cam2/settings "${B[@]}" -H "$J" -d '{"rotation":45}')"
expect "CAM-02 settings saved"                 200 "$(code POST /api/cam2/settings "${B[@]}" -H "$J" -d '{"mode":"continuous","rotation":180,"mirror":true}')"
has    "...own recording mode"                 '"mode": "continuous"'
expect "CAM-02 settings need the account"      401 "$(code POST /api/cam2/settings -H "$J" -d '{"mode":"off"}' -H 'Authorization: Bearer nope')"
expect "pan/tilt without a network camera"     400 "$(code POST /api/cam2/ptz "${B[@]}" -H "$J" -d '{"move":"left"}')"
expect "CAM-02 settings cross-site refused"    403 "$(code POST /api/cam2/settings "${B[@]}" -H 'Content-Type: text/plain' -d '{"mode":"off"}')"

echo "intelligence config"
expect "tripwire saved"                        200 "$(code POST /api/intel "${B[@]}" -H "$J" -d '{"tripwires":[{"name":"door","a":[0.5,0.1],"b":[0.5,0.9]}],"loiter_s":60}')"
has    "tripwire echoed"                       '"name": "DOOR"'
expect "bad tripwire refused"                  400 "$(code POST /api/intel "${B[@]}" -H "$J" -d '{"tripwires":[{"a":[5,0.1],"b":[0.5,0.9]}]}')"
expect "features update cannot smuggle intel"  200 "$(code POST /api/features "${B[@]}" -H "$J" -d '{"intel":{"loiter_s":7},"timelapse":{"interval":60}}')"
curl -s -m 5 "${B[@]}" $API/api/intel > "$ST/out"; has "...loiter unchanged" '"loiter_s": 60'
expect "counter reset"                         200 "$(code POST /api/intel/reset "${B[@]}" -H "$J" -d '{"what":"counters"}')"
expect "bad reset target"                      400 "$(code POST /api/intel/reset "${B[@]}" -H "$J" -d '{"what":"everything"}')"
expect "report without telegram"               409 "$(code POST /api/report/send "${B[@]}" -H "$J" -d '{}')"

echo "evidence"
N=2026-11-10_10-00-00_motion.mp4
expect "verify unsealed file"                  200 "$(code POST /api/evidence/verify "${B[@]}" -H "$J" -d "{\"name\":\"$N\"}")"
has    "reported as unsealed"                  '"state": "UNSEALED"'
expect "lock"                                  200 "$(code POST /api/lock "${B[@]}" -H "$J" -d "{\"name\":\"$N\",\"locked\":true}")"
expect "locked file cannot be deleted"         423 "$(code POST /api/delete "${B[@]}" -H "$J" -d "{\"type\":\"recordings\",\"name\":\"$N\"}")"
curl -s -m 5 "${B[@]}" $API/api/recordings > "$ST/out"; has "listing shows the lock" '"locked": true'
expect "unlock"                                200 "$(code POST /api/lock "${B[@]}" -H "$J" -d "{\"name\":\"$N\",\"locked\":false}")"
expect "delete"                                200 "$(code POST /api/delete "${B[@]}" -H "$J" -d "{\"type\":\"recordings\",\"name\":\"$N\"}")"
expect "chain still verifies"                  200 "$(code POST /api/evidence/verify "${B[@]}" -H "$J" -d '{}')"
has    "chain ok with 3 records"               '"ok": true, "records": 3'
expect "path tricks refused"                   400 "$(code GET '/files/recordings/..%2Fsettings.json' "${B[@]}")"

echo "explicit OFF holds the camera (it is off here, so OFF starts nothing)"
expect "camera OFF by hand"                    200 "$(code POST /api/camera "${B[@]}" -H "$J" -d '{"on":false}')"
has    "status says held off"                  '"camera_held_off": true'
curl -s -m 5 "${B[@]}" $API/api/features > "$ST/out"; has "automation panel data says held off" '"camera_held_off": true'

echo "restart keeps state"
sleep 6   # housekeeping writes the deferred settings
stop; start
curl -s -m 5 $API/api/status > "$ST/out"; has "the hold survived the restart" '"camera_held_off": true'
curl -s -m 5 $API/api/events > "$ST/out"; has "event log survived the restart" '"kind": "MODE"'
SEQ=$(python3 -c "import json;print(max(e['seq'] for e in json.load(open('$ST/out'))))")
code POST /api/mode "${B[@]}" -H "$J" -d '{"mode":"motion"}' > /dev/null
curl -s -m 5 $API/api/events > "$ST/out"
python3 -c "import json,sys;sys.exit(0 if max(e['seq'] for e in json.load(open('$ST/out'))) > $SEQ else 1)" && echo "  ok   event numbers continue" || { echo "  FAIL event numbers restarted"; FAIL=1; }
curl -s -m 5 "${B[@]}" $API/api/settings > "$ST/out"; has "settings survived" '"resolution": "1440x1080"'
curl -s -m 5 "${B[@]}" $API/api/intel > "$ST/out"; has "tripwire survived" '"name": "DOOR"'
curl -s -m 5 "${B[@]}" $API/api/cam2/settings > "$ST/out"; has "CAM-02 settings survived" '"rotation": 180'

echo "login throttling"
for i in 1 2 3 4 5 6 7 8; do code GET /api/recordings -u "admin:wrong$i" > /dev/null; done
expect "locked out after 8 bad passwords"      429 "$(code GET /api/recordings "${B[@]}")"
expect "token unaffected by the lockout"       200 "$(code GET /api/status -H "Authorization: Bearer $TOK")"
expect "local status unaffected"               200 "$(code GET /api/status)"

echo "connection limits (no login needed to try them)"
python3 - <<'EOF' && echo "  ok   17th idle connection from one address is refused" || { echo "  FAIL connection cap"; FAIL=1; }
import socket, sys, time
conns = []
for i in range(16):                      # idle connections that never send a request
    s = socket.create_connection(("127.0.0.1", 9100), timeout=5); conns.append(s)
time.sleep(0.5)
extra = socket.create_connection(("127.0.0.1", 9100), timeout=5)
extra.settimeout(3)
try:
    extra.sendall(b"GET /api/status HTTP/1.1\r\nHost: x\r\n\r\n")
    refused = extra.recv(100) == b""      # closed without an answer
except OSError:
    refused = True
for s in conns:
    s.close()
sys.exit(0 if refused else 1)
EOF
sleep 1
expect "server answers again once they close"  200 "$(code GET /api/status)"
python3 - <<'EOF' && echo "  ok   a request head trickling in is cut off after the deadline" || { echo "  FAIL head deadline"; FAIL=1; }
import socket, sys, time
s = socket.create_connection(("127.0.0.1", 9100), timeout=5)
s.sendall(b"GET /api/status HTTP/1.1\r\n")
t0 = time.time(); closed = False
while time.time() - t0 < 25:
    try:
        s.sendall(b"X-Slow: 1\r\n")       # one header line every 2 s, never finishing
        s.settimeout(2)
        if s.recv(100) == b"":
            closed = True; break
    except socket.timeout:
        continue
    except OSError:
        closed = True; break
sys.exit(0 if closed and time.time() - t0 < 22 else 1)
EOF
expect "oversized header refused before login" 431 "$(code GET /api/status -H "X-Big: $(head -c 9000 /dev/zero | tr '\0' a)")"

echo "a config without localhost_read (pre-2.0 installs): local programs get metadata only"
stop
python3 -c "import json;p='$ST/config.json';c=json.load(open(p));c.pop('localhost_read',None);json.dump(c,open(p,'w'))"
start
expect "local status still open"               200 "$(code GET /api/status)"
expect "local page needs login"                401 "$(code GET /)"
expect "local stream needs login"              401 "$(code GET /stream.mjpg)"
expect "local file list needs login"           401 "$(code GET /api/recordings)"
expect "local POST needs login"                401 "$(code POST /api/mode -H "$J" -d '{"mode":"continuous"}')"
expect "local delete needs login"              401 "$(code POST /api/delete -H "$J" -d '{"type":"recordings","name":"x.mp4"}')"
expect "local telegram link needs login"       401 "$(code POST /api/telegram/link -H "$J" -d '{"token":"1:x"}')"

echo "server log"
grep -E "Traceback|Error|ERROR" "$ST/log.txt" | head -10
grep -c . "$ST/log.txt" | sed 's/^/  log lines: /'
[ $FAIL = 0 ] && echo "ALL HTTP TESTS PASSED" || echo "SOME HTTP TESTS FAILED"
exit "$FAIL"
