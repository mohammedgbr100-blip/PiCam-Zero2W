# Camera notes (OV5647, Pi Zero 2 W)

Things learned by measuring, not from the datasheet. Read this before changing rotation,
sensor modes or frame-rate limits.

## Sensor

OV5647, 5 MP, active area 2592x1944 starting at (16, 6), 1.4 µm pixels, GBRG Bayer, 10-bit.
Fixed-focus lens (on most modules the lens can be turned to refocus).

## Sensor modes

Measured with `tests/probe_quality.py` (libcamera 0.7.2). "Sensor area" is the part of the
pixel array the mode reads (`crop_limits`); 100 % = full field of view.

| Readout | Max fps | crop_limits | Sensor area | Used by preset |
|---|---|---|---|---|
| 640x480 (4x4 binned) | 58.9 | (32, 6, 2560, 1920) | 98 % | **never used**, see colour bug |
| 1296x972 (2x2 binned) | 46.3 | (16, 6, 2592, 1944) | 100 % | `640x480`, `1280x960` |
| 1920x1080 (centre crop) | 32.8 | (364, 440, 1928, 1080) | 41 % | `1920x1080` ("TELE") |
| 2592x1944 (full 5 MP) | 15.6 | (16, 6, 2592, 1944) | 100 % | `1920x1080w`, `1440x1080`, 5 MP stills |

The output size also matters: a 16:9 output from the full readout (`1920x1080w`) cuts the
top and bottom, so it uses 75 % of the sensor. Only 4:3 outputs keep the whole field of view.

PiCam always asks libcamera for a specific readout (`sensor={"output_size": ...}`), because
the automatic choice changes between libcamera versions.

## Encoder limits

The VC4 H.264 encoder accepts frames up to 1920x1920 (V4L2), but stays within H.264 level 4.2
(at most 8192 macroblocks per frame). Tested at 10 fps from the 5 MP readout:

| Size (4:3, full view) | Macroblocks | Result |
|---|---|---|
| 1440x1080 | 6075 | works |
| 1600x1200 | 7500 | works (largest standard 4:3 size) |
| 1920x1440 | 10800 | refused (`ProcessLookupError`), and the encoder stays unusable until the process exits |

With a bitrate target the encoder uses much less than the target on a quiet scene (about 2.3 of
4.7 Mbps at 1440x1080@15), so the target is a ceiling, not the real file size.

5 MP is only possible as a still photo (`POST /api/still`); the pipeline is rebuilt for it and
the video pauses for about 4 seconds.

## Preview vs recording

The live preview is a separate small stream (`lores`, 640x480 for 4:3 presets) compressed with
hardware MJPEG at Picamera2's default MEDIUM quality, about 9 KB per frame. Two consequences:

- it is much softer than the recording, and the browser stretches it to the screen size;
- the stream is limited-range video YUV (16-235), but JPEG viewers expect full range, so the
  preview looks grey and flat (measured black/white points about 41/190, against 7/220 for a
  decoded recording). Up to 2.0, SNAP photos, Telegram photos, thumbnails and the timelapse were
  taken from this stream, so they inherited both problems.

Recordings (H.264, High profile) decode with the correct range.

Since 2.1:
- the page stretches the preview's levels back (SVG filter `lv`: slope 255/219, intercept -16/219);
- SNAP, `/snapshot.jpg` and Telegram photos come from the **main** stream, converted with
  `frames.yuv420_to_image()` (Rec.709, limited range). About 1.1 s of one core at 1600x1200;
- thumbnails and timelapse frames still come from the preview, with `frames.fix_levels()`;
- the `hq` preview (960x720, MJPEG HIGH) is about 26 KB per frame against 9 KB.

Measured (20 s, recording + preview together, whole-system CPU):

| Setting | Recording | Preview | CPU |
|---|---|---|---|
| 1440x1080 @15, 0.20 bpp, preview 640x480 MEDIUM (2.0 default at MAX) | 2.26 Mbps | 1.07 Mbps | 11 % |
| 1440x1080 @10, 0.35 bpp, preview 960x720 HIGH | 1.73 Mbps | 2.06 Mbps | 12 % |
| 1600x1200 @10, 0.30 bpp, preview 960x720 HIGH | 1.87 Mbps | 2.20 Mbps | 11 % |

In service after the 2.1 deploy (1600x1200 @10, ultra, HQ preview, 10 minutes, mains adapter):
ScalerCrop (16, 6, 2592, 1944) = 100 % of the active area; a finished 10-minute clip averaged
2.24 Mbps (166 MB); the service used 10-11 % of the four cores (about 40 % of one core), the
whole system 13-18 %; 63-67 °C; no throttling or under-voltage. A full-size SNAP takes about 1 s.

## Colour under changing room light

Auto white balance follows the light in the room. When the light source changes (lamps switched
on or off, a dim emergency light, strongly coloured walls lit by it) the whole picture can turn
pink or red and come back on its own; measured whole-frame R/G from 0.96 up to 2.4 in one session.
Each camera start resets the balance, so the first seconds after a restart look neutral, and
some adaptive steps of the ISP then take a few minutes to settle.

