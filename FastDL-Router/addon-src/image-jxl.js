import decode, { init } from "@jsquash/jxl/decode.js";

export async function decodeImage(file) {
  await (initialization ??= init({ locateFile: () => "/static/fastdl_image_jxl.wasm" }));
  return decode(await file.arrayBuffer());
}

let initialization;
