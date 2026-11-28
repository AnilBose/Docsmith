import { Extension, Node, mergeAttributes } from "@tiptap/core";
import { Fragment, Slice, type Mark, type Node as PMNode } from "@tiptap/pm/model";
import { Plugin, PluginKey, type EditorState } from "@tiptap/pm/state";
import { Decoration, DecorationSet, type EditorView } from "@tiptap/pm/view";
import { PT_TO_PX, type PageSetup } from "./format";
import type { WordAnchor, WordLayout, WordTabStop } from "./importDocxExact";

/**
 * Exact page layout for documents that carry it (see importDocxExact.ts).
 *
 * Paragraphs keep their Word layout -- exact line height, space above,
 * indents, tab stops, page break -- and are drawn with it. A layout pass
 * after every change does what CSS cannot:
 *
 * - tab characters take the width that reaches their tab stop (left, right
 *   or centre), as Word sets them;
 * - each paragraph's text is nudged so its baseline sits where Word puts it
 *   (80% of the way down an exact-height line), not where CSS would;
 * - paragraphs that start a page, or no longer fit on theirs, move to the
 *   next page;
 * - rules, boxes and pictures placed on the page are reported, with the page
 *   they belong to, for the view to draw behind the text.
 */

const PX = PT_TO_PX;
const BASELINE = 0.8;
const DEFAULT_TAB = 36;

function layoutOf(node: PMNode | null | undefined): WordLayout | null {
  const value = node?.attrs?.wordLayout;
  return value && typeof value === "object" ? (value as WordLayout) : null;
}

/** CSS for a paragraph's Word layout. */
export function layoutCss(l: WordLayout): string {
  const css = [
    `margin-top: ${l.before}pt`,
    `margin-bottom: ${l.after}pt`,
    `margin-left: ${l.left}pt`,
    `margin-right: ${l.right}pt`,
    `text-indent: ${l.first}pt`,
    "white-space: pre-wrap",
  ];
  if (l.line > 0) css.push(`line-height: ${l.line}pt`);
  return css.join("; ");
}

/** Word layout on paragraphs, and character spacing on text. */
export const WordLayoutAttributes = Extension.create({
  name: "wordLayoutAttributes",
  addGlobalAttributes() {
    return [
      {
        types: ["paragraph"],
        attributes: {
          wordLayout: {
            default: null,
            parseHTML: (el) => {
              const raw = el.getAttribute("data-word-layout");
              if (!raw) return null;
              try {
                return JSON.parse(raw) as WordLayout;
              } catch {
                return null;
              }
            },
            renderHTML: (attrs) =>
              attrs.wordLayout
                ? { "data-word-layout": JSON.stringify(attrs.wordLayout), style: layoutCss(attrs.wordLayout as WordLayout) }
                : {},
          },
        },
      },
      {
        types: ["textStyle"],
        attributes: {
          letterSpacing: {
            default: null,
            parseHTML: (el) => (el as HTMLElement).style.letterSpacing || null,
            renderHTML: (attrs) => (attrs.letterSpacing ? { style: `letter-spacing: ${attrs.letterSpacing}` } : {}),
          },
        },
      },
    ];
  },
});

/** A tab character; its width is set by the layout pass. */
export const WordTab = Node.create({
  name: "wordTab",
  group: "inline",
  inline: true,
  atom: true,
  selectable: false,
  parseHTML: () => [{ tag: "span[data-word-tab]" }],
  renderHTML: ({ HTMLAttributes }) => ["span", mergeAttributes(HTMLAttributes, { "data-word-tab": "", class: "word-tab" })],
  addNodeView() {
    return () => {
      const dom = document.createElement("span");
      dom.className = "word-tab";
      dom.dataset.wordTab = "";
      dom.contentEditable = "false";
      return { dom, ignoreMutation: () => true };
    };
  },
  addKeyboardShortcuts() {
    return {
      // In a paragraph with Word layout, Tab types a tab, as in Word.
      Tab: ({ editor }) => {
        const node = editor.state.selection.$from.parent;
        if (!layoutOf(node)) return false;
        return editor.commands.insertContent({ type: this.name });
      },
    };
  },
});

