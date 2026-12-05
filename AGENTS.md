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

## Git & release safety
- Before running `git tag vX.Y.Z`, verify `git commit` succeeded (never chain `git commit ...; git tag ...` without checking exit code, and ensure `user.name`/`user.email` are set) because pushing a `v*` tag immediately starts `FastDL Unified Release` on GitHub Actions.
- Never commit or write archive passwords, local machine paths, or `fastdl-update-channel.json` topics into docs, diagnostics, or logs.