The `awb` presets are not fixed: each one is auto white balance limited to a colour-temperature
range from the tuning file (`indoor` 3000-5000 K, `daylight` 5500-6500 K, `auto` 2500-8000 K ...).
They move the picture only along the warm-cool line and cannot remove a magenta (too little
green) cast. Only `manual` (`awb_r`, `awb_b` = fixed red and blue gains) is truly fixed.

Measured on 2026-11-10, indoors, room with strongly coloured walls:
- under normal indoor light auto settles at about 7000 K and a white sheet reads R/G 1.02, B/G 1.13
  (slightly magenta); the whole frame reads redder (R/G 1.38) because of the walls' own colour;
- a dim, very red light source gave a white sheet R/G 2.46: no automatic mode can correct that;
- when the normal light came back, auto was back within 20 s.

Live test (3 minutes, steady light 43-51 lux, a white sheet as neutral reference, CIELAB colour
error = distance of the sheet from neutral in a*/b*; lower is better):

| White balance | Paper R/G | Paper B/G | Paper a*, b* | Colour error |
|---|---|---|---|---|
| `auto` (settled ~7200 K) | 1.00 | 1.13 | +4.9, -12.6 | **13.3-13.7** (best measured) |
| `indoor` (settled ~5140 K) | 0.98 | 1.23 | +8.0, -21.9 | 21.0-23.7 |
| `manual` 1.51 / 0.81 | 0.97 | 0.85 | -7.9, +15.7 | 17.6 |
| `manual` 1.61 / 1.17 | 1.03 | 1.19 | +8.3, -16.5 | 18.5 |
| `manual` 1.53 / 0.80 | 0.97 | 0.83 | -8.4, +17.6 | 19.3-19.7 |

Between the two measured manual points the paper would be neutral at about awb_r 1.57 /
awb_b 0.97 (interpolated, not yet captured). The camera's tone curve is not sRGB, so a one-step
"multiply by the measured ratio" calibration overshoots; step in smaller corrections.

## The colour bug (why rotation is done in software)

With **both** sensor flips (= 180°), the 1920x1080 readout returns the wrong Bayer order: the
picture turns red (red channel 2 to 15 times too strong). The 640x480 readout does it with
**any** flip. The 1296x972 and 2592x1944 readouts are fine. This was measured with
libcamera 0.7.2 on Raspberry Pi OS 13.

So the rule in `optics.py` and `apply_settings()`:

1. never flip vertically at the sensor;
2. never use the 640x480 readout (the `640x480` preset reads 1296x972 and scales down);
3. mirror = horizontal sensor flip only (that one is safe in the modes used);
4. 90, 180 and 270 are applied where the picture is consumed (browser CSS, PIL, ffmpeg
   `-display_rotation`, EXIF orientation).

If you add a camera module or change a mode, check the colours at rotation 0 and 180 with
mirror on and off. Compare the average R/G/B of a snapshot against one taken with no flips.

## Exposure and low light

- Stock tuning stops auto exposure at 66 ms (120 ms in "long" mode).
- PiCam adds a custom exposure profile to the tuning at start-up (`optics.slow_shutter_tuning`)
  that allows up to 3 s. The IMAGING panel's LOW LIGHT factor N lets a frame last up to N
  frame times in the dark, so the frame rate drops at night instead of the picture going black.
- Measured: 0.74 s exposure in a dark room with LOW LIGHT 8x at 10 fps.
- Manual exposure: `exposure: "manual"` with `shutter_us` and `gain`. Going back to `"auto"`
  re-enables AE.

## Zoom

`ScalerCrop` selects a part of the readout; the ISP scales it to the output size. Zoom up to 6x.
In the 2592x1944 modes the first part of the zoom loses no detail, because the sensor has more pixels than the output (about 1.35x for `1920x1080w`, 1.8x for `1440x1080`; `lossless_zoom` in the status).
The crop coordinates need no correction for mirror (checked live).

## Measured load (Pi Zero 2 W, good power supply, short runs)

| Mode | fps | CPU of the service | Note |
|---|---|---|---|
| 1920x1080 | 10 | 22 % | |
| 1440x1080 (5 MP readout) | 15 | 32 %, 48 % while recording | |
| 640x480 | 40 | 43 % | |
| 1280x960 | 30 | 42 % | |
| 1920x1080 | 30 | 47 % | 61 °C after a short run; no long soak test yet |

`vcgencmd get_throttled` stayed `0x0` in all of these. On a weak supply the Pi reset itself
under heavy load in earlier versions; `max_pixel_rate` exists for that case.

## Power and SD card

- Under-voltage shows in the status (`power_ok`, `power_dipped`) and is sent to Telegram.
- An ageing SD card can return a bad page that then sits in the page cache and crashes every
  start of libcamera. `system/picam-precheck` detects that and drops the cache.
