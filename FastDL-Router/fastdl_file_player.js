const icons = {
  play: '<path fill="currentColor" stroke="none" d="M8 5a1 1 0 0 1 1.5-.86l11 6.86a1.2 1.2 0 0 1 0 2l-11 6.86A1 1 0 0 1 8 19z"/>',
  pause: '<path d="M9 5v14m6-14v14" stroke-width="3.5"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  full: '<path d="M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5"/>',
  exit: '<path d="M4 9h5V4m11 5h-5V4M9 20v-5H4m11 5v-5h5"/>',
  back: '<path d="M9 4 5 8l4 4M5 8h7a6 6 0 1 1-5.3 8.8"/>',
  forward: '<path d="m15 4 4 4-4 4m4-4h-7a6 6 0 1 0 5.3 8.8"/>',
  sound: '<path d="M4 9v6h4l4 4V5L8 9zm11 0a4 4 0 0 1 0 6m2-9a8 8 0 0 1 0 12"/>',
  mute: '<path d="M4 9v6h4l4 4V5L8 9zm12 1 4 4m0-4-4 4"/>',
  settings: '<path d="M4 7h3m4 0h9M4 17h9m4 0h3"/><circle cx="9" cy="7" r="2"/><circle cx="15" cy="17" r="2"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  rotate: '<rect x="3" y="12" width="13" height="8" rx="1.5"/><path d="M12 4h3a5 5 0 0 1 5 5v3m-3-3 3 3 3-3"/>',
};

const CAPTION_KEY = "fastdl.player.captions.v1";
const ARABIC_SUBTITLE_FONT = "/static/fastdl_subtitle_arabic.ttf";
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

function readCaptionPreferences() {
  try { return JSON.parse(localStorage.getItem(CAPTION_KEY)) || {}; }
  catch { return {}; }
}

function subtitleText(bytes) {
  const [a, b] = new Uint8Array(bytes, 0, Math.min(2, bytes.byteLength));
  if (a === 255 && b === 254) return new TextDecoder("utf-16le").decode(bytes);
  if (a === 254 && b === 255) return new TextDecoder("utf-16be").decode(bytes);
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
  catch { return new TextDecoder("windows-1256").decode(bytes); }
}

