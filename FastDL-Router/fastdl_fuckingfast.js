const addForm = document.querySelector("#addModal .modal");
const taskList = document.getElementById("taskList");
if (location.protocol === "https:" && addForm && taskList) setup();

function setup() {
  const experiment = document.createElement("button");
  experiment.type = "button";
  experiment.textContent = "FuckingFast Batch";
  addForm.querySelector(".modal-foot").before(experiment);

  const panel = document.createElement("div");
  panel.className = "modal-bg";
  panel.innerHTML = `
    <div class="modal" role="dialog" aria-labelledby="ff-heading">
      <h3 id="ff-heading">FuckingFast Batch</h3>
      <div class="field">
        <label for="ff-game">FitGirl game page or FuckingFast file pages</label>
        <textarea id="ff-game" rows="3" placeholder="https://fitgirl-repacks.site/…" autocomplete="off"></textarea>
      </div>
      <div id="ff-selection" hidden>
        <button type="button" id="ff-select-all">Select All</button>
        <button type="button" id="ff-clear-selection">Deselect All</button>
        <span id="ff-selected-count" aria-live="polite"></span>
      </div>
      <div id="ff-files" class="field" role="group" aria-label="Files" tabindex="0" style="max-height:35vh; overflow:auto"></div>
      <div id="ff-destination" class="field" hidden></div>
      <p id="ff-import-status" role="status"></p>
      <div class="modal-foot">
        <button type="button" id="ff-close">Close</button>
        <button type="button" id="ff-scan">Find Files</button>
        <button type="button" class="primary" id="ff-queue" disabled>Queue Selected</button>
      </div>
    </div>`;
  document.body.append(panel);

  const preparation = document.createElement("div");
  preparation.className = "modal-bg";
  preparation.innerHTML = `
    <div class="modal" role="dialog" aria-labelledby="ff-prep-heading">
      <h3 id="ff-prep-heading">Preparing FuckingFast links</h3>
      <div id="ff-prep-count" role="status"></div>
      <progress id="ff-prep-progress" style="width:100%" value="0"></progress>
      <p id="ff-prep-status" aria-live="polite"></p>
      <p id="ff-prep-verification" role="alert" hidden style="color:#e8b85d;font-weight:700"></p>
      <div class="modal-foot">
        <button type="button" id="ff-prep-retry" hidden>Retry now</button>
        <button type="button" id="ff-prep-close">Cancel</button>
      </div>
    </div>`;
  document.body.append(preparation);

  const banner = document.createElement("div");
  banner.hidden = true;
  banner.innerHTML = '<span role="status"></span> <button type="button">Retry</button>';
  taskList.before(banner);
  const status = banner.querySelector("span");
  const retry = banner.querySelector("button");
  const pick = selector => panel.querySelector(selector);
  const input = pick("#ff-game");
  const choices = pick("#ff-files");
  const selection = pick("#ff-selection");
  const selectedCount = pick("#ff-selected-count");
  const selectAll = pick("#ff-select-all");
  const deselectAll = pick("#ff-clear-selection");
  const importStatus = pick("#ff-import-status");
  const queue = pick("#ff-queue");
  const scan = pick("#ff-scan");
  const destination = setupGameDestination(pick("#ff-destination"));
  const destinationField = pick("#ff-destination");
  let files = [];
  let anchor = null;
  let queueing = false;
  let processing = false;
  let blocked = false;
  let nextCheck = 0;
  const prepCount = preparation.querySelector("#ff-prep-count");
  const prepStatus = preparation.querySelector("#ff-prep-status");
  const prepProgress = preparation.querySelector("#ff-prep-progress");
  const prepVerification = preparation.querySelector("#ff-prep-verification");
  const prepClose = preparation.querySelector("#ff-prep-close");
  const prepRetry = preparation.querySelector("#ff-prep-retry");
  const storageKey = "fastdl-fuckingfast-preparation-v1";
  let batch = null;
  let preparing = false;
  let wakePreparation = null;
  let retryNow = false;

  experiment.onclick = () => {
    closeModal("addModal");
    panel.style.display = "flex";
    input.focus();
  };
  pick("#ff-close").onclick = () => { panel.style.display = "none"; };
  input.oninput = () => {
    choices.replaceChildren();
    files = [];
    anchor = null;
    destinationField.hidden = true;
    updateSelection();
  };

  scan.onclick = async () => {
    const url = input.value.trim();
    scan.disabled = true;
    input.disabled = true;
    queue.disabled = true;
    choices.replaceChildren();
    files = [];
    anchor = null;
    destinationField.hidden = true;
    updateSelection();
    importStatus.textContent = "Reading the game page…";
    try {
      const result = await request("scan", { url });
      if (result.files.length) await destination.open(url);
      files = result.files;
      for (const [index, file] of files.entries()) {
        const label = document.createElement("label");
        label.style.display = "block";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = index;
        checkbox.checked = !/(?:^|[-_.])optional(?:[-_.]|$)/i.test(file.name);
        checkbox.style.width = "auto";
        label.append(checkbox, " " + file.name);
        choices.append(label);
      }
      importStatus.textContent = "Choose the parts to queue. Keep FastDL open until all links are ready.";
      updateSelection();
      if (panel.style.display === "flex") choices.focus({ preventScroll: true });
    } catch (error) {
      importStatus.textContent = error.message;
    } finally {
      scan.disabled = input.disabled = false;
    }
  };

  function updateSelection() {
    const count = choices.querySelectorAll("input:checked").length;
    selection.hidden = files.length === 0;
    selectedCount.textContent = count + " of " + files.length + " selected";
    selectAll.disabled = queueing || count === files.length;
    deselectAll.disabled = queueing || count === 0;
    queue.disabled = queueing || count === 0;
  }

  function setSelection(checked) {
    if (queueing) return;
    for (const box of choices.querySelectorAll("input")) box.checked = checked;
    anchor = null;
    updateSelection();
  }

  selectAll.onclick = () => setSelection(true);
  deselectAll.onclick = () => setSelection(false);
  panel.addEventListener("keydown", event => {
    if (panel.style.display !== "flex" || !files.length || !event.ctrlKey || event.altKey ||
        event.target.closest("textarea, input:not([type=checkbox]), [contenteditable=true]") ||
        !(event.code === "KeyA" || /^(a|ش)$/i.test(event.key))) return;
    event.preventDefault();
    setSelection(true);
  });
  choices.addEventListener("click", event => {
    const label = event.target.closest("label");
    const box = label?.querySelector("input");
    if (!box) return;
    if (queueing) {
      event.preventDefault();
      return;
    }
    const index = Number(box.value);
    if (event.shiftKey && anchor !== null) {
      const checked = event.target === box ? box.checked : !box.checked;
      if (event.target !== box) event.preventDefault();
      const boxes = choices.querySelectorAll("input");
      for (let i = Math.min(anchor, index); i <= Math.max(anchor, index); i++) boxes[i].checked = checked;
      updateSelection();
    }
    anchor = index;
  });
  choices.onchange = updateSelection;
  queue.onclick = async () => {
    if (preparing) {
      panel.style.display = "none";
      preparation.style.display = "flex";
      return;
    }
    queueing = scan.disabled = true;
    updateSelection();
    const selected = [...choices.querySelectorAll("input:checked")].map(box => files[Number(box.value)]);
    try {
      const saveTo = await destination.payload();
      const options = {
        ...saveTo,
        connections: Number(document.getElementById("addConns").value || 12),
        start_now: document.getElementById("addStartNow").checked
      };
      panel.style.display = "none";
      await prepareBatch({ files: selected, ready: 0, options });
    } catch (error) {
      importStatus.textContent = error.message;
    } finally {
      queueing = scan.disabled = false;
      updateSelection();
    }
  };

  function saveBatch() {
    try {
      if (batch) sessionStorage.setItem(storageKey, JSON.stringify(batch));
      else sessionStorage.removeItem(storageKey);
    } catch {}
  }

  function waitForNextStep(ms) {
    return new Promise(resolve => {
      const timer = setTimeout(finish, ms);
      function finish() {
        clearTimeout(timer);
        wakePreparation = null;
        resolve();
      }
      wakePreparation = finish;
    });
  }

  prepRetry.onclick = () => {
    retryNow = true;
    wakePreparation?.();
  };
  prepClose.onclick = () => {
    batch = null;
    saveBatch();
    wakePreparation?.();
    preparation.style.display = "none";
    if (preparing) browserMessage("FASTDL_FUCKINGFAST_CLOSE", {}, 5000).catch(() => {});
  };

  async function prepareBatch(current) {
    preparing = true;
    batch = current;
    saveBatch();
    preparation.style.display = "flex";
    prepProgress.max = current.files.length;
    prepClose.textContent = "Cancel";
    prepClose.disabled = false;
    let delay = 2000;
    try {
      while (batch === current && current.ready < current.files.length) {
        const file = current.files[current.ready];
        prepCount.textContent = current.ready + " of " + current.files.length + " links ready";
        prepProgress.value = current.ready;
        prepStatus.textContent = "Waiting for " + file.name + "…";
        let result;
        try {
          const refreshTab = retryNow;
          retryNow = false;
          result = await browserMessage("FASTDL_FUCKINGFAST_STEP", { page: file.page, retryNow: refreshTab });
        } catch (error) {
          if (batch !== current) break;
          prepStatus.textContent = error.message + " Retrying automatically.";
          prepRetry.hidden = false;
          await waitForNextStep(6000);
          continue;
        }
        if (batch !== current) break;
        prepVerification.hidden = !result.verification;
        prepRetry.hidden = !result.verification;
        if (result.verification) {
          prepVerification.textContent = "A verification tab is open. Complete “I am not a robot” there. FastDL will continue automatically.";
        }
        if (result.direct) {
          file.direct = result.direct;
          current.ready++;
          saveBatch();
          delay = 2000;
        } else {
          await waitForNextStep(result.verification ? 2000 : delay);
          if (!result.verification) delay = Math.min(delay + 1000, 8000);
        }
      }
      if (batch !== current) return;
      prepCount.textContent = current.ready + " of " + current.files.length + " links ready";
      prepProgress.value = current.ready;
      prepRetry.hidden = true;
      prepVerification.hidden = true;
      while (batch === current) {
        prepClose.disabled = true;
        prepStatus.textContent = "Adding the complete batch to FastDL…";
        try {
          const result = await request("queue_prepared", { files: current.files, ...current.options });
          if (batch !== current) return;
          batch = null;
          saveBatch();
          prepStatus.textContent = result.added
            ? "Batch queued. You can close FastDL or Brave."
            : "The selected files are already in FastDL. You can close FastDL or Brave.";
          prepClose.textContent = "Close";
          refresh(true);
          return;
        } catch (error) {
          prepStatus.textContent = error.message + " Retrying automatically.";
          prepClose.disabled = false;
          await waitForNextStep(6000);
        }
      }
    } finally {
      if (batch !== current) browserMessage("FASTDL_FUCKINGFAST_CLOSE", {}, 5000).catch(() => {});
      prepClose.disabled = false;
      prepRetry.hidden = true;
      prepVerification.hidden = true;
      retryNow = false;
      preparing = false;
    }
  }

  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey));
    if (saved && Array.isArray(saved.files) && saved.files.length &&
        Number.isInteger(saved.ready) && saved.ready >= 0 && saved.ready <= saved.files.length) {
      prepareBatch(saved);
    }
  } catch {}

  retry.onclick = () => {
    blocked = false;
    nextCheck = 0;
    refresh(true);
  };
  window.fastdlFuckingFastState = async snapshot => {
    if (preparing || processing) return;
    const progress = snapshot.ff_progress;
    banner.hidden = !progress;
    if (!progress) {
      blocked = false;
      return;
    }
    const count = "FuckingFast: " + progress.ready + " of " + progress.total + " links ready.";
    if (!progress.pending) {
      blocked = false;
      retry.hidden = true;
      status.textContent = count + (progress.ready === progress.total
        ? " You can close FastDL or Brave."
        : " Some links still need attention.");
      return;
    }
    retry.hidden = !blocked;
    if (blocked) return;
    status.textContent = count + " Keep FastDL open while preparing the batch.";
    if (Date.now() < nextCheck) return;
    processing = true;
    let task;
    try {
      ({ task } = await request("claim", {}));
      if (!task) return;
      status.textContent = count + " Preparing " + task.name;
      const direct = await resolveInBrowser(task.page);
      await request("apply", { id: task.id, lease: task.lease, direct }, 35000);
    } catch (error) {
      if (task) await request("release", { id: task.id, lease: task.lease }).catch(() => {});
      blocked = true;
      retry.hidden = false;
      status.textContent = count + " " + error.message;
    } finally {
      nextCheck = Date.now() + 1000;
      processing = false;
    }
  };
}

