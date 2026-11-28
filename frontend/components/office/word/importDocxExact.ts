import { unzip, type ZipEntries } from "./zip";
import type { PageSetup } from "./format";

/**
 * .docx -> editor content that keeps the exact layout.
 *
 * Documents written by the PDF -> Word export (and the same documents after
 * editing in Word) lay every paragraph out exactly: an exact line height, the
 * space above it, indents, tab stops, page breaks, fonts embedded in the
 * file, character spacing, and rules and pictures placed on the page. The
 * general importer reads Word's look through docx-preview and keeps only an
 * approximation; this reads those properties straight from the XML, so the
 * page in the editor matches the PDF the document came from.
 *
 * Bullets written as Word numbering (one bullet level) come in as the dot and
 * a tab, in the level's font, like the typed bullets the editor continues.
 *
 * Returns ``null`` for documents using anything else (tables, numbered lists,
 * styles, sections), which keep the general importer.
 */

export interface WordTabStop {
  kind: "left" | "right" | "center";
  pos: number; // points from the left margin
}

/** Paragraph layout in points, kept on the paragraph (see layout.ts). */
export interface WordLayout {
  before: number;
  after: number;
  line: number; // exact line height
  left: number;
  right: number;
  first: number; // first-line offset; negative = hanging
  tabs: WordTabStop[];
  pageBreak: boolean;
  /** Stay on the same page as the next paragraph (Word's "keep with next"). */
  keepNext?: boolean;
  /** Never split across pages (Word's "keep lines together"). */
  keepLines?: boolean;
}

/** A rule, box or picture placed on the page. */
export interface WordAnchor {
  x: number;
  y: number;
  w: number;
  h: number;
  relX: "page" | "margin" | "column";
  relY: "page" | "margin" | "paragraph";
  behind: boolean;
  fill?: string; // hex, for shapes
  src?: string; // data URL, for pictures
}

export interface EmbeddedFont {
  family: string;
  bold: boolean;
  italic: boolean;
  data: Uint8Array;
}

export interface ExactImport {
  html: string;
  page: PageSetup;
  background: string | null;
  fonts: EmbeddedFont[];
}

const W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing";
const A = "http://schemas.openxmlformats.org/drawingml/2006/main";
const EMU = 12700;

class Unsupported extends Error {}

const esc = (text: string) => text.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c] ?? c);
const attr = (el: Element | null | undefined, name: string) => el?.getAttributeNS(W, name) ?? el?.getAttribute(`w:${name}`) ?? null;
const twips = (v: string | null, fallback = 0) => (v === null || v === "" || Number.isNaN(Number(v)) ? fallback : Number(v) / 20);
const kids = (el: Element) => Array.from(el.children);
const child = (el: Element | null | undefined, name: string) => (el ? kids(el).find((c) => c.localName === name) ?? null : null);
const on = (el: Element | null) => el !== null && !["0", "false", "off", "none"].includes((attr(el, "val") ?? "1").toLowerCase());

interface RunStyle {
  font: string;
  size: number;
  bold: boolean;
  italic: boolean;
  color: string;
  spacing: number;
  underline: boolean;
  strike: boolean;
}

function runStyle(rpr: Element | null, base: RunStyle): RunStyle {
  const s = { ...base };
  if (!rpr) return s;
  const fonts = child(rpr, "rFonts");
  const family = attr(fonts, "ascii") ?? attr(fonts, "hAnsi");
  if (family) s.font = family;
  const half = attr(child(rpr, "sz"), "val");
  const scale = attr(child(rpr, "w"), "val");
  if (half) s.size = Number(half) / 2;
  // Word stores sizes in half points and makes up the rest with a horizontal
  // scale; the browser can draw the exact size, which is what the PDF had.
  if (scale) s.size = Math.round(s.size * Number(scale)) / 100;
  if (child(rpr, "b")) s.bold = on(child(rpr, "b"));
  if (child(rpr, "i")) s.italic = on(child(rpr, "i"));
  const color = attr(child(rpr, "color"), "val");
  if (color && /^[0-9a-f]{6}$/i.test(color)) s.color = color.toUpperCase();
  const spacing = attr(child(rpr, "spacing"), "val");
  if (spacing) s.spacing = twips(spacing);
  if (child(rpr, "u")) s.underline = (attr(child(rpr, "u"), "val") ?? "single") !== "none";
  if (child(rpr, "strike")) s.strike = on(child(rpr, "strike"));
  return s;
}