function icon(name) {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[name]}</svg>`;
}

function setControl(button, name, label) {
  button.innerHTML = icon(name);
  button.setAttribute("aria-label", label);
  button.title = label;
}

function timestamp(value) {
  const parts = value.trim().replace(",", ".").split(":").map(Number);
  return parts.reduce((seconds, part) => seconds * 60 + part, 0);
}

function parseSubtitles(text, ass) {
  if (ass) {
    return text.split(/\r?\n/).flatMap(line => {
      if (!/^Dialogue:/i.test(line)) return [];
      const fields = line.slice(line.indexOf(":") + 1).split(",");
      const value = fields.slice(9).join(",").replace(/\{[^}]*\}/g, "").replace(/\\[Nn]/g, "\n");
      return [{ start: timestamp(fields[1] || ""), end: timestamp(fields[2] || ""), value }];
    }).sort((a, b) => a.start - b.start);
  }
  return text.replace(/\r/g, "").trimEnd().split(/\n\s*\n/).flatMap(block => {
    const lines = block.split("\n");
    const at = lines.findIndex(line => line.includes("-->"));
    if (at < 0) return [];
    const [start, end] = lines[at].split("-->").map(value => value.trim().split(/\s+/)[0]);
    return [{ start: timestamp(start), end: timestamp(end), value: lines.slice(at + 1).join("\n").replace(/<[^>]*>/g, "") }];
  }).sort((a, b) => a.start - b.start);
}

function clock(seconds) {
  const value = Math.max(0, Math.floor(seconds || 0));
  const hours = Math.floor(value / 3600);
  const min = Math.floor(value / 60) % 60;
  const sec = String(value % 60).padStart(2, "0");
  return hours ? `${hours}:${String(min).padStart(2, "0")}:${sec}` : `${min}:${sec}`;
}

function nativePlayback(video, url, hooks, signal) {
  return new Promise((resolve, reject) => {
    let ready = false;
    const on = (name, callback) => video.addEventListener(name, callback, { signal });
    on("timeupdate", () => hooks.time(video.currentTime));
    on("seeked", () => hooks.time(video.currentTime));
    on("play", hooks.playing);
    on("pause", hooks.paused);
    on("error", () => {
      const error = new Error("This browser could not play the video. Use Download to open it in a local player.");
      if (ready) hooks.error(error);
      else reject(error);
    });
    signal.addEventListener("abort", () => { video.removeAttribute("src"); video.load(); reject(new DOMException("Closed", "AbortError")); }, { once: true });
    on("loadedmetadata", () => {
      if (ready) return;
      ready = true;
      const tracks = Array.from(video.audioTracks || []);
      resolve({
        duration: video.duration, tracks: tracks.map(track => ({ name: track.label, language: track.language, supported: true })),
        audioIndex: tracks.findIndex(track => track.enabled),
        time: () => video.currentTime, play: () => video.play(), pause: () => video.pause(),
        seek(at) { video.currentTime = at; },
        sound(index) { tracks.forEach((track, i) => { track.enabled = i === index; }); },
        setVolume(value) { video.volume = value; video.muted = value === 0; },
      });
    });
    video.src = url;
  });
}

export async function openPlayer(entry, media) {
  if (document.querySelector(".fastdl-player-dialog")) return;
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = "/static/fastdl_file_player.css?v=6";
  document.head.append(css);
  const dialog = document.createElement("dialog");
  dialog.className = "fastdl-player-dialog";
  dialog.innerHTML = `
    <div class="player-shell">
    <div class="player-flip">
    <section class="player-stage" tabindex="0" aria-label="Video">
      <div class="player-picture"><video playsinline preload="metadata" hidden></video><canvas></canvas>
      <div class="player-captions" dir="auto" hidden></div></div>
    </section>
    <header><strong class="player-name"></strong><button type="button" class="player-close"></button></header>
    <output class="player-gesture" hidden></output>
    <div class="player-status" role="status">Reading video…</div>
    <div class="player-controls">
      <input type="range" class="player-seek" aria-label="Playback position" min="0" max="0" step="0.1" value="0">
      <div class="player-buttons">
      <button type="button" class="player-toggle"></button>
      <button type="button" class="player-back"></button>
      <button type="button" class="player-forward"></button>
      <output class="player-time">0:00</output>
      <div class="player-volume-controls"><button type="button" class="player-mute"></button>
      <input type="range" class="player-volume" aria-label="Volume" min="0" max="1" step="0.01" value="1"></div>
      <details class="player-settings"><summary aria-label="Video and subtitles" title="Video and subtitles">${icon("settings")}</summary>
      <div class="player-options" aria-label="Player settings">
        <div class="player-settings-tabs" aria-label="Settings sections">
          <button type="button" class="player-tab-playback" aria-pressed="true">Playback</button>
          <button type="button" class="player-tab-subtitles" aria-pressed="false">Subtitles</button>
          <button type="button" class="player-settings-close"></button>
        </div>
        <div class="player-pane player-pane-playback">
          <label><span>Audio track</span><select class="player-audio" aria-label="Audio track" disabled></select></label>
          <label><span>Aspect ratio</span><select class="player-aspect" aria-label="Aspect ratio"><option value="">Original</option><option>16:9</option>
            <option>4:3</option><option>21:9</option><option>1:1</option><option>Fit</option><option>Fill</option></select></label>
        </div>
        <div class="player-pane player-pane-subtitles" hidden>
          <div class="player-track-heading">
            <strong>Subtitle tracks</strong>
            <button type="button" class="player-sub-add"></button>
            <input class="player-subfile" type="file" aria-label="Subtitle files" accept=".srt,.vtt,.ass,.ssa" multiple hidden>
          </div>
          <div class="player-subs" role="group" aria-label="Subtitle tracks"></div>
          <div class="player-caption-appearance">
            <label><span>ASS style</span><select class="player-style" aria-label="ASS style"><option value="original">Original</option><option value="custom">Custom</option></select></label>
            <label><span>Text direction</span><select class="player-direction" aria-label="Text subtitle direction"><option value="auto">Auto</option><option value="rtl">Right to left</option><option value="ltr">Left to right</option></select></label>
            <label><span>Font</span><select class="player-font" aria-label="Font"><option>Sans-serif</option><option>Tahoma</option><option>Serif</option><option>Monospace</option></select></label>
            <label class="player-size-setting"><span>Size</span><input class="player-size" aria-label="Subtitle size" type="range" min="14" max="74" step="1" value="26"><output class="player-size-value">26 px</output></label>
            <label><span>Color</span><input class="player-color" aria-label="Color" type="color" value="#ffffff"></label>
          </div>
        </div>
      </div></details>
      <button type="button" class="player-rotate" hidden></button>
      <button type="button" class="player-full"></button>
    </div></div></div></div>`;
  const find = name => dialog.querySelector(".player-" + name);
  const video = dialog.querySelector("video");
  const canvas = dialog.querySelector("canvas");
  const picture = find("picture");
  const stage = find("stage");
  const status = find("status");
  const shell = find("shell");
  const progress = find("seek");
  const captions = find("captions");
  const toggle = find("toggle");
  const audio = find("audio");
  const subs = find("subs");
  const abort = new AbortController();
  const signal = abort.signal;
  const sources = [...media.subtitles];
  const stem = entry.name.replace(/\.[^.]+$/, "").toLowerCase();
  const exactSrt = sources.findIndex(item => item.name.toLowerCase() === stem + ".srt");
  let subtitleIndex = exactSrt;
  let engine;
  let engineAbort;
  let audioContext;
  let activeMode;
  const playbackIssues = new Map();
  let switchInProgress = false;
  const attempted = new Set();
  const mobile = navigator.userAgentData?.mobile || matchMedia("(pointer: coarse)").matches;
  shell.classList.toggle("player-touch-captions", mobile);
  const nativeFirst = mobile && /\.(mp4|m4v|mov|webm)$/i.test(entry.name);
  const softwareHevc = /\.(mkv|mp4|m4v|mov)$/i.test(entry.name) ? ["hevc"] : [];
  const modes = nativeFirst ? ["native", "codecs", ...softwareHevc]
    : /\.mkv$/i.test(entry.name) ? ["codecs", ...softwareHevc, "native"] : ["codecs", "native", ...softwareHevc];
  let playing = false;
  let cueList = [];
  let subtitleCache;
  let displayedCaption = "";
  let ass = null;
  let assCanvas = null;
  let assTime = -1;
  let subtitleRequest = 0;
  let busy = false;
  let seekJob;
  const volumeControl = find("volume");
  const settings = find("settings");
  const sizeControl = find("size");
  const directionControl = find("direction");
  const rotateButton = find("rotate");
  const hud = find("gesture");
  let brightness = 1;
  let restoreVolume = 1;
  let controlTimer;
  let hudTimer;
  let tapTimer;
  let lastTap;
  let touch;
  let rotation = "";
  let openedFullscreenForRotation = false;
  let captionPosition = null;
  let captionGesture;
  const captionPointers = new Map();
  function showControls() {
    shell.classList.remove("controls-hidden");
    clearTimeout(controlTimer);
    if (playing && !settings.open && !touch) {
      controlTimer = setTimeout(() => {
        if (!settings.open && !touch && !progress.matches(":active")) shell.classList.add("controls-hidden");
      }, 3200);
    }
  }
  function setVolume(value) {
    const level = Math.max(0, Math.min(1, value));
    volumeControl.value = String(level);
    engine?.setVolume(level);
    if (level > 0) restoreVolume = level;
    setControl(find("mute"), level ? "sound" : "mute", level ? "Mute" : "Unmute");
    return level;
  }
  function gestureLabel(text, side) {
    hud.dataset.side = side;
    hud.textContent = text;
    hud.hidden = false;
    clearTimeout(hudTimer);
    hudTimer = setTimeout(() => { hud.hidden = true; }, 750);
  }
  function skip(seconds, side) {
    if (!engine) return;
    gestureLabel(seconds > 0 ? "+10 s" : "−10 s", side);
    run(() => seek(engine?.time() + seconds));
  }
  const setError = error => {
    if (!signal.aborted) status.textContent = error.message || "Playback failed.";
  };
  const run = fn => Promise.resolve().then(() => !signal.aborted && fn()).catch(setError);
  function drawCaptions(now) {
    if (ass && Math.abs(now - assTime) >= .02) {
      assTime = now;
      const { clientWidth: width, clientHeight: height } = assCanvas;
      if (width && height) {
        ass.manualRender({ expectedDisplayTime: performance.now(), width, height, mediaTime: now }, !playing).catch(() => {});
      }
    }
    captions.toggleAttribute("data-ass-guide", Boolean(ass));
    let left = 0;
    let right = cueList.length;
    while (left < right) {
      const middle = (left + right) >> 1;
      if (cueList[middle].start <= now) left = middle + 1;
      else right = middle;
    }
    const lines = cueList.slice(Math.max(0, left - 12), left).filter(cue => now < cue.end).map(cue => cue.value);
    const text = lines.join("\n");
    if (displayedCaption !== text) {
      displayedCaption = text;
      captions.replaceChildren(...(text ? text.split("\n").map(line => {
        const row = document.createElement("span");
        row.dir = directionControl.value;
        row.textContent = line || "\u00a0";
        return row;
      }) : []));
    }
    captions.hidden = !text || Boolean(ass && !mobile);
    if (captionPosition !== null && !ass) placeCaption(captionPosition);
  }
  function clearStyledSubtitles() {
    if (ass) ass.destroy().catch(() => {});
    ass = null;
    assCanvas?.remove();
    assCanvas = null;
    assTime = -1;
    captions.removeAttribute("data-ass-guide");
  }
  function clearSubtitles() {
    clearStyledSubtitles();
    cueList = [];
    displayedCaption = "";
    captions.replaceChildren();
    captions.hidden = true;
  }
  async function showSubtitles() {
    const request = ++subtitleRequest;
    clearSubtitles();
    const item = sources[subtitleIndex];
    if (!item) return;
    if (subtitleCache?.item !== item) {
      let response = item.file;
      if (!response) {
        response = await fetch(item.url, { signal });
        if (!response.ok) throw new Error("Could not read the subtitle file.");
      }
      const decoded = subtitleText(await response.arrayBuffer());
      if (signal.aborted || request !== subtitleRequest) return;
      subtitleCache = { item, text: decoded };
    }
    const text = subtitleCache.text;
    const styled = /\.(ass|ssa)$/i.test(item.name);
    cueList = parseSubtitles(text, styled);
    drawCaptions(engine?.time() || 0);
    if (styled && find("style").value === "original") {
      try {
        const { default: JASSUB } = await import("/static/fastdl_player_ass.js?v=1");
        if (signal.aborted || request !== subtitleRequest) return;
        const layer = document.createElement("canvas");
        layer.className = "player-ass";
        assCanvas = layer;
        picture.append(layer);
        const hasArabic = /\p{Script=Arabic}/u.test(text);
        const renderer = new JASSUB({
          canvas: layer, subContent: text, queryFonts: false,
          workerUrl: "/static/fastdl_player_ass_worker.js",
          wasmUrl: "/static/fastdl_player_ass.wasm", modernWasmUrl: "/static/fastdl_player_ass_modern.wasm",
          wasmWorkerUrl: "/static/fastdl_player_ass_wasm.js", modernWasmWorkerUrl: "/static/fastdl_player_ass_wasm_modern.js",
          defaultFont: hasArabic ? "noto sans arabic" : "liberation sans",
          availableFonts: {
            "liberation sans": "/static/fastdl_player_ass.woff2",
            "noto sans arabic": ARABIC_SUBTITLE_FONT,
          },
          libassMemoryLimit: 32, libassGlyphLimit: 1000,
        });
        await Promise.race([renderer.ready, new Promise((_, reject) => {
          setTimeout(() => reject(new Error("Styled subtitle renderer did not start.")), 8000);
        })]).catch(error => { renderer.destroy().catch(() => {}); throw error; });
        if (signal.aborted || request !== subtitleRequest) { renderer.destroy().catch(() => {}); return; }
        ass = renderer;
        assTime = -1;
        layoutCaptions();
        return;
      } catch {
        if (signal.aborted || request !== subtitleRequest) return;
        clearStyledSubtitles();
        status.textContent = "Styled ASS renderer unavailable. Using text subtitles.";
      }
    }
    drawCaptions(engine?.time() || 0);
  }
  function applyCaptionStyle(remember = false) {
    const size = Number(sizeControl.value);
    const color = find("color").value;
    const font = find("font").value;
    const direction = directionControl.value;
    find("size-value").textContent = size + " px";
    captions.style.fontSize = size + "px";
    captions.style.color = color;
    captions.style.fontFamily = font.toLowerCase() === "sans-serif"
      ? '"FastDL Subtitle Arabic", sans-serif'
      : `${font}, "FastDL Subtitle Arabic", sans-serif`;
    for (const row of captions.children) row.dir = direction;
    if (captionPosition !== null) placeCaption(captionPosition);
    if (remember) {
      try { localStorage.setItem(CAPTION_KEY, JSON.stringify({
        size, color, font, direction, style: find("style").value,
        mobilePosition: mobile ? captionPosition : preferences.mobilePosition
      })); }
      catch {}
    }
  }
  function placeCaption(position) {
    const height = picture.clientHeight;
    if (!height || captions.hidden) return;
    const margin = 8;
    const top = clamp(position * height, margin, Math.max(margin, height - captions.offsetHeight - margin));
    captions.style.top = top + "px";
    captions.style.bottom = "auto";
  }

  function useCustomCaptionStyle() {
    if (!/\.(ass|ssa)$/i.test(sources[subtitleIndex]?.name || "") || find("style").value === "custom") return;
    find("style").value = "custom";
    if (subtitleCache?.item === sources[subtitleIndex]) {
      subtitleRequest++;
      clearStyledSubtitles();
      drawCaptions(engine?.time() || 0);
    } else {
      run(showSubtitles);
    }
  }
  function mediaAspectRatio() {
    const width = video.hidden ? canvas.width : video.videoWidth;
    const height = video.hidden ? canvas.height : video.videoHeight;
    return width > 0 && height > 0 ? width / height : 0;
  }
  function layoutCaptions() {
    const width = picture.clientWidth;
    const height = picture.clientHeight;
    if (stage.clientHeight) shell.style.setProperty("--player-stage-height", stage.clientHeight + "px");
    const ratio = mediaAspectRatio();
    const fit = picture.dataset.fit;
    let x = 0;
    let y = 0;
    if (ratio && width && height && fit !== "fill") {
      const scaleWidth = fit === "cover" ? Math.max(width, height * ratio) : Math.min(width, height * ratio);
      x = (width - scaleWidth) / 2;
      y = (height - scaleWidth / ratio) / 2;
    }
    picture.style.setProperty("--ass-frame-x", x + "px");
    picture.style.setProperty("--ass-frame-y", y + "px");
    picture.style.setProperty("--caption-box-x", Math.max(0, x) + "px");
    picture.style.setProperty("--caption-box-y", Math.max(0, y) + "px");
    assTime = -1;
    drawCaptions(engine?.time() || 0);
  }
  function renderSubtitleTracks() {
    subs.replaceChildren();
    for (const [index, item] of [null, ...sources].entries()) {
      const choice = document.createElement("button");
      choice.type = "button";
      choice.className = "player-track";
      choice.dataset.index = String(index - 1);
      choice.setAttribute("aria-pressed", String(subtitleIndex === index - 1));
      if (item) choice.title = item.name;
      const extension = item?.name.split(".").at(-1)?.toUpperCase();
      const label = document.createElement("span");
      label.textContent = item?.name.toLowerCase() === stem + ".srt" ? "Matching subtitle" : (item?.name || "Off");
      label.dir = "auto";
      choice.append(label);
      if (extension) {
        const format = document.createElement("small");
        format.textContent = extension;
        choice.append(format);
      }
      subs.append(choice);
    }
  }
  const hooks = {
    time(now) {
      if (document.activeElement !== progress || !progress.matches(":active")) progress.value = String(now);
      find("time").textContent = clock(now) + " / " + clock(engine?.duration);
      progress.style.setProperty("--played", (engine?.duration ? now * 100 / engine.duration : 0) + "%");
      drawCaptions(now);
    },
    playing() { playing = true; setControl(toggle, "pause", "Pause"); showControls(); },
    paused() { playing = false; setControl(toggle, "play", "Play"); showControls(); },
    error(error) { run(() => recoverPlayback(error, true)); },
    audioError() { status.textContent = "The audio track could not start. Video can keep playing."; },
  };

  function getAudioContext() {
    if (!audioContext || audioContext.state === "closed") audioContext = new AudioContext();
    return audioContext;
  }

  async function playbackDeadline(operation, label) {
    let deadline;
    try {
      return await Promise.race([
        operation(),
        new Promise((_, reject) => {
          deadline = setTimeout(() => reject(new DOMException(label, "TimeoutError")), 12000);
        }),
      ]);
    } finally { clearTimeout(deadline); }
  }

  function showPlaybackFailure() {
    const hint = [...playbackIssues].map(([mode, name]) => `${mode}: ${name}`).join(" · ");
    status.textContent = "This browser could not decode the video. Use Download to open it in a local player."
      + (hint ? ` (${hint})` : "");
  }

  async function startEngine(mode, engineHooks, engineSignal, preview) {
    if (mode === "native") return nativePlayback(video, media.url, engineHooks, engineSignal);
    const url = new URL(media.url, location.href);
    const create = mode === "hevc"
      ? (await import("/static/fastdl_player_hevc.js?v=4")).createHevcPlayback
      : (await import("/static/fastdl_player_codecs.js?v=5")).createFilePlayback;
    if (engineSignal.aborted) throw new DOMException("Playback cancelled", "AbortError");
    const playback = await create(url, canvas, engineHooks, engineSignal, { getAudioContext });
    if (preview) await playback.still();
    return playback;
  }

  async function recoverPlayback(error, resume) {
    if (signal.aborted || switchInProgress) return;
    if (error?.name === "NotAllowedError") {
      status.textContent = "Tap Play to start the video.";
      return;
    }
    if (error && activeMode) playbackIssues.set(activeMode, error.name || "Error");
    if (attempted.size === modes.length) {
      showPlaybackFailure();
      return;
    }
    const position = engine?.time() || 0;
    switchInProgress = true;
    toggle.disabled = true;
    hooks.paused();
    try {
      for (const mode of modes) {
        if (attempted.has(mode)) continue;
        attempted.add(mode);
        activeMode = mode;
        engineAbort?.abort();
        engine = null;
        if (signal.aborted) return;
        engineAbort = new AbortController();
        const engineSignal = engineAbort.signal;
        canvas.hidden = mode === "native";
        video.hidden = mode !== "native";
        status.textContent = mode === "hevc" ? "Starting HEVC decoding on this device…"
          : attempted.size > 1 ? "Trying another playback mode…" : "Reading video…";
        const engineHooks = Object.fromEntries(Object.entries(hooks).map(([name, callback]) =>
          [name, (...args) => { if (!engineSignal.aborted) callback(...args); }]));
        try {
          engine = await playbackDeadline(() => startEngine(mode, engineHooks, engineSignal, !resume), "Playback setup timed out.");
          if (signal.aborted) return;
          if (!(engine.duration > 0) || !Number.isFinite(engine.duration)) continue;
          configureControls();
          if (position > 0) await engine.seek(Math.min(position, engine.duration), !resume);
          if (resume) {
            try { await playbackDeadline(() => engine.play(), "Starting playback timed out."); }
            catch (playError) {
              if (playError.name !== "NotAllowedError") throw playError;
              status.textContent = "Tap Play to continue in the new playback mode.";
            }
          }
          toggle.disabled = false;
          return;
        } catch (failure) {
          if (signal.aborted) return;
          playbackIssues.set(mode, failure?.name || "Error");
        }
      }
      engineAbort?.abort();
      engine = null;
      showPlaybackFailure();
    } finally { switchInProgress = false; }
  }

  async function togglePlay() {
    if (!engine || (busy && !seekJob)) return;
    if (!playing && typeof AudioContext !== "undefined") {
      try { getAudioContext().resume().catch(() => {}); } catch {}
    }
    if (seekJob) await seekJob;
    if (!engine || busy || signal.aborted) return;
    busy = true;
    try {
      if (playing) engine.pause();
      else await playbackDeadline(() => engine.play(), "Starting playback timed out.");
    }
    catch (error) { await recoverPlayback(error, true); }
    finally { busy = false; }
  }
  function seek(at) {
    if (!engine || busy) return;
    busy = true;
    seekJob = Promise.resolve().then(() => engine.seek(Math.max(0, Math.min(engine.duration, at))))
      .catch(error => recoverPlayback(error, playing))
      .finally(() => { busy = false; seekJob = null; });
    return seekJob;
  }
  async function fullscreen() {
    if (rotation) { await clearRotation(); return; }
    const expand = () => {
      const expanded = dialog.classList.toggle("player-expanded");
      setControl(find("full"), expanded ? "exit" : "full", expanded ? "Exit fullscreen" : "Fullscreen");
      requestAnimationFrame(layoutCaptions);
    };
    try {
      if (dialog.classList.contains("player-expanded")) expand();
      else if (document.fullscreenElement === shell) await document.exitFullscreen();
      else if (document.fullscreenEnabled && shell.requestFullscreen) await shell.requestFullscreen();
      else expand();
    } catch {
      expand();
    }
  }
  async function clearRotation(exit = true) {
    if (rotation === "locked") screen.orientation.unlock?.();
    if (rotation === "visual") dialog.classList.remove("player-rotated", "player-expanded");
    rotation = "";
    setControl(rotateButton, "rotate", "Landscape");
    const entered = openedFullscreenForRotation;
    openedFullscreenForRotation = false;
    if (exit && entered && document.fullscreenElement === shell) await document.exitFullscreen();
    setControl(find("full"), document.fullscreenElement === shell ? "exit" : "full",
      document.fullscreenElement === shell ? "Exit fullscreen" : "Fullscreen");
  }
  async function rotateScreen() {
    if (rotation) { await clearRotation(); return; }
    if (document.fullscreenElement !== shell && document.fullscreenEnabled && shell.requestFullscreen) {
      try {
        await shell.requestFullscreen();
        openedFullscreenForRotation = true;
      } catch {}
    }
    if (signal.aborted) return;
    try {
      await screen.orientation.lock("landscape");
      if (signal.aborted) { screen.orientation.unlock?.(); return; }
      rotation = "locked";
    } catch {
      rotation = "visual";
      dialog.classList.add("player-rotated", "player-expanded");
    }
    setControl(rotateButton, "rotate", "Exit landscape");
    setControl(find("full"), "exit", "Exit fullscreen");
    layoutCaptions();
  }
  const pictureResize = new ResizeObserver(layoutCaptions);
  pictureResize.observe(picture);
  pictureResize.observe(stage);
  dialog.addEventListener("close", () => {
    clearRotation().catch(() => {});
    pictureResize.disconnect();
    clearTimeout(controlTimer);
    clearTimeout(hudTimer);
    clearTimeout(tapTimer);
    clearTimeout(captionGesture?.timer);
    engineAbort?.abort();
    abort.abort();
    audioContext?.close().catch(() => {});
    clearSubtitles();
    dialog.remove();
    css.remove();
  });
  document.addEventListener("fullscreenchange", () => {
    const expanded = document.fullscreenElement === shell;
    if (!expanded && (rotation || openedFullscreenForRotation)) clearRotation(false).catch(() => {});
    setControl(find("full"), expanded ? "exit" : "full", expanded ? "Exit fullscreen" : "Fullscreen");
    requestAnimationFrame(layoutCaptions);
  }, { signal });
  find("close").onclick = () => dialog.close();
  find("name").textContent = entry.name;
  setControl(find("close"), "close", "Close");
  setControl(find("full"), "full", "Fullscreen");
  setControl(rotateButton, "rotate", "Landscape");
  rotateButton.hidden = !mobile;
  setControl(find("sub-add"), "plus", "Add subtitle files");
  setControl(find("settings-close"), "close", "Close settings");
  setControl(find("back"), "back", "Back 10 seconds");
  setControl(find("forward"), "forward", "Forward 10 seconds");
  setControl(toggle, "play", "Play");
  setVolume(Number(volumeControl.value));
  toggle.disabled = true;
  toggle.onclick = () => run(togglePlay);
  find("back").onclick = () => skip(-10, "left");
  find("forward").onclick = () => skip(10, "right");
  find("full").onclick = () => run(fullscreen);
  rotateButton.onclick = () => {
    rotateButton.disabled = true;
    run(rotateScreen).finally(() => { rotateButton.disabled = false; });
  };
  progress.onchange = () => run(() => seek(Number(progress.value)));
  find("mute").onclick = () => setVolume(Number(volumeControl.value) ? 0 : restoreVolume);
  volumeControl.oninput = () => setVolume(Number(volumeControl.value));
  settings.addEventListener("toggle", () => {
    showControls();
  });
  dialog.addEventListener("cancel", event => {
    if (!settings.open) return;
    event.preventDefault();
    settings.open = false;
    settings.querySelector("summary").focus();
  });
  find("settings-close").onclick = () => { settings.open = false; settings.querySelector("summary").focus(); };
  for (const section of ["playback", "subtitles"]) {
    find("tab-" + section).onclick = () => {
      settings.dataset.section = section;
      for (const tab of ["playback", "subtitles"]) {
        find("tab-" + tab).setAttribute("aria-pressed", String(tab === section));
        find("pane-" + tab).hidden = tab !== section;
      }
    };
  }
  shell.addEventListener("focusin", showControls);
  shell.addEventListener("pointermove", event => { if (event.pointerType === "mouse") showControls(); });
  stage.addEventListener("click", event => {
    if (settings.open) { settings.open = false; return; }
    if (event.pointerType === "mouse") run(togglePlay);
  });
  function gesturePoint(event) {
    const box = stage.getBoundingClientRect();
    if (rotation === "visual" && matchMedia("(orientation: portrait)").matches) {
      return { x: event.clientY - box.top, y: box.right - event.clientX };
    }
    return { x: event.clientX - box.left, y: event.clientY - box.top };
  }
  function pointerDistance() {
    const [first, second] = captionPointers.values();
    return Math.max(12, Math.hypot(first.x - second.x, first.y - second.y));
  }
  function startCaptionGesture(event) {
    if (!mobile || settings.open || event.pointerType !== "touch" ||
        (!captionGesture && !captions.contains(event.target))) return false;
    if (captionPointers.size >= 2 || captionGesture?.mode === "finished") return true;
    const point = gesturePoint(event);
    captionPointers.set(event.pointerId, point);
    stage.setPointerCapture(event.pointerId);
    event.preventDefault();
    if (!captionGesture) {
      lastTap = null;
      clearTimeout(tapTimer);
      captionGesture = { mode: "hold", origin: point,
        top: captions.offsetTop, changed: false };
      captionGesture.timer = setTimeout(() => { captionGesture.mode = "drag"; }, 350);
    } else {
      clearTimeout(captionGesture.timer);
      captionGesture.mode = "pinch";
      captionGesture.distance = pointerDistance();
      captionGesture.size = Number(sizeControl.value);
    }
    return true;
  }
  function moveCaptionGesture(event) {
    if (!captionPointers.has(event.pointerId)) return false;
    const point = gesturePoint(event);
    captionPointers.set(event.pointerId, point);
    const gesture = captionGesture;
    const dy = point.y - gesture.origin.y;
    if (gesture.mode === "hold" && Math.hypot(point.x - gesture.origin.x, dy) > 12) {
      clearTimeout(gesture.timer);
      gesture.mode = "finished";
    }
    if (gesture.mode === "pinch" && captionPointers.size === 2) {
      const size = clamp(Math.round(gesture.size * pointerDistance() / gesture.distance), 14, 74);
      if (size !== Number(sizeControl.value)) {
        useCustomCaptionStyle();
        sizeControl.value = String(size);
        gesture.changed = true;
        applyCaptionStyle();
      }
    } else if (gesture.mode === "drag" && Math.abs(dy) > 2) {
      useCustomCaptionStyle();
      const height = picture.clientHeight;
      if (height) {
        captionPosition = clamp((gesture.top + dy) / height, 0, 1);
        placeCaption(captionPosition);
        gesture.changed = true;
      }
    }
    return true;
  }
  function endCaptionGesture(event) {
    if (!captionPointers.delete(event.pointerId)) return false;
    clearTimeout(captionGesture.timer);
    if (captionPointers.size) {
      captionGesture.mode = "finished";
    } else {
      if (captionGesture.changed) applyCaptionStyle(true);
      captionGesture = null;
    }
    return true;
  }
  stage.addEventListener("pointerdown", event => {
    if (startCaptionGesture(event)) return;
    if (event.pointerType !== "touch" || !event.isPrimary || settings.open) return;
    const point = gesturePoint(event);
    const side = point.x < stage.clientWidth / 2 ? "left" : "right";
    touch = { id: event.pointerId, ...point, side,
      volume: Number(volumeControl.value), brightness, vertical: false };
    stage.setPointerCapture(event.pointerId);
  });
  stage.addEventListener("pointermove", event => {
    if (moveCaptionGesture(event)) return;
    if (touch?.id !== event.pointerId) return;
    const point = gesturePoint(event);
    const dx = point.x - touch.x;
    const dy = touch.y - point.y;
    if (!touch.vertical && Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) {
      touch.vertical = true;
      lastTap = null;
      clearTimeout(tapTimer);
    }
    if (!touch.vertical) return;
    const delta = dy / Math.max(150, stage.clientHeight) * 1.65;
    if (touch.side === "right") {
      gestureLabel(`Volume ${Math.round(setVolume(touch.volume + delta) * 100)}%`, "right");
    } else {
      brightness = Math.max(.25, Math.min(1, touch.brightness + delta));
      picture.style.setProperty("--video-brightness", brightness);
      gestureLabel(`Brightness ${Math.round(brightness * 100)}%`, "left");
    }
  });
  stage.addEventListener("pointerup", event => {
    if (endCaptionGesture(event)) return;
    if (touch?.id !== event.pointerId) return;
    const ended = touch;
    touch = null;
    const point = gesturePoint(event);
    if (ended.vertical || Math.hypot(point.x - ended.x, point.y - ended.y) > 18) return;
    const now = performance.now();
    if (lastTap?.side === ended.side && now - lastTap.time < 320) {
      clearTimeout(tapTimer);
      lastTap = null;
      skip(ended.side === "left" ? -10 : 10, ended.side);
    } else {
      lastTap = { side: ended.side, time: now };
      clearTimeout(tapTimer);
      tapTimer = setTimeout(() => {
        lastTap = null;
        if (playing && !settings.open && !shell.classList.contains("controls-hidden")) shell.classList.add("controls-hidden");
        else showControls();
      }, 320);
    }
  });
  stage.addEventListener("pointercancel", event => {
    if (!endCaptionGesture(event)) touch = null;
  });
  stage.addEventListener("lostpointercapture", endCaptionGesture);
  audio.onchange = () => run(() => engine?.sound(Number(audio.value)));
  find("aspect").onchange = event => {
    const value = event.target.value;
    const [width, height] = value.split(":").map(Number);
    picture.style.aspectRatio = value.includes(":") ? value.replace(":", " / ") : "";
    if (width && height) picture.style.setProperty("--picture-ratio", width / height);
    picture.dataset.fit = value === "Fill" ? "cover" : value.includes(":") ? "fill" : "contain";
    layoutCaptions();
  };
  const preferences = readCaptionPreferences();
  if (mobile && Number.isFinite(preferences.mobilePosition)) captionPosition = clamp(preferences.mobilePosition, 0, 1);
  if (["auto", "rtl", "ltr"].includes(preferences.direction)) directionControl.value = preferences.direction;
  directionControl.onchange = () => {
    if (directionControl.value !== "auto") useCustomCaptionStyle();
    applyCaptionStyle(true);
  };
  if ([...find("font").options].some(option => option.value === preferences.font)) find("font").value = preferences.font;
  if (Number.isFinite(preferences.size)) sizeControl.value = clamp(preferences.size, 14, 74);
  if (/^#[0-9a-f]{6}$/i.test(preferences.color)) find("color").value = preferences.color;
  if (preferences.style === "custom") find("style").value = "custom";
  for (const field of ["size", "color", "font"]) find(field).oninput = () => {
    useCustomCaptionStyle();
    applyCaptionStyle(true);
  };
  applyCaptionStyle();
  find("style").onchange = () => { applyCaptionStyle(true); run(showSubtitles); };
  subs.onclick = event => {
    const choice = event.target.closest("button[data-index]");
    if (!choice) return;
    subtitleIndex = Number(choice.dataset.index);
    for (const item of subs.children) item.setAttribute("aria-pressed", String(item === choice));
    run(showSubtitles);
  };
  renderSubtitleTracks();
  find("sub-add").onclick = () => find("subfile").click();
  find("subfile").onchange = event => {
    const files = [...event.target.files];
    event.target.value = "";
    const accepted = files.filter(file => /\.(srt|vtt|ass|ssa)$/i.test(file.name) && file.size <= 2 * 1024 * 1024);
    if (!accepted.length) {
      if (files.length) setError(new Error("Choose SRT, VTT, ASS or SSA files up to 2 MiB each."));
      return;
    }
    subtitleIndex = sources.length;
    for (const file of accepted) sources.push({ name: file.name, file });
    renderSubtitleTracks();
    run(showSubtitles);
  };
  dialog.addEventListener("keydown", event => {
    if (event.target.closest("input, select, .player-options")) return;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      run(() => seek(engine?.time() + (event.key === "ArrowLeft" ? -5 : 5)));
    } else if (event.code === "Space" && !event.target.closest("button, summary")) {
      event.preventDefault();
      run(togglePlay);
    } else if (event.key.toLowerCase() === "f") run(fullscreen);
  });
  document.body.append(dialog);
  dialog.showModal();
  stage.focus();
  function configureControls() {
    audio.replaceChildren();
    const named = new Intl.DisplayNames([navigator.language], { type: "language", fallback: "none" });
    for (const [index, track] of engine.tracks.entries()) {
      let language;
      try { language = track.language !== "und" ? named.of(track.language || "und") : null; } catch {}
      const label = track.name || language || `Track ${index + 1}`;
      const usable = track.supported || track.codec === "aac";
      const option = new Option(label + (track.codec ? ` (${track.codec})` : "") + (!usable ? " · unsupported" : ""), index);
      option.disabled = !usable;
      audio.add(option);
    }
    if (engine.audioIndex >= 0) audio.value = String(engine.audioIndex);
    audio.disabled = engine.tracks.filter(track => track.supported || track.codec === "aac").length < 2;
    progress.max = engine.duration;
    layoutCaptions();
    hooks.time(engine.time());
    status.textContent = engine.tracks.length && engine.audioIndex < 0
      ? "No supported audio track was found. Video can still play." : "";
    setVolume(Number(volumeControl.value));
  }
  if (exactSrt >= 0) run(showSubtitles);
  await recoverPlayback();
}
