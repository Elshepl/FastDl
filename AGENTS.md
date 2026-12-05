# FastDL release workflow

- Before changing project files, save a dated and timed local backup under `.fastdl-local-preview/backups`.
- Apply the change to the local workspace first, then publish the next sequential FastDL patch release to GitHub. Keep the router, Windows EXE, and browser extension on the same public version.
- Check that GitHub Actions published the release and sent the update notification.
- When a reported problem is diagnosed, add a relevant check or a safe runtime failure record to FastDL diagnostics. Reports should distinguish the failed operation from current connectivity and omit secrets and paths meant to stay local.
- Leave router installation to the maintainer through the FastDL web interface.
