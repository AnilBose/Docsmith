import type { JSONContent } from "@tiptap/core";
import { api } from "@/lib/api";
import type { EmbeddedFont } from "./importDocxExact";
import { primaryFont } from "./format";

/** Library fonts loaded from the server, by family, kept for embedding on save. */
const library = new Map<string, EmbeddedFont[]>();
const loading = new Map<string, Promise<void>>();

const STYLE_SLOTS: Record<string, [boolean, boolean]> = {
  regular: [false, false],
  bold: [true, false],
  italic: [false, true],
  bolditalic: [true, true],
};

/**
 * Make a library font (Inter, ...) drawable in the page and embeddable on
 * save: every style the server has is fetched once and registered.
 */
export function ensureLibraryFont(family: string, styles: string[]): Promise<void> {
  const key = family.toLowerCase();
  if (!loading.has(key)) {
    loading.set(
      key,
      (async () => {
        const fonts: EmbeddedFont[] = [];
        await Promise.all(
          styles.map(async (style) => {
            const slot = STYLE_SLOTS[style];
            if (!slot) return;
            const response = await fetch(api.libraryFontUrl(family, style));
            if (!response.ok) return;
            fonts.push({ family, bold: slot[0], italic: slot[1], data: new Uint8Array(await response.arrayBuffer()) });
          }),
        );
        library.set(key, fonts);
        await registerFonts(fonts);
      })(),
    );
  }
  return loading.get(key)!;
}

/** Library fonts the document uses that the file does not already carry. */
export function libraryFontsUsed(doc: JSONContent, embedded: EmbeddedFont[]): EmbeddedFont[] {
  const used = new Set<string>();
  const walk = (node: JSONContent) => {
    node.marks?.forEach((m) => {
      if (m.type === "textStyle" && typeof m.attrs?.fontFamily === "string") used.add(primaryFont(m.attrs.fontFamily).toLowerCase());
    });
    node.content?.forEach(walk);
  };
  walk(doc);
  const have = new Set(embedded.map((f) => `${f.family.toLowerCase()}|${f.bold}|${f.italic}`));
  return Array.from(used).flatMap((family) =>
    (library.get(family) ?? []).filter((f) => !have.has(`${f.family.toLowerCase()}|${f.bold}|${f.italic}`)),
  );
}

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
