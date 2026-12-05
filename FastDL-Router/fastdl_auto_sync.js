import { nextAutoSyncFile, pendingSync, savedDestination, syncFiles } from "./fastdl_sync.js?v=5";

const configKey = "fastdl-auto-sync-config";
const statusKey = "fastdl-auto-sync-status";
const secureSync = window.isSecureContext && location.protocol === "https:";
const priorityRates = new Map([["low", 1_000_000], ["medium", 2_000_000], ["high", 0]]);
const enabled = document.getElementById("fastdlAutoSync");
const windowsPair = document.getElementById("fastdlWindowsPair");
const windowsPairStatus = document.getElementById("fastdlWindowsPairStatus");
const windowsCodeField = document.getElementById("fastdlWindowsPairCodeField");
const windowsCode = document.getElementById("fastdlWindowsPairCode");
const transportSelect = document.getElementById("fastdlAutoSyncTransport");
const priority = document.getElementById("fastdlAutoSyncPriority");
const settingsStatus = document.getElementById("fastdlAutoSyncSettingsStatus");
const pageStatus = document.getElementById("fastdlAutoSyncPageStatus");
const control = document.getElementById("fastdlAutoSyncControl");
const trigger = control?.querySelector("summary");
const panel = control?.querySelector(".sync-panel");
const deviceLabel = panel?.querySelector("[data-sync-device]");
const pauseButton = panel?.querySelector("[data-sync-toggle]");
const quickPriority = panel && priority?.cloneNode(true);
const progress = panel?.querySelector("[data-sync-progress]");
const progressBar = progress?.querySelector("progress");
let config = readConfig();
let routerEnabled = null;
let routerTransport = "auto";
let activeTransport = "https";
let smbPriority = "high";
let smbProgress = null;
let windowsName = "";
let pairingNotice = "";
let pairingTimer;
let routerVersion = 0;
let updatingRouter = false;
let routerError = "";
let checkingRouter = false;
let controller;
let timer;
let running = false;
let retryRequested = false;
let lastBadge = "";
let lastMessage = "";
let lastProgressAt = 0;

if (quickPriority) {
  quickPriority.id = "fastdlAutoSyncQuickPriority";
  quickPriority.setAttribute("aria-label", "Auto-sync priority");
  pauseButton.before(quickPriority);
}
if (control) {
  control.hidden = false;
  panel.querySelector(".sync-actions").hidden = !secureSync;
  if (secureSync) pauseButton.addEventListener("click", () => setRouterEnabled(!syncEnabled()));
  control.addEventListener("toggle", () => { if (control.open) refreshRouterState(); });
}

function formatBytes(bytes) {
  if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(2) + " GB";
  if (bytes >= 1024 ** 2) return (bytes / 1024 ** 2).toFixed(1) + " MB";
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + " KB";
  return Math.round(bytes) + " B";
}

function readConfig() {
  try {
    const saved = JSON.parse(localStorage.getItem(configKey));
    const priority = priorityRates.has(saved?.priority) ? saved.priority
      : saved?.rate === 0 ? "high" : saved?.rate === 1 ? "low" : "medium";
    return { enabled: saved?.enabled === true, priority };
  } catch {
    return { enabled: false, priority: "medium" };
  }
}

function post(type, data) {
  window.postMessage({ source: "fastdl-page", type, ...data }, location.origin);
}

