// Embed the logo so updating the ISP interface does not require a separate PNG upload.
const ETISALAT_LOGO = "data:image/png;base64," +
  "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";

const ispRoot = document.getElementById("fastdlIsp");

if (ispRoot) {
  const downloadsView = ispRoot.closest("#downloadsView");
  const providerSelect = document.getElementById("ispDisplayProvider");
  const providerLabels = { etisalat: "e& Egypt", we: "WE" };
  const fmt = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
  const money = new Intl.NumberFormat("en-EG", { style: "currency", currency: "EGP", currencyDisplay: "code" });
  let providers = {};
  let extensionReady = false;
  let refreshing = {};
  let preferredProvider = "";
  try {
    const saved = localStorage.getItem("fastdl_isp_provider");
    if (Object.hasOwn(providerLabels, saved)) preferredProvider = saved;
  } catch {}

  providerSelect?.addEventListener("change", () => {
    if (!Object.hasOwn(providerLabels, providerSelect.value)) return;
    preferredProvider = providerSelect.value;
    try { localStorage.setItem("fastdl_isp_provider", preferredProvider); } catch {}
    render();
  });

  async function apiIsp(payload) {
    const response = await fetch("/api/isp", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
      body: JSON.stringify(payload),
      cache: "no-store",
      signal: AbortSignal.timeout(10000)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "ISP quota error");
    return result;
  }

  function formatAgo(ts) {
    if (!ts) return "";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (diff < 60) return "just now";
    if (diff < 3600) return Math.floor(diff / 60) + "m ago";
    if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
    return Math.floor(diff / 86400) + "d ago";
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function render() {
    const fallbackProvider = providers.we && !providers.etisalat ? "we" : "etisalat";
    const provider = preferredProvider || fallbackProvider;
    if (providerSelect) providerSelect.value = provider;
    if (!providers[provider] && !extensionReady && !preferredProvider) {
      ispRoot.hidden = true;
      ispRoot.replaceChildren();
      return;
    }

    ispRoot.hidden = false;
    ispRoot.replaceChildren();

    const item = providers[provider] || {
      provider,
      label: providerLabels[provider],
      status: "syncing",
      bundle: "",
      error: extensionReady ? "Click ↻ to sync quota" : "Not synced"
    };
    const card = el("div", "isp-card");
    const isBusy = !!refreshing[item.provider];

    const leftCol = el("div", "isp-controls");
    const controlRow = el("div", "isp-control-row");
    leftCol.appendChild(controlRow);
    const brand = el("span", "isp-brand", item.label || item.provider);
    const plan = item.provider === "we" ? item.bundle?.replace(/\bPS4\b/gi, "PS") : item.bundle;
    const title = [item.label, item.line, plan].filter(Boolean).join(" · ");
    const balance = Number.isFinite(item.balance_egp)
      ? money.format(item.balance_egp)
      : "";
    brand.title = item.provider === "we" ? [
      title,
      item.total_gb > 0 ? "Plan size: " + fmt.format(item.total_gb) + " GB" : "",
      balance ? "Balance: " + balance : "Balance unavailable"
    ].filter(Boolean).join("\n") : title;
    if (item.provider === "etisalat") {
      const logo = el("img", "isp-logo");
      logo.src = ETISALAT_LOGO;
      logo.alt = "e& Egypt";
      logo.title = title;
      logo.addEventListener("error", () => logo.replaceWith(brand), { once: true });
      controlRow.appendChild(logo);
    } else {
      controlRow.appendChild(brand);
    }

    const btn = el("button", "isp-refresh" + (isBusy ? " is-spinning" : ""), isBusy ? "…" : "↻");
    btn.type = "button";
    btn.disabled = isBusy;
    btn.setAttribute("aria-label", "Refresh " + (item.label || item.provider) + " quota");
    btn.title = extensionReady
      ? "Refresh " + (item.label || item.provider) + " quota"
      : "Open in PC browser with FastDL ISP Extension to refresh";
    btn.addEventListener("click", () => requestRefresh(item.provider));
    controlRow.appendChild(btn);
    if (item.line) leftCol.appendChild(el("span", "isp-line", item.line));

    const readout = el("div", "isp-readout");
    const hasNumbers = typeof item.remaining_gb === "number" && typeof item.total_gb === "number" && item.total_gb > 0;
    const topLine = el("div", "isp-quota-line");
    const days = item.remaining_days;
    const daysLeft = Number.isFinite(days) ? " · " + days + (days === 1 ? " day left" : " days left") : "";

    if (hasNumbers) {
      const ratio = Math.max(0, Math.min(1, item.remaining_gb / item.total_gb));
      const captionTxt = item.status && item.status !== "ok"
        ? "Cached"
        : "Main";
      const caption = el("span", "isp-caption" + (item.status && item.status !== "ok" ? " is-warn" : ""), captionTxt);
      if (item.renewal_date) caption.title = "Renew on " + item.renewal_date;
      topLine.appendChild(caption);

      const nums = el("span", "isp-numbers");
      nums.append(
        el("strong", "isp-left", fmt.format(item.remaining_gb)),
        el("span", "isp-total", " / " + fmt.format(item.total_gb) + " GB")
      );
      topLine.appendChild(nums);
      readout.appendChild(topLine);

      const prog = document.createElement("progress");
      prog.max = 1;
      prog.value = ratio;
      prog.dataset.level = ratio > 0.3 ? "good" : ratio > 0.1 ? "low" : "critical";
      prog.setAttribute("aria-label", "Main bundle data remaining");
      readout.appendChild(prog);
      const dates = el("div", "isp-main-dates");
      if (item.expiry_date && item.expiry_date === item.renewal_date) {
        dates.appendChild(el("div", "", "Main expires & renews " + item.expiry_date + daysLeft));
      } else {
        if (item.expiry_date) dates.appendChild(el("div", "", "Main expires " + item.expiry_date));
        if (item.renewal_date) dates.appendChild(el("div", "", "Main renews " + item.renewal_date + daysLeft));
      }
      if (dates.childElementCount) readout.appendChild(dates);
      const activeAddons = Array.isArray(item.addons) ? item.addons.filter(addon => addon?.remaining_gb > 0) : [];
      if (activeAddons.length) {
        const addons = el("ul", "isp-addons");
        addons.setAttribute("aria-label", "Extra bundles");
        if (activeAddons.length > 3) addons.tabIndex = 0;
        for (const [index, addon] of activeAddons.entries()) {
          let name = addon.name || "Extra " + (index + 1);
          if (item.provider === "we") name = name.replace(/\bPS4\b/gi, "PS");
          const amount = addon.total_gb > 0
            ? fmt.format(addon.remaining_gb) + " / " + fmt.format(addon.total_gb) + " GB left"
            : fmt.format(addon.remaining_gb) + " GB left";
          const row = el("li", "isp-addon");
          const label = el("span", "isp-addon-name", name);
          label.title = name;
          row.append(label, el("span", "isp-addon-quota", amount));
          if (addon.expiry_date) {
            row.appendChild(el("span", "isp-addon-expiry", "Expires " + addon.expiry_date));
          }
          addons.appendChild(row);
        }
        readout.appendChild(addons);
      }
    } else {
      topLine.appendChild(el("span", "isp-caption is-warn", item.error || "Not synced"));
      readout.appendChild(topLine);
    }

    const ts = item.last_good_at || item.updated_at;
    const tip = [
      [item.label, item.line].filter(Boolean).join(" · "),
      item.renewal_date ? "Main renews: " + item.renewal_date + daysLeft : "",
      ts ? "Updated: " + formatAgo(ts) + " (" + new Date(ts * 1000).toLocaleTimeString() + ")" : "",
      item.error ? "Note: " + item.error : ""
    ].filter(Boolean).join("\n");
    if (tip) card.title = tip;

    card.append(leftCol, readout);
    ispRoot.appendChild(card);
  }

  function requestRefresh(provider) {
    if (!extensionReady) {
      alert("To refresh live quota, open FastDL on your PC browser with the FastDL ISP Extension enabled.");
      return;
    }
    refreshing[provider] = true;
    render();
    window.postMessage({ source: "fastdl-page", type: "FASTDL_ISP_REFRESH", provider }, window.location.origin);
  }

  async function loadFromRouter() {
    if (document.hidden || (downloadsView && downloadsView.hidden)) return;
    try {
      const res = await apiIsp({ action: "get" });
      if (res && res.providers) {
        providers = res.providers;
        render();
      }
    } catch {}
  }

  window.addEventListener("message", async event => {
    if (event.source !== window || event.origin !== window.location.origin) return;
    const msg = event.data;
    if (!msg || msg.source !== "fastdl-isp-ext") return;

    if (msg.type === "FASTDL_ISP_READY") {
      extensionReady = true;
      if (msg.providers && typeof msg.providers === "object") {
        for (const [k, v] of Object.entries(msg.providers)) {
          if (v && (!providers[k] || (v.updated_at || 0) > (providers[k].updated_at || 0))) {
            try {
              const saved = await apiIsp({ action: "update", data: v });
              if (saved && saved.providers) providers = saved.providers;
            } catch {}
          }
        }
      }
      render();
    } else if (msg.type === "FASTDL_ISP_DATA" && msg.data) {
      const pid = msg.data.provider || "etisalat";
      delete refreshing[pid];
      try {
        const saved = await apiIsp({ action: "update", data: msg.data });
        if (saved && saved.providers) providers = saved.providers;
      } catch {
        providers[pid] = msg.data;
      }
      render();
    } else if (msg.type === "FASTDL_ISP_DONE") {
      if (msg.provider) delete refreshing[msg.provider];
      render();
    }
  });

  window.postMessage({ source: "fastdl-page", type: "FASTDL_ISP_HELLO" }, window.location.origin);
  document.addEventListener("visibilitychange", loadFromRouter);
  if (downloadsView) {
    new MutationObserver(loadFromRouter).observe(downloadsView, { attributes: true, attributeFilter: ["hidden"] });
  }
  setInterval(loadFromRouter, 30000);
  loadFromRouter();
}