function paraLayout(ppr: Element | null, base: WordLayout & { align: string; exact: boolean }) {
  const p = { ...base, tabs: [...base.tabs] };
  if (!ppr) return p;
  for (const el of kids(ppr)) {
    switch (el.localName) {
      case "pageBreakBefore":
        p.pageBreak = on(el);
        break;
      case "keepNext":
        p.keepNext = on(el);
        break;
      case "keepLines":
        p.keepLines = on(el);
        break;
      case "spacing": {
        if (attr(el, "before") !== null) p.before = twips(attr(el, "before"));
        if (attr(el, "after") !== null) p.after = twips(attr(el, "after"));
        const line = attr(el, "line");
        const rule = attr(el, "lineRule") ?? "auto";
        if (line !== null) {
          if (rule === "exact" || rule === "atLeast") {
            p.line = twips(line);
            p.exact = true;
          } else {
            p.line = 0; // auto: worked out from the font
            p.exact = false;
          }
        }
        break;
      }
      case "ind": {
        const left = attr(el, "left") ?? attr(el, "start");
        const right = attr(el, "right") ?? attr(el, "end");
        if (left !== null) p.left = twips(left);
        if (right !== null) p.right = twips(right);
        if (attr(el, "hanging") !== null) p.first = -twips(attr(el, "hanging"));
        else if (attr(el, "firstLine") !== null) p.first = twips(attr(el, "firstLine"));
        break;
      }
      case "jc": {
        const v = attr(el, "val") ?? "left";
        p.align = ({ both: "justify", distribute: "justify", start: "left", end: "right" } as Record<string, string>)[v] ?? v;
        break;
      }
      case "tabs":
        p.tabs = kids(el)
          .filter((t) => t.localName === "tab" && attr(t, "val") !== "clear")
          .map((t) => ({
            kind: (["right", "center"].includes(attr(t, "val") ?? "") ? attr(t, "val") : "left") as WordTabStop["kind"],
            pos: twips(attr(t, "pos")),
          }))
          .sort((a, b) => a.pos - b.pos);
        break;
      case "framePr":
      case "sectPr":
      case "pStyle":
        throw new Unsupported(el.localName);
    }
  }
  return p;
}

const BODY_OK = new Set(["p", "sectPr", "bookmarkStart", "bookmarkEnd", "proofErr"]);
const PARA_OK = new Set(["pPr", "r", "hyperlink", "bookmarkStart", "bookmarkEnd", "proofErr", "smartTag", "fldSimple", "ins", "del", "permStart", "permEnd"]);

class Reader {
  rels = new Map<string, string>();
  defaultsRun: RunStyle = { font: "Calibri", size: 11, bold: false, italic: false, color: "000000", spacing: 0, underline: false, strike: false };
  defaultsPara: WordLayout & { align: string; exact: boolean } = {
    before: 0, after: 0, line: 0, left: 0, right: 0, first: 0, tabs: [], pageBreak: false, align: "left", exact: false,
  };

  /** numId -> ilvl -> w:lvl */
  numbering = new Map<string, Map<string, Element>>();

  constructor(private files: ZipEntries, private parser = new DOMParser()) {}

  readNumbering() {
    const doc = this.xml("word/numbering.xml");
    if (!doc) return;
    const abstract = new Map<string, Map<string, Element>>();
    for (const a of Array.from(doc.getElementsByTagNameNS(W, "abstractNum"))) {
      const levels = new Map<string, Element>();
      kids(a).filter((l) => l.localName === "lvl").forEach((l) => levels.set(attr(l, "ilvl") ?? "0", l));
      abstract.set(attr(a, "abstractNumId") ?? "", levels);
    }
    for (const num of Array.from(doc.getElementsByTagNameNS(W, "num"))) {
      const levels = new Map(abstract.get(attr(child(num, "abstractNumId"), "val") ?? "") ?? []);
      for (const o of kids(num).filter((c) => c.localName === "lvlOverride")) {
        const l = child(o, "lvl");
        if (l) levels.set(attr(o, "ilvl") ?? "0", l);
      }
      this.numbering.set(attr(num, "numId") ?? "", levels);
    }
  }

