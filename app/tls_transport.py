"""Optional native TLS and verified local-client connection settings."""
import json
import os
import re
import ssl
import sys


def enabled(config):
    value = config.get("tls_enabled", False)
    if not isinstance(value, bool):
        raise ValueError("tls_enabled must be true or false")
    return value


def local_endpoint(config):
    """Return local client URL, curl --connect-to value and optional CA path."""
    port = config.get("port", 9000)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("invalid port")
    if not enabled(config):
        return f"http://127.0.0.1:{port}", "", ""
    host = config.get("tls_host", "localhost")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", host):
        raise ValueError("tls_host must be a DNS name or IPv4 address")
    ca = config.get("tls_ca", "")
    if not isinstance(ca, str) or (ca and (not os.path.isabs(ca) or any(ord(c) < 32 for c in ca))):
        raise ValueError("tls_ca must be an absolute CA certificate path or empty")
    return f"https://{host}:{port}", f"{host}:{port}:127.0.0.1:{port}", ca


def server_context(config):
    if not enabled(config):
        return None
    local_endpoint(config)
    cert, key = config.get("tls_cert"), config.get("tls_key")
    if not all(isinstance(p, str) and os.path.isabs(p) for p in (cert, key)):
        raise ValueError("tls_cert and tls_key must be absolute paths")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key, password=lambda: "")
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as f:
        config = json.load(f)
    print("\n".join(local_endpoint(config)))
