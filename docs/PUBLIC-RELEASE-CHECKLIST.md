# Public source and release checklist

PiCam-Zero2W is public and MIT-licensed. Version 2.2.4 adds opt-in HTTPS. The repository release
is source-only; it is not a security certification or an installation on a physical camera.

## Evidence

- [v2.2.3 audit CI](https://github.com/mohammedgbr100-blip/PiCam-Zero2W/actions/runs/48473219499):
  unit, hold, Telegram, HTTP and reachable-history pattern checks passed (17 commits, 171
  unique Git blobs, zero findings).
- [v2.2.4 HTTPS CI](https://github.com/mohammedgbr100-blip/PiCam-Zero2W/actions/runs/48478855187):
  all camera-free suites including HTTPS passed after the rejection/connection-close fix.
- MIT license and font OFL notices, Arabic/English guides, SECURITY.md and sample configuration
  are present. The automatic history scanner detects common secret patterns and private-data
  paths, not every possible credential or identifying detail.
- Older private-range IP addresses in history were found in unit-test fixtures.
  Commit identity metadata is public on GitHub. No full independent historical/security audit
  or hardware validation is claimed.
- Fresh CI on the publication commit is mandatory before the automated version-specific
  release job runs. Follow [Actions](https://github.com/mohammedgbr100-blip/PiCam-Zero2W/actions)
  for the exact result.

## Before deployment or a future release

- Review source/history and dependency terms; rotate any genuinely exposed credentials.
  Do not bundle real configs, keys, camera output or private files.
- Follow [HTTPS setup](HTTPS.md). Keep PiCam off the public internet; never ignore certificate
  verification errors. HTTP remains the compatibility default, and separate RTSP/ONVIF
  traffic may remain unencrypted. Field mode is experimental.
- Use a separate authorized Pi and test scene to measure encrypted-stream performance and
  verify upgrade, rollback, certificate renewal and device trust.
- Preserve recordings and configuration; do not silently restart or change deployed devices.
- Releasing a source archive does not license or redistribute the separately installed OS
  packages or imply that all legal, privacy or security obligations have been reviewed.
