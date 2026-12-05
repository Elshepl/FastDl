let database;
const CHECKPOINT_BYTES = 32 * 1024 * 1024;
const nameOrder = new Intl.Collator("en", { numeric: true, sensitivity: "base" });

function comparePaths(left, right) {
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    const a = left[i];
    const b = right[i];
    if (a !== b) return nameOrder.compare(a, b) || (a < b ? -1 : 1);
  }
  return left.length - right.length;
}

function getDatabase() {
  database ??= new Promise((resolve, reject) => {
    const request = indexedDB.open("fastdl-sync", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("sync");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  return database;
}

async function read(key) {
  const db = await getDatabase();
  return new Promise((resolve, reject) => {
    const request = db.transaction("sync").objectStore("sync").get(key);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function save(key, value, record) {
  const db = await getDatabase();
  return new Promise((resolve, reject) => {
    const transaction = db.transaction("sync", "readwrite");
    const store = transaction.objectStore("sync");
    store.put(value, key);
    if (record) store.put(record[1], record[0]);
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
  });
}

export async function savedDestination() {
  return (await read("destination"))?.handle;
}

export async function chooseDestination() {
  const handle = await window.showDirectoryPicker({ mode: "readwrite", id: "fastdl-sync" });
  const saved = await read("destination");
  if (!saved || !await saved.handle.isSameEntry(handle)) {
    await save("destination", { handle, id: crypto.randomUUID() });
  }
  return handle;
}

async function existingFile(folder, name) {
  try {
    return await folder.getFileHandle(name);
  } catch (error) {
    if (error.name === "NotFoundError") return undefined;
    throw error;
  }
}

function sameStamp(first, second) {
  return first && second && first.size === second.size && first.lastModified === second.lastModified;
}

function stamp(file) {
  return file && { size: file.size, lastModified: file.lastModified };
}

function pendingKey(automatic) {
  return automatic ? "pending-auto" : "pending";
}

export function pendingSync(automatic = false) {
  return read(pendingKey(automatic));
}

export async function nextAutoSyncFile(entries) {
  const destination = await read("destination");
  if (!destination) return { conflicts: 0 };
  let conflicts = 0;
  for (const entry of entries) {
    let handle;
    const parts = entry.relative;
    if (!Array.isArray(parts) || !parts.length || parts.some(part => !usablePart(part))) {
      conflicts++;
      continue;
    }
    try {
      let folder = destination.handle;
      for (const part of parts.slice(0, -1)) folder = await folder.getDirectoryHandle(part);
      handle = await existingFile(folder, parts.at(-1));
    } catch (error) {
      if (error.name === "NotFoundError") return { entry, conflicts };
      if (error.name !== "TypeMismatchError") throw error;
      conflicts++;
      continue;
    }
    if (!handle) return { entry, conflicts };
    if ((await handle.getFile()).size !== entry.size) return { entry, conflicts };
  }
  return { conflicts };
}

function usablePart(part) {
  return typeof part === "string" && part.length > 0 &&
    !/[<>:"/\\|?*\x00-\x1f]|[. ]$|^(con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(part);
}

export async function discardPending(id) {
  const job = await pendingSync();
  if (job?.id !== id) return;
  const access = { mode: "readwrite" };
  if (await job.destination.handle.queryPermission(access) !== "granted"
      && await job.destination.handle.requestPermission(access) !== "granted") {
    throw new Error("Allow access to the sync folder to discard the saved transfer.");
  }
  async function discard() {
    const current = await pendingSync();
    if (current?.id === id) await removeJob(current);
  }
  if (!navigator.locks) return discard();
  return navigator.locks.request("fastdl-local-sync", { ifAvailable: true }, lock => {
    if (!lock) throw new Error("The sync is running in another FastDL tab.");
    return discard();
  });
}

export async function syncFiles({ source, resume, interactive, scan, stream, signal, report, automatic = false, pace, beforePublish }) {
  if (signal.aborted) throw signal.reason;
  const pending = await pendingSync(automatic);
  if (resume && pending?.id !== resume) return;
  if (!resume && pending) throw new Error("Resume the pending sync first.");
  const destination = pending?.destination || await read("destination");
  if (!destination) throw new Error("Choose a sync destination in Settings first.");
  const access = { mode: "readwrite" };
  if (await destination.handle.queryPermission(access) !== "granted"
      && (!interactive || await destination.handle.requestPermission(access) !== "granted")) {
    throw new Error("Allow write access to the sync folder to continue.");
  }
  if (signal.aborted) throw signal.reason;
  if (navigator.locks) {
    return navigator.locks.request("fastdl-local-sync", { signal }, runSync);
  }
  return runSync();

  async function runSync() {
    if (automatic && await pendingSync()) throw new Error("Resume or finish the manual sync first.");
    let job = await pendingSync(automatic);
    if (resume && job?.id !== resume) return;
    if (!resume && job) throw new Error("Resume the pending sync first.");
    if (!job) {
      job = { id: crypto.randomUUID(), source, destination, doneBytes: 0, copied: 0, elapsed: 0, automatic };
      await save(pendingKey(automatic), job);
    }
    try {
      return await copyJob(job);
    } catch (error) {
      if (signal.aborted && !automatic) await removeJob(job);
      throw error;
    }
  }

  async function copyJob(job) {
    await cleanCommittedStage(job);
    const plan = [];
    const status = { stage: "Checking files…", bytes: job.doneBytes + (job.current?.offset || 0), total: job.total || 0,
      copied: job.copied, skipped: 0, conflicts: 0,
      speed: 0, elapsed: job.elapsed || 0, current: "", destination: destination.handle.name };
    report(status);
    status.total = job.doneBytes;
    const seen = new Set();
    for await (const entry of scan(job.source)) {
      if (signal.aborted) throw signal.reason;
      const relative = entry.relative.join("/");
      if (seen.has(relative)) continue;
      seen.add(relative);
      let folder = destination.handle;
      if (entry.relative.some(part => !usablePart(part))) {
        status.conflicts++;
        continue;
      }
      try {
        for (const part of entry.relative.slice(0, entry.folder ? undefined : -1)) {
          folder = await folder.getDirectoryHandle(part, { create: true });
        }
      } catch (error) {
        if (error.name !== "TypeMismatchError") throw error;
        status.conflicts++;
        continue;
      }
      if (entry.folder) continue;
      const name = entry.relative.at(-1);
      const cacheKey = [destination.id, relative];
      let handle;
      try {
        handle = await existingFile(folder, name);
      } catch (error) {
        if (error.name !== "TypeMismatchError") throw error;
        status.conflicts++;
        continue;
      }
      const current = handle && await handle.getFile();
      const part = job.current;
      const resumingFile = part?.relative === relative && part.version === entry.version;
      if (!resumingFile && current?.size === entry.size) {
        status.skipped++;
      } else {
        plan.push({ entry, name, cacheKey, folder, relative, current });
        status.total += entry.size;
      }
    }
    plan.sort((a, b) => comparePaths(a.entry.relative, b.entry.relative));
    const continued = plan.findIndex(target =>
      job.current?.relative === target.relative && job.current.version === target.entry.version);
    if (continued !== -1) {
      plan.unshift(plan.splice(continued, 1)[0]);
    } else if (job.current) {
      await discardCurrent(job);
    }
    status.bytes = job.doneBytes + (job.current?.offset || 0);
    job.total = status.total;
    await save(pendingKey(automatic), job);
    const started = performance.now();
    const elapsedBefore = job.elapsed || 0;
    let sampleTime = started;
    let sampleBytes = status.bytes;
    function update(force = false) {
      const now = performance.now();
      status.elapsed = elapsedBefore + (now - started) / 1000;
      job.elapsed = status.elapsed;
      if (now - sampleTime >= 250) {
        const rate = Math.max(0, status.bytes - sampleBytes) * 1000 / (now - sampleTime);
        status.speed = status.speed ? status.speed * 0.65 + rate * 0.35 : rate;
        sampleTime = now;
        sampleBytes = status.bytes;
      } else if (!force) {
        return;
      }
      report(status);
    }
    for (const target of plan) {
      if (signal.aborted) throw signal.reason;
      status.stage = "Syncing…";
      status.current = target.entry.relative.join("\\");
      update(true);
      if (await copyFile(job, target, stream, signal, offset => {
        status.bytes = job.doneBytes + offset;
        update();
      }, pace, beforePublish)) {
        status.copied = job.copied;
        status.bytes = job.doneBytes;
      } else {
        status.conflicts++;
        status.total -= target.entry.size;
        status.bytes = job.doneBytes;
        sampleBytes = status.bytes;
      }
    }
    status.stage = status.conflicts ? "Sync finished with conflicts" : status.copied ? "Sync complete" : "Already up to date";
    status.current = "";
    update(true);
    await save(pendingKey(automatic), null);
    return status;
  }
}

async function stageDirectory(folder, part, create = false) {
  try {
    return await folder.getDirectoryHandle(".fastdl-sync-" + part.id, { create });
  } catch (error) {
    if (error.name === "NotFoundError" && !create) return undefined;
    throw error;
  }
}

async function clearStage(folder, part) {
  if (!part) return;
  const stage = await stageDirectory(folder, part);
  if (!stage) return;
  const chunks = [];
  for await (const name of stage.keys()) {
    if (/^\d+\.chunk$/.test(name)) chunks.push(name);
  }
  for (const name of chunks) await stage.removeEntry(name);
  try {
    await folder.removeEntry(".fastdl-sync-" + part.id);
  } catch (error) {
    if (!["InvalidModificationError", "NotFoundError"].includes(error.name)) throw error;
  }
}

async function discardCurrent(job) {
  await clearPlaceholder(job);
  await clearStage(job.destination.handle, job.current);
  job.current = null;
  await save(pendingKey(job.automatic), job);
}

async function clearPlaceholder(job) {
  const root = job.destination.handle;
  const part = job.current;
  if (part?.placeholder) {
    try {
      const relative = part.relative.split("/");
      const name = relative.pop();
      let folder = root;
      for (const step of relative) folder = await folder.getDirectoryHandle(step);
      const file = await existingFile(folder, name);
      if (file && part.placeholderHandle && await file.isSameEntry(part.placeholderHandle)
          && sameStamp(part.placeholder, await file.getFile())) await folder.removeEntry(name);
    } catch (error) {
      if (!["NotFoundError", "TypeMismatchError"].includes(error.name)) throw error;
    }
  }
}

async function removeJob(job) {
  await clearPlaceholder(job);
  await clearStage(job.destination.handle, job.current);
  await clearStage(job.destination.handle, job.cleanup);
  await save(pendingKey(job.automatic), null);
}

async function cleanCommittedStage(job) {
  if (!job.cleanup) return;
  await clearStage(job.destination.handle, job.cleanup);
  job.cleanup = null;
  await save(pendingKey(job.automatic), job);
}

async function verifiedOffset(stage, part, size) {
  let offset = 0;
  for (let index = 0; offset < part.offset; index++) {
    const handle = await existingFile(stage, index + ".chunk");
    const expected = Math.min(CHECKPOINT_BYTES, size - offset);
    if (!handle) break;
    const file = await handle.getFile();
    if (file.size !== expected || (part.digests && await chunkDigest(await file.arrayBuffer()) !== part.digests[index])) break;
    offset += expected;
  }
  return offset;
}

async function chunkDigest(bytes) {
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(hash, value => value.toString(16).padStart(2, "0")).join("");
}

async function downloadChunks(job, entry, stage, stream, signal, onBytes, pace) {
  const part = job.current;
  if (part.offset === entry.size) return;
  const response = await stream(entry, signal, part.offset);
  if (!response.body || response.headers.get("X-FastDL-Offset") !== String(part.offset)
      || Number(response.headers.get("Content-Length")) !== entry.size - part.offset) {
    await response.body?.cancel();
    throw new Error("The router did not return the requested file position.");
  }
  const reader = response.body.getReader();
  let writer;
  let chunkBytes = 0;
  let chunkData;
  try {
    while (true) {
      if (signal.aborted) throw signal.reason;
      const { done, value } = await reader.read();
      if (done) break;
      if (pace) await pace(value.byteLength, signal);
      let position = 0;
      while (position < value.byteLength) {
        const length = Math.min(CHECKPOINT_BYTES, entry.size - part.offset);
        if (!length) throw new Error("Unexpected file size.");
        if (!writer) {
          const chunk = await stage.getFileHandle(Math.floor(part.offset / CHECKPOINT_BYTES) + ".chunk", { create: true });
          writer = await chunk.createWritable({ mode: "exclusive" });
          if (job.automatic) chunkData = new Uint8Array(length);
        }
        const count = Math.min(length - chunkBytes, value.byteLength - position);
        const bytes = value.subarray(position, position + count);
        if (chunkData) chunkData.set(bytes, chunkBytes);
        await writer.write(bytes);
        position += count;
        chunkBytes += count;
        onBytes(part.offset + chunkBytes);
        if (chunkBytes === length) {
          await writer.close();
          writer = null;
          if (chunkData) {
            part.digests[Math.floor(part.offset / CHECKPOINT_BYTES)] = await chunkDigest(chunkData);
            chunkData = null;
          }
          part.offset += length;
          chunkBytes = 0;
          await save(pendingKey(job.automatic), job);
        }
      }
    }
    if (part.offset !== entry.size) throw new Error("The transfer was interrupted.");
  } finally {
    if (writer) await writer.abort().catch(() => {});
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function* chunks(stage, size, digests) {
  for (let index = 0; index * CHECKPOINT_BYTES < size; index++) {
    const file = await (await stage.getFileHandle(index + ".chunk")).getFile();
    if (file.size !== Math.min(CHECKPOINT_BYTES, size - index * CHECKPOINT_BYTES)) {
      throw new Error("A local sync checkpoint changed.");
    }
    if (digests && await chunkDigest(await file.arrayBuffer()) !== digests[index]) {
      throw new Error("A local sync checkpoint failed its checksum. Auto-sync will try again.");
    }
    yield file;
  }
}

async function matchesPublished(stage, file, size, signal, digests) {
  if (file?.size !== size) return false;
  let offset = 0;
  const block = 256 * 1024;
  for await (const chunk of chunks(stage, size, digests)) {
    for (let position = 0; position < chunk.size; position += block) {
      if (signal.aborted) throw signal.reason;
      const length = Math.min(block, chunk.size - position);
      const a = new Uint8Array(await chunk.slice(position, position + length).arrayBuffer());
      const b = new Uint8Array(await file.slice(offset, offset + length).arrayBuffer());
      if (!a.every((byte, index) => byte === b[index])) return false;
      offset += length;
    }
  }
  return true;
}

async function copyFile(job, { entry, folder, name, cacheKey, relative, current }, stream, signal, onBytes, pace, beforePublish) {
  if (!job.current) {
    job.current = { id: crypto.randomUUID(), relative, version: entry.version, offset: 0, baseline: stamp(current) };
    await save(pendingKey(job.automatic), job);
  }
  const part = job.current;
  if (job.automatic) part.digests ??= [];
  const stage = await stageDirectory(job.destination.handle, part, true);
  const offset = await verifiedOffset(stage, part, entry.size);
  if (offset !== part.offset) {
    part.offset = offset;
    part.publishing = false;
    await save(pendingKey(job.automatic), job);
  }
  onBytes(part.offset);
  await downloadChunks(job, entry, stage, stream, signal, onBytes, pace);
  if (signal.aborted) throw signal.reason;
  if (beforePublish) await beforePublish(signal);
  if (signal.aborted) throw signal.reason;

  let handle = await existingFile(folder, name);
  let file = handle && await handle.getFile();
  const baseline = part.placeholder || part.baseline;
  const original = baseline ? sameStamp(file, baseline) : !file;
  if (!original && !(part.publishing && await matchesPublished(stage, file, entry.size, signal, part.digests))) {
    await discardCurrent(job);
    return false;
  }
  if (original) {
    part.publishing = true;
    await save(pendingKey(job.automatic), job);
    if (!handle) {
      handle = await folder.getFileHandle(name, { create: true });
      file = await handle.getFile();
      if (file.size !== 0) {
        await discardCurrent(job);
        return false;
      }
      part.placeholder = stamp(file);
      part.placeholderHandle = handle;
      await save(pendingKey(job.automatic), job);
    }
    const writer = await handle.createWritable({ mode: "exclusive" });
    try {
      for await (const chunk of chunks(stage, entry.size, part.digests)) {
        if (signal.aborted) throw signal.reason;
        await writer.write(chunk);
      }
      if (signal.aborted) throw signal.reason;
      if (!sameStamp(file, await handle.getFile())) throw new Error("The destination file changed during sync.");
      if (beforePublish) await beforePublish(signal);
      if (signal.aborted) throw signal.reason;
      await writer.close();
    } catch (error) {
      await writer.abort().catch(() => {});
      throw error;
    }
    file = await handle.getFile();
    if (job.automatic && !await matchesPublished(stage, file, entry.size, signal)) {
      const currentHandle = await existingFile(folder, name);
      if (part.placeholderHandle && currentHandle && await currentHandle.isSameEntry(part.placeholderHandle)
          && sameStamp(file, await currentHandle.getFile())) {
        await folder.removeEntry(name);
        part.placeholder = null;
        part.placeholderHandle = null;
        part.publishing = false;
        await save(pendingKey(true), job);
      }
      throw new Error("The local copy could not be verified. Auto-sync will try again.");
    }
  }
  job.doneBytes += entry.size;
  job.copied++;
  job.cleanup = part;
  job.current = null;
  await save(pendingKey(job.automatic), job, [cacheKey, { jobId: job.id, version: entry.version, ...stamp(file) }]);
  await cleanCommittedStage(job);
  return true;
}
