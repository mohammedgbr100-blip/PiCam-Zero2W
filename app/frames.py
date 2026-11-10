"""Picture helpers for frames taken from the camera streams.

Both camera streams are video YUV from libcamera: Rec.709, *limited* range (Y 16-235,
Cb/Cr 16-240). That matters in two places:

- A frame of the main (recording) stream has to be converted to RGB with that range and
  matrix, or the picture looks grey (blacks lifted, whites dimmed): yuv420_to_image().
- The live preview is hardware MJPEG of the limited-range lores stream. JPEG viewers read
  its samples as full range, so it looks flat. Pictures made from the preview (thumbnails,
  timelapse frames, fallback snapshots) get the range stretched back: fix_levels().
  The web page does the same for the live view with an SVG filter (id "lv" in index.html,
  slope 255/219, intercept -16/219).

Recorded H.264 clips are not affected: video players expect limited range.
"""
import numpy as np
from PIL import Image

# limited -> full range for 8-bit values: 16 -> 0, 235 -> 255
LEVELS = [min(255, max(0, round((i - 16) * 255 / 219))) for i in range(256)]


def fix_levels(img):
    """Stretch a decoded preview picture (RGB or L) from limited to full range."""
    return img.point(LEVELS * len(img.getbands()))


def yuv420_to_image(buf, w, h, stride, band=240):
    """Picamera2 YUV420 buffer (Rec.709, limited range) -> RGB PIL image.

    Integer maths in bands of rows, so a 1600x1200 frame needs only a few MB of
    temporary memory on a 512 MB Pi."""
    a = np.frombuffer(buf, np.uint8)
    cw = stride // 2
    ch = h // 2
    y = a[:stride * h].reshape(h, stride)
    u = a[stride * h:stride * h + cw * ch].reshape(ch, cw)
    v = a[stride * h + cw * ch:stride * h + 2 * cw * ch].reshape(ch, cw)
    out = np.empty((h, w, 3), np.uint8)
    band -= band % 2
    for r0 in range(0, h, band):
        r1 = min(h, r0 + band)
        Y = (y[r0:r1, :w].astype(np.int32) - 16) * 298                  # 1.164 * 256
        U = u[r0 // 2:(r1 + 1) // 2, :w // 2].astype(np.int32) - 128
        V = v[r0 // 2:(r1 + 1) // 2, :w // 2].astype(np.int32) - 128
        U = U.repeat(2, 0).repeat(2, 1)[:r1 - r0, :w]
        V = V.repeat(2, 0).repeat(2, 1)[:r1 - r0, :w]
        out[r0:r1, :, 0] = np.clip((Y + 459 * V + 128) >> 8, 0, 255)               # R: 1.793
        out[r0:r1, :, 1] = np.clip((Y - 55 * U - 136 * V + 128) >> 8, 0, 255)      # G: 0.213, 0.533
        out[r0:r1, :, 2] = np.clip((Y + 541 * U + 128) >> 8, 0, 255)               # B: 2.112
    return Image.fromarray(out)
