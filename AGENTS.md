# FastDL release workflow

- Before changing project files, save a dated and timed local backup under `.fastdl-local-preview/backups`.
- Apply the change to the local workspace first, then publish the next sequential FastDL patch release to GitHub. Keep the router, Windows EXE, and browser extension on the same public version.
- Check that GitHub Actions published the release and sent the update notification.
- When a reported problem is diagnosed, add a relevant check or a safe runtime failure record to FastDL diagnostics. Reports should distinguish the failed operation from current connectivity and omit secrets and paths meant to stay local.
- Leave router installation to the maintainer through the FastDL web interface.

# Lessons learned & invariants (do not regress)

## Windows packaging & antivirus false positives
- Never switch `FastDL-Windows-Sync` back to an unsigned PyInstaller `--onefile` binary or enable UPX, and never reintroduce a hidden `powershell.exe -NoProfile -ExecutionPolicy Bypass` `.ps1` self-updater in `FastDL-Windows-Sync/fastdl_app_update.py`. Both combinations trigger Windows Defender cloud ML detections (`Trojan:Win32/Bearfoos.A!ml`, `Cloxer`) on fresh GitHub releases.
- Keep `FastDL-Windows-Sync/Build FastDL Sync.ps1` building PyInstaller `--onedir` packaged inside the Inno Setup installer (`FastDL-Sync-Setup-<version>.exe`), with `fastdl-windows-update.json` including `asset` and `"mode": "installer"`, and `fastdl_app_update.py` invoking the verified installer silently (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`).
- Keep the `FastDLWindowsSyncRunning` Win32 mutex and `stop.signal` graceful exit check in `FastDL-Windows-Sync/fastdl_tray.py` aligned with Inno Setup's `PrepareToInstall` so upgrades close the tray app cleanly before copying files.
- Always resolve `$OutputPath` to an absolute path in `Build FastDL Sync.ps1` before running `ISCC.exe` (Inno Setup resolves relative `OutputDir` relative to the `.iss` file directory), and update `fastdl_version.py` before local test builds.

## Router USB permissions & SMB access (`ext4`)
- FastDL runs on OpenWrt as `root`, while OpenWrt `samba4`/`ksmbd` typically accesses shares as a non-root user (`nobody`). On POSIX USB drives (`ext4`, etc.), `0o600` files or `0o700` directories block SMB metadata/reads (`lstat()` -> `WinError 59`, Explorer -> `File Access Denied` / `0x80004005`) even while the root share folder itself is readable.
- Any file or folder created, uploaded, edited, copied, or moved onto a USB mount (`usb.root != "/"`) in `FastDL-Router/fastdl_files.py` (or `fastdl.py`) must be world-readable/traversable (`0o644` for files, `0o755` for directories, suppressing `OSError` on FAT/NTFS), while keeping router `/` system writes private (`0o600`/`0o700`).
- Keep `FileManager.heal_usb_smb_permissions()` running on router startup (daemon thread in `fastdl.py`) and during File Manager listing/sync (`_list`, `_completed_sync_files`, `_disk_sync_entries`, `smb_manual_entries`) so existing `root`-owned `0o600`/`0o700` USB entries are healed immediately on boot without waiting for a sync poll.
- Keep the `smb_permissions` check in `FastDL-Router/fastdl_diagnostics.py` (scanning ancestors up to the mountpoint boundary as well as the download tree) so SMB permission lockouts are immediately distinguishable from network/share issues.

## Chrome Web Store & extension packaging
- Keep the unified FastDL version line strictly increasing from `1.8.0` upward (`1.8.1`, `1.8.2`, ...): Chrome Web Store strictly rejects `manifest.json` `"version"` values lower than or equal to the previously uploaded `1.6.0` on item `lnfbaipheddoppfgaacllpbjnhjdoija`, and `v1.8.0`+ sorts cleanly above legacy `v1.7.0`–`v1.7.3` git tags in `.github/workflows/router-release.yml`. Never reset the version back to `1.0.x`.
- Keep both extension packages in sync on every extension/version release: the AES-256 encrypted `FastDL-ISP-Extension-Encrypted.zip` for GitHub releases, and an unencrypted `.zip` (`manifest.json` at root) for Chrome Web Store (`Unlisted` visibility) when submitting store updates.
- Whenever permissions in `FastDL-ISP-Extension-v1.6.0-v4/manifest.json` change (including `activeTab`, `debugger`, `browsingData`, `offscreen`, `cookies`, `host_permissions`, or `optional_host_permissions`), update both `FastDL-ISP-Extension-v1.6.0-v4/privacy.html` and `docs/privacy.html` (published via GitHub Pages on `main` `/docs` at `https://elshepl.github.io/FastDl/privacy.html`) and update the Chrome Web Store Privacy practices justifications to match.

## Git & release safety
- Before running `git tag vX.Y.Z`, verify `git commit` succeeded (never chain `git commit ...; git tag ...` without checking exit code, and ensure `user.name`/`user.email` are set) because pushing a `v*` tag immediately starts `FastDL Unified Release` on GitHub Actions.
- Never commit or write archive passwords, local machine paths, or `fastdl-update-channel.json` topics into docs, diagnostics, or logs.

## Stable and beta releases
- Keep the numeric version unique across channels. Publish a stable tag `vX.Y.Z` from `main` and a beta tag `beta-vX.Y.Z` from `beta`. Merge approved code before preparing a new stable version.
- Stable stays GitHub Latest. Beta is a prerelease and has a separate feed and notification. Wait for packaging, feed verification, and notifications to finish successfully before reporting a release.
- Keep beta changes compatible with the supported stable router, Windows installer and persisted settings. Test mixed versions and an explicit beta-to-stable return before publishing beta changes that affect storage or pairing.

## Router HTTPS update recovery
- Retain the IPv4 loopback-only legacy GET /api/update/version probe on the primary listener for upgrades from 1.8.1 through 1.8.4. Never dispatch plaintext requests from that compatibility path to the general web handler or expose it on LAN addresses.
- Test the old updater against a real TLS listener before releasing a compatible router package. The current updater should select TLS from the service configuration and verify the configured leaf certificate before requesting health.