/** A rule, box or picture placed on the page, anchored in a paragraph. */
export const WordAnchorNode = Node.create({
  name: "wordAnchor",
  group: "inline",
  inline: true,
  atom: true,
  selectable: false,
  addAttributes() {
    return {
      data: {
        default: null,
        parseHTML: (el) => {
          try {
            return JSON.parse(el.getAttribute("data-word-anchor") ?? "null");
          } catch {
            return null;
          }
        },
        renderHTML: (attrs) => ({ "data-word-anchor": JSON.stringify(attrs.data) }),
      },
    };
  },
  parseHTML: () => [{ tag: "span[data-word-anchor]" }],
  renderHTML: ({ HTMLAttributes }) => ["span", mergeAttributes(HTMLAttributes, { class: "word-anchor" })],
  addNodeView() {
    return () => {
      const dom = document.createElement("span");
      dom.className = "word-anchor";
      dom.contentEditable = "false";
      return { dom, ignoreMutation: () => true };
    };
  },
});

/**
 * Pasting as Word's "Merge Formatting": pasted text takes the font, size and
 * colour of the text where it lands, keeping its own bold, italic,
 * underline and links. Text copied from a web page or another document would
 * otherwise arrive in its own font, or in the editor's default (Calibri).
 * Paragraphs pasted into a document with Word layout take the layout of the
 * paragraph they land in.
 */
export const WordPaste = Extension.create({
  name: "wordPaste",
  addProseMirrorPlugins() {
    return [
      new Plugin({
        props: {
          transformPasted: (slice, view) => {
            const { $from } = view.state.selection;
            const parent = $from.parent;
            const styleType = view.state.schema.marks.textStyle;
            if (!styleType) return slice;
            // The style at the cursor; in an empty spot, the paragraph's nearest text.
            let style = (view.state.storedMarks ?? $from.marks()).find((m) => m.type === styleType) ?? null;
            if (!style) {
              const near = $from.nodeBefore ?? $from.nodeAfter;
              style = near?.marks.find((m) => m.type === styleType) ?? null;
            }
            if (!style) {
              parent.descendants((n) => {
                if (!style && n.isText) style = n.marks.find((m) => m.type === styleType) ?? null;
                return !style;
              });
            }
            const layout = layoutOf(parent);
            if (!style && !layout) return slice;
            const styleMark = style
              ? styleType.create({ ...(style as { attrs: Record<string, unknown> }).attrs, letterSpacing: null })
              : null;
            const paragraph = view.state.schema.nodes.paragraph;

            // In a list item drawn as "•" + tab, new paragraphs start with the same bullet.
            const marker = bulletOf(parent);
            const mapFragment = (fragment: Fragment, top = false): Fragment => {
              const out: PMNode[] = [];
              fragment.forEach((node, _offset, index) => {
                if (node.isText) {
                  // Highlight and other text styles of the source go; emphasis and links stay.
                  let marks: readonly Mark[] = node.marks.filter((m) => m.type !== styleType && m.type.name !== "highlight");
                  if (styleMark) marks = styleMark.addToSet(marks);
                  out.push(node.mark(marks));
                } else if (layout && (node.type === paragraph || node.type.name === "heading")) {
                  // The first pasted paragraph joins the one at the cursor; the others are new.
                  const joins = top && index === 0 && slice.openStart > 0;
                  let content = mapFragment(node.content);
                  if (marker && !joins && !(content.firstChild?.text ?? "").startsWith(marker[0].text ?? "")) {
                    content = Fragment.fromArray(marker).append(content);
                  }
                  out.push(
                    paragraph.create(
                      { ...node.attrs, wordLayout: { ...layout, pageBreak: false }, textAlign: node.attrs.textAlign ?? parent.attrs.textAlign },
                      content,
                    ),
                  );
                } else {
                  out.push(node.copy(mapFragment(node.content)));
                }
              });
              return Fragment.fromArray(out);
            };
            return new Slice(mapFragment(slice.content, true), slice.openStart, slice.openEnd);
          },
        },
      }),
    ];
  },
});

const BULLET = /^[•·▪◦–—\-*]$/;

/** A paragraph's bullet drawn as text: its glyph and the tab after it. */
function bulletOf(paragraph: PMNode): PMNode[] | null {
  const first = paragraph.firstChild;
  const second = paragraph.childCount > 1 ? paragraph.child(1) : null;
  if (!first?.isText || !second || second.type.name !== "wordTab") return null;
  const glyph = (first.text ?? "").trim();
  if (!BULLET.test(glyph)) return null;
  return [first, second];
}

