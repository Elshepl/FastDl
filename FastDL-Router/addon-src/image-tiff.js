import tiff from "utif";

export async function decodeImage(file) {
  const buffer = await file.arrayBuffer();
  const [page] = tiff.decode(buffer);
  const width = page?.t256?.[0];
  const height = page?.t257?.[0];
  if (!width || !height || width * height > 40_000_000) {
    throw new Error("TIFF dimensions are missing or exceed the preview limit.");
  }
  tiff.decodeImage(buffer, page);
  return new ImageData(new Uint8ClampedArray(tiff.toRGBA8(page)), width, height);
}
