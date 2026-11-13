"""Stand-in for picamera2 (tests only, see tests/stubs/README.md)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _stand_in import make  # noqa: E402

Picamera2 = make("Picamera2")
MappedArray = make("MappedArray")
