# Native HTTPS (v2.2.4)

HTTPS is opt-in to preserve existing deployments. When enabled, the configured port serves TLS
only: plain HTTP is rejected, not redirected. No cloud account, public DNS, port forwarding or
paid certificate is required for a private network. The browser must trust the issuing CA and
the address it visits must match a certificate Subject Alternative Name (SAN).
TLS does not encrypt the separate CAM-02 RTSP/ONVIF connection. Do not expose PiCam to the internet.

## Prepare a trusted certificate

Use a certificate from your organization's CA, a locally administered CA, or another trusted
issuer. For a private LAN, create a CA on a separate trusted administration machine, issue a
server certificate with the Pi's stable LAN DNS name or IP as a SAN, and install the CA's
**public certificate only** into the trust stores of authorized viewing devices. Keep the CA
private key offline and never copy it onto the Pi. Do not accept certificate warnings or turn
verification off. Certificate expiry and renewal are the operator's responsibility.

Install the server certificate chain and private key under a root-controlled directory readable
by the service account (default `picam`). For example, certificate 0644, private key 0640
root:picam, directory 0750 root:picam. Never put keys, certificates or live configuration in Git.
If upgrading from HTTP, back up the existing config and arrange a separate SSH/console route
before switching; schedule a short restart window.

## Configure

After installing the updated application, edit `/etc/picam/config.json` as root, retaining all
existing settings. Add these keys together (example names/paths, replace with your own):

```json
{
  "tls_enabled": true,
  "tls_cert": "/etc/picam/tls/server.crt",
  "tls_key": "/etc/picam/tls/server.key",
  "tls_host": "picam.home.arpa",
  "tls_ca": "/etc/picam/tls/ca.crt",
  "localhost_read": false
}
```

`tls_host` must be the SAN DNS name or IPv4 address. For browser access configure local DNS
or use a certificate with the fixed IP SAN. `tls_ca` is used by the CLI; leave it empty if
the issuer is in the system trust store. `localhost_read: false` is recommended, especially
behind a proxy. It requires authentication for metadata too; use the web UI or an authenticated
client (including `sudo picamctl status` over HTTPS) for status. The service checks the
certificate/key at startup and does not fall back to HTTP if loading fails. Ensure the key is usable without a password prompt.

```bash
sudo systemctl restart picam
sudo systemctl status picam
sudo picamctl url
```

Open the reported HTTPS URL using the trusted certificate. Verify the browser shows a valid
certificate before entering credentials. The local control CLI connects to loopback with
the configured certificate hostname and validates the issuing CA. Use sudo for commands on
HTTPS installations because the configuration is protected; sudo picamctl status authenticates
and verifies the certificate. Unauthenticated status is refused when localhost_read is disabled.
The development HTTP login proxy is not available under TLS.

## Rollback and limitations

If startup fails, inspect `journalctl -u picam`, restore the saved configuration, and restart
from the separate SSH/console route. Do not disable certificate checks. Returning to HTTP
exposes credentials on the local network again; only do so on an isolated trusted network.
HTTPS protects transport, not the camera's physical environment, stored recordings, or a
compromised client. Raspberry Pi Zero 2 W encryption/streaming performance must be measured
on real hardware; CI uses camera stubs, not a physical camera.