  /** The bullet level a paragraph is in, or null when it is not in a list. */
  bulletLevel(ppr: Element | null): Element | null {
    const numPr = child(ppr, "numPr");
    const id = attr(child(numPr, "numId"), "val");
    if (!numPr || id === null || id === "0") return null;
    const level = this.numbering.get(id)?.get(attr(child(numPr, "ilvl"), "val") ?? "0");
    if (!level || attr(child(level, "numFmt"), "val") !== "bullet") throw new Unsupported("numbered list");
    return level;
  }

  /** The dot and what follows it, as editor HTML. */
  bullet(level: Element, ppr: Element | null): string {
    const s = runStyle(child(level, "rPr"), runStyle(child(ppr, "rPr"), this.defaultsRun));
    const text = attr(child(level, "lvlText"), "val") ?? "";
    const suffix = attr(child(level, "suff"), "val") ?? "tab";
    return (
      (text ? styled(text, s, null) : "") +
      (suffix === "tab" ? `<span data-word-tab=""></span>` : suffix === "space" ? styled(" ", s, null) : "")
    );
  }

  xml(name: string): Document | null {
    const data = this.files.get(name);
    return data ? this.parser.parseFromString(new TextDecoder().decode(data), "application/xml") : null;
  }

  relations(name: string): Map<string, string> {
    const map = new Map<string, string>();
    const doc = this.xml(name);
    doc?.querySelectorAll("Relationship").forEach((r) => map.set(r.getAttribute("Id") ?? "", r.getAttribute("Target") ?? ""));
    return map;
  }

  media(rid: string): string | undefined {
    const target = this.rels.get(rid);
    if (!target) return undefined;
    const path = target.startsWith("/") ? target.slice(1) : `word/${target}`;
    const data = this.files.get(path);
    if (!data) return undefined;
    const ext = path.split(".").pop()?.toLowerCase() ?? "png";
    const mime = ext === "jpg" || ext === "jpeg" ? "image/jpeg" : ext === "gif" ? "image/gif" : "image/png";
    let bin = "";
    for (let i = 0; i < data.length; i += 0x8000) bin += String.fromCharCode(...data.subarray(i, i + 0x8000));
    return `data:${mime};base64,${btoa(bin)}`;
  }

  fonts(): EmbeddedFont[] {
    const table = this.xml("word/fontTable.xml");
    if (!table) return [];
    const rels = this.relations("word/_rels/fontTable.xml.rels");
    const slots: Record<string, [boolean, boolean]> = {
      embedRegular: [false, false], embedBold: [true, false], embedItalic: [false, true], embedBoldItalic: [true, true],
    };
    const out: EmbeddedFont[] = [];
    for (const font of Array.from(table.getElementsByTagNameNS(W, "font"))) {
      const family = attr(font, "name") ?? "";
      for (const el of kids(font)) {
        const slot = slots[el.localName];
        if (!slot) continue;
        const target = rels.get(el.getAttributeNS(R, "id") ?? el.getAttribute("r:id") ?? "");
        const data = target ? this.files.get(`word/${target}`) : undefined;
        if (!data) continue;
        const copy = new Uint8Array(data);
        const key = (attr(el, "fontKey") ?? "").replace(/[{}-]/g, "");
        if (key.length === 32) {
          const digits = Array.from({ length: 16 }, (_, i) => parseInt(key.slice(i * 2, i * 2 + 2), 16)).reverse();
          for (let i = 0; i < 32 && i < copy.length; i += 1) copy[i] ^= digits[i % 16];
        }
        out.push({ family, bold: slot[0], italic: slot[1], data: copy });
      }
    }
    return out;
  }