function render() {
  let state;
  try { state = JSON.parse(localStorage.getItem(statusKey)); } catch {}
  let message = "Checking auto-sync on the router…";
  if (routerEnabled === false) message = "Auto-sync is off on the router.";
  if (routerEnabled === true) message = config.enabled ? state?.message || "Auto-sync is waiting."
    : "Auto-sync is on at the router. This browser is paused.";
  if (routerEnabled && activeTransport === "smb") {
    message = smbProgress?.stage === "checking" ? "SMB · Verifying existing file"
      : smbProgress?.stage === "waiting" ? "SMB · Waiting for the share to respond"
      : smbProgress ? "SMB · Copying" : "SMB · Waiting for completed downloads.";
  }
  if (routerEnabled && !activeTransport) message = "SMB · Waiting for the Windows sync client and SMB share.";
  if (routerEnabled && activeTransport === "https") message = secureSync ? "HTTPS · " + message
    : "HTTPS · Status for browser transfers is shown in the browser running them.";
  if (routerError) message = routerError;
  const unavailable = routerEnabled === null || updatingRouter;
  if (transportSelect) {
    transportSelect.value = routerTransport;
    transportSelect.disabled = unavailable || !secureSync;
  }
  if (windowsPair && !secureSync) windowsPair.disabled = true;
  if (windowsPairStatus) {
    windowsPairStatus.textContent = pairingNotice || (windowsName ? windowsName + " connected" : "No Windows client connected.");
  }
  const selectedPriority = activeTransport === "https" ? config.priority : smbPriority;
  if (enabled) {
    enabled.checked = routerEnabled === true;
    enabled.disabled = unavailable || !secureSync;
    priority.value = selectedPriority;
    priority.disabled = unavailable || !secureSync;
    settingsStatus.textContent = message;
  }
  if (control) {
    const native = activeTransport === "smb";
    const transfer = routerEnabled && native && smbProgress ? {
      ...smbProgress,
      percent: smbProgress.total ? Math.floor(100 * smbProgress.bytes / smbProgress.total) : 0
    } : canSync() && state?.code === "syncing" ? state.progress : null;
    const active = Boolean(transfer) && !routerError;
    const needsAttention = Boolean(routerError) || (canSync() && ["conflict", "disk", "access", "destination"].includes(state?.code));
    const verifying = native && transfer?.stage === "checking";
    const label = needsAttention ? "Check" : routerEnabled === null ? "Checking…"
      : updatingRouter ? "Updating…" : !syncEnabled() ? "Paused"
      : active ? transfer.percent + "%" : "Waiting";
    control.dataset.active = String(active);
    trigger.querySelector("[data-sync-label]").textContent = label;
    panel.querySelector("[data-sync-status]").textContent = active && !native ? "HTTPS · Syncing" : message;
    if (deviceLabel) {
      deviceLabel.hidden = !windowsName || !(native || routerTransport === "smb");
      deviceLabel.textContent = windowsName;
    }
    progress.hidden = !transfer;
    if (transfer) {
      progressBar.value = transfer.percent;
      const source = transfer.archived ? "Secondary USB" : "Primary USB";
      progress.querySelector("[data-sync-source]").textContent = verifying
        ? source + " ↔ Existing local file" : source + " → Sync folder";
      progress.querySelector("[data-sync-file]").textContent = transfer.name;
      progress.querySelector("[data-sync-amount]").textContent =
        formatBytes(transfer.bytes) + " / " + formatBytes(transfer.total)
        + (transfer.speed > 0 ? " · " + formatBytes(transfer.speed) + "/s" : "");
    }
    if (quickPriority) {
      quickPriority.value = selectedPriority;
      quickPriority.disabled = unavailable || !secureSync;
    }
    pauseButton.textContent = syncEnabled() ? "Pause auto-sync" : "Resume auto-sync";
    pauseButton.disabled = unavailable || !secureSync;
  }
  if (pageStatus) pageStatus.textContent = message;
}

function report(code, message, progress) {
  const now = Date.now();
  if (code === lastBadge && message === lastMessage && (!progress || now - lastProgressAt < 1000)) return;
  if (progress) lastProgressAt = now;
  lastMessage = message;
  try { localStorage.setItem(statusKey, JSON.stringify({ code, message, progress })); } catch {}
  if (code !== lastBadge) {
    lastBadge = code;
    post("FASTDL_AUTO_SYNC_STATUS", { code });
  }
  render();
}

function schedule(delay = 0) {
  clearTimeout(timer);
  if (canSync()) timer = setTimeout(tick, delay);
}