async function request(action, data, timeout = 12000) {
  const response = await fetch("/api/fuckingfast/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
    body: JSON.stringify(data),
    signal: AbortSignal.timeout(timeout),
    redirect: "error"
  });
  const result = await response.json();
  if (!response.ok || !result.ok) throw new Error(result.error || "FuckingFast request failed.");
  return result;
}

function resolveInBrowser(page) {
  return browserMessage("FASTDL_FUCKINGFAST_RESOLVE", { page }).then(result => result.direct);
}

function browserMessage(type, body, timeout = 28000) {
  const requestId = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    function finish() {
      clearTimeout(timer);
      window.removeEventListener("message", onReply);
    }
    function onReply(event) {
      const data = event.data;
      if (event.source !== window || event.origin !== location.origin ||
          data?.source !== "fastdl-isp-ext" || data.type !== "FASTDL_FUCKINGFAST_RESULT" ||
          data.requestId !== requestId) return;
      finish();
      if (data.result?.ok) resolve(data.result);
      else reject(new Error(data.result?.error || "The extension did not return a link."));
    }
    const timer = setTimeout(() => {
      finish();
      reject(new Error("No reply from Brave. Reload the FastDL extension and refresh this page."));
    }, timeout);
    window.addEventListener("message", onReply);
    window.postMessage({ source: "fastdl-page", type, requestId, ...body }, location.origin);
  });
}
