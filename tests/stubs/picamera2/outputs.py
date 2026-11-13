"""Stand-in for picamera2.outputs (tests only)."""
from picamera2 import make

CircularOutput2 = make("CircularOutput2")
FileOutput = make("FileOutput")
PyavOutput = make("PyavOutput")