/** The text style of the paragraph's text nearest ``offset`` (after it first). */
function nearestStyle(paragraph: PMNode, offset: number): Mark | null {
  let best: { distance: number; mark: Mark } | null = null;
  paragraph.forEach((child, at) => {
    const mark = child.isText ? child.marks.find((m) => m.type.name === "textStyle") : undefined;
    if (!mark) return;
    const distance = at >= offset ? at - offset : offset - (at + child.nodeSize) + 0.5;
    if (!best || distance < best.distance) best = { distance, mark };
  });
  return (best as { distance: number; mark: Mark } | null)?.mark ?? null;
}

/**
 * Enter in a list item drawn as "•" + tab starts the next item with the same
 * bullet; and typing where no font is set (after a tab, in a new item) uses
 * the paragraph's own font and size instead of the editor's default.
 */
export const WordBullets = Extension.create({
  name: "wordBullets",
  addProseMirrorPlugins() {
    return [
      new Plugin({
        props: {
          handleTextInput: (view, from, to, text) => {
            const $from = view.state.doc.resolve(from);
            const parent = $from.parent;
            if (!layoutOf(parent)) return false;
            const marks = view.state.storedMarks ?? $from.marks();
            if (marks.some((m) => m.type.name === "textStyle")) return false;
            const style = nearestStyle(parent, $from.parentOffset);
            if (!style) return false;
            const tr = view.state.tr.insertText(text, from, to);
            tr.addMark(from, from + text.length, style);
            view.dispatch(tr);
            return true;
          },
        },
      }),
    ];
  },
  addKeyboardShortcuts() {
    return {
      Enter: ({ editor }) => {
        const { $from, empty } = editor.state.selection;
        const parent = $from.parent;
        if (!empty || !layoutOf(parent)) return false;
        const marker = bulletOf(parent);
        if (!marker) return false;
        // Enter on an item holding only its bullet ends the list, as in Word.
        if (parent.content.size === marker.reduce((n, m) => n + m.nodeSize, 0)) {
          return editor.commands.deleteRange({ from: $from.start(), to: $from.end() });
        }
        return editor
          .chain()
          .splitBlock({ keepMarks: true })
          .insertContent(marker.map((m) => m.toJSON()))
          .run();
      },
    };
  },
});

export interface PlacedAnchor extends WordAnchor {
  page: number;
  /** Top of the anchoring paragraph within its page, in points. */
  paragraphTop: number;
}

interface PagesState {
  /** Extra space (px) before each top-level block that had to move to a new page. */
  pushes: number[];
  /** Vertical nudge (px) of each top-level block's text onto Word's baselines. */
  shifts: number[];
  /** Where a paragraph continues on the next page: before which line, and how far down. */
  splits: (Split | null)[];
  decorations: DecorationSet;
}

interface Split {
  /** Document position of the first character that moves to the next page. */
  pos: number;
  height: number;
}

interface Placement {
  pushes: number[];
  shifts: number[];
  splits: (Split | null)[];
}

export const wordPagesKey = new PluginKey<PagesState>("wordPages");

function decorate(state: EditorState, { pushes, shifts, splits }: Placement): DecorationSet {
  const decos: Decoration[] = [];
  let index = 0;
  state.doc.forEach((node, offset) => {
    const push = pushes[index] ?? 0;
    const shift = shifts[index] ?? 0;
    const split = splits[index];
    if (split && split.pos > offset && split.pos < offset + node.nodeSize - 1) {
      // The rest of the paragraph starts on the next page: a block-level gap
      // inside the paragraph ends its line there and moves the text down.
      decos.push(
        Decoration.widget(split.pos, () => {
          const gap = document.createElement("span");
          gap.className = "word-line-gap";
          gap.style.height = `${split.height}px`;
          return gap;
        }, { side: -1, key: `split-${index}-${split.pos}-${split.height.toFixed(1)}` }),
      );
    }
    if (push > 0.5) {
      decos.push(
        Decoration.widget(offset, () => {
          const spacer = document.createElement("div");
          spacer.className = "word-page-gap";
          spacer.style.height = `${push}px`;
          return spacer;
        }, { side: -1, key: `gap-${index}-${push.toFixed(1)}` }),
      );
    }
    if (Math.abs(shift) > 0.05) {
      decos.push(Decoration.node(offset, offset + node.nodeSize, { style: `transform: translateY(${shift.toFixed(2)}px)` }));
    }
    index += 1;
  });
  return DecorationSet.create(state.doc, decos);
}

export interface WordPagesOptions {
  /** The page geometry, or null when the document has no exact layout. */
  getPage: () => PageSetup | null;
  /** Placed rules and pictures, and the page count, after every layout. */
  onLayout: (anchors: PlacedAnchor[], pages: number) => void;
}

