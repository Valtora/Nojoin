/**
 * Derive the installed app's icons from the brand logo. Run it from frontend/
 * after the logo changes, and commit the PNGs it writes:
 *
 *   node scripts/generate-app-icons.mjs
 *
 * It uses sharp, which Next installs for image optimisation, so it needs no
 * download. The manifest (public/manifest.webmanifest) and the root layout
 * name these files, and appManifest.test.ts checks their sizes.
 */
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";

import sharp from "sharp";

const logo = fileURLToPath(new URL("../public/assets/NojoinLogo.png", import.meta.url));
const output = fileURLToPath(new URL("../public/assets/app-icons/", import.meta.url));

// --background in light mode, and the manifest's background_color.
const background = "#ffffff";
const transparent = { r: 0, g: 0, b: 0, alpha: 0 };

/** The logo cropped to its visible pixels, and how far they reach from its centre. */
async function loadMark() {
  const { data, info } = await sharp(logo).ensureAlpha().raw().toBuffer({ resolveWithObject: true });
  let left = info.width;
  let top = info.height;
  let right = -1;
  let bottom = -1;
  for (let y = 0; y < info.height; y++) {
    for (let x = 0; x < info.width; x++) {
      if (data[(y * info.width + x) * 4 + 3] === 0) continue;
      left = Math.min(left, x);
      right = Math.max(right, x);
      top = Math.min(top, y);
      bottom = Math.max(bottom, y);
    }
  }
  const width = right - left + 1;
  const height = bottom - top + 1;
  const centreX = left + width / 2;
  const centreY = top + height / 2;
  let reach = 0;
  for (let y = top; y <= bottom; y++) {
    for (let x = left; x <= right; x++) {
      if (data[(y * info.width + x) * 4 + 3] === 0) continue;
      // The far corner of the pixel, not its centre.
      const dx = Math.abs(x - centreX) + 1;
      const dy = Math.abs(y - centreY) + 1;
      reach = Math.max(reach, Math.hypot(dx, dy));
    }
  }
  const image = await sharp(logo).extract({ left, top, width, height }).png().toBuffer();
  return { image, width, height, reach };
}

/** The mark scaled by `scale` and centred on a square canvas of `size` pixels. */
async function icon(mark, size, scale, fill) {
  const width = Math.round(mark.width * scale);
  const height = Math.round(mark.height * scale);
  const resized = await sharp(mark.image)
    .resize(width, height, { kernel: "lanczos3", fit: "fill" })
    .png()
    .toBuffer();
  let canvas = sharp({
    create: { width: size, height: size, channels: 4, background: fill ?? transparent },
  }).composite([
    {
      input: resized,
      left: Math.round((size - width) / 2),
      top: Math.round((size - height) / 2),
    },
  ]);
  if (fill) {
    // An opaque icon: the platform masks it to its own shape and would
    // otherwise fill transparent pixels with black.
    canvas = sharp(await canvas.png().toBuffer()).flatten({ background: fill }).removeAlpha();
  }
  return canvas.png({ compressionLevel: 9, adaptiveFiltering: true });
}

async function main() {
  const mark = await loadMark();
  await mkdir(output, { recursive: true });

  // "any" icons stay transparent, with the mark 80% of the height.
  for (const size of [192, 512]) {
    const scale = (size * 0.8) / mark.height;
    await (await icon(mark, size, scale)).toFile(`${output}icon-${size}.png`);
  }

  // A maskable icon keeps everything inside the safe zone, a centred circle
  // whose radius is 40% of the icon, since the platform may crop to a circle.
  // 0.38 leaves a margin inside it.
  const maskableScale = (512 * 0.38) / mark.reach;
  await (await icon(mark, 512, maskableScale, background)).toFile(`${output}icon-maskable-512.png`);

  // iOS rounds the corners of the Home Screen icon and fills transparency
  // with black, so it gets an opaque square with the mark 70% of the height.
  const appleScale = (180 * 0.7) / mark.height;
  await (await icon(mark, 180, appleScale, background)).toFile(`${output}apple-touch-icon.png`);
}

await main();
