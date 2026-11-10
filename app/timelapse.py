"""Daily timelapse for PiCam.

While the camera is on, one live frame (already JPEG, with the timestamp) is
saved every `interval` seconds into frames/YYYY-MM-DD/. Shortly after midnight
the previous day is turned into timelapse_YYYY-MM-DD.mp4 using the Pi's
hardware H.264 encoder, at low priority and throttled read speed so the board
stays cool and within its power budget.
"""
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime

log = logging.getLogger("picam.timelapse")


class Timelapse:
    def __init__(self, get_frame, get_cfg, get_rotation, frames_root, out_dir, keep_days=30):
        self.get_frame = get_frame        # -> raw live JPEG bytes or None
        self.get_cfg = get_cfg            # -> {"enabled": bool, "interval": int}
        self.get_rotation = get_rotation  # -> clockwise display rotation (0/90/270)
        self.frames_root = frames_root
        self.out_dir = out_dir
        self.keep_days = keep_days
        self.building = None
        self.last_error = None
        self._last_shot = 0.0
        self._build_lock = threading.Lock()
        os.makedirs(frames_root, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)
        threading.Thread(target=self._loop, daemon=True, name="timelapse").start()

    def frames_today(self):
        d = os.path.join(self.frames_root, datetime.now().strftime("%Y-%m-%d"))
        try:
            return len([f for f in os.listdir(d) if f.endswith(".jpg")])
        except FileNotFoundError:
            return 0

    def _capture(self):
        frame = self.get_frame()
        if not frame:
            return
        day = datetime.now().strftime("%Y-%m-%d")
        d = os.path.join(self.frames_root, day)
        os.makedirs(d, exist_ok=True)
        n = len([f for f in os.listdir(d) if f.endswith(".jpg")])
        with open(os.path.join(d, f"{n:05d}.jpg"), "wb") as f:
            f.write(frame)

    def build(self, day, remove_frames=False):
        """Encode frames of `day` into an MP4. Returns the file name or None."""
        with self._build_lock:
            d = os.path.join(self.frames_root, day)
            if not os.path.isdir(d):
                return None
            n = len([f for f in os.listdir(d) if f.endswith(".jpg")])
            if n < 2:
                if remove_frames:
                    shutil.rmtree(d, ignore_errors=True)
                return None
            self.building = day
            name = f"timelapse_{day}.mp4"
            out = os.path.join(self.out_dir, name)
            tmp = out + ".tmp"
            cmd = ["nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-threads", "1", "-framerate", "24", "-readrate", "3"]
            rot = self.get_rotation()
            if rot:
                cmd += ["-display_rotation", str((360 - rot) % 360)]
            cmd += ["-i", os.path.join(d, "%05d.jpg"),
                    "-pix_fmt", "yuv420p", "-c:v", "h264_v4l2m2m", "-b:v", "2M",
                    "-movflags", "+faststart", "-f", "mp4", tmp]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
                if r.returncode == 0 and os.path.getsize(tmp) > 0:
                    os.replace(tmp, out)
                    log.info("timelapse built: %s (%d frames)", name, n)
                    self.last_error = None
                    if remove_frames:
                        shutil.rmtree(d, ignore_errors=True)
                    return name
                self.last_error = (r.stderr or "ffmpeg failed").strip()[-200:]
                log.warning("timelapse %s failed: %s", day, self.last_error)
            except Exception as e:
                self.last_error = str(e)
                log.exception("timelapse build")
            finally:
                self.building = None
                if os.path.exists(tmp):
                    os.remove(tmp)
            return None

    def build_today_async(self):
        day = datetime.now().strftime("%Y-%m-%d")
        threading.Thread(target=self.build, args=(day, False), daemon=True).start()

    def _housekeeping(self):
        today = datetime.now().strftime("%Y-%m-%d")
        for day in sorted(os.listdir(self.frames_root)):
            if day < today and os.path.isdir(os.path.join(self.frames_root, day)):
                self.build(day, remove_frames=True)
        cutoff = time.time() - self.keep_days * 86400
        for f in os.listdir(self.out_dir):
            p = os.path.join(self.out_dir, f)
            if f.endswith(".mp4") and os.path.getmtime(p) < cutoff:
                os.remove(p)

    def _loop(self):
        last_day = None
        started = time.time()
        time.sleep(15)
        while True:
            try:
                cfg = self.get_cfg()
                now = time.time()
                if cfg.get("enabled") and now - self._last_shot >= cfg.get("interval", 60):
                    self._last_shot = now
                    self._capture()
                day = datetime.now().strftime("%Y-%m-%d")
                # build finished days a few minutes after midnight; after a reboot,
                # wait 10 minutes so encoding does not add to the boot-time load
                due = (day != last_day and datetime.now().minute >= 5) if last_day else now - started > 600
                if due:
                    last_day = day
                    self._housekeeping()
            except Exception:
                log.exception("timelapse loop")
            time.sleep(5)
