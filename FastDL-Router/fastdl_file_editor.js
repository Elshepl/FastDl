const ENCODINGS = ["UTF-8", "UTF-8 BOM", "UTF-16LE", "UTF-16BE", "Windows-1256", "Windows-1252"];
const MAX_BYTES = 1024 * 1024;
const styles = new URL("./fastdl_file_editor.css?v=2", import.meta.url);
const FONT_SIZES = [12, 14, 16, 18, 20, 22];

function preference(name, fallback) {
  try { return localStorage.getItem("fastdl-editor-" + name) ?? fallback; }
  catch { return fallback; }
}

function savePreference(name, value) {
  try { localStorage.setItem("fastdl-editor-" + name, value); } catch {}
}

function encodingOf(bytes) {
  if (bytes[0] === 255 && bytes[1] === 254) return "UTF-16LE";
  if (bytes[0] === 254 && bytes[1] === 255) return "UTF-16BE";
  if (bytes[0] === 239 && bytes[1] === 187 && bytes[2] === 191) return "UTF-8 BOM";
  if (bytes.includes(0)) throw new Error("This appears to be a binary file or UTF-16 without a BOM.");
  try {
    new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    return "UTF-8";
  } catch {
    return "";
  }
}

function decode(bytes, encoding) {
  const text = new TextDecoder(encoding === "UTF-8 BOM" ? "UTF-8" : encoding, { fatal: true }).decode(bytes);
  if (/[\x00-\x08\x0b\x0c\x0e-\x1f]/.test(text)) throw new Error("This file contains binary data.");
  return text;
}

function encode(text, encoding) {
  if (encoding === "UTF-8") return new TextEncoder().encode(text);
  if (encoding === "UTF-8 BOM") return new TextEncoder().encode("\ufeff" + text);
  if (encoding.startsWith("UTF-16")) {
    const bytes = new Uint8Array(2 + text.length * 2);
    const writer = new DataView(bytes.buffer);
    const little = encoding === "UTF-16LE";
    writer.setUint16(0, 0xfeff, little);
    for (let i = 0; i < text.length; i++) writer.setUint16(2 + i * 2, text.charCodeAt(i), little);
    return bytes;
  }
  const decoder = new TextDecoder(encoding);
  const alphabet = new Map(Array.from({ length: 256 }, (_, value) => [decoder.decode(Uint8Array.of(value)), value]));
  return Uint8Array.from(Array.from(text, char => {
    if (!alphabet.has(char)) throw new Error(`The character ${char} cannot be saved as ${encoding}.`);
    return alphabet.get(char);
  }));
}

