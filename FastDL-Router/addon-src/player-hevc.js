import { registerHevcDecoder } from "@hevcjs/mediabunny-plugin";
import { createFilePlayback } from "./player-codecs.js";

export async function createHevcPlayback(url, canvas, hooks, signal, options) {
  return createFilePlayback(url, canvas, hooks, signal, {
    ...options,
    softwareAac: true,
    async prepareVideo(track) {
      if (await track.getCodec() !== "hevc") throw new Error("The video does not use HEVC.");
      await registerHevcDecoder({
        force: true,
        workerUrl: "/static/fastdl_hevc_worker.js",
        wasmUrl: new URL("/static/fastdl_hevc_decode.js", location.href).href,
        wasmBinaryUrl: new URL("/static/fastdl_hevc_decode.wasm", location.href).href,
      });
    },
  });
}
