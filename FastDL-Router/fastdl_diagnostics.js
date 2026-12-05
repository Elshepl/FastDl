const startButton = document.getElementById("fastdlDiagnosticsStart");
const copyButton = document.getElementById("fastdlDiagnosticsCopy");
const status = document.getElementById("fastdlDiagnosticsStatus");
const report = document.getElementById("fastdlDiagnosticsReport");
const storagePaths = document.getElementById("fastdlDiagnosticsPaths");
const storagePathsText = document.getElementById("fastdlDiagnosticsPathsText");
const endpoint = "/api/diagnostics";
const components = { router: "Router", extension: "Browser extension", windows: "Windows Sync" };
const labels = {
  service: "FastDL service", storage: "Download storage", updates: "Update check",
  bridge: "Extension connection", pairing: "Router pairing", smb: "Primary SMB share", folder: "Sync folder",
  mount: "Active mount", filesystem: "Filesystem", mount_setup: "Mount configuration",
  smb_mapping: "Download folder covered by SMB", smb_permissions: "SMB file permissions",
  archive_smb: "Windows access to secondary archives",
};
const descriptions = {
  ok: "OK", pending: "Checking…", ready: "Available and writable",
  readable: "Readable", writable: "Writable", missing: "Missing or not configured",
  denied: "Permission denied or read-only", full: "No free space",
  restricted: "Some router files or folders block non-root SMB access",
  unavailable: "Unavailable", unreachable: "Could not connect or received an invalid response",
  timeout: "Did not respond in time", limited: "GitHub temporarily limited requests",
  background_unavailable: "The extension background process did not respond",
  router_unreachable: "The extension could not reach the FastDL diagnostics endpoint",
  mounted: "Mounted", internal: "Resolves to internal or virtual router storage",
  read_only: "Mounted read-only", fstab_configured: "Mount point listed in OpenWrt fstab",
  not_in_fstab: "Mounted; not listed in OpenWrt fstab",
  subtree: "Mounted filesystem subtree (for example a bind mount or subvolume)",
  mapped: "A configured SMB share covers this folder",
  not_exported: "No configured SMB share covers this folder",
  no_path: "Download folder is missing", unknown: "Could not determine",
  not_configured: "No secondary archive shares found", partial: "Only some checked archive shares were readable",
  some_unchecked: "The checked archives were readable; some are outside this run's probe limit",
};
let displayed = null;
let displayDeadline = 0;
let running = false;
let extensionRun = null;

async function request(data) {
  const options = { cache: "no-store", signal: AbortSignal.timeout(5500) };
  if (data) Object.assign(options, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
    body: JSON.stringify(data),
  });
  const response = await fetch(endpoint, options);
  if (!response.ok) throw new Error("FastDL diagnostics is unavailable.");
  return response.json();
}

function showReport(run, finished) {
  const lines = ["FastDL diagnostics"];
  for (const [component, title] of Object.entries(components)) {
    const result = run?.components?.[component];
    if (!result) {
      lines.push(`${title}: ${finished ? "No response during this check" : "Waiting…"}`);
      continue;
    }
    lines.push(`${title} v${result.version}`);
    for (const [check, value] of Object.entries(result.checks)) {
      lines.push(`  ${labels[check]}: ${descriptions[value] || (check === "filesystem" ? value : "Unknown")}`);
    }
    if (Array.isArray(result.storage_lines)) lines.push(...result.storage_lines);
    if (result.last_failure) lines.push("  " + result.last_failure);
  }
  report.value = lines.join("\n");
  report.hidden = false;
  copyButton.hidden = !finished;
  const paths = run?.storage_details;
  storagePaths.hidden = !paths;
  if (paths) {
    storagePathsText.textContent = [
      ["Configured download folder", paths.configured_path], ["Resolved folder", paths.resolved_path],
      ["Mount point", paths.mountpoint], ["Root in filesystem", paths.filesystem_root],
      ["Configured Move target", paths.move_target],
    ].filter(([, value]) => value).map(([label, value]) => `${label}: ${value}`).join("\n");
    for (const [index, volume] of (paths.volumes || []).entries()) {
      storagePathsText.textContent += `\nVolume ${index + 1} (${volume.device})\n  Active: ${volume.mountpoints.join(", ") || "none"}\n  Expected: ${volume.expected.join(", ") || "none"}`;
    }
    if (paths.unmatched_targets?.length) {
      storagePathsText.textContent += "\nMount targets without a detected volume: " + paths.unmatched_targets.join(", ");
    }
  }
}

function probeExtension(run) {
  if (!run || run.components.extension || extensionRun === run.id) return;
  extensionRun = run.id;
  window.postMessage({
    source: "fastdl-page", type: "FASTDL_DIAGNOSTICS_PROBE", requestId: run.id,
  }, location.origin);
}

window.addEventListener("message", event => {
  const message = event.data;
  if (event.source !== window || event.origin !== location.origin ||
      message?.source !== "fastdl-isp-ext" || message.type !== "FASTDL_DIAGNOSTICS_RESULT" ||
      !extensionRun || message.requestId !== extensionRun) return;
  request({
    action: "extension", id: message.requestId, version: message.version,
    checks: { bridge: message.bridge },
  }).catch(() => { if (extensionRun === message.requestId) extensionRun = null; });
});

async function poll() {
  if (running || (document.hidden && !displayDeadline)) return;
  running = true;
  try {
    const { run } = await request();
    probeExtension(run);
    if (displayDeadline && run?.id === displayed.id) displayed = run;
  } catch {
    // Keep partial results if FastDL goes offline.
  } finally {
    running = false;
    if (displayDeadline) {
      const results = displayed.components;
      const done = Date.now() >= displayDeadline ||
        (results.windows && results.extension && results.router && results.router.checks.updates !== "pending");
      showReport(displayed, done);
      if (done) {
        displayDeadline = 0;
        status.textContent = "Checks finished. Review the report before sharing.";
        startButton.disabled = false;
      }
    }
  }
}

startButton.addEventListener("click", async () => {
  startButton.disabled = true;
  copyButton.hidden = true;
  report.hidden = true;
  storagePaths.hidden = true;
  storagePaths.open = false;
  status.textContent = "Checking FastDL components…";
  try {
    const result = await request({ action: "start" });
    if (!result.run) throw new Error("Could not start diagnostics.");
    displayed = result.run;
    displayDeadline = Date.now() + 23000;
    showReport(displayed, false);
    await poll();
  } catch {
    status.textContent = "Could not start diagnostics on the router.";
    startButton.disabled = false;
  }
});

copyButton.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(report.value);
    status.textContent = "Report copied.";
  } catch {
    report.focus();
    report.select();
    status.textContent = "Report selected. Copy it using your browser.";
  }
});

window.setInterval(poll, 5000);