let measurer: CanvasRenderingContext2D | null = null;

/** Where CSS puts the baseline in a line box of ``linePx`` for ``el``'s font. */
function cssBaseline(el: Element, linePx: number): number | null {
  measurer ??= document.createElement("canvas").getContext("2d");
  if (!measurer) return null;
  const cs = getComputedStyle(el);
  measurer.font = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
  const m = measurer.measureText("Hg");
  const ascent = m.fontBoundingBoxAscent;
  const descent = m.fontBoundingBoxDescent;
  if (!Number.isFinite(ascent) || !Number.isFinite(descent)) return null;
  return (linePx - (ascent + descent)) / 2 + ascent;
}

/** The viewport y of the baseline of a paragraph's first character, if it has text. */
function firstBaseline(p: HTMLElement): number | null {
  const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
  let text: Text | null;
  while ((text = walker.nextNode() as Text | null)) {
    const data = text.data;
    const at = data.search(/\S/);
    if (at < 0) continue;
    const range = document.createRange();
    range.setStart(text, at);
    range.setEnd(text, at + 1);
    const rect = range.getClientRects()[0];
    const parent = text.parentElement;
    if (!rect || !parent) return null;
    measurer ??= document.createElement("canvas").getContext("2d");
    if (!measurer) return null;
    const cs = getComputedStyle(parent);
    measurer.font = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    const ascent = measurer.measureText("Hg").fontBoundingBoxAscent;
    return Number.isFinite(ascent) ? rect.top + ascent : null;
  }
  return null;
}

function stops(layout: WordLayout): WordTabStop[] {
  const out = [...layout.tabs];
  // A hanging indent is a tab stop too.
  if (layout.first < 0) out.push({ kind: "left", pos: layout.left });
  return out.sort((a, b) => a.pos - b.pos);
}

/** Give each tab the width that takes the text to its stop. */
function setTabs(view: EditorView): void {
  const columnLeft = view.dom.getBoundingClientRect().left;
  view.dom.querySelectorAll<HTMLElement>("p[data-word-layout]").forEach((p) => {
    const tabs = Array.from(p.querySelectorAll<HTMLElement>(".word-tab"));
    if (!tabs.length) return;
    let layout: WordLayout;
    try {
      layout = JSON.parse(p.dataset.wordLayout ?? "");
    } catch {
      return;
    }
    tabs.forEach((tab) => (tab.style.width = "0px"));
    const all = stops(layout);
    tabs.forEach((tab, no) => {
      const startPt = (tab.getBoundingClientRect().left - columnLeft) / PX;
      const stop = all.find((s) => s.pos > startPt + 0.01) ?? {
        kind: "left" as const,
        pos: (Math.floor(startPt / DEFAULT_TAB) + 1) * DEFAULT_TAB,
      };
      let width = (stop.pos - startPt) * PX;
      if (stop.kind !== "left") {
        const range = document.createRange();
        range.setStartAfter(tab);
        if (tabs[no + 1]) range.setEndBefore(tabs[no + 1]);
        else range.setEnd(p, p.childNodes.length);
        const following = range.getBoundingClientRect().width;
        width -= stop.kind === "right" ? following : following / 2;
      }
      tab.style.width = `${Math.max(0, width)}px`;
    });
  });
}

