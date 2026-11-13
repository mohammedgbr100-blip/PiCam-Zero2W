"""Stand-in for picamera2.encoders (tests only)."""
from picamera2 import make

H264Encoder = make("H264Encoder")
MJPEGEncoder = make("MJPEGEncoder")


class Quality:
    VERY_LOW, LOW, MEDIUM, HIGH, VERY_HIGH = range(5)
