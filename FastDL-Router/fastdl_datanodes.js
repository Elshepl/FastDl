const taskList = document.getElementById("taskList");
if (location.protocol === "https:" && taskList) setup();

function setup() {
  const banner = document.createElement("div");
  banner.hidden = true;
  banner.style.cssText = "display:none; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; padding:10px 14px; margin-bottom:10px; border:1px solid var(--border); border-radius:10px; background:var(--panel); font-size:13px;";
  banner.innerHTML = '<span role="status"></span><div style="display:flex; gap:6px;"><button type="button" data-dn="retry" hidden>Retry</button></div>';
  taskList.before(banner);

  const status = banner.querySelector("span");
  const retryBtn = banner.querySelector('[data-dn="retry"]');
  const normalColor = status.style.color;
  let processing = false;
  let blocked = false;
  let nextCheck = 0;
  let bridgeMode = "";
  let bridgeProbeId;
  let onBridgeReady;

  window.addEventListener("message", event => {
    const data = event.data;
    if (event.source !== window || event.origin !== location.origin ||
        data?.source !== "fastdl-isp-ext") return;
    if (data.type === "FASTDL_BRIDGE_READY" &&
        (data.requestId === undefined || data.requestId === bridgeProbeId)) {
      bridgeMode = "ack";
    } else if (data.type === "FASTDL_ISP_READY" && !bridgeMode) {
      bridgeMode = "legacy";
    } else {
      return;
    }
    onBridgeReady?.();
  });

  function ensureBridge() {
    if (bridgeMode) return Promise.resolve(true);
    return new Promise(resolve => {
      bridgeProbeId = crypto.randomUUID();
      const ping = () => {
        window.postMessage({
          source: "fastdl-page", type: "FASTDL_BRIDGE_PING", requestId: bridgeProbeId
        }, location.origin);
        // The current extension answers HELLO without a request ID.
        window.postMessage({ source: "fastdl-page", type: "FASTDL_ISP_HELLO" }, location.origin);
      };
      function finish() {
        clearTimeout(timeout);
        clearInterval(interval);
        onBridgeReady = undefined;
        bridgeProbeId = undefined;
        resolve(Boolean(bridgeMode));
      }
      const interval = setInterval(ping, 500);
      const timeout = setTimeout(finish, 2200);
      onBridgeReady = finish;
      ping();
    });
  }

  retryBtn.onclick = () => {
    blocked = false;
    nextCheck = 0;
    refresh(true);
  };

  window.fastdlDataNodesState = async snapshot => {
    if (processing) return;
    const pending = Boolean(snapshot.dn_pending);
    banner.hidden = !pending;
    banner.style.display = pending ? "flex" : "none";
    if (!pending) {
      blocked = false;
      return;
    }
    retryBtn.hidden = !blocked;
    if (blocked) return;
    const prog = snapshot.dn_progress;
    const progTxt = prog ? ` (${prog.ready}/${prog.total})` : "";
    status.style.color = normalColor;
    status.textContent = bridgeMode
      ? `DataNodes${progTxt}: waiting to prepare the next file…`
      : `DataNodes${progTxt}: waiting for the FastDL browser extension…`;
    if (Date.now() < nextCheck) return;
    processing = true;
    let task;
    let browserStarted = false;
    try {
      if (!await ensureBridge()) return;
      ({ task } = await request("claim", {}));
      if (!task) return;
      const lease = { id: task.id, lease: task.lease };
      let renewAt = Date.now() + 45000;
      let result;
      do {
        if (Date.now() >= renewAt) {
          await request("claim", lease);
          renewAt = Date.now() + 45000;
        }
        result = await browserAction("STEP", task.page, bridgeMode === "ack");
        browserStarted = true;
        status.style.color = result.waiting ? "#f5c46b" : normalColor;
        status.textContent = result.waiting
          ? `DataNodes${progTxt}: Complete the verification in the opened tab. FastDL will continue automatically.`
          : `DataNodes${progTxt}: preparing ${task.name}`;
        if (!result.direct) await new Promise(resolve => setTimeout(resolve, 500));
      } while (!result.direct);
      await request("apply", { ...lease, direct: result.direct }, 35000);
    } catch (error) {
      if (error.bridgeUnavailable) bridgeMode = "";
      if (task) await request("release", { id: task.id, lease: task.lease }).catch(() => {});
      blocked = true;
      retryBtn.hidden = false;
      status.style.color = normalColor;
      status.textContent = error.message;
    } finally {
      if (task && (browserStarted || bridgeMode)) {
        await browserAction("CLOSE", undefined, bridgeMode === "ack").catch(() => {});
      }
      nextCheck = Date.now() + 3000;
      processing = false;
    }
  };
}

async function request(action, data, timeout = 12000) {
  const response = await fetch("/api/datanodes/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
    body: JSON.stringify(data),
    signal: AbortSignal.timeout(timeout),
    redirect: "error"
  });
  const result = await response.json();
  if (!response.ok || !result.ok) throw new Error(result.error || "DataNodes request failed.");
  return result;
}

function browserAction(action, page, expectAck) {
  const requestId = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    function finish() {
      clearTimeout(ackTimer);
      clearTimeout(timer);
      window.removeEventListener("message", onReply);
    }
    function onReply(event) {
      const data = event.data;
      if (event.source !== window || event.origin !== location.origin ||
          data?.source !== "fastdl-isp-ext" ||
          data.requestId !== requestId) return;
      if (data.type === "FASTDL_DATANODES_ACK") {
        clearTimeout(ackTimer);
        return;
      }
      if (data.type !== "FASTDL_DATANODES_RESULT") return;
      finish();
      if (data.result?.ok) resolve(data.result);
      else reject(new Error(data.result?.error || "The browser extension did not return a DataNodes link."));
    }
    const ackTimer = expectAck ? setTimeout(() => {
      finish();
      const error = new Error("The browser extension did not acknowledge DataNodes. Reload the extension and retry.");
      error.bridgeUnavailable = true;
      reject(error);
    }, 4000) : undefined;
    const timer = setTimeout(() => {
      finish();
      const error = new Error("No reply from the browser extension for DataNodes. Reload the FastDL extension and retry.");
      error.bridgeUnavailable = true;
      reject(error);
    }, expectAck && action !== "CLOSE" ? 60000 : 8000);
    window.addEventListener("message", onReply);
    window.postMessage({ source: "fastdl-page", type: "FASTDL_DATANODES_" + action, requestId, page }, location.origin);
  });
}
