const stylesheet = new Promise((resolve, reject) => {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = "/static/fastdl_files.css?v=2";
  link.onload = resolve;
  link.onerror = reject;
  document.head.append(link);
});

let manager;
const routerBrowse = window.location.protocol === "https:";
const syncSupported = routerBrowse && window.isSecureContext;
let syncModule;

export async function open(downloads, launcher, restore = false) {
  await stylesheet;
  manager ??= createManager(downloads, launcher);
  if (syncSupported) {
    syncModule ??= import("/static/fastdl_sync.js?v=5");
    syncModule.catch(() => {});
  }
  await manager.open(restore);
}

function createManager(downloads, launcher) {
  const view = document.createElement("section");
  view.id = "fastdlFiles";
  view.className = "wrap";
  view.hidden = true;
  view.setAttribute("aria-label", "File Manager");
  view.innerHTML = `
    <header class="topbar">
      <div class="brand"><span class="fastdl-brand-name">FastDL</span><span class="fm-heading">File Manager</span></div>
      <button type="button" class="fastdl-settings-button" data-action="settings" aria-label="Settings" title="Settings">⚙︎</button>
      <button type="button" class="fastdl-screen-switch" data-action="back">← Back to Downloads</button>
    </header>
    <section class="fm-sync-panel" aria-labelledby="fm-sync-stage" hidden>
      <div class="fm-sync-top">
        <strong id="fm-sync-stage" role="status"></strong>
        <span class="fm-sync-percent"></span>
        <button type="button" data-action="resume-sync" hidden>Resume sync</button>
        <button type="button" data-action="cancel-sync">Cancel sync</button>
      </div>
      <div class="fm-sync-location"></div>
      <progress value="0" max="100" aria-label="Sync progress"></progress>
      <div class="fm-sync-metrics"></div>
      <div class="fm-sync-current"></div>
    </section>
    <div class="fm-browser">
      <div class="fm-toolbar">
        <nav class="fm-path" aria-label="Current folder path"></nav>
        <div class="fm-controls">
          <span class="fm-summary" role="status" aria-atomic="true">
            <span class="fm-icon fm-drive" aria-hidden="true"></span>
            Selected size <strong>0 B</strong><span class="fm-count">0 selected</span>
          </span>
          <button type="button" data-action="refresh">Refresh</button>
          <button type="button" data-action="mkdir" disabled>New Folder</button>
          <button type="button" data-action="new-text" hidden>New Text File</button>
          <button type="button" data-action="upload" popovertarget="fm-upload-picker" disabled>↑ Upload</button>
          <div id="fm-upload-picker" class="fm-upload-picker" popover role="group" aria-label="Upload options">
            <button type="button" data-action="upload-files" autofocus>Upload files</button>
            <button type="button" data-action="upload-folder">Upload folder</button>
          </div>
          <input type="file" multiple hidden class="fm-upload-files">
          <input type="file" multiple webkitdirectory hidden class="fm-upload-folder">
        </div>
        <div class="fm-controls fm-actions" role="group" aria-label="File actions">
          <button type="button" data-action="cut" disabled>Cut</button>
          <button type="button" data-action="copy" disabled>Copy</button>
          <button type="button" data-action="paste" disabled>Paste</button>
          <button type="button" data-action="delete" class="danger" disabled>Delete</button>
          <button type="button" data-action="sync-folder" disabled>↻ Sync this folder</button>
        </div>
        <div class="fm-controls fm-navigation" role="group" aria-label="Folder navigation and sorting">
          <button type="button" data-action="previous-folder" aria-label="Back" title="Back (Backspace)" disabled>←</button>
          <button type="button" data-action="next-folder" aria-label="Forward" title="Forward" disabled>→</button>
          <select class="fm-sort" aria-label="Sort by" disabled>
            <option value="">Sort by</option>
            <option value="name">Name</option>
            <option value="size">Size</option>
            <option value="modified">Last modified</option>
            <option value="uploaded">Last upload</option>
          </select>
          <button type="button" class="fm-search-toggle" aria-label="Search files and folders" title="Search files and folders"
                  aria-expanded="false" aria-controls="fm-search-form" disabled><span aria-hidden="true"></span></button>
          <form class="fm-search-form" id="fm-search-form" role="search" inert>
            <input type="search" placeholder="Search by name" aria-label="Search files and folders"
                   maxlength="255" autocomplete="off" spellcheck="false">
          </form>
        </div>
      </div>
      <div class="fm-columns">
        <div class="fm-name-column">
          <label><input type="checkbox" class="fm-select-all" disabled><span>Select all</span></label>
          <span>Name</span>
        </div>
        <span>Size</span><span></span>
      </div>
      <ul class="fm-list" aria-label="Folder contents"></ul>
      <div class="fm-more-panel" hidden><button type="button" data-action="more">Load more</button></div>
      <section class="fm-search-results" aria-label="Search results" hidden>
        <p class="fm-search-status" role="status"></p>
        <ul class="fm-search-list" aria-label="Matching files and folders"></ul>
        <div class="fm-more-panel" hidden><button type="button" data-action="search-more">More results</button></div>
      </section>
      <footer class="fm-footer">
        <span class="fm-notice" role="status"></span>
        <span class="fm-clipboard" hidden></span>
      </footer>
      <div class="fm-menu" role="group" aria-label="File actions" hidden>
        <button type="button" data-action="open">Open</button>
        <button type="button" data-action="play">Play</button>
        <button type="button" data-action="image">View Image</button>
        <button type="button" data-action="edit">Edit as Text</button>
        <button type="button" data-action="download">Download</button>
        <button type="button" data-action="cut">Cut <kbd>Ctrl+X</kbd></button>
        <button type="button" data-action="copy">Copy <kbd>Ctrl+C</kbd></button>
        <button type="button" data-action="paste">Paste <kbd>Ctrl+V</kbd></button>
        <button type="button" data-action="rename">Rename <kbd>F2</kbd></button>
        <button type="button" data-action="delete">Delete <kbd>Del</kbd></button>
      </div>
    </div>
    <dialog class="fm-dialog" aria-labelledby="fm-dialog-title">
      <form>
        <h2 id="fm-dialog-title"></h2>
        <p class="fm-dialog-detail"></p>
        <label><span></span><input required autocomplete="off"></label>
        <div class="fm-controls">
          <button type="button" data-action="cancel">Cancel</button>
          <button type="submit" class="primary"></button>
        </div>
      </form>
    </dialog>`;
  downloads.after(view);
  const syncHint = document.createElement("span");
  launcher.append(syncHint);

  const find = selector => view.querySelector(selector);
  const phoneLayout = () => document.documentElement.hasAttribute("data-fastdl-phone");
  const folderControls = find(".fm-toolbar > .fm-controls");
  const fileActions = find(".fm-actions");
  const selectionSummary = find(".fm-summary");
  const folderNavigation = find(".fm-navigation");
  const phoneActions = document.createElement("details");
  phoneActions.className = "fm-phone-actions";
  phoneActions.innerHTML = "<summary>Folder actions</summary>";
  folderNavigation.after(phoneActions);

  function layoutFolderTools() {
    phoneActions.hidden = !phoneLayout();
    if (phoneLayout()) {
      folderNavigation.before(selectionSummary);
      phoneActions.append(folderControls, fileActions);
    } else {
      phoneActions.open = false;
      folderControls.prepend(selectionSummary);
      folderNavigation.before(folderControls, fileActions);
    }
  }
  new MutationObserver(layoutFolderTools).observe(document.documentElement, {
    attributes: true, attributeFilter: ["data-fastdl-phone"]
  });
  layoutFolderTools();

  const list = find(".fm-list");
  const breadcrumb = find(".fm-path");
  const notice = find(".fm-notice");
  const clearNotice = () => { notice.textContent = writePath === null ? "Read-only storage"
    : phoneLayout() ? "Use the checkboxes to select multiple items."
    : "Ctrl+click or use the checkboxes to select multiple items."; };
  const browser = find(".fm-browser");
  const menu = find(".fm-menu");
  const dialog = find("dialog");
  const input = find("dialog input");
  const submit = find("dialog button[type=submit]");
  const syncPanel = find(".fm-sync-panel");
  const syncBar = syncPanel.querySelector("progress");
  const syncStage = find("#fm-sync-stage");
  const syncCancel = find("[data-action=cancel-sync]");
  const syncResume = find("[data-action=resume-sync]");
  const syncFolderButton = find("[data-action=sync-folder]");
  const newFolderButton = find("[data-action=mkdir]");
  const newTextButton = find("[data-action=new-text]");
  const uploadButton = find("[data-action=upload]");
  const uploadPicker = find("#fm-upload-picker");
  const uploadInput = find(".fm-upload-files");
  const uploadFolderButton = find("[data-action=upload-folder]");
  const uploadFolderInput = find(".fm-upload-folder");
  const selectAll = find(".fm-select-all");
  const backFolder = find("[data-action=previous-folder]");
  const forwardFolder = find("[data-action=next-folder]");
  const sortPicker = find(".fm-sort");
  const searchToggle = find(".fm-search-toggle");
  const searchForm = find(".fm-search-form");
  const searchInput = searchForm.querySelector("input");
  const searchPanel = find(".fm-search-results");
  const searchList = find(".fm-search-list");
  const searchStatus = find(".fm-search-status");
  const searchMore = find("[data-action=search-more]");
  const columns = find(".fm-columns");
  syncFolderButton.hidden = !syncSupported;
  uploadButton.hidden = !routerBrowse;
  let activeSync = null;
  let pausedSync = null;
  const selection = new Set();
  const items = new Map();
  const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
  const nameOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  const history = [];
  let historyIndex = -1;
  let key = "";
  let volume = "";
  let storage = "";
  let rootName = "";
  let path = [];
  let usbPath = null;
  let syncRelative = [];
  let writePath = null;
  let writeScope = null;
  let readSource = null;
  let addons = [];
  let menuFile = null;
  let writeVolume = null;
  let mount = [];
  let lastPath = null;
  let folderDirty = false;
  let nextOffset = null;
  let clipboard = null;
  let menuAnchor = null;
  let menuSearchResult = null;
  let searchTimer = null;
  let searchJob = null;
  let dialogAction = "";
  let deleteTargets = [];
  let generation = 0;
  let sizing = null;
  let activeScan = null;
  const scanPrefix = Math.random().toString(36).slice(2);
  let scanSequence = 0;
  let moving = false;
  let working = false;
  let loading = false;
  let locationReady = false;
  let restoring = false;
  let restoredLocation = null;

  function rememberView() {
    try {
      localStorage.setItem("fastdl-files-view", JSON.stringify({ storage, path, usbPath, routerBrowse }));
    } catch (error) {}
  }

  function pathLabel(parts) {
    return [rootName.replace(/\/$/, ""), ...parts].join("/") || "/";
  }

  function readView() {
    try {
      return JSON.parse(localStorage.getItem("fastdl-files-view"));
    } catch (error) {
      return null;
    }
  }

  function formatSize(bytes) {
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let unit = 0;
    while (bytes >= 1000 && unit < units.length - 1) {
      bytes /= 1000;
      unit++;
    }
    return number.format(bytes) + " " + units[unit];
  }

  async function api(action, data, options = {}) {
    const retries = options.retries ?? (options.signal || options.keepalive ? 0 : 4);
    for (let attempt = 0; ; attempt++) {
      const response = await fetch("/api/files", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-FastDL-UI": "1", "X-FastDL-File-Key": key },
        body: JSON.stringify({ action, volume, ...data }),
        signal: options.signal,
        keepalive: options.keepalive
      });
      const result = await response.json();
      if (response.status === 429 && attempt < retries) {
        await new Promise(resolve => setTimeout(resolve, 160));
        continue;
      }
      if (!response.ok || !result.ok) {
        throw Object.assign(new Error(result.error || "USB request failed."), { status: response.status });
      }
      return result;
    }
  }

  async function flip(showFiles) {
    if (document.documentElement.dataset.ui === "n-aurora" && window.fastdlAuroraWorkspace) {
      if (moving) return false;
      moving = true;
      try { return await window.fastdlAuroraWorkspace.showFiles(view, showFiles); }
      finally { moving = false; }
    }
    if (moving) return false;
    moving = true;
    const previous = showFiles ? downloads : view;
    const next = showFiles ? view : downloads;
    const direction = showFiles ? -1 : 1;
    const animate = !matchMedia("(prefers-reduced-motion: reduce)").matches && Boolean(previous.animate);
    const flat = { transform: "perspective(1400px) rotateY(0deg)", opacity: 1 };
    const turned = angle => ({ transform: "perspective(1400px) rotateY(" + angle + "deg) scale(.97)", opacity: 0 });
    try {
      if (animate) {
        const exit = previous.animate([flat, turned(direction * 57)], { duration: 185, easing: "ease-in", fill: "forwards" });
        await exit.finished;
        previous.hidden = true;
        exit.cancel();
      } else {
        previous.hidden = true;
      }
      next.hidden = false;
      if (animate) await next.animate([turned(-direction * 57), flat], { duration: 245, easing: "ease-out" }).finished;
      (showFiles ? find("[data-action=back]") : launcher).focus({ preventScroll: true });
      return true;
    } finally {
      moving = false;
    }
  }

  function cancelSizes() {
    sizing?.abort();
    sizing = null;
    if (activeScan) {
      api("cancel-size", { scan: activeScan }, { keepalive: true }).catch(() => {});
      activeScan = null;
    }
  }

  function openDialog(action, entry) {
    dialogAction = action;
    const isKey = action === "key";
    const creating = action === "mkdir";
    const deleting = action === "delete";
    if (deleting) deleteTargets = selectedTargets();
    find("#fm-dialog-title").textContent = isKey ? "Unlock File Manager" : creating ? "New Folder"
      : deleting ? "Delete permanently?" : "Rename " + (entry.folder ? "folder" : "file");
    const detail = find(".fm-dialog-detail");
    detail.textContent = isKey ? "Enter the access key configured on the router."
      : creating ? pathLabel(path)
        : deleting ? (deleteTargets.length === 1
          ? "Permanently delete " + deleteTargets[0].name + " from " + pathLabel(path) + "?"
          : "Permanently delete " + deleteTargets.length + " items from " + pathLabel(path) + "?")
          + " Any contents of selected folders will also be deleted."
        : entry.name;
    input.closest("label").hidden = deleting;
    input.disabled = deleting;
    input.type = isKey ? "password" : "text";
    input.value = action === "rename" ? entry.name : "";
    input.maxLength = isKey ? 256 : 255;
    find("dialog label span").textContent = isKey ? "Access key" : creating ? "Folder name" : "New name";
    submit.textContent = isKey ? "Unlock" : creating ? "Create" : deleting ? "Delete permanently" : "Rename";
    submit.classList.toggle("danger-solid", deleting);
    dialog.showModal();
    if (deleting) {
      find("dialog [data-action=cancel]").focus();
    } else {
      input.focus();
      if (action === "rename") input.select();
    }
  }

  function listPage(target, offset) {
    return api(routerBrowse ? "browse" : target === null ? "start" : "list", { path: target, offset, show_managed: true });
  }

  function samePath(left, right) {
    return left.length === right.length && left.every((name, index) => name === right[index]);
  }

  function rememberFolder(navigation) {
    if (!history.length || navigation === "restore") {
      history.splice(0, history.length, path);
      historyIndex = 0;
    } else if (navigation === "parent") {
      history.unshift(path);
    } else if (typeof navigation === "number") {
      historyIndex = navigation;
    } else if (!samePath(history[historyIndex], path)) {
      history.splice(++historyIndex, history.length, path);
    }
  }

  function navigate(target, navigation) {
    if (working || loading || moving) return;
    closeSearch();
    load(target, 0, null, navigation);
  }

  function stepFolder(direction) {
    const index = historyIndex + direction;
    if (history[index]) navigate(history[index], index);
    else if (direction === -1 && historyIndex === 0 && path.length) navigate(path.slice(0, -1), "parent");
  }

  function sortRows() {
    const mode = sortPicker.value;
    if (!mode && nextOffset !== null) return;
    const sorted = [...items.values()].sort((a, b) => {
      const byName = nameOrder.compare(a.name, b.name);
      if (!mode) return Number(b.folder) - Number(a.folder) || byName;
      if (mode === "name") return byName;
      const left = a[mode], right = b[mode];
      if (!Number.isFinite(left)) return Number.isFinite(right) ? 1 : byName;
      if (!Number.isFinite(right)) return -1;
      return (mode === "size" ? left - right : right - left) || byName;
    });
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    const rows = document.createDocumentFragment();
    for (const entry of sorted) rows.append(entry.row);
    list.replaceChildren(rows);
    focused?.focus({ preventScroll: true });
  }

  function appendRows(entries) {
    if (!sortPicker.value) entries.sort((a, b) => Number(b.folder) - Number(a.folder) || nameOrder.compare(a.name, b.name));
    for (const entry of entries) {
      if (items.has(entry.name)) continue;
      renderEntry(entry);
    }
  }

  async function load(target, offset = 0, selectedName = null, navigation) {
    cancelSizes();
    closeMenu();
    const request = ++generation;
    loading = true;
    notice.textContent = "Loading folder…";
    updateSelection();
    try {
      const result = await listPage(target, offset);
      if (request !== generation || view.hidden) return;
      if (!offset) {
        selection.clear();
        items.clear();
        list.replaceChildren();
      }
      if (storage !== result.storage || (result.volume && volume && result.volume !== volume)) {
        if (clipboard?.scope === "usb") clipboard = null;
        volume = "";
      }
      if (result.volume) volume = result.volume;
      storage = result.storage;
      rootName = result.root;
      path = result.path;
      mount = result.mount || [];
      usbPath = routerBrowse ? result.usb_path : path;
      syncRelative = result.sync_relative || [];
      writePath = routerBrowse ? result.write_path ?? null : path;
      writeScope = routerBrowse ? result.write_scope ?? null : "usb";
      readSource = routerBrowse ? result.read_source ?? null : null;
      addons = result.addons || [];
      writeVolume = routerBrowse ? result.write_volume ?? null : volume;
      if (clipboard && clipboard.scope === writeScope && clipboard.volume !== writeVolume) clipboard = null;
      lastPath = path;
      folderDirty = false;
      nextOffset = result.next;
      locationReady = true;
      if (!offset) rememberFolder(navigation);
      if (!restoring) rememberView();
      if (!offset) renderPath();
      appendRows(result.entries);
      if (sortPicker.value || selectedName && !items.has(selectedName)) {
        await appendRemaining(request, false, sortPicker.value ? null : selectedName);
      }
      if (request !== generation || view.hidden) return;
      const selected = items.get(selectedName);
      if (selected && !selected.managed) {
        selection.add(selectedName);
        selected.button.focus({ preventScroll: true });
      }
      sortRows();
      if (!items.size && nextOffset === null) notice.textContent = "This folder is empty.";
      else clearNotice();
      return true;
    } catch (error) {
      if (request !== generation || view.hidden) return;
      notice.textContent = error.message;
      if (error.status === 401) {
        key = "";
        openDialog("key");
      } else if (target === null && !locationReady) {
        breadcrumb.textContent = "";
      }
    } finally {
      if (request === generation && !view.hidden) {
        loading = false;
        updateSelection();
        if (locationReady && !working && !restoring && searchPanel.hidden) fillSizes(request);
      }
    }
  }

  async function appendRemaining(request, select = false, untilName = null) {
    while (nextOffset !== null && !(untilName && items.has(untilName))) {
      const result = await listPage(path, nextOffset);
      if (request !== generation || view.hidden) return;
      if (result.storage !== storage || (usbPath !== null && result.volume !== volume)) {
        throw new Error("The USB drive changed. Refresh the folder and try again.");
      }
      nextOffset = result.next;
      appendRows(result.entries);
      if (select) selectAvailableEntries(result.entries);
    }
  }

  function selectAvailableEntries(entries) {
    for (const entry of entries) if (!entry.managed) selection.add(entry.name);
  }

  function cancelSearchScan(cursor) {
    if (cursor) api("search-cancel", { cursor }, { keepalive: true, retries: 2 }).catch(() => {});
  }

  function resetSearchResults(show, resumeSizes = false) {
    clearTimeout(searchTimer);
    cancelSearchScan(searchJob?.cursor);
    searchJob = null;
    closeMenu();
    const wasSearching = !searchPanel.hidden;
    searchPanel.hidden = !show;
    columns.hidden = list.hidden = show;
    searchList.replaceChildren();
    searchMore.parentElement.hidden = true;
    updateSelection();
    if (resumeSizes && wasSearching && locationReady && !working && !loading) fillSizes(generation);
  }

  function closeSearch(resumeSizes = false) {
    if (searchForm.inert) return;
    searchToggle.setAttribute("aria-expanded", "false");
    searchForm.inert = true;
    searchInput.value = "";
    resetSearchResults(false, resumeSizes);
  }

  function queueSearch(delay) {
    const query = searchInput.value.trim();
    resetSearchResults(Boolean(query), !query);
    if (!query) return;
    cancelSizes();
    searchStatus.textContent = "Searching…";
    const job = { query, cursor: null, seen: new Set(), loading: false };
    searchJob = job;
    searchTimer = setTimeout(() => searchBatch(job), delay);
  }

  async function searchBatch(job) {
    if (!job || job !== searchJob || job.loading) return;
    job.loading = true;
    searchMore.parentElement.hidden = true;
    searchStatus.textContent = "Searching…";
    const limit = job.seen.size + 80;
    try {
      do {
        const result = await api("search", { query: job.query, cursor: job.cursor });
        if (job !== searchJob || view.hidden) {
          cancelSearchScan(result.cursor);
          return;
        }
        job.cursor = result.cursor;
        for (const entry of result.matches) {
          const identity = JSON.stringify([entry.path, entry.name]);
          if (job.seen.has(identity)) continue;
          job.seen.add(identity);
          renderSearchResult(entry);
        }
        if (!job.cursor || job.seen.size >= limit) break;
        if (job.seen.size) searchStatus.textContent = number.format(job.seen.size) + " found · Searching…";
        await new Promise(resolve => setTimeout(resolve, 60));
      } while (job === searchJob && !view.hidden);
      if (job !== searchJob || view.hidden) return;
      searchStatus.textContent = job.seen.size
        ? number.format(job.seen.size) + (job.seen.size === 1 ? " result" : " results")
        : "No matching files or folders.";
      searchMore.parentElement.hidden = !job.cursor;
    } catch (error) {
      if (job !== searchJob || view.hidden) return;
      cancelSearchScan(job.cursor);
      job.cursor = null;
      if (error.status === 401) {
        closeSearch();
        key = "";
        openDialog("key");
      } else {
        searchStatus.textContent = error.message;
      }
    } finally {
      job.loading = false;
    }
  }

  function renderSearchResult(entry) {
    const row = document.createElement("li");
    row.className = "fm-search-row";
    const identity = document.createElement("div");
    const name = document.createElement("button");
    const icon = document.createElement("span");
    const parent = document.createElement("div");
    name.type = "button";
    name.className = "fm-name";
    name.setAttribute("aria-label", "Actions for " + entry.name);
    icon.className = "fm-icon " + (entry.folder ? "fastdl-folder-icon" : "fm-file");
    icon.setAttribute("aria-hidden", "true");
    name.append(icon, entry.name);
    parent.className = "fm-search-path";
    parent.textContent = [entry.root.replace(/\/$/, ""), ...entry.path].join("/") || "/";
    identity.append(name, parent);
    const size = document.createElement("span");
    size.className = "fm-size";
    size.textContent = entry.size === null ? "Folder" : formatSize(entry.size);
    const controls = document.createElement("div");
    controls.className = "fm-search-actions";
    const go = document.createElement("button");
    go.type = "button";
    go.textContent = "↗ Go to";
    go.setAttribute("aria-label", "Go to " + (entry.folder ? entry.name : "the folder containing " + entry.name));
    go.addEventListener("click", () => searchItemAction(entry, "open"));
    const more = document.createElement("button");
    more.type = "button";
    more.className = "fm-more";
    more.textContent = "⋯";
    more.setAttribute("aria-label", "Actions for " + entry.name);
    const showActions = event => {
      if (working || loading) return;
      const anchor = event.currentTarget === row ? name : event.currentTarget;
      if (!menu.hidden && menuAnchor === anchor) {
        closeMenu(true);
        return;
      }
      const rect = anchor.getBoundingClientRect();
      openMenu(event.type === "contextmenu" && event.clientX ? event.clientX : rect.left,
        event.type === "contextmenu" && event.clientY ? event.clientY : rect.bottom, anchor, entry);
    };
    name.addEventListener("click", showActions);
    name.addEventListener("dblclick", event => openPreview(event, entry, entry.source, true));
    more.addEventListener("click", showActions);
    row.addEventListener("contextmenu", event => {
      event.preventDefault();
      showActions(event);
    });
    controls.append(go, more);
    row.append(identity, size, controls);
    searchList.append(row);
  }

  async function searchItemAction(entry, command) {
    if (working || loading || moving || searchPanel.hidden) return;
    closeMenu(true);
    if (command === "copy" || command === "cut") {
      if (!entry.source) return;
      clipboard = { action: command, source: entry.source.path, scope: entry.source.scope,
        volume: entry.source.volume, entries: [{ name: entry.name, id: entry.id }] };
      updateSelection();
      searchStatus.textContent = "Open the destination folder and choose Paste.";
      return;
    }
    if (command !== "open" && !entry.source) return;
    closeSearch();
    const openFolder = command === "open" && entry.folder;
    const target = openFolder ? [...entry.path, entry.name] : entry.path;
    if (!(await load(target, 0, openFolder ? null : entry.name))) return;
    if (openFolder) return;
    const current = items.get(entry.name);
    if (command === "open") {
      current?.row.scrollIntoView({ block: "nearest" });
    } else if (current?.id === entry.id && writeVolume === entry.source.volume && writeScope === entry.source.scope) {
      action(command);
    } else {
      notice.textContent = "The search result changed. Search again before editing it.";
    }
  }

  async function prepareAllRows(select) {
    if (!locationReady || working || loading) return;
    closeMenu();
    if (select) selectAvailableEntries(items.values());
    if (nextOffset === null || (!select && !sortPicker.value)) {
      if (!select) sortRows();
      updateSelection();
      return;
    }
    cancelSizes();
    const request = ++generation;
    let failure;
    loading = true;
    updateSelection();
    notice.textContent = select ? "Selecting all items…" : "Sorting folder…";
    try {
      await appendRemaining(request, select);
    } catch (error) {
      failure = error;
    } finally {
      if (request === generation && !view.hidden) {
        loading = false;
        sortRows();
        if (failure) notice.textContent = failure.message;
        else clearNotice();
        updateSelection();
        fillSizes(request);
      }
    }
  }

  function renderPath() {
    breadcrumb.replaceChildren();
    [rootName, ...path].forEach((name, depth) => {
      if (depth) {
        const separator = document.createElement("span");
        separator.setAttribute("aria-hidden", "true");
        separator.textContent = "›";
        breadcrumb.append(separator);
      }
      const current = depth === path.length;
      const crumb = document.createElement(current ? "strong" : "button");
      crumb.textContent = name;
      if (current) crumb.setAttribute("aria-current", "location");
      else {
        crumb.type = "button";
        crumb.addEventListener("click", () => {
          navigate(path.slice(0, depth));
        });
      }
      breadcrumb.append(crumb);
    });
  }

  function renderEntry(entry) {
    const row = document.createElement("li");
    row.className = "fm-row";
    if (entry.managed) {
      row.classList.add("fm-managed");
      const spacer = document.createElement("span");
      const name = document.createElement("span");
      const icon = document.createElement("span");
      const status = document.createElement("span");
      spacer.setAttribute("aria-hidden", "true");
      name.className = "fm-name";
      icon.className = "fm-icon fastdl-folder-icon";
      icon.setAttribute("aria-hidden", "true");
      name.append(icon, entry.name);
      status.className = "fm-size";
      status.textContent = "Protected";
      row.append(spacer, name, status);
      list.append(row);
      entry.row = row;
      items.set(entry.name, entry);
      return;
    }
    const checkLabel = document.createElement("label");
    const check = document.createElement("input");
    check.type = "checkbox";
    check.setAttribute("aria-label", "Select " + entry.name);
    check.addEventListener("change", () => {
      if (check.checked) selection.add(entry.name);
      else selection.delete(entry.name);
      updateSelection();
    });
    checkLabel.append(check);
    const button = document.createElement("button");
    button.className = "fm-name";
    button.type = "button";
    const icon = document.createElement("span");
    icon.className = "fm-icon " + (entry.folder ? "fastdl-folder-icon" : "fm-file");
    icon.setAttribute("aria-hidden", "true");
    button.append(icon, entry.name);
    button.addEventListener("click", event => {
      closeMenu();
      if (phoneLayout() && entry.folder && entry.browsable !== false && !event.ctrlKey && !event.metaKey) {
        if (!working && !loading) navigate([...path, entry.name]);
        return;
      }
      if (event.ctrlKey || event.metaKey) {
        if (selection.has(entry.name)) selection.delete(entry.name);
        else selection.add(entry.name);
        updateSelection();
      } else {
        selectOnly(entry.name);
      }
    });
    if (entry.folder && entry.browsable !== false) {
      button.addEventListener("dblclick", event => {
        if (!phoneLayout() && !event.ctrlKey && !event.metaKey) navigate([...path, entry.name]);
      });
      button.addEventListener("keydown", event => {
        if (event.key === "Enter" && !working) {
          event.preventDefault();
          navigate([...path, entry.name]);
        }
      });
    } else {
      button.addEventListener("dblclick", event => openPreview(event, entry, readSource));
      button.addEventListener("keydown", event => {
        if (event.key === "Enter") openPreview(event, entry, readSource);
      });
    }
    const size = document.createElement("span");
    size.className = "fm-size";
    size.textContent = entry.link ? "Link" : entry.size === null
      ? usbPath !== null && entry.folder ? "…" : "—" : formatSize(entry.size);
    const more = document.createElement("button");
    more.type = "button";
    more.className = "fm-more";
    more.textContent = "⋯";
    more.disabled = writePath === null && (!entry.folder || entry.browsable === false);
    more.setAttribute("aria-label", "Actions for " + entry.name);
    more.addEventListener("click", () => {
      if (working) return;
      if (!menu.hidden && menuAnchor === more) {
        closeMenu(true);
        return;
      }
      if (!selection.has(entry.name)) selectOnly(entry.name);
      const rect = more.getBoundingClientRect();
      openMenu(rect.right - 200, rect.bottom, more, null, entry);
    });
    row.addEventListener("contextmenu", event => {
      event.preventDefault();
      if (working) return;
      if (!selection.has(entry.name)) selectOnly(entry.name);
      const rect = button.getBoundingClientRect();
      openMenu(event.clientX || rect.left, event.clientY || rect.bottom, button, null, entry);
    });
    row.append(checkLabel, button, size, more);
    list.append(row);
    Object.assign(entry, { row, button, check, sizeLabel: size });
    items.set(entry.name, entry);
  }

  async function fillSizes(request) {
    if (usbPath === null || (nextOffset !== null && !items.size)) return;
    const controller = new AbortController();
    sizing = controller;
    // Visible selections get their totals first. Each request scans only one folder.
    const attempted = new Set();
    let sizesChanged = false;
    while (!controller.signal.aborted && request === generation) {
      const pending = [...items.values()].filter(entry => !entry.managed && entry.folder && entry.size === null && !attempted.has(entry));
      const entry = pending.find(item => selection.has(item.name)) || pending[0];
      if (!entry) break;
      attempted.add(entry);
      const scan = scanPrefix + ":" + (++scanSequence);
      activeScan = scan;
      try {
        const result = await api("size", { path: [...usbPath, entry.name], scan }, { signal: controller.signal });
        if (controller.signal.aborted || request !== generation) break;
        entry.size = result.size;
        sizesChanged = true;
        entry.sizeLabel.textContent = formatSize(entry.size);
      } catch (error) {
        if (controller.signal.aborted || request !== generation) break;
        entry.sizeUnavailable = true;
        entry.sizeLabel.textContent = "—";
        entry.sizeLabel.title = error.message;
      } finally {
        if (activeScan === scan) activeScan = null;
      }
      updateSelection();
    }
    if (sizesChanged && !controller.signal.aborted && request === generation && sortPicker.value === "size") sortRows();
    if (sizing === controller) sizing = null;
  }

  function selectedEntry() {
    return selection.size === 1 ? items.get(selection.values().next().value) : undefined;
  }

  function selectedTargets() {
    return [...selection].map(name => ({ name, id: items.get(name).id }));
  }

  function selectOnly(name) {
    selection.clear();
    if (name !== null) selection.add(name);
    updateSelection();
  }

  function canPaste() {
    return clipboard && writePath !== null
      && (clipboard.scope !== writeScope || clipboard.volume === writeVolume);
  }

  function clipboardIsHere() {
    return canPaste() && clipboard.scope === writeScope && clipboard.source.length === writePath.length
      && writePath.every((name, index) => name === clipboard.source[index]);
  }

  function updateSelection() {
    const searching = !searchPanel.hidden;
    let bytes = 0;
    let pending = false;
    let unavailable = false;
    let selectable = 0;
    const cut = clipboardIsHere() && clipboard.action === "cut"
      ? new Map(clipboard.entries.map(entry => [entry.name, entry.id])) : null;
    for (const entry of items.values()) {
      if (entry.managed) continue;
      selectable++;
      const active = selection.has(entry.name);
      entry.check.checked = active;
      entry.row.classList.toggle("fm-selected", active);
      entry.row.classList.toggle("fm-cut", Boolean(cut && cut.get(entry.name) === entry.id));
      if (active) {
        if (entry.sizeUnavailable) unavailable = true;
        else if (entry.size === null) pending = true;
        else bytes += entry.size;
      }
    }
    find(".fm-summary strong").textContent = unavailable ? "Unavailable"
      : pending ? usbPath === null ? "—" : "Calculating…" : formatSize(bytes);
    find(".fm-count").textContent = selection.size + " selected";
    find(".fm-summary").hidden = searching;
    const writeBlocked = searching || working || loading || !locationReady || writePath === null;
    selectAll.checked = selection.size > 0 && selection.size === selectable && nextOffset === null;
    selectAll.indeterminate = selection.size > 0 && !selectAll.checked;
    selectAll.disabled = working || loading || !locationReady || (!selectable && nextOffset === null);
    backFolder.disabled = working || loading || !(historyIndex > 0 || (historyIndex === 0 && path.length));
    forwardFolder.disabled = working || loading || historyIndex >= history.length - 1;
    sortPicker.disabled = searching || working || loading || !locationReady;
    searchToggle.disabled = working || loading || !locationReady;
    for (const operation of ["cut", "copy", "delete"]) {
      find(".fm-actions [data-action=" + operation + "]").disabled = writeBlocked || !selection.size;
    }
    find(".fm-toolbar [data-action=paste]").disabled = !canPaste() || writeBlocked;
    newFolderButton.disabled = writeBlocked;
    uploadButton.disabled = writeBlocked;
    if (writeBlocked) uploadPicker.hidePopover?.();
    newTextButton.hidden = !addons.includes("editor");
    newTextButton.disabled = writeBlocked;
    syncFolderButton.textContent = selection.size ? "↻ Sync selected files/folders" : "↻ Sync this folder";
    syncFolderButton.disabled = searching || working || loading || !locationReady ||
      !readSource || readSource.scope === "router" || Boolean(pausedSync);
    find(".fm-more-panel").hidden = searching || nextOffset === null;
    find("[data-action=more]").disabled = working || loading;
    const status = find(".fm-clipboard");
    status.hidden = !clipboard;
    status.textContent = clipboard ? (clipboard.action === "cut" ? "Cut: " : "Copied: ")
      + (clipboard.entries.length === 1 ? clipboard.entries[0].name : clipboard.entries.length + " items") : "";
  }

  function isImage(entry) {
    return !entry.folder && !entry.link && /\.(avif|bmp|gif|ico|cur|jpe?g|jpe|jfif|apng|png|svg|tiff?|webp|heic|heif|jxl|jp2)$/i.test(entry.name);
  }

  function isVideo(entry) {
    return /\.(mkv|mp4|m4v|webm|mov)$/i.test(entry.name);
  }

  function openPreview(event, entry, source, fromSearch = false) {
    if (!source || entry.folder || entry.link || !Number.isFinite(entry.size) || working || loading
        || event.ctrlKey || event.metaKey || event.shiftKey) return;
    let operation;
    if (isVideo(entry) && addons.includes("player")) operation = "play";
    else if (isImage(entry) && addons.includes("images")) operation = "image";
    else if (entry.size <= 1024 * 1024 && addons.includes("editor") && isText(entry.name)) operation = "edit";
    if (!operation) return;
    event.preventDefault();
    closeMenu();
    openFileAddon(operation, entry, source, fromSearch);
  }

  function isText(name) {
    return /\.(txt|log|ini|cfg|conf|md|markdown|py|sh|bash|js|mjs|ts|jsx|tsx|css|scss|html?|json|jsonl|ya?ml|toml|xml|csv|tsv|env|service|lua|sql|srt|vtt|ass|ssa|java|c|cpp|h|rs|go|rb|php|ps1)$/i.test(name)
      || /^(README|LICENSE|Makefile|Dockerfile|\.gitignore|\.env)$/i.test(name);
  }

  function openMenu(x, y, anchor, searchResult = null, clickedEntry = null) {
    menuAnchor = anchor;
    menuSearchResult = searchResult;
    const entry = selectedEntry();
    menuFile = searchResult || clickedEntry || (anchor ? entry : null);
    for (const button of menu.querySelectorAll("button")) {
      const action = button.dataset.action;
      if (action === "open") button.textContent = searchResult ? "Go to" : "Open";
      if (["play", "image", "edit", "download"].includes(action)) {
        const regular = menuFile && !menuFile.folder && !menuFile.link && Number.isFinite(menuFile.size)
          && (searchResult ? searchResult.source : readSource);
        const video = regular && isVideo(menuFile);
        const image = regular && isImage(menuFile);
        button.hidden = !regular || (action === "play" && (!addons.includes("player") || !video))
          || (action === "image" && (!addons.includes("images") || !image))
          || (action === "edit" && (!addons.includes("editor") || video || (image && !/\.svg$/i.test(menuFile.name)) || menuFile.size > 1024 * 1024));
      } else if (searchResult) button.hidden = action === "paste" || (action !== "open" && !searchResult.source);
      else if (action === "open") button.hidden = !entry?.folder || entry.browsable === false;
      else if (["cut", "copy", "delete"].includes(action)) button.hidden = writePath === null || !selection.size;
      else button.hidden = writePath === null || (action !== "paste" && !entry);
      button.disabled = action === "paste" && (!canPaste() || !locationReady);
    }
    menu.hidden = false;
    const rect = browser.getBoundingClientRect();
    menu.style.left = Math.max(0, Math.min(x - rect.left, browser.clientWidth - menu.offsetWidth)) + "px";
    menu.style.top = Math.max(0, Math.min(y - rect.top, browser.clientHeight - menu.offsetHeight)) + "px";
    menu.querySelector("button:not([disabled]):not([hidden])")?.focus({ preventScroll: true });
  }

  function closeMenu(focus = false) {
    if (focus) menuAnchor?.focus({ preventScroll: true });
    menuAnchor = null;
    menuSearchResult = null;
    menuFile = null;
    menu.hidden = true;
  }

  async function mutate(action, fields) {
    if (working || loading || !locationReady || writePath === null) return;
    cancelSizes();
    working = true;
    updateSelection();
    const transferring = action === "copy" || action === "cut";
    const entries = fields.entries || [fields];
    const across = transferring && fields.scope !== writeScope;
    notice.textContent = action === "copy" ? "Copying files…"
      : action === "cut" ? "Moving files…"
        : action === "delete" ? "Deleting files…" : "Updating storage…";
    let result;
    let count = 0;
    let failure;
    try {
      for (const entry of entries) {
        const request = { path: writePath, scope: writeScope, volume: writeVolume, ...entry };
        if (transferring) request.source = fields.source;
        if (across) {
          request.source_scope = fields.scope;
          request.source_volume = fields.volume;
        }
        result = await api(across ? action + "-across" : action, request);
        count++;
        if (action === "cut") {
          clipboard.entries = clipboard.entries.filter(item => item !== entry);
          if (!clipboard.entries.length) clipboard = null;
        } else if (action === "delete" && clipboardIsHere()) {
          clipboard.entries = clipboard.entries.filter(item => item.name !== entry.name || item.id !== entry.id);
          if (!clipboard.entries.length) clipboard = null;
        }
      }
    } catch (error) {
      failure = error;
    }
    try {
      if (count) {
        folderDirty = true;
        const tracked = action === "rename" && clipboardIsHere()
          && clipboard.entries.find(item => item.name === fields.name && item.id === fields.id);
        const selectedName = action === "delete" || action === "mkdir" || entries.length > 1 ? null : result.name;
        if (!view.hidden) await load(path, 0, selectedName);
        if (tracked && clipboard) {
          const renamed = !view.hidden && items.get(result.name);
          if (renamed) Object.assign(tracked, { name: renamed.name, id: renamed.id });
          else {
            clipboard.entries = clipboard.entries.filter(item => item !== tracked);
            if (!clipboard.entries.length) clipboard = null;
          }
        }
      }
      const completed = count > 0 && (action === "delete" || action === "cut" || action === "copy")
        ? count + (action === "delete" ? " deleted." : action === "cut" ? " moved." : " copied.") : "";
      if (completed || failure) notice.textContent = [completed, failure?.message].filter(Boolean).join(" ");
    } finally {
      working = false;
      updateSelection();
      if (locationReady && !view.hidden) fillSizes(generation);
    }
  }

  function action(name) {
    closeMenu(true);
    if (working || loading) return;
    const entry = selectedEntry();
    if (name === "open") {
      if (entry?.folder && entry.browsable !== false) navigate([...path, entry.name]);
    } else if (writePath === null) {
      return;
    } else if (name === "paste") {
      if (canPaste()) mutate(clipboard.action, clipboard);
    } else if ((name === "cut" || name === "copy") && selection.size) {
      clipboard = { action: name, source: [...writePath], scope: writeScope, volume: writeVolume,
        entries: selectedTargets() };
      notice.textContent = "Open the destination folder and choose Paste.";
      updateSelection();
    } else if ((name === "delete" && selection.size) || entry) {
      openDialog(name, entry);
    }
  }

  async function downloadFile(entry, source) {
    try {
      const result = await api("download-ticket", { ...source, name: entry.name, id: entry.id });
      const link = document.createElement("a");
      link.href = "/api/files/download/" + encodeURIComponent(result.ticket);
      link.download = entry.name;
      document.body.append(link);
      link.click();
      link.remove();
    } catch (error) {
      (searchPanel.hidden ? notice : searchStatus).textContent = error.message || "Download could not start.";
    }
  }

  async function openFileAddon(action, entry, source, fromSearch = false) {
    try {
      if (action === "image") {
        const { openImages } = await import("/static/fastdl_file_images.js?v=1");
        await openImages(entry, (operation, params, signal) =>
          api("addon-player:" + operation, { ...source, ...params }, { signal, retries: 4 }));
        return;
      }
      if (action === "play") {
        const { openPlayer } = await import("/static/fastdl_file_player.js?v=3");
        const media = await api("addon-player:open", { ...source, name: entry.name, id: entry.id });
        await openPlayer(entry, media);
        return;
      }
      const { openEditor } = await import("/static/fastdl_file_editor.js?v=2");
      const data = entry ? await api("addon-editor:read", { ...source, name: entry.name, id: entry.id }) : null;
      const destination = entry ? source : { path: writePath, scope: writeScope, volume: writeVolume };
      const editable = !entry || fromSearch || (source.scope === writeScope && source.volume === writeVolume);
      await openEditor(entry, data, editable ? async (name, bytes) => {
        await uploadFile(new File([bytes], name), destination, data?.revision, () => {});
        await load(path, 0, name);
      } : null);
    } catch (error) {
      (searchPanel.hidden ? notice : searchStatus).textContent = error.message || "Could not open the file.";
    }
  }

  function uploadFile(file, destination, replaceId, onProgress) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", "/api/files/upload");
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.setRequestHeader("X-FastDL-UI", "1");
      request.setRequestHeader("X-FastDL-File-Key", key);
      request.setRequestHeader("X-FastDL-Upload",
        encodeURIComponent(JSON.stringify({ ...destination, name: file.name, replace_id: replaceId })));
      request.responseType = "json";
      request.upload.addEventListener("progress", event => onProgress(event.loaded));
      request.addEventListener("load", () => {
        if (request.status === 200 && request.response?.ok) resolve(request.response);
        else reject(new Error(request.response?.error || "Upload failed."));
      });
      request.addEventListener("error", () => reject(new Error("Upload interrupted. Check the connection and try again.")));
      request.addEventListener("abort", () => reject(new Error("Upload canceled.")));
      request.send(file);
    });
  }

  async function uploadFiles(files, folders = []) {
    if ((!files.length && !folders.length) || !routerBrowse || working || loading || !locationReady || writePath === null) return;
    cancelSizes();
    closeMenu();
    working = true;
    updateSelection();
    const destination = { path: [...writePath], scope: writeScope, volume: writeVolume };
    let count = 0;
    let replaced = 0;
    let skipped = 0;
    let failure;
    try {
      if (folders.length || files.some(file => file.relativePath || file.webkitRelativePath)) {
        const allFolders = new Set(folders.map(parts => JSON.stringify(parts)));
        for (const file of files) {
          const parts = (file.relativePath || file.webkitRelativePath || file.name).split("/").slice(0, -1);
          for (let i = 1; i <= parts.length; i++) allFolders.add(JSON.stringify(parts.slice(0, i)));
        }
        for (const parts of [...allFolders].map(value => JSON.parse(value)).sort((a, b) => a.length - b.length)) {
          if (!parts.length) continue;
          const parent = { ...destination, path: [...destination.path, ...parts.slice(0, -1)] };
          const existing = await api("upload-check", { ...parent, names: [parts.at(-1)] });
          if (existing.conflicts.length) throw new Error("An item named " + parts.at(-1) + " already exists.");
          await api("mkdir", { ...parent, name: parts.at(-1) });
          folderDirty = true;
        }
        for (const file of files) {
          const parts = (file.relativePath || file.webkitRelativePath || file.name).split("/");
          const target = { ...destination, path: [...destination.path, ...parts.slice(0, -1)] };
          notice.textContent = "Uploading " + file.name + " (" + (count + 1) + "/" + files.length + ")";
          await uploadFile(file, target, undefined, () => {});
          count++;
          folderDirty = true;
        }
        return;
      }
      notice.textContent = "Checking the destination…";
      const conflicts = new Map();
      for (let start = 0; start < files.length; start += 50) {
        const names = files.slice(start, start + 50).map(file => file.name);
        const result = await api("upload-check", { ...destination, names });
        for (const { name, id } of result.conflicts) conflicts.set(name, id);
      }
      const replaceable = [...conflicts].filter(([, id]) => id !== null);
      const replace = replaceable.length && window.confirm(
        "Replace " + replaceable.length + " existing " + (replaceable.length === 1 ? "file" : "files") + " in "
        + pathLabel(path) + "?\n\n" + replaceable.slice(0, 8).map(([name]) => name).join("\n")
        + (replaceable.length > 8 ? "\n…and " + (replaceable.length - 8) + " more." : ""));
      const queued = files.filter(file => !conflicts.has(file.name) || (replace && conflicts.get(file.name) !== null));
      skipped = files.length - queued.length;
      for (const file of queued) {
        const caption = "Uploading " + file.name + " (" + (count + 1) + "/" + queued.length + ")";
        let shownPercent = 0;
        notice.textContent = caption + " · 0%";
        const result = await uploadFile(file, destination, conflicts.get(file.name), bytes => {
          const percent = file.size ? Math.min(100, Math.floor(100 * bytes / file.size)) : 100;
          if (percent !== shownPercent) {
            shownPercent = percent;
            notice.textContent = caption + " · " + percent + "%";
          }
        });
        count++;
        if (result.replaced) replaced++;
        folderDirty = true;
      }
    } catch (error) {
      failure = error.message;
    } finally {
      if (folderDirty && !view.hidden) await load(path);
      working = false;
      notice.textContent = count + " uploaded." + (replaced ? " " + replaced + " replaced." : "")
        + (skipped ? " " + skipped + " skipped." : "") + (failure ? " " + failure : "");
      updateSelection();
      if (locationReady && !view.hidden) fillSizes(generation);
    }
  }

  function formatTime(seconds) {
    const whole = Math.max(0, Math.floor(seconds));
    return whole >= 60 ? Math.floor(whole / 60) + "m " + (whole % 60) + "s" : whole + "s";
  }

  async function startSync(pending = null, automatic = false) {
    if (!syncSupported || working || loading || !locationReady ||
        (!pending && (!readSource || readSource.scope === "router"))) return;
    closeMenu();
    cancelSizes();
    working = true;
    const controller = new AbortController();
    activeSync = controller;
    const source = pending?.source || {
      path: [...readSource.path],
      names: [...items.keys()].filter(name => selection.has(name)),
      storage,
      scope: readSource.scope,
      volume: readSource.volume,
      rootPath: path.slice(0, path.length - readSource.path.length),
      destination: syncRelative
    };
    // Saved syncs from before multi-selection may contain a single name.
    const names = source.names ?? (source.name == null ? [] : [source.name]);
    const folderLabel = pathLabel([...(source.rootPath || mount), ...source.path]);
    const label = names.length === 1 ? folderLabel + "/" + names[0]
      : names.length ? folderLabel + " · " + names.length + " selected" : folderLabel;
    const originVolume = source.volume || volume;
    const signal = controller.signal;
    syncPanel.hidden = false;
    syncCancel.hidden = false;
    syncResume.hidden = true;
    pausedSync = null;
    syncStage.textContent = pending ? "Resuming sync…" : "Checking files…";
    syncHint.textContent = " · Syncing…";
    const progress = pending?.total ? 100 * (pending.doneBytes + (pending.current?.offset || 0)) / pending.total : 0;
    syncBar.value = progress;
    find(".fm-sync-percent").textContent = Math.floor(progress) + "%";
    find(".fm-sync-location").textContent = label;
    find(".fm-sync-metrics").textContent = "";
    find(".fm-sync-current").textContent = "";
    updateSelection();

    function listSyncFolder(folderPath, offset) {
      if (source.scope?.startsWith("secondary:")) {
        return api("browse", { path: [...source.rootPath, ...folderPath], offset }, { signal, retries: 4 });
      }
      return api("list", { path: folderPath, volume: originVolume, offset }, { signal, retries: 4 });
    }

    async function* walk(folderPath, relative) {
      let offset = 0;
      do {
        if (signal.aborted) throw signal.reason;
        const result = await listSyncFolder(folderPath, offset);
        for (const item of result.entries) {
          const destinationPath = [...relative, item.name];
          yield { ...item, path: folderPath, relative: destinationPath };
          if (item.folder) yield* walk([...folderPath, item.name], destinationPath);
        }
        offset = result.next;
      } while (offset !== null);
    }

    async function* scan() {
      if (!names.length) {
        const relative = source.destination || (source.rootFolder ? [source.rootFolder] : []);
        if (relative.length) yield { folder: true, relative };
        yield* walk(source.path, relative);
        return;
      }
      const wanted = new Set(names);
      const found = new Map();
      let offset = 0;
      do {
        const result = await listSyncFolder(source.path, offset);
        for (const item of result.entries) {
          if (wanted.has(item.name)) found.set(item.name, item);
        }
        offset = result.next;
      } while (offset !== null && found.size < wanted.size);
      if (found.size !== wanted.size) throw new Error("A selected file or folder is no longer available.");
      for (const name of names) {
        const item = found.get(name);
        const relative = [...(source.destination || []), name];
        yield { ...item, path: source.path, relative };
        if (item.folder) yield* walk([...source.path, name], relative);
      }
    }

    async function stream(file, signal, offset) {
      for (let attempt = 0; ; attempt++) {
        const response = await fetch("/api/files/stream", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-FastDL-UI": "1", "X-FastDL-File-Key": key },
          body: JSON.stringify({ volume: originVolume, path: file.path, name: file.name, id: file.id, offset, manual_sync: true, scope: source.scope }),
          signal
        });
        if (response.ok) return response;
        const result = await response.json().catch(() => ({}));
        if (response.status === 429 && attempt < 8) {
          await new Promise(resolve => setTimeout(resolve, 250));
          continue;
        }
        throw new Error(result.error || "USB transfer failed.");
      }
    }

    function report(status) {
      const running = status.stage === "Syncing…";
      const checking = status.stage === "Checking files…";
      const percent = status.total ? Math.min(100, 100 * status.bytes / status.total) : running || checking ? 0 : 100;
      if (status.stage !== syncStage.textContent) syncStage.textContent = status.stage;
      syncBar.value = percent;
      if (running || checking) syncHint.textContent = " · Sync " + Math.floor(percent) + "%";
      find(".fm-sync-percent").textContent = Math.floor(percent) + "%";
      find(".fm-sync-location").textContent = label + " → " + status.destination;
      const remaining = running ? (status.speed ? formatTime(Math.ceil((status.total - status.bytes) / status.speed)) : "—") : "0s";
      find(".fm-sync-metrics").textContent = [
        formatSize(status.bytes) + " / " + formatSize(status.total),
        "Speed " + (running && status.speed ? formatSize(status.speed) + "/s" : "—"),
        "Elapsed " + formatTime(status.elapsed),
        "Remaining " + remaining
      ].join(" · ");
      find(".fm-sync-current").textContent = status.current
        ? "Copying " + status.current
        : status.copied + " copied · " + status.skipped + " unchanged"
          + (status.conflicts ? " · " + status.conflicts + " destination conflicts skipped" : "");
    }

    let manualJob;
    try {
      if (source.storage !== storage || !originVolume) {
        throw new Error("Reconnect the original USB drive, then refresh File Manager.");
      }
      const state = await fetch("/api/auto-sync", { cache: "no-store", signal });
      if (!state.ok) throw new Error("Could not check the configured sync transport.");
      const { transport } = await state.json();
      if (transport !== "https") {
        if (pending) throw new Error("This saved browser transfer requires HTTPS. Select HTTPS in Settings to resume it.");
        const job = await api("smb-manual-start", { volume: originVolume, path: source.path, names, scope: source.scope }, { signal });
        manualJob = job.id;
        let current = job;
        while (!signal.aborted) {
          const progress = current.progress;
          const fraction = progress?.total ? progress.bytes / progress.total : 0;
          const percent = Math.floor(100 * (current.index + fraction) / current.total);
          syncStage.textContent = current.state === "queued"
            ? (current.accepted ? "Windows connected · Checking SMB source…" : "Waiting for Windows FastDL Sync…")
            : current.state === "done" ? "SMB sync complete"
            : current.state === "canceled" ? "SMB sync canceled"
            : progress?.stage === "waiting" ? "SMB share is responding slowly…" : "Syncing over SMB…";
          syncBar.value = percent;
          syncHint.textContent = " · SMB " + percent + "%";
          find(".fm-sync-percent").textContent = percent + "%";
          find(".fm-sync-current").textContent = progress?.name ||
            current.copied + " copied · " + current.skipped + " unchanged";
          if (current.state === "done" || current.state === "canceled") return;
          if (current.state === "error") throw new Error((current.error || "SMB copy failed.") +
            " Check the SMB share or select HTTPS in FastDL Settings.");
          await new Promise(resolve => setTimeout(resolve, 1200));
          if (!signal.aborted) current = await api("smb-manual-status", { job: manualJob }, { signal });
        }
        throw signal.reason;
      }
      if (typeof window.showDirectoryPicker !== "function") {
        throw new Error("This browser does not support HTTPS folder sync.");
      }
      const sync = await syncModule;
      const result = await sync.syncFiles({ source, resume: pending?.id, interactive: !automatic, scan, stream, signal, report });
      if (!result && !signal.aborted) syncStage.textContent = "Sync already completed";
    } catch (error) {
      if (manualJob && signal.aborted) {
        await api("smb-manual-cancel", { job: manualJob }, { keepalive: true }).catch(() => {});
      }
      pausedSync = manualJob ? null : await syncModule.then(sync => sync.pendingSync()).catch(() => null);
      syncStage.textContent = pausedSync ? "Sync paused" : signal.aborted ? "Sync canceled" : "Sync stopped";
      find(".fm-sync-current").textContent = signal.aborted ? "Completed files were kept." : error.message;
    } finally {
      activeSync = null;
      syncCancel.hidden = !pausedSync;
      syncResume.hidden = !pausedSync;
      working = false;
      syncHint.textContent = pausedSync ? " · Sync paused" : "";
      updateSelection();
      if (locationReady && !view.hidden && !restoring) fillSizes(generation);
    }
  }

  async function restoreLocation() {
    restoring = true;
    try {
      await load(null);
      if (!locationReady || view.hidden) return;
      const saved = restoredLocation;
      restoredLocation = null;
      let previousPath;
      if (Array.isArray(saved?.path)) {
        if (routerBrowse && saved.routerBrowse && saved.usbPath === null) previousPath = saved.path;
        else if (saved.storage === storage) {
          if (!routerBrowse) previousPath = saved.routerBrowse ? saved.usbPath : saved.path;
          else if (!saved.routerBrowse || Array.isArray(saved.usbPath)) previousPath = [...mount, ...(saved.usbPath || saved.path)];
        }
      }
      if (Array.isArray(previousPath) && JSON.stringify(previousPath) !== JSON.stringify(path)) {
        await load(previousPath, 0, null, "restore");
        if (!locationReady && !dialog.open && !view.hidden) await load(null);
      }
      if (!locationReady || view.hidden) return;
      rememberView();
      if (syncSupported) {
        const pending = await syncModule.then(sync => sync.pendingSync()).catch(() => null);
        if (pending && !view.hidden) startSync(pending, true);
      }
    } finally {
      restoring = false;
      if (locationReady && !working && !view.hidden) fillSizes(generation);
    }
  }

  async function openView(restore) {
    if (!view.hidden) return;
    restoredLocation = restore ? readView() : null;
    if (restore && document.documentElement.dataset.ui === "n-aurora" && window.fastdlAuroraWorkspace) {
      await window.fastdlAuroraWorkspace.showFiles(view, true, true);
    } else if (restore) {
      downloads.hidden = true;
      view.hidden = false;
    } else if (!(await flip(true))) {
      return;
    }
    if (!restore && locationReady) {
      rememberView();
      if (!working && folderDirty) await load(path);
      else if (!working) fillSizes(generation);
    } else if (!restore && lastPath !== null && !working) {
      await load(lastPath);
    } else if (!working) {
      await restoreLocation();
    }
  }

  find(".fm-toolbar [data-action=paste]").addEventListener("click", () => action("paste"));
  for (const operation of ["cut", "copy", "delete"]) {
    find(".fm-actions [data-action=" + operation + "]").addEventListener("click", () => action(operation));
  }
  find("[data-action=settings]").addEventListener("click", () => window.openSettingsModal());
  newFolderButton.addEventListener("click", () => {
    if (working || loading || !locationReady || writePath === null) return;
    closeMenu();
    openDialog("mkdir");
  });
  find("[data-action=upload-files]").addEventListener("click", () => {
    uploadPicker.hidePopover();
    uploadInput.value = "";
    uploadInput.click();
  });
  uploadInput.addEventListener("change", () => uploadFiles(Array.from(uploadInput.files)));
  uploadFolderButton.addEventListener("click", () => {
    uploadPicker.hidePopover();
    uploadFolderInput.value = "";
    uploadFolderInput.click();
  });
  uploadFolderInput.addEventListener("change", () => uploadFiles(Array.from(uploadFolderInput.files)));
  view.addEventListener("dragover", event => {
    if (routerBrowse && !uploadButton.disabled && event.dataTransfer?.types.includes("Files")) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    }
  });
  view.addEventListener("drop", async event => {
    if (!routerBrowse || uploadButton.disabled) return;
    event.preventDefault();
    const dropGeneration = generation;
    const items = [...event.dataTransfer.items];
    const roots = items.map(item => item.webkitGetAsEntry?.()).filter(Boolean);
    if (!roots.length) {
      await uploadFiles([...event.dataTransfer.files]);
      return;
    }
    const files = [], folders = [];
    async function read(entry, parent = []) {
      const parts = [...parent, entry.name];
      if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        if (parent.length) Object.defineProperty(file, "relativePath", { value: parts.join("/") });
        files.push(file);
      } else if (entry.isDirectory) {
        folders.push(parts);
        const reader = entry.createReader();
        let batch;
        do {
          batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
          for (const child of batch) await read(child, parts);
        } while (batch.length);
      }
    }
    try {
      for (const entry of roots) await read(entry);
      if (generation !== dropGeneration || view.hidden) return;
      await uploadFiles(files, folders);
    } catch (error) {
      notice.textContent = error.message || "Could not read the dropped items.";
    }
  });
  selectAll.addEventListener("change", () => {
    if (selectAll.checked) prepareAllRows(true);
    else selectOnly(null);
  });
  backFolder.addEventListener("click", () => stepFolder(-1));
  forwardFolder.addEventListener("click", () => stepFolder(1));
  sortPicker.addEventListener("change", () => prepareAllRows(false));
  searchToggle.addEventListener("click", () => {
    if (!searchForm.inert) {
      closeSearch(true);
      return;
    }
    searchForm.inert = false;
    searchToggle.setAttribute("aria-expanded", "true");
    searchInput.focus();
  });
  searchInput.addEventListener("input", () => queueSearch(350));
  searchForm.addEventListener("submit", event => {
    event.preventDefault();
    queueSearch(0);
  });
  searchMore.addEventListener("click", () => searchBatch(searchJob));
  syncFolderButton.addEventListener("click", () => startSync());
  syncResume.addEventListener("click", () => startSync(pausedSync));
  syncCancel.addEventListener("click", async () => {
    if (activeSync) {
      activeSync.abort();
    } else if (pausedSync && window.confirm("Discard the pending sync? Completed files will be kept.")) {
      try {
        const sync = await syncModule;
        await sync.discardPending(pausedSync.id);
        pausedSync = null;
        syncResume.hidden = true;
        syncCancel.hidden = true;
        syncStage.textContent = "Sync canceled";
        find(".fm-sync-current").textContent = "Completed files were kept.";
        syncHint.textContent = "";
        updateSelection();
      } catch (error) {
        find(".fm-sync-current").textContent = error.message;
      }
    }
  });
  find("[data-action=back]").addEventListener("click", () => {
    if (moving) return;
    uploadPicker.hidePopover?.();
    generation++;
    loading = false;
    closeSearch();
    cancelSizes();
    closeMenu();
    try { localStorage.removeItem("fastdl-files-view"); } catch (error) {}
    flip(false);
  });
  find("[data-action=more]").addEventListener("click", () => {
    if (!working && !loading && nextOffset !== null) load(path, nextOffset);
  });
  find("[data-action=refresh]").addEventListener("click", () => {
    if (working) return;
    if (!searchPanel.hidden) queueSearch(0);
    else load(locationReady ? path : null);
  });
  find("dialog [data-action=cancel]").addEventListener("click", () => dialog.close());
  find("dialog form").addEventListener("submit", event => {
    event.preventDefault();
    const value = input.value;
    const entry = selectedEntry();
    if (dialogAction === "mkdir" && !value.trim()) {
      input.value = "";
      input.reportValidity();
      return;
    }
    dialog.close();
    input.value = "";
    if (dialogAction === "key") {
      key = value.trim();
      restoreLocation();
    } else if (dialogAction === "mkdir") {
      mutate("mkdir", { name: value.trim() });
    } else if (dialogAction === "delete") {
      mutate("delete", { entries: deleteTargets });
    } else if (entry) {
      mutate(dialogAction, { name: entry.name, id: entry.id, newName: value });
    }
  });
  newTextButton.addEventListener("click", () => openFileAddon("edit", null, null));
  menu.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    const operation = button.dataset.action;
    if (["play", "image", "edit", "download"].includes(operation)) {
      const entry = menuFile;
      const fromSearch = Boolean(menuSearchResult);
      const source = menuSearchResult ? menuSearchResult.source : readSource;
      closeMenu(true);
      if (entry && source) {
        if (operation === "download") downloadFile(entry, source);
        else openFileAddon(operation, entry, source, fromSearch);
      }
    } else if (menuSearchResult) searchItemAction(menuSearchResult, button.dataset.action);
    else action(button.dataset.action);
  });
  browser.addEventListener("contextmenu", event => {
    if (event.defaultPrevented || working || loading || !searchPanel.hidden) return;
    event.preventDefault();
    if (event.target.closest(".fm-managed")) return;
    selectOnly(null);
    openMenu(event.clientX, event.clientY, null);
  });
  document.addEventListener("pointerdown", event => {
    if (!menu.hidden && !menu.contains(event.target) && !menuAnchor?.contains(event.target)) closeMenu();
  });
  window.addEventListener("pagehide", () => {
    closeSearch();
    cancelSizes();
  });
  document.addEventListener("keydown", event => {
    if (view.hidden || moving || dialog.open || document.getElementById("settingsModal")?.style.display === "flex") return;
    if (event.target.closest?.(".fastdl-player-dialog, .fastdl-editor-dialog, .fastdl-image-dialog")) return;
    if (!searchForm.inert && event.key === "Escape" && view.contains(event.target)) {
      event.preventDefault();
      if (!menu.hidden) closeMenu(true);
      else {
        closeSearch(true);
        searchToggle.focus();
      }
      return;
    }
    if (!searchPanel.hidden) return;
    const shortcut = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey;
    const textInput = event.target?.closest?.("input:not([type=checkbox]), textarea, select, [contenteditable]");
    if (event.key === "Backspace" && !textInput && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      event.preventDefault();
      if (!event.repeat) stepFolder(-1);
      return;
    }
    const selectAllKey = event.code === "KeyA"
      || ((!event.code || event.code === "Unidentified") && ["a", "ش"].includes(event.key.toLowerCase()));
    if (shortcut && !textInput && selectAllKey) {
      event.preventDefault();
      if (!event.repeat) prepareAllRows(true);
      return;
    }
    if (event.key === "Delete" && !textInput && writePath !== null && selection.size) {
      event.preventDefault();
      if (!event.repeat) action("delete");
      return;
    }
    if (!view.contains(event.target) || textInput) return;
    if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault();
      closeMenu(true);
      return;
    }
    const shortcuts = { x: "cut", c: "copy", v: "paste" };
    const command = shortcut ? shortcuts[event.key.toLowerCase()] : event.key === "F2" ? "rename" : null;
    if (writePath !== null && command && (command === "paste" ? canPaste() : command === "rename" ? selectedEntry() : selection.size)) {
      event.preventDefault();
      if (!event.repeat) action(command);
    }
  });
  return { open: openView };
}
