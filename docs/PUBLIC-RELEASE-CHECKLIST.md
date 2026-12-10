# v2.2.3 public-release checklist

Status: **candidate, not approved for publication**. No change to repository visibility or to a deployed Raspberry Pi.

## Evidence reviewed

- Original main: 093241b6de00fcf077d011755886a8bd29728a80. Nine commits were listed, and both original branches pointed to that commit. Commit author/committer email metadata used noreply addresses.
- Historical tree inventory: 164 unique blobs, 59 distinct paths. No unexpected file extensions were observed in that inventory. Selected current and historical source/configuration files were screened for common credential patterns; no credential-pattern match was found in that subset. Older unit-test fixtures contain private-range example addresses; review their provenance before publishing. The complete historical content review has NOT been completed.
- MIT license, font notices and both full OFL texts, Arabic/English documentation, SECURITY.md, and example configuration exist. System dependencies are installed separately; their terms and redistribution implications still need review before distributing any bundled image.
- The latest original commit records 197 unit, 27 hold, 8 Telegram, and 155 HTTP checks passing on WSL. These are historical claims, not a fresh run.

## New camera-free CI

The workflow checks syntax, screens reachable history, runs the unit, hold, simulated Telegram and isolated HTTP suites on Ubuntu. It does not run install.sh, access hardware, send Telegram messages, or deploy. Automatic execution is limited to public repositories; manually opting in on the private repository may consume Actions minutes. Review the results before merging.

## Remaining security/privacy gates

- Run the history scanner and a maintained secret scanner against all refs; manually review historical content, commit metadata, network identifiers, and any GitHub issues/releases/attachments before publication. Pattern checks cannot establish absence of secrets. Rotate any exposed credentials before publication and sanitize history if needed.
- Plain HTTP Basic authentication is unsuitable on untrusted networks. Keep the service off the public internet; use a trusted VPN or authenticated HTTPS reverse proxy with localhost_read disabled. Review and test the deployment-specific configuration; do not silently change existing devices.
- Network-camera RTSP/ONVIF traffic may be unencrypted; use a separate camera network/account. Presence detection is not an authentication factor. Field mode remains experimental and not approved for unattended deployment.
- Review consent and recording/privacy obligations, installer privilege boundaries, and third-party dependency licenses. Verify no personal images or recordings are distributed.
- Hardware tests require an authorized, separate Raspberry Pi and test scene. No hardware test or production deployment was performed in this audit.

## Release candidate

Version: v2.2.3 (already in application). Suggested release: source-only, MIT, with existing hardware/platform requirements and security limitations clearly stated. Do not create a tag, publish, merge, or change visibility until the owner reviews the remaining gates and fresh test evidence.
