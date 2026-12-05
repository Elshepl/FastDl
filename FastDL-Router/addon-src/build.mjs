import { createRequire } from "node:module";
import { copyFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const source = dirname(fileURLToPath(import.meta.url));
const router = dirname(source);
const dependencies = resolve(process.argv[2] || source);
const require = createRequire(join(dependencies, "package.json"));
const { build } = require("esbuild");
const jassub = dirname(require.resolve("jassub"));
const output = [
  [join(source, "editor.js"), "fastdl_editor_code.js"],
  [join(source, "player-codecs.js"), "fastdl_player_codecs.js"],
  [join(source, "player-hevc.js"), "fastdl_player_hevc.js"],
  [join(source, "player-aac-worker.js"), "fastdl_player_aac_worker.js"],
  [join(source, "image-tiff.js"), "fastdl_image_tiff.js"],
  [join(source, "image-heic.js"), "fastdl_image_heic.js"],
  [join(source, "image-jxl.js"), "fastdl_image_jxl.js"],
  [join(jassub, "jassub.js"), "fastdl_player_ass.js"],
  [join(jassub, "worker/worker.js"), "fastdl_player_ass_worker.js"],
];
await Promise.all(output.map(([entry, name]) => build({
  entryPoints: [entry],
  outfile: join(router, name),
  nodePaths: [join(dependencies, "node_modules")],
  bundle: true,
  external: ["/static/*"],
  minify: true,
  format: "esm",
  target: "es2022",
  legalComments: "eof",
})));

const resources = [
  ["default.woff2", "fastdl_player_ass.woff2"],
  ["wasm/jassub-worker.wasm", "fastdl_player_ass.wasm"],
  ["wasm/jassub-worker-modern.wasm", "fastdl_player_ass_modern.wasm"],
  ["wasm/jassub-worker.js", "fastdl_player_ass_wasm.js"],
  ["wasm/jassub-worker-modern.js", "fastdl_player_ass_wasm_modern.js"],
];
await Promise.all(resources.map(([asset, name]) => copyFile(join(jassub, asset), join(router, name))));
const jxl = dirname(require.resolve("@jsquash/jxl/decode.js"));
await copyFile(join(jxl, "codec/dec/jxl_dec.wasm"), join(router, "fastdl_image_jxl.wasm"));
const hevcModules = join(dependencies, "node_modules/@hevcjs");
await Promise.all([
  copyFile(join(hevcModules, "mediabunny-plugin/dist/decode-worker.js"), join(router, "fastdl_hevc_worker.js")),
  copyFile(join(hevcModules, "core/dist/wasm/hevc-decode.js"), join(router, "fastdl_hevc_decode.js")),
  copyFile(join(hevcModules, "core/dist/wasm/hevc-decode.wasm"), join(router, "fastdl_hevc_decode.wasm")),
]);