export async function openEditor(entry, data, saveFile) {
  if (document.querySelector(".fastdl-editor-dialog")) return;
  const original = data ? Uint8Array.from(atob(data.bytes), char => char.charCodeAt(0)) : new Uint8Array();
  const detected = encodingOf(original);
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = styles.href;
  const cssReady = new Promise((resolve, reject) => {
    css.onload = resolve;
    css.onerror = () => reject(new Error("Could not load the text editor styles."));
  });
  document.head.append(css);
  const dialog = document.createElement("dialog");
  dialog.className = "fastdl-editor-dialog";
  dialog.setAttribute("aria-label", "Text editor");
  dialog.innerHTML = `
    <header>
      <button type="button" class="editor-close" aria-label="Close editor" title="Close editor">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5m7-7-7 7 7 7"/></svg>
      </button>
      <input class="editor-name" aria-label="File name" maxlength="255" placeholder="Filename, e.g. script.py">
      <span class="editor-dirty" role="status" aria-label="Unsaved changes" title="Unsaved changes" hidden></span>
      <button type="button" class="editor-save">Save</button>
      <details class="editor-options">
        <summary aria-label="Editor options" title="Editor options">⋯</summary>
        <div class="editor-options-panel">
          <label><span>Wrap lines</span><input type="checkbox" class="editor-wrap"></label>
          <label><span>Font size</span><select class="editor-font"></select></label>
          <label><span>Encoding</span><select class="editor-encoding"></select></label>
          <button type="button" class="editor-reopen" hidden>Open with encoding</button>
          <label><span>Line endings</span><select class="editor-eol"><option>LF</option><option>CRLF</option><option>CR</option></select></label>
        </div>
      </details>
    </header>
    <div class="editor-toolbar" role="toolbar" aria-label="Text tools">
      <button type="button" class="editor-find">Find</button>
      <button type="button" class="editor-goto">Go to line</button>
      <button type="button" class="editor-undo" disabled>Undo</button>
      <button type="button" class="editor-redo" disabled>Redo</button>
    </div>
    <div class="editor-surface"></div>
    <footer>
      <span class="editor-status" role="status"></span>
      <span class="editor-cursor"></span>
    </footer>
    <dialog class="editor-exit" aria-labelledby="editor-exit-title">
      <strong id="editor-exit-title">Unsaved changes</strong>
      <p>Save your changes before closing the editor?</p>
      <div class="editor-exit-actions">
        <button type="button" class="editor-keep" autofocus>Keep editing</button>
        <button type="button" class="editor-discard">Discard</button>
        <button type="button" class="editor-save-exit">Save &amp; close</button>
      </div>
    </dialog>`;
  const get = selector => dialog.querySelector(selector);
  const filename = get(".editor-name");
  const encoding = get(".editor-encoding");
  const eol = get(".editor-eol");
  const status = get(".editor-status");
  const save = get(".editor-save");
  const reopen = get(".editor-reopen");
  const surface = get(".editor-surface");
  const options = get(".editor-options");
  const wrap = get(".editor-wrap");
  const font = get(".editor-font");
  const dirtyDot = get(".editor-dirty");
  const cursor = get(".editor-cursor");
  const undo = get(".editor-undo");
  const redo = get(".editor-redo");
  const exit = get(".editor-exit");
  const viewport = window.visualViewport;
  const layout = () => document.documentElement.hasAttribute("data-fastdl-phone") ? "phone" : "desktop";
  filename.value = entry?.name || "";
  filename.readOnly = Boolean(entry);
  save.hidden = !saveFile;
  for (const value of ENCODINGS) encoding.add(new Option(value, value));
  for (const value of FONT_SIZES) font.add(new Option(String(value), String(value)));
  encoding.value = detected || "Windows-1256";
  save.disabled = !detected;
  reopen.hidden = Boolean(detected);
  let baseline = null;
  let saving = false;
  let editor;
  let dirty = false;
  const preventUnload = event => {
    event.preventDefault();
    event.returnValue = "";
  };
  function updateDirty() {
    const changed = Boolean(saveFile && baseline && (
      filename.value.trim() !== baseline.name || encoding.value !== baseline.encoding
      || eol.value !== baseline.eol || !editor.document().eq(baseline.doc)));
    if (changed !== dirty) {
      dirty = changed;
      dirtyDot.hidden = !dirty;
      if (dirty) window.addEventListener("beforeunload", preventUnload);
      else window.removeEventListener("beforeunload", preventUnload);
    }
    save.disabled = saving || !baseline || (Boolean(entry) && !dirty);
  }
  function updateViewport() {
    if (!viewport) return;
    dialog.style.setProperty("--editor-viewport-height", viewport.height + "px");
    dialog.style.setProperty("--editor-viewport-top", viewport.offsetTop + "px");
  }
  function updateLayout() {
    const mode = layout();
    wrap.checked = preference(mode + "-wrap", mode === "phone" ? "on" : "off") === "on";
    const size = Number(preference(mode + "-font", mode === "phone" ? "16" : "14"));
    font.value = String(FONT_SIZES.includes(size) ? size : 16);
    dialog.style.setProperty("--editor-font-size", font.value + "px");
    editor?.setWrap(wrap.checked);
    editor?.measure();
    updateViewport();
  }
  const observer = new MutationObserver(updateLayout);

  function loadText(selected) {
    const text = decode(original, selected);
    const endings = new Set(text.match(/\r\n|\r|\n/g) || []);
    eol.value = endings.has("\r\n") ? "CRLF" : endings.has("\r") ? "CR" : "LF";
    editor.set(text.replace(/\r\n|\r/g, "\n"));
    baseline = { name: filename.value.trim(), encoding: encoding.value, eol: eol.value, doc: editor.document() };
    status.textContent = endings.size > 1 ? "Mixed line endings. Saving uses the selected format." : saveFile ? "" : "Read only";
    surface.inert = false;
    reopen.hidden = true;
    updateDirty();
  }
  function closeEditor() {
    if (saving || exit.open) return;
    if (dirty) exit.showModal();
    else dialog.close();
  }
  dialog.addEventListener("close", event => {
    if (event.target !== dialog) return;
    observer.disconnect();
    viewport?.removeEventListener("resize", updateViewport);
    viewport?.removeEventListener("scroll", updateViewport);
    window.removeEventListener("beforeunload", preventUnload);
    editor?.destroy();
    dialog.remove();
    css.remove();
  });
  dialog.addEventListener("cancel", event => {
    if (event.target !== dialog) return;
    event.preventDefault();
    closeEditor();
  });
  get(".editor-close").onclick = closeEditor;
  get(".editor-keep").onclick = () => exit.close();
  get(".editor-discard").onclick = () => { exit.close(); dialog.close(); };
  get(".editor-save-exit").onclick = () => { exit.close(); commit(); };
  dialog.addEventListener("pointerdown", event => {
    if (options.open && !options.contains(event.target)) options.open = false;
  });
  document.body.append(dialog);
  try {
    const [{ mountEditor }] = await Promise.all([import("/static/fastdl_editor_code.js?v=2"), cssReady]);
    updateLayout();
    editor = mountEditor(surface, filename.value, !saveFile, { wrap: wrap.checked }, update => {
      cursor.textContent = `Ln ${update.line}, Col ${update.column}`;
      undo.disabled = !saveFile || !update.canUndo;
      redo.disabled = !saveFile || !update.canRedo;
      if (update.docChanged) updateDirty();
    });
    if (detected) loadText(detected);
    else {
      surface.inert = true;
      options.open = true;
      status.textContent = "Choose the file’s encoding to read it.";
    }
  } catch (error) {
    editor?.destroy();
    dialog.remove();
    css.remove();
    throw error;
  }
  filename.addEventListener("input", () => { editor.setLanguage(filename.value); updateDirty(); });
  for (const select of [encoding, eol]) select.addEventListener("change", updateDirty);
  wrap.addEventListener("change", () => {
    savePreference(layout() + "-wrap", wrap.checked ? "on" : "off");
    editor.setWrap(wrap.checked);
  });
  font.addEventListener("change", () => {
    savePreference(layout() + "-font", font.value);
    dialog.style.setProperty("--editor-font-size", font.value + "px");
    editor.measure();
  });
  get(".editor-find").onclick = () => { if (baseline && !saving) editor.find(); };
  get(".editor-goto").onclick = () => { if (baseline && !saving) editor.goto(); };
  undo.onclick = () => { if (!saving) { editor.undo(); editor.focus(); } };
  redo.onclick = () => { if (!saving) { editor.redo(); editor.focus(); } };
  reopen.onclick = () => {
    try { loadText(encoding.value); options.open = false; }
    catch (error) { status.textContent = error.message; }
  };
  async function commit() {
    if (saving || save.disabled || !saveFile) return;
    const name = filename.value.trim();
    if (!name || /[\\/]/.test(name) || name === "." || name === "..") {
      status.textContent = "Enter a valid filename.";
      filename.focus();
      return;
    }
    try {
      const ending = { LF: "\n", CRLF: "\r\n", CR: "\r" }[eol.value];
      const bytes = encode(editor.get().replace(/\n/g, ending), encoding.value);
      if (bytes.length > MAX_BYTES) throw new Error("Text files must stay within 1 MiB.");
      saving = true;
      save.disabled = true;
      surface.inert = true;
      filename.disabled = true;
      encoding.disabled = true;
      eol.disabled = true;
      status.textContent = "Saving…";
      await saveFile(name, bytes);
      dialog.close();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      saving = false;
      surface.inert = false;
      filename.disabled = false;
      encoding.disabled = false;
      eol.disabled = false;
      updateDirty();
    }
  }
  save.onclick = commit;
  dialog.addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      commit();
    }
  });
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-fastdl-phone"] });
  viewport?.addEventListener("resize", updateViewport);
  viewport?.addEventListener("scroll", updateViewport);
  dialog.showModal();
  if (!entry) filename.focus();
  else if (!detected) encoding.focus();
  else if (layout() === "desktop") editor.focus();
}
