import { heicTo } from "heic-to/csp";

export async function decodeImage(file) {
  return heicTo({ blob: file, type: "bitmap" });
}