function layoutPass(view: EditorView, options: WordPagesOptions): void {
  const page = options.getPage();
  const state = wordPagesKey.getState(view.state);
  if (!state) return;
  const blocks: { node: PMNode; dom: HTMLElement }[] = [];
  let index = 0;
  const children = Array.from(view.dom.children).filter((c) => !c.classList.contains("word-page-gap")) as HTMLElement[];
  view.state.doc.forEach((node) => {
    const dom = children[index];
    if (dom) blocks.push({ node, dom });
    index += 1;
  });
  const exact = blocks.some((b) => layoutOf(b.node));
  if (!page || !exact) {
    if (state.pushes.length || state.shifts.length || state.splits.length) {
      view.dispatch(view.state.tr.setMeta(wordPagesKey, { pushes: [], shifts: [], splits: [] }));
    }
    options.onLayout([], 0);
    return;
  }

  setTabs(view);

  // Word's baselines: the first line's text moves to 80% of its line box.
  // Measured, not predicted: the first character's real baseline is compared
  // with where Word puts it, and the difference corrects the current nudge.
  const shifts = blocks.map(({ node, dom }, i) => {
    const layout = layoutOf(node);
    if (!layout || !(layout.line > 0)) return 0;
    const old = state.shifts[i] ?? 0;
    const measured = firstBaseline(dom);
    if (measured !== null) {
      const untransformedTop = dom.getBoundingClientRect().top - old;
      return old + (untransformedTop + BASELINE * layout.line * PX - measured);
    }
    // Lines take their height from the paragraph alone (see word.css), so
    // its own font decides where CSS puts the baseline.
    const linePx = layout.line * PX;
    const css = cssBaseline(dom, linePx);
    return css === null ? 0 : BASELINE * linePx - css;
  });

  // Pagination, as in Word: a paragraph that starts a page moves to the next
  // one; paragraphs kept together ("keep with next", "keep lines together")
  // move as one when they do not fit; any other paragraph that runs past the
  // bottom margin keeps the lines that fit and continues on the next page.
  // Space above a paragraph that pagination puts at the top of a page is
  // dropped, as Word drops it.
  const P = page.heightPt * PX;
  const body = (page.heightPt - page.marginTopPt - page.marginBottomPt) * PX;
  const top0 = view.dom.getBoundingClientRect().top;
  const old = state.pushes;

  // Measure every block as laid out without this pass's pushes and splits.
  const measured: { original: number; height: number; layout: WordLayout | null; dom: HTMLElement }[] = [];
  let oldSum = 0;
  blocks.forEach(({ node, dom }, i) => {
    const rect = dom.getBoundingClientRect();
    oldSum += old[i] ?? 0;
    const oldSplit = state.splits[i] ?? null;
    // The rectangle includes the baseline nudge, and any gap a split put inside.
    const original = rect.top - top0 - oldSum - (state.shifts[i] ?? 0);
    const height = rect.height - (oldSplit?.height ?? 0);
    oldSum += oldSplit?.height ?? 0;
    measured.push({ original, height, layout: layoutOf(node), dom });
  });
  const linePx = (m: (typeof measured)[number]) => (m.layout && m.layout.line > 0 ? m.layout.line * PX : m.height);
  /** What must fit below a block's top for it to start where it is. */
  const kept = (i: number): number => {
    const first = measured[i];
    let need = first.height;
    let k = i;
    while (measured[k].layout?.keepNext && k + 1 < measured.length) {
      k += 1;
      const next = measured[k];
      need += (next.layout?.before ?? 0) * PX + (next.layout?.keepLines ? next.height : Math.min(next.height, linePx(next)));
    }
    return need;
  };

  const pushes: number[] = [];
  const splits: (Split | null)[] = [];
  const tops: number[] = [];
  const atTop: boolean[] = [];
  let newSum = 0;
  let prevBottom = 0;
  let pending = false; // a split moved and must be measured again
  measured.forEach((m, i) => {
    const { original, height, layout, dom } = m;
    const oldSplit = state.splits[i] ?? null;
    let top = original + newSum;
    const beforePx = (layout?.before ?? 0) * PX;
    const line = layout && layout.line > 0 ? layout.line * PX : 0;
    let push = 0;
    let split: Split | null = null;
    let flowedToTop = false;
    const pageNo = Math.floor(top / P);
    const pageEnd = pageNo * P + body;
    const nearTop = top - (pageNo * P + beforePx) <= 1;
    if (layout?.pageBreak && i > 0) {
      const target = (Math.floor(Math.max(0, prevBottom - 1) / P) + 1) * P + beforePx;
      push = Math.max(0, target - top);
    } else if (!nearTop && (layout?.keepNext || layout?.keepLines) && top + kept(i) > pageEnd + 1 && kept(i) < body) {
      push = (pageNo + 1) * P - top;
      flowedToTop = true;
    } else if ((top > pageEnd || top + height > pageEnd + 1) && !nearTop && height < body) {
      const lines = line ? Math.round(height / line) : 1;
      const fit = line && top <= pageEnd ? Math.floor((pageEnd + 1 - top) / line) : 0;
      if (lines > 1 && fit >= 1 && fit < lines && !layout?.keepLines) {
        const gap = (pageNo + 1) * P - (top + fit * line);
        const pos = oldSplit ? oldSplit.pos : lineStart(view, dom, fit, line, state.shifts[i] ?? 0);
        if (pos !== null) {
          split = { pos, height: gap };
          if (!oldSplit) pending = true; // measured with no split in place; check again once it is
        } else {
          push = (pageNo + 1) * P - top;
          flowedToTop = true;
        }
      } else {
        // Moved by pagination, the paragraph starts at the top of the next page.
        push = (pageNo + 1) * P - top;
        flowedToTop = true;
      }
    }
    newSum += push + (split?.height ?? 0);
    top += push;
    pushes.push(push);
    splits.push(split);
    tops.push(top);
    atTop.push(flowedToTop);
    prevBottom = top + height + (split?.height ?? 0);
  });

  const same = (a: number[], b: number[], tol: number) =>
    a.length === b.length && a.every((v, i) => Math.abs(v - (b[i] ?? 0)) <= tol);
  const sameSplits =
    splits.length === state.splits.length &&
    splits.every((sp, i) => {
      const o = state.splits[i] ?? null;
      return sp === null ? o === null : o !== null && o.pos === sp.pos && Math.abs(o.height - sp.height) <= 0.5;
    });
  if (pending || !same(pushes, state.pushes, 0.5) || !same(shifts, state.shifts, 0.05) || !sameSplits) {
    view.dispatch(view.state.tr.setMeta(wordPagesKey, { pushes, shifts, splits }).setMeta("addToHistory", false));
    return; // the next pass, after the new layout, reports the anchors
  }

  const anchors: PlacedAnchor[] = [];
  blocks.forEach(({ node }, i) => {
    const pageNo = Math.max(0, Math.floor(tops[i] / P));
    // Word measures "relative to paragraph" from where the paragraph's space
    // above begins (no space when pagination put it at the top of a page).
    const before = atTop[i] ? 0 : (layoutOf(node)?.before ?? 0) * PX;
    node.descendants((child) => {
      if (child.type.name === "wordAnchor" && child.attrs.data) {
        anchors.push({
          ...(child.attrs.data as WordAnchor),
          page: pageNo,
          paragraphTop: page.marginTopPt + (tops[i] - before - pageNo * P) / PX,
        });
      }
    });
  });
  const pages = Math.max(1, Math.floor(Math.max(0, prevBottom - 1) / P) + 1);
  options.onLayout(anchors, pages);
}

