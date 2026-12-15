# RSLive heritage geocoder v2 — recovery

Recovery for [Issue #526](https://github.com/Antiokh/rslive_content/issues/526). This directory contains the exact recovered Python source, tests, Linux service/timer, original worker ZIP and Windows installer. The RGZ SQLite index is provided separately in `rgz_geocoder.zip` (not committed). No credentials, production data or migrations are included.

## Windows

Download `install-geocoder.ps1` and `rslive_heritage_geocoder_v2.zip` from this directory; place them next to your existing `rgz_geocoder.zip`. Read [README_WINDOWS.md](README_WINDOWS.md). Run locally as the intended Windows user:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install-geocoder.ps1
```

Python 3.10+ required. The original archive SHA256 is `7be9c8e664a7da3fddb71dfc7d76b7a69de04769e7343721fe8c60ceab114826`. The RGZ archive must be obtained separately from project files. Disable the old worker before starting this one. Default smoke configuration enables RGZ only; no publication or main registry updates.

## Source and verification

See [src/README.md](src/README.md) for configuration and architecture. Files are preserved byte-for-byte from the recovered archive and installer. Python tests and SQL EXPLAIN were completed in the preceding technical iteration; real Windows execution and real API/PostgreSQL integration are still unverified. No site build needed for this isolated tooling.
