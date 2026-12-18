# RSLive heritage geocoder v2 — recovery

Recovery for [Issue #526](https://github.com/Antiokh/rslive_content/issues/526). This directory contains the updated Python source, tests, Linux service/timer, matching worker ZIP and Windows installer. The RGZ SQLite index is provided separately in `rgz_geocoder.zip` (not committed). No credentials, production data or migrations are included.

## Windows

Download `install-geocoder.ps1` and `rslive_heritage_geocoder_v2.zip` from this directory; place them next to your existing `rgz_geocoder.zip`. Read [README_WINDOWS.md](README_WINDOWS.md). Run locally as the intended Windows user:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install-geocoder.ps1
```

Python 3.10+ required. The current archive SHA256 is `e5e7f54c5241cbe5b667bbf1b1377e8f29a2f13f22eb6f51d729fb1eb2123405`. The RGZ archive must be obtained separately from project files. Disable the old worker before starting this one. Default smoke configuration enables RGZ only; no publication or main registry updates.

## Source and verification

See [src/README.md](src/README.md) for configuration and architecture. The installer ZIP tracks src. Run python -m unittest from src with TEST_RGZ_DB set to the local index.
