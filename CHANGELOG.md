# Changelog

## 0.9.0

First public release, split out of a private deployment repository.

- Doctor remapping moved to a **doctors file** (`PHR_SYNC_DOCTORS_FILE`, TOML, one
  `[[doctor]]` per person with `ids`, `aliases` and an optional `source` scope),
  replacing the inline `PHR_SYNC_DOCTOR_NAMES`. Convert each `id = Name` line to an
  `ids` entry and each `written name = Name` line to an `aliases` entry.
- `YOURPHR_URL`, `HA_URL` (and `FASTEN_URL` for `import-fasten`) are required; no
  site-specific defaults. `HA_HOST` defaults to empty, sending no Host override.
- `phr-sync check` validates the settings and the doctors file; `--version`.
- Licensed GPL-3.0-only, matching YourPHR.
- Packaged (`pyproject.toml`, `uv.lock`); the image installs exactly the lock.
- Stable ids, digests and the state file are unchanged from 0.8.x: no re-send needed.
