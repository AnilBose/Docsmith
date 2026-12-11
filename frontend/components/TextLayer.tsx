"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { createDoubleTap } from "@/lib/mobile";
import { useEditor } from "@/lib/store";
import type { PageLayout, Paragraph, TextSpan } from "@/lib/types";
import ParagraphEditor from "./ParagraphEditor";

interface Props {
  page: number;
  layout: PageLayout | undefined;
  scale: number;
}

/**
 * The editable text overlay.
 *
 * Text is edited a paragraph at a time, as in a word processor: each
 * paragraph the server recognised gets a transparent hit box over the glyphs
 * the canvas already painted. Click selects it (the properties panel then
 * styles it); double-click opens it as rich text, and applying the edit
 * reflows the content after it. Runs that belong to no paragraph (stray
 * glyphs, vertical text) keep the single-run editor.
 */
export default function TextLayer({ page, layout, scale }: Props) {
  // Touch screens: a double-tap edits, as a double-click does with a mouse.
  const doubleTap = useRef(createDoubleTap());
  const doc = useEditor((s) => s.doc);
  const tool = useEditor((s) => s.tool);
  const selectedSpanIds = useEditor((s) => s.selectedSpanIds);
  const selectSpans = useEditor((s) => s.selectSpans);
  const applyEdits = useEditor((s) => s.applyEdits);
  const editParagraph = useEditor((s) => s.editParagraph);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingParagraph, setEditingParagraph] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const inputRef = useRef<HTMLDivElement>(null);

  const active = tool === "editText";

  // Leaving edit mode must not strand a half-typed edit.
  useEffect(() => {
    if (!active) {
      setEditingId(null);
      setEditingParagraph(null);
      setDraft("");
    }
  }, [active]);

  // A new layout (after any edit) invalidates paragraph ids.
  useEffect(() => setEditingParagraph(null), [layout?.version]);

  useEffect(() => {
    if (editingId && inputRef.current) {
      inputRef.current.focus();
      const range = document.createRange();
      range.selectNodeContents(inputRef.current);
      range.collapse(false);
      const selection = window.getSelection();
      selection?.removeAllRanges();
      selection?.addRange(range);
    }
  }, [editingId]);

  const paragraphs = layout?.paragraphs ?? [];
  const spans = layout?.spans ?? [];
  const inParagraph = useMemo(() => new Set(paragraphs.flatMap((p) => p.spanIds)), [paragraphs]);
  const looseSpans = spans.filter((span) => !inParagraph.has(span.id));
  const embeddedFonts = useMemo(
    () => new Set(spans.filter((span) => span.embeddable).map((span) => span.fontId)),
    [spans],
  );

  const styleFor = useMemo(
    () => (span: TextSpan) => {
      const [x0, y0, x1, y1] = span.bbox;
      const family = span.mono
        ? "ui-monospace, monospace"
        : span.serif
          ? "Georgia, 'Times New Roman', serif"
          : "Arial, Helvetica, sans-serif";
      return {
        left: x0 * scale,
        top: y0 * scale,
        width: Math.max((x1 - x0) * scale, 4),
        height: Math.max((y1 - y0) * scale, 6),
        fontSize: span.size * scale,
        lineHeight: `${Math.max((y1 - y0) * scale, 6)}px`,
        fontFamily: family,
        fontWeight: span.bold ? 700 : 400,
        fontStyle: span.italic ? "italic" : "normal",
      } as const;
    },
    [scale],
  );

  function beginEdit(span: TextSpan) {
    setEditingId(span.id);
    setDraft(span.text);
    selectSpans([span.id]);
  }

  async function commit(span: TextSpan) {
    const next = (inputRef.current?.innerText ?? draft).replace(/ /g, " ");
    setEditingId(null);
    if (next === span.text) return;
    await applyEdits([
      { page, action: "replace", spanIds: [span.id], text: next },
    ]);
  }

  function paragraphSelected(paragraph: Paragraph) {
    return paragraph.spanIds.length > 0 && paragraph.spanIds.every((id) => selectedSpanIds.includes(id));
  }

  function partlySelected(paragraph: Paragraph) {
    return !paragraphSelected(paragraph) && paragraph.spanIds.some((id) => selectedSpanIds.includes(id));
  }

  /**
   * The part of a paragraph under the pointer: the run there plus the runs
   * next to it in the same style, so "Cloud & DevOps:" and the list after it
   * are two parts even when the list wraps onto a second line.
   */
  function partAt(paragraph: Paragraph, x: number, y: number): string[] {
    const own = paragraph.spanIds
      .map((id) => spans.find((span) => span.id === id))
      .filter((span): span is TextSpan => span !== undefined);
    if (!own.length) return paragraph.spanIds;
    const distance = (span: TextSpan) => {
      const [x0, y0, x1, y1] = span.bbox;
      const dx = x < x0 ? x0 - x : x > x1 ? x - x1 : 0;
      const dy = y < y0 ? y0 - y : y > y1 ? y - y1 : 0;
      return dx + 4 * dy;   // prefer the run on the clicked row
    };
    const hit = own.reduce((best, span) => (distance(span) < distance(best) ? span : best));
    const same = (span: TextSpan) =>
      span.font === hit.font &&
      span.size === hit.size &&
      span.color === hit.color &&
      span.bold === hit.bold &&
      span.italic === hit.italic;
    let start = own.indexOf(hit);
    let end = start;
    while (start > 0 && same(own[start - 1])) start -= 1;
    while (end < own.length - 1 && same(own[end + 1])) end += 1;
    return own.slice(start, end + 1).map((span) => span.id);
  }

  if (!active || !layout) return null;

  return (
    <div className="absolute inset-0" data-layer="text">
      {paragraphs.map((paragraph) => {
        if (editingParagraph === paragraph.id && doc) {
          return (
            <ParagraphEditor
              key={paragraph.id}
              docId={doc.id}
              paragraph={paragraph}
              background={layout.background ?? "#ffffff"}
              scale={scale}
              embeddedFonts={embeddedFonts}
              onCancel={() => setEditingParagraph(null)}
              onCommit={(items, lift) => {
                setEditingParagraph(null);
                void editParagraph(page, paragraph.id, items, layout.version, lift);
              }}
            />
          );
        }
        const [x0, y0, x1, y1] = paragraph.bbox;
        const partial = partlySelected(paragraph);
        return (
          <div key={paragraph.id}>
            <div
              className={`para-box ${paragraphSelected(paragraph) ? "is-selected" : ""}`}
              style={{ left: x0 * scale - 2, top: y0 * scale - 1, width: (x1 - x0) * scale + 4, height: (y1 - y0) * scale + 2 }}
              title="Click again to select one part of it · double-click to edit this paragraph"
              onMouseDown={(event) => {
                event.stopPropagation();
                const additive = event.shiftKey || event.ctrlKey || event.metaKey;
                if (!additive && (paragraphSelected(paragraph) || partial)) {
                  // A second click picks the part under the pointer (a bold
                  // label, or the text after it) for the properties panel.
                  const layer = event.currentTarget.closest('[data-layer="text"]')?.getBoundingClientRect();
                  if (layer) {
                    const x = (event.clientX - layer.left) / scale;
                    const y = (event.clientY - layer.top) / scale;
                    selectSpans(partAt(paragraph, x, y));
                    return;
                  }
                }
                selectSpans(paragraph.spanIds, additive);
              }}
              onDoubleClick={(event) => {
                event.stopPropagation();
                setEditingId(null);
                setEditingParagraph(paragraph.id);
              }}
              onPointerUp={(event) =>
                doubleTap.current(paragraph.id, event, () => {
                  setEditingId(null);
                  setEditingParagraph(paragraph.id);
                })
              }
            />
            {partial &&
              spans
                .filter((span) => paragraph.spanIds.includes(span.id) && selectedSpanIds.includes(span.id))
                .map((span) => {
                  const [sx0, sy0, sx1, sy1] = span.bbox;
                  return (
                    <div
                      key={span.id}
                      className="part-box"
                      style={{ left: sx0 * scale - 1, top: sy0 * scale - 1, width: (sx1 - sx0) * scale + 2, height: (sy1 - sy0) * scale + 2 }}
                    />
                  );
                })}
          </div>
        );
      })}

      {looseSpans.map((span) => {
        const isEditing = editingId === span.id;
        const isSelected = selectedSpanIds.includes(span.id);
        const base = styleFor(span);

        if (isEditing) {
          return (
            <div
              key={span.id}
              ref={inputRef}
              contentEditable
              suppressContentEditableWarning
              spellCheck
              className="span-box is-editing"
              style={{
                ...base,
                color: span.color,
                width: Math.max(base.width, 40),
                minWidth: 40,
                padding: "0 1px",
              }}
              onBlur={() => void commit(span)}
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault();
                  setEditingId(null);
                } else if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  void commit(span);
                }
                event.stopPropagation();
              }}
            >
              {draft}
            </div>
          );
        }

        return (
          <div
            key={span.id}
            className={`span-box ${isSelected ? "is-selected" : ""}`}
            style={base}
            title={span.text}
            onMouseDown={(event) => {
              event.stopPropagation();
              selectSpans([span.id], event.shiftKey || event.ctrlKey || event.metaKey);
            }}
            onDoubleClick={(event) => {
              event.stopPropagation();
              beginEdit(span);
            }}
            onPointerUp={(event) => doubleTap.current(span.id, event, () => beginEdit(span))}
          >
            {span.text}
          </div>
        );
      })}
    </div>
  );
}
