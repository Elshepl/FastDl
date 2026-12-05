function loadImage(url, signal) {
  const image = new Image();
  return new Promise((resolve, reject) => {
    const stop = () => {
      image.removeAttribute("src");
      reject(new DOMException("Image changed", "AbortError"));
    };
    const finish = fn => value => {
      signal.removeEventListener("abort", stop);
      fn(value);
    };
    if (signal.aborted) { stop(); return; }
    image.onload = finish(() => resolve(image));
    image.onerror = finish(() => reject(new Error("The browser could not display this image.")));
    signal.addEventListener("abort", stop, { once: true });
    image.src = url;
  });
}

async function loadPicture(url, name, signal) {
  try {
    return await loadImage(url, signal);
  } catch (error) {
    const format = /\.tiff?$/i.test(name) ? "tiff" : /\.hei[cf]$/i.test(name) ? "heic" : /\.jxl$/i.test(name) ? "jxl" : null;
    if (signal.aborted || !format) throw error;
    const response = await fetch(url, { signal });
    if (!response.ok) throw new Error("Could not read the image.");
    if (Number(response.headers.get("Content-Length")) > 48 * 1024 * 1024) {
      throw new Error("This image is too large for the browser converter.");
    }
    const photo = await response.blob();
    if (photo.size > 48 * 1024 * 1024) throw new Error("This image is too large for the browser converter.");
    const decoder = await import(`/static/fastdl_image_${format}.js`);
    if (signal.aborted) throw new DOMException("Image changed", "AbortError");
    const pixels = await decoder.decodeImage(photo);
    const canvas = document.createElement("canvas");
    canvas.width = pixels.width;
    canvas.height = pixels.height;
    const context = canvas.getContext("2d");
    if (pixels instanceof ImageData) context.putImageData(pixels, 0, 0);
    else {
      try { context.drawImage(pixels, 0, 0); }
      finally { pixels.close(); }
    }
    return canvas;
  }
}

