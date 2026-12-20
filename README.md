# OpenBMC Criterion 5 - Service Health Monitor

This source-only snapshot contains the deployed Criterion 5 monitor and its validation tools. The service checks systemd, a D-Bus CPU temperature probe, and Redfish ServiceRoot. Boot starts observation-only mode; bounded restart tests use an explicit, isolated demo configuration. This is not the full OpenBMC firmware tree or a flashable image.

| File | Contents |
| --- | --- |
| `criterion5` | Deployed Python monitor and restart policy |
| `criterion5.service.original` | Reference systemd unit definition |
| `unit.config` | Deployed effective service configuration |
| `wang-run.py` | On-device validation runner for an isolated demo Raspberry Pi |
| `verify.py` | Validator for the resulting evidence |

## Tested snapshot

Validated on a revised OpenBMC demo SD card on Raspberry Pi 4 on December 20, 2026. Unattended monitor startup was verified; the five validation categories passed three isolated runs each (15 total). The runner includes controlled service interruptions and is not intended for a production device. The repository snapshot does not include device logs, browser captures, credentials, private addresses, certificate pin data, or the firmware image.

## Source integrity

The five files match the verified deployed source archive byte for byte. `SHA256SUMS` lists their individual SHA-256 digests. On a system with GNU coreutils, verify from the repository root with `sha256sum -c SHA256SUMS`.

Verified original source archive SHA-256 (archive not included): `1f48fbfd8bbd6a5b04d6c31546636c6c4e1a9a79c66cf28961d955baf78db64a`.
