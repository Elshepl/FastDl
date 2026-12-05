export async function* decodeAacPackets(config, packets, context, signal) {
  const worker = new Worker("/static/fastdl_player_aac_worker.js", { type: "module" });
  const terminate = () => worker.terminate();
  function send(message, transfer) {
    return new Promise((resolve, reject) => {
      const cleanup = () => {
        worker.removeEventListener("message", receive);
        worker.removeEventListener("error", failure);
        signal.removeEventListener("abort", cancel);
      };
      const cancel = () => { cleanup(); reject(new DOMException("Audio cancelled", "AbortError")); };
      const failure = () => { cleanup(); reject(new Error("AAC worker did not respond.")); };
      const receive = ({ data }) => {
        cleanup();
        if (data.error) reject(new Error(data.error));
        else resolve(data);
      };
      if (signal.aborted) { cancel(); return; }
      worker.addEventListener("message", receive);
      worker.addEventListener("error", failure);
      signal.addEventListener("abort", cancel, { once: true });
      worker.postMessage(message, transfer);
    });
  }
  async function* decodeBatch(batch) {
    const { output } = await send({ packets: batch }, batch.map(item => item.data.buffer));
    for (const { channelData, sampleRate, timestamp } of output) {
      const buffer = context.createBuffer(channelData.length, channelData[0].length, sampleRate);
      channelData.forEach((channel, index) => buffer.copyToChannel(channel, index));
      yield { buffer, timestamp };
    }
  }
  try {
    signal.addEventListener("abort", terminate, { once: true });
    const bytes = config.description;
    const description = (ArrayBuffer.isView(bytes)
      ? new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength) : new Uint8Array(bytes)).slice();
    await send({ description }, [description.buffer]);
    let batch = [];
    for await (const packet of packets) {
      if (signal.aborted) return;
      batch.push({ data: packet.data.slice(), timestamp: packet.timestamp });
      if (batch.length >= 8) {
        yield* decodeBatch(batch);
        batch = [];
      }
    }
    if (batch.length) yield* decodeBatch(batch);
  } finally {
    signal.removeEventListener("abort", terminate);
    terminate();
  }
}
