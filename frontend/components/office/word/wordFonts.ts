import type { EmbeddedFont } from "./importDocxExact";

/**
 * Fonts embedded in a Word document, made available to the page.
 *
 * Each program is registered with the browser under its Word family name,
 * with the weight and style of its slot, so text set in "Inter" bold draws
 * with the document's own Inter Bold. The programs are kept so saving the
 * document embeds them again.
 */
const registered = new Set<string>();

export async function registerFonts(fonts: EmbeddedFont[]): Promise<void> {
  if (typeof FontFace === "undefined") return;
  await Promise.all(
    fonts.map(async (font) => {
      const key = `${font.family}|${font.bold}|${font.italic}|${font.data.length}`;
      if (registered.has(key)) return;
      try {
        const face = new FontFace(font.family, font.data as BufferSource, {
          weight: font.bold ? "700" : "400",
          style: font.italic ? "italic" : "normal",
        });
        await face.load();
        document.fonts.add(face);
        registered.add(key);
      } catch {
        /* a program the browser cannot read: the text falls back */
      }
    }),
  );
}
