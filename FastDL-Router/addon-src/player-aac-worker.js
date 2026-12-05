import { decoder } from "@audio/decode-aac";

let aac;
self.addEventListener("message", async ({ data: request }) => {
  try {
    if (request.description) {
      aac = await decoder({ asc: request.description });
      self.postMessage({ ready: true });
      return;
    }
    const output = request.packets.flatMap(({ data, timestamp }) => {
      const { channelData, sampleRate } = aac.decode(data);
      return channelData[0]?.length && sampleRate ? [{ channelData, sampleRate, timestamp }] : [];
    });
    self.postMessage({ output }, [...new Set(output.flatMap(item => item.channelData.map(channel => channel.buffer)))]);
  } catch (error) {
    self.postMessage({ error: error?.message || "AAC decoding failed." });
  }
});