export async function openImages(initial, request) {
  if (document.querySelector(".fastdl-image-dialog")) return;
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = "/static/fastdl_file_images.css?v=1";
  document.head.append(css);
  const dialog = document.createElement("dialog");
  dialog.className = "fastdl-image-dialog";
  dialog.innerHTML = `
    <header>
      <strong class="image-name"></strong>
      <output class="image-count" aria-live="polite"></output>
      <button type="button" class="image-close">Close</button>
    </header>
    <div class="image-viewport" tabindex="0" aria-label="Image preview"></div>
    <footer>
      <div class="image-navigation">
        <button type="button" class="image-previous" aria-label="Previous image">←</button>
        <button type="button" class="image-next" aria-label="Next image">→</button>
      </div>
      <output role="status" class="image-status"></output>
      <div class="image-zoom">
        <button type="button" class="image-smaller" aria-label="Zoom out">−</button>
        <button type="button" class="image-reset" aria-label="Reset zoom">Fit</button>
        <button type="button" class="image-larger" aria-label="Zoom in">+</button>
      </div>
    </footer>`;
  const get = name => dialog.querySelector(".image-" + name);
  const viewport = get("viewport");
  const abort = new AbortController();
  const { signal } = abort;
  const images = new Map([[initial.name, initial]]);
  const compare = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  let ordered = [initial];
  let current = initial;
  let controller;
  let picture;
  let zoom = 1;
  let x = 0;
  let y = 0;
  let drag;
  const touches = new Map();
  let pinch;

  function controls() {
    const index = ordered.findIndex(item => item.name === current.name);
    get("count").textContent = `${index + 1} / ${ordered.length}`;
    get("previous").disabled = index <= 0;
    get("next").disabled = index >= ordered.length - 1;
    get("smaller").disabled = !picture || zoom <= 1;
    get("larger").disabled = !picture || zoom >= 12;
    get("reset").disabled = !picture || zoom === 1;
    get("reset").textContent = zoom === 1 ? "Fit" : Math.round(zoom * 100) + "%";
  }

  function updatePicture() {
    if (!picture) { controls(); return; }
    const width = picture.naturalWidth || picture.width;
    const height = picture.naturalHeight || picture.height;
    const fit = Math.min(1, viewport.clientWidth / width, viewport.clientHeight / height);
    const fittedWidth = width * fit;
    const fittedHeight = height * fit;
    picture.style.width = fittedWidth + "px";
    picture.style.height = fittedHeight + "px";
    picture.style.transform = `translate(-50%, -50%) translate(${x}px, ${y}px) scale(${zoom})`;
    viewport.classList.toggle("zoomed", zoom > 1);
    controls();
  }

  function zoomAt(target, pointX, pointY, nextX = pointX, nextY = pointY) {
    if (!picture) return;
    const next = Math.max(1, Math.min(12, target));
    const rect = viewport.getBoundingClientRect();
    const centerX = rect.left + rect.width / 2;
    const centerY = rect.top + rect.height / 2;
    const px = pointX == null ? 0 : pointX - centerX;
    const py = pointY == null ? 0 : pointY - centerY;
    x = (nextX == null ? 0 : nextX - centerX) - (px - x) * next / zoom;
    y = (nextY == null ? 0 : nextY - centerY) - (py - y) * next / zoom;
    zoom = next;
    if (zoom === 1) x = y = 0;
    updatePicture();
  }

  async function show(item) {
    controller?.abort();
    controller = new AbortController();
    const imageSignal = controller.signal;
    current = item;
    picture?.remove();
    picture = null;
    touches.clear();
    pinch = drag = null;
    zoom = 1;
    x = y = 0;
    viewport.classList.remove("zoomed");
    get("name").textContent = item.name;
    get("status").textContent = "Loading…";
    controls();
    try {
      const { url } = await request("image", { name: item.name, id: item.id }, imageSignal);
      const frame = await loadPicture(url, item.name, imageSignal);
      if (imageSignal.aborted) return;
      frame.className = "image-frame";
      if (frame instanceof HTMLImageElement) {
        frame.alt = item.name;
        frame.draggable = false;
      } else {
        frame.setAttribute("role", "img");
        frame.setAttribute("aria-label", item.name);
      }
      picture = frame;
      viewport.append(frame);
      get("status").textContent = "";
      updatePicture();
    } catch (error) {
      if (!imageSignal.aborted) get("status").textContent = error?.message || "Image unavailable. Use Download to open it.";
    }
  }

  function step(direction) {
    const index = ordered.findIndex(item => item.name === current.name);
    const next = ordered[index + direction];
    if (next) show(next);
  }

  async function loadGallery() {
    let offset = 0;
    try {
      do {
        const page = await request("images", { offset }, signal);
        for (const item of page.images) images.set(item.name, item);
        ordered = [...images.values()].sort((a, b) => compare.compare(a.name, b.name));
        controls();
        offset = page.next;
      } while (offset !== null && !signal.aborted);
    } catch {
      // The selected image remains viewable if the folder list changes.
    }
  }

  viewport.addEventListener("wheel", event => {
    if (!picture) return;
    event.preventDefault();
    const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1);
    zoomAt(zoom * Math.exp(Math.max(-.55, Math.min(.55, -delta / 300))), event.clientX, event.clientY);
  }, { passive: false });
  function pinchPosition() {
    const [a, b] = touches.values();
    return b ? { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2,
      distance: Math.hypot(a.x - b.x, a.y - b.y) } : null;
  }
  viewport.onpointerdown = event => {
    if (!picture || event.button !== 0) return;
    if (event.pointerType === "touch") {
      touches.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (touches.size >= 2) {
        pinch = pinchPosition();
        drag = null;
        viewport.setPointerCapture(event.pointerId);
        return;
      }
    } else if (!event.isPrimary) return;
    drag = { id: event.pointerId, startX: event.clientX, startY: event.clientY, x, y };
    viewport.setPointerCapture(event.pointerId);
  };
  viewport.onpointermove = event => {
    if (touches.has(event.pointerId)) {
      touches.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const currentPinch = pinchPosition();
      if (pinch?.distance > 4 && currentPinch?.distance > 4) {
        zoomAt(zoom * currentPinch.distance / pinch.distance, pinch.x, pinch.y, currentPinch.x, currentPinch.y);
        pinch = currentPinch;
        return;
      }
      pinch = currentPinch;
    }
    if (drag?.id !== event.pointerId || zoom <= 1) return;
    x = drag.x + event.clientX - drag.startX;
    y = drag.y + event.clientY - drag.startY;
    const maxX = Math.max(0, (picture.offsetWidth * zoom + viewport.clientWidth) / 2 - 24);
    const maxY = Math.max(0, (picture.offsetHeight * zoom + viewport.clientHeight) / 2 - 24);
    x = Math.max(-maxX, Math.min(maxX, x));
    y = Math.max(-maxY, Math.min(maxY, y));
    updatePicture();
  };
  function forgetPointer(event) {
    if (touches.delete(event.pointerId)) pinch = pinchPosition();
    if (drag?.id === event.pointerId) drag = null;
  }
  viewport.onpointerup = event => {
    const ended = drag?.id === event.pointerId ? drag : null;
    forgetPointer(event);
    if (!ended) return;
    const dx = event.clientX - ended.startX;
    const dy = event.clientY - ended.startY;
    if (event.pointerType === "touch" && zoom === 1 && Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy)) step(dx < 0 ? 1 : -1);
  };
  viewport.onpointercancel = viewport.onlostpointercapture = forgetPointer;
  dialog.onkeydown = event => {
    if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
      event.preventDefault();
      step(event.key === "ArrowLeft" ? -1 : 1);
    }
  };
  get("previous").onclick = () => step(-1);
  get("next").onclick = () => step(1);
  get("smaller").onclick = () => zoomAt(zoom / 1.35);
  get("larger").onclick = () => zoomAt(zoom * 1.35);
  get("reset").onclick = () => zoomAt(1);
  get("close").onclick = () => dialog.close();
  const resize = new ResizeObserver(updatePicture);
  resize.observe(viewport);
  dialog.addEventListener("close", () => {
    abort.abort();
    controller?.abort();
    resize.disconnect();
    dialog.remove();
    css.remove();
  });
  document.body.append(dialog);
  dialog.showModal();
  viewport.focus();
  show(initial);
  loadGallery();
}