  defaults() {
    const styles = this.xml("word/styles.xml");
    if (!styles) return;
    const docDefaults = styles.getElementsByTagNameNS(W, "docDefaults")[0];
    const rpr = docDefaults?.getElementsByTagNameNS(W, "rPr")[0] ?? null;
    const ppr = docDefaults?.getElementsByTagNameNS(W, "pPr")[0] ?? null;
    this.defaultsRun = runStyle(rpr, this.defaultsRun);
    this.defaultsPara = paraLayout(ppr, this.defaultsPara);
    for (const style of Array.from(styles.getElementsByTagNameNS(W, "style"))) {
      if (attr(style, "type") === "paragraph" && ["1", "true"].includes(attr(style, "default") ?? "")) {
        this.defaultsRun = runStyle(child(style, "rPr"), this.defaultsRun);
        this.defaultsPara = paraLayout(child(style, "pPr"), this.defaultsPara);
      }
    }
  }

  anchor(el: Element): WordAnchor {
    const pos = (axis: "H" | "V") => {
      const p = Array.from(el.getElementsByTagNameNS(WP, `position${axis}`))[0];
      const off = p ? Array.from(p.getElementsByTagNameNS(WP, "posOffset"))[0] : undefined;
      if (!p || !off) throw new Unsupported("aligned anchor");
      return { rel: p.getAttribute("relativeFrom") ?? "page", value: Number(off.textContent) / EMU };
    };
    const extent = Array.from(el.getElementsByTagNameNS(WP, "extent"))[0];
    const h = pos("H");
    const v = pos("V");
    const out: WordAnchor = {
      x: h.value,
      y: v.value,
      relX: (["margin", "column"].includes(h.rel) ? h.rel : "page") as WordAnchor["relX"],
      relY: (["margin", "paragraph"].includes(v.rel) ? v.rel : "page") as WordAnchor["relY"],
      w: Number(extent?.getAttribute("cx") ?? 0) / EMU,
      h: Number(extent?.getAttribute("cy") ?? 0) / EMU,
      behind: ["1", "true"].includes(el.getAttribute("behindDoc") ?? ""),
    };
    const fill = Array.from(el.getElementsByTagNameNS(A, "solidFill"))[0];
    const rgb = fill ? Array.from(fill.getElementsByTagNameNS(A, "srgbClr"))[0] : undefined;
    const blip = Array.from(el.getElementsByTagNameNS(A, "blip"))[0];
    if (rgb) out.fill = (rgb.getAttribute("val") ?? "000000").toUpperCase();
    else if (blip) out.src = this.media(blip.getAttributeNS(R, "embed") ?? blip.getAttribute("r:embed") ?? "");
    else throw new Unsupported("shape kind");
    return out;
  }

  /** A run's content as editor HTML. */
  run(run: Element, link: string | null): string {
    const s = runStyle(child(run, "rPr"), this.defaultsRun);
    let out = "";
    for (const el of kids(run)) {
      switch (el.localName) {
        case "t": {
          const text = el.textContent ?? "";
          if (text) out += styled(text, s, link);
          break;
        }
        case "tab":
          out += `<span data-word-tab=""></span>`;
          break;
        case "br":
        case "cr":
          if (["page", "column"].includes(attr(el, "type") ?? "")) throw new Unsupported("break");
          out += "<br>";
          break;
        case "noBreakHyphen":
          out += styled("-", s, link);
          break;
        case "drawing":
        case "AlternateContent": {
          const drawings =
            el.localName === "drawing"
              ? [el]
              : kids(el)
                  .filter((c) => c.localName === "Choice")
                  .flatMap((c) => kids(c).filter((d) => d.localName === "drawing"));
          if (!drawings.length) throw new Unsupported("alternate content");
          for (const d of drawings) {
            for (const a of kids(d)) {
              if (a.localName !== "anchor") throw new Unsupported("inline picture");
              out += `<span data-word-anchor="${esc(JSON.stringify(this.anchor(a)))}"></span>`;
            }
          }
          break;
        }
        case "rPr":
        case "lastRenderedPageBreak":
        case "softHyphen":
        case "fldChar":
        case "instrText":
          break;
        default:
          throw new Unsupported(el.localName);
      }
    }
    return out;
  }