/** Document position of the first character on line ``k`` of a paragraph. */
function lineStart(view: EditorView, dom: HTMLElement, k: number, linePx: number, shift: number): number | null {
  let from: number;
  try {
    from = view.posAtDOM(dom, 0);
  } catch {
    return null;
  }
  const node = view.state.doc.nodeAt(from - 1);
  const end = from + (node ? node.content.size : 0);
  // Lines are exactly linePx apart; find the first position at or below line k.
  const target = dom.getBoundingClientRect().top - shift + shift + k * linePx + linePx / 2;
  let lo = from;
  let hi = end;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    let top: number;
    try {
      top = view.coordsAtPos(mid, 1).top;
    } catch {
      return null;
    }
    if (top < target - linePx / 2) lo = mid + 1;
    else hi = mid;
  }
  return lo > from && lo < end ? lo : null;
}

export const WordPages = Extension.create<WordPagesOptions>({
  name: "wordPages",
  addOptions() {
    return { getPage: () => null, onLayout: () => undefined };
  },
  addProseMirrorPlugins() {
    const options = this.options;
    return [
      new Plugin<PagesState>({
        key: wordPagesKey,
        state: {
          init: () => ({ pushes: [], shifts: [], splits: [], decorations: DecorationSet.empty }),
          apply: (tr, value, _old, next) => {
            const meta = tr.getMeta(wordPagesKey) as Placement | undefined;
            if (meta) return { ...meta, decorations: decorate(next, meta) };
            if (tr.docChanged) {
              // Keep the old placement until the next pass, mapped onto the new document.
              const splits = value.splits.map((sp) => (sp ? { ...sp, pos: tr.mapping.map(sp.pos) } : null));
              const placed = { pushes: value.pushes, shifts: value.shifts, splits };
              return { ...placed, decorations: decorate(next, placed) };
            }
            return value;
          },
        },
        props: {
          decorations: (state) => wordPagesKey.getState(state)?.decorations,
        },
        view: (view) => {
          let frame = 0;
          const schedule = () => {
            cancelAnimationFrame(frame);
            frame = requestAnimationFrame(() => layoutPass(view, options));
          };
          schedule();
          const fonts = document.fonts;
          fonts?.addEventListener?.("loadingdone", schedule);
          const resize = new ResizeObserver(schedule);
          resize.observe(view.dom);
          return {
            update: schedule,
            destroy: () => {
              cancelAnimationFrame(frame);
              fonts?.removeEventListener?.("loadingdone", schedule);
              resize.disconnect();
            },
          };
        },
      }),
    ];
  },
});