function retry() {
  retryRequested = true;
  if (!running) schedule();
}

function applyConfig() {
  const wasEnabled = canSync();
  config = readConfig();
  render();
  if (!canSync()) {
    clearTimeout(timer);
    controller?.abort();
  } else if (!wasEnabled && !running) {
    schedule();
  }
}

function canSync() {
  return secureSync && Boolean(navigator.locks) && routerEnabled === true && activeTransport === "https" && config.enabled && !updatingRouter;
}

function syncEnabled() {
  return routerEnabled === true && (routerTransport !== "https" || config.enabled);
}

function applyRouterState(value) {
  const wasEnabled = canSync();
  routerEnabled = value?.enabled ?? null;
  routerTransport = value?.transport ?? routerTransport;
  activeTransport = value && "active" in value ? value.active : "https";
  smbPriority = value?.priority ?? smbPriority;
  smbProgress = value?.progress ?? null;
  windowsName = value?.windows_client ?? "";
  if (!canSync()) {
    clearTimeout(timer);
    controller?.abort();
  } else if (!wasEnabled && !running) {
    schedule();
  }
  render();
}

async function readRouterState(signal) {
  const timeout = AbortSignal.timeout?.(6000);
  const response = await fetch("/api/auto-sync", {
    cache: "no-store",
    signal: signal && timeout && AbortSignal.any ? AbortSignal.any([signal, timeout]) : signal || timeout
  });
  if (!response.ok) throw new Error("Could not check auto-sync on the router.");
  const result = await response.json();
  if (typeof result.enabled !== "boolean") throw new Error("Invalid auto-sync status from the router.");
  return result;
}

async function refreshRouterState() {
  if (updatingRouter || checkingRouter) return;
  checkingRouter = true;
  const version = routerVersion;
  try {
    const active = await readRouterState();
    if (version === routerVersion && !updatingRouter) {
      routerError = "";
      applyRouterState(active);
    }
  } catch {
    if (version === routerVersion && !updatingRouter) {
      routerError = "Could not check auto-sync on the router. This browser is paused until it can reconnect.";
      applyRouterState(null);
    }
  } finally { checkingRouter = false; }
}

async function setRouterEnabled(active) {
  if (updatingRouter || routerEnabled === null) return;
  updatingRouter = true;
  routerVersion++;
  clearTimeout(timer);
  controller?.abort();
  if (!active) saveConfig({ ...config, enabled: false });
  render();
  try {
    const response = await routerRequest("/api/auto-sync", { enabled: active }, AbortSignal.timeout(8000));
    const result = await response.json();
    if (result.enabled !== active) throw new Error("Could not confirm the router setting.");
    routerError = "";
    if (active) {
      saveConfig({ ...config, enabled: true });
      report("idle", "Auto-sync is checking completed downloads.");
    }
    applyRouterState(result);
    post("FASTDL_AUTO_SYNC_CONFIG", { enabled: active });
  } catch (error) {
    routerError = "Could not change auto-sync on the router. " + error.message;
  } finally {
    updatingRouter = false;
    render();
    if (!running) schedule();
  }
}

async function setRouterOptions(options) {
  if (updatingRouter || routerEnabled === null) return;
  updatingRouter = true;
  routerVersion++;
  render();
  try {
    const response = await routerRequest("/api/auto-sync", options, AbortSignal.timeout(8000));
    const result = await response.json();
    if (options.priority) saveConfig({ ...config, priority: result.priority });
    routerError = "";
    applyRouterState(result);
  } catch (error) {
    routerError = "Could not change sync settings. " + error.message;
  } finally {
    updatingRouter = false;
    render();
    if (!running) schedule();
  }
}

function saveConfig(next) {
  localStorage.setItem(configKey, JSON.stringify(next));
  applyConfig();
}

