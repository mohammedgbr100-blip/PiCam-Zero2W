#!/bin/bash
# Staged check of the sensor presets on the live camera: measured frame rate, CPU share of the
# service, temperature, throttle flags. Short stages; restores 1920x1080@10 rot 180 at the end.
A="$(dirname "$0")/../dev/api.sh"
PID=$(systemctl show -p MainPID --value picam)
DATA=$(sudo python3 -c "import json;print(json.load(open('/etc/picam/config.json')).get('data_dir','/var/lib/picam'))")
cpu() { # CPU % of the service over N seconds
  local a b; a=$(awk '{print $14+$15}' /proc/$PID/stat); sleep "$1"; b=$(awk '{print $14+$15}' /proc/$PID/stat)
  echo $(( (b - a) * 100 / ($(getconf CLK_TCK) * $1) )); }
stage() { # preset fps quality
  local r; r=$("$A" POST /api/settings "{\"resolution\":\"$1\",\"fps\":$2,\"quality\":\"$3\"}")
  echo "$r" | grep -q '"camera_on": true' || { echo "   $1@$2: REFUSED $(echo "$r" | head -c 200)"; return; }
  sleep 10; local c; c=$(cpu 8)
  curl -s -m 5 http://127.0.0.1:9000/api/status | python3 -c "
import json,sys; d=json.load(sys.stdin)
print('   %-11s @%-2s %-8s sensor %sx%s  fps %.1f  cpu $c%%  temp %.1f C  bitrate %.1f Mbps  lossless zoom %.2fx  throttled %s  err %s' % ('$1', $2, '$3', d['sensor_mode'][0], d['sensor_mode'][1], d['fps'], d['cpu_temp'], d['bitrate_mbps'], d['lossless_zoom'], d['throttled'], d['error']))"
}
echo "### presets (live view only)"
stage 1440x1080 15 high
echo "### record 8 s in the 5MP-readout mode"
sudo picamctl mode continuous > /dev/null; sleep 3; c=$(cpu 5); sudo picamctl mode off > /dev/null; echo "   cpu while recording $c%  temp $(($(cat /sys/class/thermal/thermal_zone0/temp) / 1000)) C"; sleep 6
F=$(sudo ls -t "$DATA/recordings" | head -1)
echo "   $F $(sudo stat -c %s "$DATA/recordings/$F") bytes $(sudo ffprobe -v error -select_streams v:0 -show_entries stream=width,height,avg_frame_rate:stream_side_data=rotation -of csv=p=0 "$DATA/recordings/$F" | tr '\n' ' ')"
sudo nice -n 15 ffmpeg -nostdin -hide_banner -loglevel error -y -ss 4 -i "$DATA/recordings/$F" -frames:v 1 -q:v 3 /tmp/v2_max_frame.jpg
stage 1920x1080w 15 standard
stage 640x480 40 standard
stage 1280x960 30 standard
stage 1920x1080 30 standard
echo "### back to 1920x1080 @10"
stage 1920x1080 10 standard
vcgencmd get_throttled
sudo journalctl -u picam --since "-4min" --no-pager -o cat | grep -v -E "^INFO|pam_unix|Start|Stop" | tail -10
