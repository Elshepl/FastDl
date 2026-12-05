const toolbar = document.getElementById("fastdlHomeProxy");

if (toolbar) {
  const downloads = toolbar.closest("#downloadsView");
  const toggle = toolbar.querySelector("[role=switch]");
  const flag = toolbar.querySelector(".hp-flag");
  const flagImage = flag.querySelector("img");
  const flagText = flag.querySelector("span");
  const label = toolbar.querySelector(".hp-label");
  const switchState = toolbar.querySelector(".hp-state");
  const quotaText = toolbar.querySelector(".hp-quota-text");
  const quotaCaption = toolbar.querySelector(".hp-quota-caption");
  const quotaLeft = toolbar.querySelector(".hp-quota-left");
  const quotaTotal = toolbar.querySelector(".hp-quota-total");
  const quotaProgress = toolbar.querySelector("progress");
  const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
  let running = null;
  let changing = false;
  let checking = false;
  let available = false;
  let canControl = false;
  let quotaPending = false;
  let quotaResult = {};
  let revision = 0;
  let ipRequest = 0;
  let ipChecking = false;
  let currentReading = null;
  let flagURL = "";
  let instanceKey = null;
  let nextIPCheck = 0;
  let nextQuotaCheck = 0;

  async function request(action, fields = {}) {
    const response = await fetch("/api/files/homeproxy", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
      body: JSON.stringify({ action, ...fields }),
      cache: "no-store",
      signal: AbortSignal.timeout(action === "public-ip" ? 8000 : 40000)
    });
    const result = await response.json();
    if (!response.ok) throw Object.assign(new Error(result.error || "HomeProxy is unavailable."), { status: response.status });
    return result;
  }

  function renderSwitch(message) {
    toggle.disabled = changing || !canControl || running === null;
    toggle.setAttribute("aria-checked", String(running === true));
    const status = message || (running ? "On" : "Off");
    label.textContent = status;
    switchState.textContent = status === "Unlock File Manager" ? "Unlock"
      : status.length > 12 ? "Unavailable" : status;
    toggle.title = canControl ? status : "Unlock File Manager to control HomeProxy";
  }

  function renderQuota({ quota, quota_error, quota_pending, quota_updated_at }) {
    const updated = quota_updated_at ? "Last read: " + new Date(quota_updated_at * 1000).toLocaleTimeString() : "";
    quotaText.title = [quota_error, updated, "Click to refresh quota"].filter(Boolean).join("\n");
    quotaProgress.hidden = !quota;
    quotaCaption.hidden = !quota;
    if (!quota) {
      quotaLeft.textContent = quota_pending ? "Checking quota…" : "Quota unavailable";
      quotaTotal.textContent = "";
      quotaText.setAttribute("aria-label", quotaLeft.textContent + ". Click to refresh.");
      return;
    }
    const ratio = Math.max(0, Math.min(1, quota.remaining / quota.total));
    const gib = bytes => format.format(bytes / (1024 ** 3));
    quotaProgress.value = ratio;
    quotaProgress.dataset.level = ratio > 0.3 ? "good" : ratio > 0.1 ? "low" : "critical";
    quotaCaption.textContent = quota_error ? "Data left · last known" : "Data left";
    quotaLeft.textContent = gib(quota.remaining);
    quotaTotal.textContent = " / " + gib(quota.total) + " GiB";
    const remaining = quotaLeft.textContent + quotaTotal.textContent + " left";
    quotaText.setAttribute("aria-label", remaining + ". Click to refresh.");
    quotaProgress.setAttribute("aria-valuetext", remaining);
  }

  async function refreshQuota(force = false) {
    if (quotaPending || quotaText.hidden || (!force && Date.now() < nextQuotaCheck)) return;
    quotaPending = true;
    quotaText.disabled = true;
    if (!quotaResult.quota) quotaLeft.textContent = "Checking quota…";
    try {
      quotaResult = await request("quota", { refresh: force });
      nextQuotaCheck = Date.now() + (quotaResult.quota_retry_in || 60) * 1000;
    } catch {
      quotaResult = { ...quotaResult, quota_error: "Quota refresh failed", quota_pending: false };
      nextQuotaCheck = Date.now() + 15000;
    } finally {
      quotaPending = false;
      quotaText.disabled = false;
      if (!quotaText.hidden) renderQuota(quotaResult);
    }
  }

  function renderIP(description = "") {
    if (currentReading) {
      const { country, ip } = currentReading;
      const countryName = new Intl.DisplayNames(undefined, { type: "region" }).of(country);
      description = [countryName + " · " + ip, description].filter(Boolean).join(" · ");
    }
    flag.title = description;
    flag.setAttribute("aria-label", description + ". Check router public IP");
    const url = currentReading ? "https://flagcdn.com/w40/" + currentReading.country.toLowerCase() + ".png" : "";
    if (url === flagURL) return;
    flagURL = url;
    flagText.textContent = currentReading?.country || "IP";
    flagText.hidden = false;
    flagImage.hidden = true;
    if (url) {
      flagImage.src = url;
      if (flagImage.complete && flagImage.naturalWidth) {
        flagImage.hidden = false;
        flagText.hidden = true;
      }
    }
  }

  function resetIP() {
    ++ipRequest;
    ipChecking = false;
    currentReading = null;
    nextIPCheck = 0;
    renderIP("Check router public IP");
  }

  async function checkIP(followChange = false, refresh = false) {
    if (!canControl || (ipChecking && !followChange && !refresh)) return;
    ipChecking = true;
    const check = ++ipRequest;
    const previousIP = currentReading?.ip;
    renderIP("Checking router public IP");
    const attempts = followChange ? 4 : 1;
    try {
      for (let attempt = 0; attempt < attempts; attempt++) {
        if (attempt) await new Promise(resolve => setTimeout(resolve, 2200));
        if (ipRequest !== check) return;
        const result = await request("public-ip", { refresh: refresh || followChange }).catch(() => null);
        if (ipRequest !== check) return;
        const reading = result?.public_ip;
        const valid = /^[A-Z]{2}$/.test(reading?.country) && typeof reading?.ip === "string";
        if (valid) currentReading = reading;
        const ready = valid && !result.ip_stale && !result.ip_pending;
        nextIPCheck = Date.now() + (result?.ip_retry_in || (ready ? 60 : 5)) * 1000;
        if (ready && (!followChange || !previousIP || reading.ip !== previousIP || attempt === attempts - 1)) {
          renderIP();
          return;
        }
        renderIP(attempt + 1 < attempts ? "Checking router route"
          : currentReading ? "Last known IP" : "Router public IP unavailable");
      }
    } finally {
      if (ipRequest === check) ipChecking = false;
    }
  }

  async function refresh() {
    if (document.hidden || downloads.hidden || changing || checking) return;
    checking = true;
    const requestedRevision = revision;
    try {
      const state = await request("status");
      if (requestedRevision !== revision) return;
      available = state.installed;
      toolbar.hidden = !available;
      if (!available) return;
      const nextCanControl = state.can_control !== false;
      if (canControl && !nextCanControl) resetIP();
      canControl = nextCanControl;
      flag.hidden = !canControl;
      quotaText.hidden = false;
      running = state.running;
      renderSwitch(state.changing ? "Changing…" : undefined);
      if (state.changing) {
        ++ipRequest;
        ipChecking = false;
        nextIPCheck = 0;
        renderIP("Waiting for the router route");
        return;
      }
      const newInstanceKey = JSON.stringify([state.running, state.instances]);
      const routeChanged = instanceKey !== null && instanceKey !== newInstanceKey;
      instanceKey = newInstanceKey;
      if (canControl && (routeChanged || Date.now() >= nextIPCheck)) checkIP(routeChanged);
      refreshQuota();
    } catch (error) {
      if (requestedRevision !== revision) return;
      if (error.status === 401 || available) {
        toolbar.hidden = false;
        running = null;
        canControl = false;
        resetIP();
        flag.hidden = error.status === 401;
        renderIP("Router public IP unavailable");
        if (error.status === 401) {
          quotaText.hidden = true;
          quotaCaption.hidden = true;
          quotaProgress.hidden = true;
          nextQuotaCheck = 0;
          quotaResult = {};
        }
        renderSwitch(error.status === 401 ? "Unlock File Manager" : error.message);
      }
    } finally {
      checking = false;
    }
  }

  flagImage.addEventListener("load", () => {
    if (!flagURL || flagImage.src !== flagURL) return;
    flagImage.hidden = false;
    flagText.hidden = true;
  });
  flag.addEventListener("click", () => { if (!changing) checkIP(false, true); });
  quotaText.addEventListener("click", () => refreshQuota(true));
  toggle.addEventListener("click", async () => {
    if (changing || !canControl || running === null) return;
    const target = !running;
    revision++;
    ++ipRequest;
    changing = true;
    renderSwitch(target ? "Starting…" : "Stopping…");
    renderIP("Waiting for the router route");
    try {
      const state = await request("set", { enabled: target });
      running = state.running;
      instanceKey = JSON.stringify([state.running, state.instances]);
      renderSwitch();
      checkIP(true);
    } catch (error) {
      running = null;
      ipChecking = false;
      nextIPCheck = 0;
      renderIP(currentReading ? "Last known IP" : "Router public IP unavailable");
      renderSwitch(error.message);
      setTimeout(refresh, 5000);
    } finally {
      changing = false;
      toggle.disabled = !canControl || running === null;
    }
  });

  document.addEventListener("visibilitychange", refresh);
  new MutationObserver(refresh).observe(downloads, { attributes: true, attributeFilter: ["hidden"] });
  setInterval(refresh, 5000);
  refresh();
}