if (enabled && secureSync) {
  enabled.disabled = true;
  enabled.addEventListener("change", () => setRouterEnabled(enabled.checked));
  for (const select of [priority, quickPriority]) {
    select?.addEventListener("change", () => setRouterOptions({ priority: select.value }));
  }
  transportSelect?.addEventListener("change", () => setRouterOptions({ transport: transportSelect.value }));
  windowsPair?.addEventListener("click", async () => {
    windowsPair.disabled = true;
    windowsCodeField.hidden = true;
    windowsCodeField.style.display = "none";
    windowsCode.value = "";
    clearTimeout(pairingTimer);
    try {
      const response = await routerRequest("/api/files", { action: "auto-sync-pair" }, AbortSignal.timeout(8000));
      const { code } = await response.json();
      try {
        await navigator.clipboard.writeText(code);
        pairingNotice = "Code copied. Paste it in FastDL Sync within 5 minutes.";
      } catch {
        windowsCodeField.hidden = false;
        windowsCodeField.style.removeProperty("display");
        windowsCode.value = code;
        windowsCode.select();
        pairingNotice = "Copy the code and paste it in FastDL Sync within 5 minutes.";
      }
      pairingTimer = setTimeout(() => {
        windowsCode.value = "";
        windowsCodeField.hidden = true;
        windowsCodeField.style.display = "none";
        pairingNotice = "";
        render();
      }, 300000);
    } catch (error) {
      pairingNotice = error.status === 401 ? "Open File Manager and unlock it, then try again." : error.message;
    } finally {
      windowsPair.disabled = false;
      render();
    }
  });
  window.addEventListener("message", event => {
    if (event.source === window && event.origin === location.origin && event.data?.source === "fastdl-isp-ext" &&
        event.data.type === "FASTDL_ISP_READY" && config.enabled) post("FASTDL_AUTO_SYNC_CONFIG", { enabled: true });
  });
  if (config.enabled) post("FASTDL_AUTO_SYNC_CONFIG", { enabled: true });
}
window.addEventListener("storage", event => {
  if (event.key === configKey) applyConfig();
  if (event.key === statusKey) render();
});
window.addEventListener("online", retry);
window.addEventListener("online", refreshRouterState);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshRouterState(); });
document.getElementById("fastdlAutoSyncRetry")?.addEventListener("click", retry);
render();
refreshRouterState();
setInterval(refreshRouterState, 3000);

async function routerRequest(path, body, signal) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
    body: JSON.stringify(body), signal, cache: "no-store"
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw Object.assign(new Error(data.error || "FastDL could not be reached."), { status: response.status });
  }
  return response;
}

async function tick() {
  if (running || !canSync()) return;
  running = true;
  retryRequested = false;
  let delay = 12000;
  try {
    await navigator.locks.request("fastdl-auto-sync-runner", { ifAvailable: true }, async lock => {
      if (!lock || !canSync()) return;
      controller = new AbortController();
      const signal = controller.signal;
      try {
        delay = await copyNext(signal) ? 750 : 12000;
      } catch (error) {
        if (signal.aborted) return;
        if (error.status === 409) {
          await refreshRouterState();
          if (!canSync()) return;
        }
        const diskFull = error.name === "QuotaExceededError" ||
          /disk (?:is )?full|out of space|no space|not enough space|insufficient space|enospc|0x80070070/i.test(error.message);
        if (diskFull) {
          report("disk", "Auto-sync paused. The destination is out of space.");
          delay = 30000;
        } else if ([401, 403].includes(error.status)) {
          report("access", "Auto-sync needs File Manager access. Open File Manager in FastDL to unlock it.");
        } else if (error.name === "NotFoundError" || error.name === "NotAllowedError" ||
            error.name === "UnknownError" || error.name === "InvalidStateError") {
          report("destination", "Auto-sync is waiting for the destination. Check the drive, free space and folder permission.");
        } else {
          report("waiting", "Auto-sync will retry. " + error.message);
        }
      } finally {
        controller = null;
      }
    });
  } finally {
    running = false;
    schedule(retryRequested ? 0 : delay);
  }
}

