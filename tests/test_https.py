"""Exercise the real PiCam HTTPS listener without camera hardware or a production install."""
import base64
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import tls_transport


class HTTPSIntegration(unittest.TestCase):
    def test_tls_listener(self):
        self.assertIsNone(tls_transport.server_context({}))
        self.assertRaises(ValueError, tls_transport.server_context, {"tls_enabled": "false"})
        with tempfile.TemporaryDirectory(prefix="picam-https-") as tmp:
            p = Path(tmp)
            cert, key = p / "server.crt", p / "server.key"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-days", "1", "-subj", "/CN=localhost",
                            "-addext", "subjectAltName=DNS:localhost",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            cfg = dict(port=port, user="admin", password="test-only", data_dir=str(p),
                       localhost_read=False, boot_camera="last", min_free_gb=0,
                       tls_enabled=True, tls_cert=str(cert), tls_key=str(key),
                       tls_host="localhost", tls_ca=str(cert))
            self.assertRaises(OSError, tls_transport.server_context, dict(cfg, tls_key=str(p / "missing")))
            self.assertRaises(ValueError, tls_transport.local_endpoint, dict(cfg, tls_host="bad/host"))
            self.assertEqual(tls_transport.local_endpoint(cfg),
                             (f"https://localhost:{port}", f"localhost:{port}:127.0.0.1:{port}", str(cert)))
            self.assertEqual(tls_transport.server_context(cfg).minimum_version, ssl.TLSVersion.TLSv1_2)
            (p / "config.json").write_text(json.dumps(cfg))
            (p / "state.json").write_text(json.dumps({"camera_on": False, "mode": "off"}))
            env = dict(os.environ, PICAM_CONFIG=str(p / "config.json"),
                       PYTHONPATH=str(ROOT / "tests" / "stubs"))
            ctx = ssl.create_default_context(cafile=str(cert))
            auth = "Basic " + base64.b64encode(b"admin:test-only").decode()
            def request(method, path, headers=None, body=None, context=ctx, host="localhost"):
                c = http.client.HTTPSConnection(host, port, context=context, timeout=4)
                try:
                    c.request(method, path, body=body, headers=headers or {})
                    response = c.getresponse()
                    return response.status, response.read()
                finally:
                    c.close()
            with (p / "server.log").open("w+") as log:
                proc = subprocess.Popen([sys.executable, str(ROOT / "app" / "picam.py")],
                                        env=env, stdout=log, stderr=log)
                try:
                    for _ in range(80):
                        if proc.poll() is not None:
                            self.fail("HTTPS process exited before listening")
                        try:
                            if request("GET", "/api/status")[0] == 401:
                                break
                        except (OSError, http.client.HTTPException):
                            time.sleep(0.15)
                    else:
                        self.fail("HTTPS process did not become ready")
                    self.assertEqual(request("GET", "/api/status")[0], 401)
                    headers = {"Authorization": auth}
                    status, data = request("GET", "/api/status", headers)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(data)["version"], "2.2.4")
                    self.assertEqual(request("GET", "/", headers)[0], 200)
                    self.assertEqual(request("HEAD", "/stream.mjpg", headers)[0], 200)
                    post = dict(headers, **{"Content-Type": "application/json"})
                    body = '{"mode":"off"}'
                    self.assertEqual(request("POST", "/api/mode", dict(post, Origin=f"https://localhost:{port}"), body)[0], 200)
                    self.assertEqual(request("POST", "/api/mode", dict(post, Origin=f"http://localhost:{port}"), body)[0], 403)
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        request("GET", "/api/status", context=ssl.create_default_context())
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        request("GET", "/api/status", host="127.0.0.1")
                    plain = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        with self.assertRaises((OSError, http.client.HTTPException)):
                            plain.request("GET", "/api/status")
                            plain.getresponse()
                    finally:
                        plain.close()
                    # A silent handshake must not block accept() or unrelated clients.
                    with socket.create_connection(("127.0.0.1", port), timeout=3):
                        self.assertEqual(request("GET", "/api/status", headers)[0], 200)
                    # Exercise the exact verified curl transport used by picamctl.
                    url, connect, ca = tls_transport.local_endpoint(cfg)
                    result = subprocess.run(["curl", "-q", "--noproxy", "*", "--connect-to", connect,
                                             "--cacert", ca, "-fsS", "--max-time", "5",
                                             "-H", "Authorization: " + auth, url + "/api/status"],
                                            check=True, capture_output=True)
                    self.assertEqual(json.loads(result.stdout)["version"], "2.2.4")
                    # Repeated connections must release raw socket accounting slots.
                    for _ in range(20):
                        self.assertEqual(request("GET", "/api/status", headers)[0], 200)
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    if sys.exc_info()[0] is not None:
                        log.seek(0)
                        print(log.read()[-8000:])


if __name__ == "__main__":
    unittest.main(verbosity=2)
