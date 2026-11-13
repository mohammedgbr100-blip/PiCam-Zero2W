Stand-ins for `libcamera` and `picamera2`, so the camera-free tests (`tests/test_hold.py`,
`tests/stage_http.sh`) also run on a PC without a Raspberry Pi. They are used only when the
real libraries cannot be imported, and they cannot open a camera: any attempt raises.