async function copyNext(signal) {
  if (await pendingSync()) {
    report("waiting", "Auto-sync is waiting for the manual sync.");
    return false;
  }
  const pending = await pendingSync(true);
  const folder = pending?.destination.handle || await savedDestination();
  if (!folder || await folder.queryPermission({ mode: "readwrite" }) !== "granted") {
    report("destination", "Auto-sync needs write access. Choose the sync folder in FastDL Settings.");
    return false;
  }
  const response = await routerRequest("/api/files", { action: "auto-sync-completed", include_archive: true },
    AbortSignal.any([signal, AbortSignal.timeout(8000)]));
  const { entries, paused } = await response.json();
  if (paused) {
    applyRouterState(await readRouterState(signal));
    return false;
  }
  const candidate = pending
    ? { entry: entries.find(entry => pending.source.relative
        ? entry.version === pending.source.version &&
          JSON.stringify(entry.relative) === JSON.stringify(pending.source.relative)
        : entry.name === pending.source.name && entry.archive_uuid === pending.source.archive_uuid &&
          JSON.stringify(entry.path) === JSON.stringify(pending.source.path)) }
    : await nextAutoSyncFile(entries);
  if (!candidate.entry && !pending) {
    report(candidate.conflicts ? "conflict" : "idle", candidate.conflicts
      ? "Auto-sync found local files with the same names. Those files were kept."
      : "Auto-sync is waiting for completed downloads.");
    return false;
  }
  let deadline = 0;
  let speed = 0;
  let sampleAt = performance.now();
  let sampleBytes;
  let previousRate = priorityRates.get(config.priority);
  const result = await syncFiles({
    source: pending?.source || { name: candidate.entry.name, path: candidate.entry.path, archive_uuid: candidate.entry.archive_uuid,
      relative: candidate.entry.relative, version: candidate.entry.version },
    resume: pending?.id,
    automatic: true, interactive: false, signal,
    async *scan() { if (candidate.entry) yield candidate.entry; },
    stream: (file, signal, offset) => routerRequest("/api/files/stream", {
      volume: file.volume, id: file.id, path: file.path, name: file.name, offset, automatic: true, archive_uuid: file.archive_uuid
    }, signal),
    async beforePublish(signal) {
      const current = await readRouterState(signal);
      applyRouterState(current);
      if (!canSync()) {
        throw signal.reason || new DOMException("Auto-sync is off.", "AbortError");
      }
    },
    async pace(bytes, signal) {
      const now = performance.now();
      const rate = priorityRates.get(config.priority);
      if (previousRate !== rate) deadline = 0;
      previousRate = rate;
      if (!rate) return;
      deadline = Math.max(deadline, now) + bytes * 1000 / rate;
      const wait = deadline - now;
      if (wait <= 0) return;
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          signal.removeEventListener("abort", cancel);
          resolve();
        }, wait);
        function cancel() {
          clearTimeout(timer);
          reject(signal.reason);
        }
        if (signal.aborted) cancel();
        else signal.addEventListener("abort", cancel, { once: true });
      });
    },
    report(status) {
      if (status.stage !== "Syncing…") return;
      const now = performance.now();
      if (sampleBytes === undefined) {
        sampleAt = now;
        sampleBytes = status.bytes;
      } else if (now - sampleAt >= 900) {
        speed = Math.max(0, (status.bytes - sampleBytes) * 1000 / (now - sampleAt));
        sampleAt = now;
        sampleBytes = status.bytes;
      }
      const percent = status.total ? Math.min(100, Math.floor(100 * status.bytes / status.total)) : 0;
      report("syncing", "Auto-sync " + percent + "% · " + status.current, {
        percent, name: status.current, bytes: status.bytes, total: status.total, speed,
        archived: Boolean((pending?.source || candidate.entry)?.archive_uuid)
      });
    }
  });
  return !!result?.copied;
}
