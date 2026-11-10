#!/bin/bash
# Live test of sensor zoom (with and without mirror) and the imaging controls.
# Leaves zoom reset, mirror off and the DAY imaging profile.
A="$(dirname "$0")/../dev/api.sh"
tel() { curl -s -m 4 -N http://127.0.0.1:9000/api/telemetry 2>/dev/null | grep -m1 '^data: {' | cut -c7- | python3 -c "
import json,sys; t=json.load(sys.stdin); s=t.get('sen',{})
print('   $1: exp %s us  gain %s  lux %s  frame %s us  fps %s  zoom %s  busy %s' % (s.get('exp'), s.get('gain'), s.get('lux'), s.get('fd'), t.get('fps'), t.get('zoom'), t.get('busy')))"; }
snap() { "$A" GET /snapshot.jpg > "/tmp/ptz_$1.jpg"; }
cmp() { python3 - "$1" "$2" "$3" <<'EOF'
import sys
import numpy as np
from PIL import Image
full, zoomed, label = sys.argv[1:4]
def g(p): return Image.open(p).convert('L').rotate(180)          # back to stream orientation
A, B = g(full), g(zoomed)
W, H = A.size
b = np.asarray(B.resize((160, 90))).astype(float)[12:]           # skip the time stamp rows
def ncc(box):
    a = np.asarray(A.crop(box).resize((160, 90))).astype(float)[12:]
    return float(((a - a.mean()) * (b - b.mean())).mean() / (a.std() * b.std() + 1e-6))
left = ncc((0, H // 4, W // 2, 3 * H // 4)); right = ncc((W // 2, H // 4, W, 3 * H // 4)); centre = ncc((W // 4, H // 4, 3 * W // 4, 3 * H // 4))
print('   %s: match with the LEFT half %.2f, centre %.2f, RIGHT half %.2f  -> view is on the %s' % (label, left, centre, right, 'LEFT (as asked)' if left > max(right, centre) else 'WRONG SIDE'))
EOF
}
echo "### sensor zoom, mirror off"
"$A" POST /api/ptz '{"reset":true}' > /dev/null; sleep 2.5; snap full
"$A" POST /api/ptz '{"zoom":2,"x":0.25,"y":0.5}'; echo; sleep 2.5; snap zoom; tel "zoomed"
cmp /tmp/ptz_full.jpg /tmp/ptz_zoom.jpg "mirror off"
echo "### sensor zoom, mirror on (camera restarts, zoom must survive)"
"$A" POST /api/settings '{"mirror":true}' | python3 -c "import json,sys; d=json.load(sys.stdin); print('  ', {k: d.get(k) for k in ('camera_on','mirror','zoom','fps','error')})"
sleep 5; snap zoom_m; tel "after restart"
"$A" POST /api/ptz '{"reset":true}' > /dev/null; sleep 2.5; snap full_m
cmp /tmp/ptz_full_m.jpg /tmp/ptz_zoom_m.jpg "mirror on"
"$A" POST /api/settings '{"mirror":false}' > /dev/null; sleep 5
echo "### imaging"
tel "auto, stock"
"$A" POST /api/imaging '{"lowlight":8,"ev":3}' > /dev/null; sleep 8; tel "low light 8x, EV+3"
"$A" POST /api/imaging '{"preset":"DAY"}' > /dev/null; sleep 5; tel "DAY profile again"
"$A" POST /api/imaging '{"exposure":"manual","shutter_us":8000,"gain":2}' > /dev/null; sleep 3; tel "manual 1/125 gain 2"
"$A" POST /api/imaging '{"exposure":"auto"}' > /dev/null; sleep 5; tel "back to auto"
"$A" POST /api/imaging '{"flicker":"50"}' > /dev/null; sleep 4; tel "anti-flicker 50 Hz"
"$A" POST /api/imaging '{"preset":"DAY"}' > /dev/null; sleep 3; tel "DAY profile"
echo "### state afterwards"
"$A" GET /api/settings | python3 -c "import json,sys; c=json.load(sys.stdin)['current']; print('  ', {k: c[k] for k in ('resolution','fps','rotation','mirror','quality','ptz')}); print('   imaging == defaults:', c['imaging'])"
sudo cat "$(sudo python3 -c "import json;print(json.load(open('/etc/picam/config.json')).get('data_dir','/var/lib/picam'))")/settings.json" | head -c 400; echo
sudo journalctl -u picam --since "-3min" --no-pager -o cat | grep -v -E "^INFO|pam_unix|Start|Stop" | tail -12
curl -s -m 5 http://127.0.0.1:9000/api/events | python3 -c "
import json,sys
for e in json.load(sys.stdin)[-8:]: print('  ', e['seq'], e['kind'], e['msg'])"