  inline(parent: Element, link: string | null): string {
    let out = "";
    for (const el of kids(parent)) {
      if (el.localName === "r") out += this.run(el, link);
      else if (el.localName === "hyperlink") {
        const target = this.rels.get(el.getAttributeNS(R, "id") ?? el.getAttribute("r:id") ?? "") ?? null;
        out += this.inline(el, target);
      } else if (["ins", "smartTag", "fldSimple"].includes(el.localName)) out += this.inline(el, link);
    }
    return out;
  }
}

function styled(text: string, s: RunStyle, link: string | null): string {
  const css = [
    `font-family: '${s.font.replace(/'/g, "")}'`,
    `font-size: ${Math.round(s.size * 100) / 100}pt`,
    `color: #${s.color}`,
  ];
  if (s.spacing) css.push(`letter-spacing: ${Math.round(s.spacing * 100) / 100}pt`);
  let html = `<span style="${esc(css.join("; "))}">${esc(text)}</span>`;
  if (s.underline) html = `<u>${html}</u>`;
  if (s.strike) html = `<s>${html}</s>`;
  if (s.italic) html = `<em>${html}</em>`;
  if (s.bold) html = `<strong>${html}</strong>`;
  if (link) html = `<a href="${esc(link)}">${html}</a>`;
  return html;
}

export async function importDocxExact(bytes: ArrayBuffer): Promise<ExactImport | null> {
  let files: ZipEntries;
  try {
    files = await unzip(bytes);
  } catch {
    return null;
  }
  const reader = new Reader(files);
  const doc = reader.xml("word/document.xml");
  const body = doc?.getElementsByTagNameNS(W, "body")[0];
  if (!doc || !body) return null;
  reader.rels = reader.relations("word/_rels/document.xml.rels");
  try {
    reader.defaults();
    reader.readNumbering();
    let exact = 0;
    let html = "";
    for (const el of kids(body)) {
      if (!BODY_OK.has(el.localName)) throw new Unsupported(el.localName);
      if (el.localName !== "p") continue;
      for (const c of kids(el)) if (!PARA_OK.has(c.localName)) throw new Unsupported(c.localName);
      const ppr = child(el, "pPr");
      const level = reader.bulletLevel(ppr);
      const p = paraLayout(ppr, level ? paraLayout(child(level, "pPr"), reader.defaultsPara) : reader.defaultsPara);
      if (p.exact) exact += 1;
      const layout: WordLayout = {
        before: p.before, after: p.after, line: p.line, left: p.left, right: p.right, first: p.first,
        tabs: p.tabs, pageBreak: p.pageBreak,
        ...(p.keepNext ? { keepNext: true } : {}),
        ...(p.keepLines ? { keepLines: true } : {}),
      };
      const align = p.align !== "left" ? ` style="text-align: ${p.align}"` : "";
      html += `<p data-word-layout="${esc(JSON.stringify(layout))}"${align}>${level ? reader.bullet(level, ppr) : ""}${reader.inline(el, null)}</p>`;
    }
    if (!exact) return null;

    const section = body.getElementsByTagNameNS(W, "sectPr")[0];
    const size = section ? child(section, "pgSz") : null;
    const margin = section ? child(section, "pgMar") : null;
    const page: PageSetup = {
      widthPt: twips(attr(size, "w"), 612),
      heightPt: twips(attr(size, "h"), 792),
      marginTopPt: twips(attr(margin, "top"), 72),
      marginRightPt: twips(attr(margin, "right"), 72),
      marginBottomPt: twips(attr(margin, "bottom"), 72),
      marginLeftPt: twips(attr(margin, "left"), 72),
    };
    const bg = attr(doc.getElementsByTagNameNS(W, "background")[0], "color");
    return {
      html: html || "<p></p>",
      page,
      background: bg && /^[0-9a-f]{6}$/i.test(bg) ? bg.toUpperCase() : null,
      fonts: reader.fonts(),
    };
  } catch (err) {
    if (err instanceof Unsupported) return null;
    throw err;
  }
}
