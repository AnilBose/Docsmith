"use client";

import { createContext, useCallback, useContext, useMemo, useState } from "react";
import { api, type MarkdownResult } from "@/lib/api";
import { useEditor } from "@/lib/store";
import type { PermissionFlags } from "@/lib/types";
import { Icon } from "../Icons";

export type DialogId =
  | "protect"
  | "split"
  | "numbering"
  | "cover"
  | "compress"
  | "import"
  | "markdown"
  | "unlock"
  | null;

interface DialogApi {
  open: (id: Exclude<DialogId, null>) => void;
  close: () => void;
}

const DialogContext = createContext<DialogApi>({ open: () => undefined, close: () => undefined });
export const useDialogs = () => useContext(DialogContext);

/* -------------------------------------------------------------------------- */
function Modal({
  title,
  onClose,
  children,
  width = 420,
}: {
  title: string;
  onClose: () => void;
  children: React.ReactNode;
  width?: number;
}) {
  return (
    <div
      className="fixed inset-0 z-50 grid animate-fade-in place-items-center bg-black/55 p-6 max-md:p-2"
      onMouseDown={onClose}
    >
      <div
        className="animate-slide-up rounded-lg border border-chrome-700 bg-chrome-850 shadow-panel max-md:!w-[calc(100vw-1rem)]"
        style={{ width }}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-chrome-800 px-4 py-2.5">
          <h2 className="text-sm font-semibold text-white">{title}</h2>
          <button type="button" className="tool-btn" onClick={onClose} aria-label="Close">
            <Icon.Close size={16} />
          </button>
        </div>
        <div className="max-h-[70vh] overflow-y-auto p-4 max-md:max-h-[80dvh] max-md:p-3">{children}</div>
      </div>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-3 block">
      <span className="mb-1 block text-2xs uppercase tracking-wider text-chrome-400">{label}</span>
      {children}
    </label>
  );
}

/* ========================================================================== */
export default function DialogHost({ children }: { children: React.ReactNode }) {
  const [dialog, setDialog] = useState<DialogId>(null);
  const value = useMemo<DialogApi>(
    () => ({ open: (id) => setDialog(id), close: () => setDialog(null) }),
    [],
  );
  const close = useCallback(() => setDialog(null), []);

  return (
    <DialogContext.Provider value={value}>
      {children}
      {dialog === "protect" && <ProtectDialog onClose={close} />}
      {dialog === "split" && <SplitDialog onClose={close} />}
      {dialog === "numbering" && <NumberingDialog onClose={close} />}
      {dialog === "cover" && <CoverDialog onClose={close} />}
      {dialog === "compress" && <CompressDialog onClose={close} />}
      {dialog === "import" && <ImportDialog onClose={close} />}
      {dialog === "markdown" && <MarkdownDialog onClose={close} />}
    </DialogContext.Provider>
  );
}

/* ========================================================================== */
function ProtectDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const run = useEditor((s) => s.run);
  const notify = useEditor((s) => s.notify);

  const [openPassword, setOpenPassword] = useState("");
  const [ownerPassword, setOwnerPassword] = useState("");
  const [algorithm, setAlgorithm] = useState("aes-256");
  const [permissions, setPermissions] = useState<PermissionFlags>({
    printDocument: true,
    printHighResolution: true,
    copyContent: true,
    modifyContent: true,
    modifyAnnotations: true,
    fillForms: true,
    accessibility: true,
    assembleDocument: true,
  });

  const labels: [keyof PermissionFlags, string][] = [
    ["printDocument", "Allow printing"],
    ["printHighResolution", "Allow high-resolution printing"],
    ["copyContent", "Allow copying text and images"],
    ["modifyContent", "Allow editing content"],
    ["modifyAnnotations", "Allow commenting"],
    ["fillForms", "Allow filling forms"],
    ["assembleDocument", "Allow page assembly"],
    ["accessibility", "Allow screen readers"],
  ];

  return (
    <Modal title="Protect document" onClose={onClose} width={460}>
      <Field label="Open password (required to view)">
        <input
          type="password"
          className="field w-full"
          value={openPassword}
          onChange={(event) => setOpenPassword(event.target.value)}
          placeholder="Leave blank for no open password"
        />
      </Field>
      <Field label="Owner password (required to change permissions)">
        <input
          type="password"
          className="field w-full"
          value={ownerPassword}
          onChange={(event) => setOwnerPassword(event.target.value)}
        />
      </Field>
      <Field label="Encryption">
        <select
          className="field w-full"
          value={algorithm}
          onChange={(event) => setAlgorithm(event.target.value)}
        >
          <option value="aes-256">AES-256 (recommended)</option>
          <option value="aes-128">AES-128</option>
          <option value="rc4-128">RC4-128 (legacy readers only)</option>
        </select>
      </Field>

      <div className="mb-3 space-y-1 rounded border border-chrome-800 p-2.5">
        {labels.map(([key, label]) => (
          <label key={key} className="flex items-center gap-2 text-2xs text-chrome-300">
            <input
              type="checkbox"
              className="h-3 w-3 accent-accent"
              checked={permissions[key]}
              onChange={(event) =>
                setPermissions({ ...permissions, [key]: event.target.checked })
              }
            />
            {label}
          </label>
        ))}
      </div>

      <p className="mb-3 flex gap-2 rounded border border-warn/40 bg-warn/10 p-2.5 text-[10px] leading-relaxed text-chrome-300">
        <Icon.Warning size={14} />
        <span>
          Permission flags are advisory: a conforming reader honours them, but they are not
          enforced cryptographically. Only the open password actually restricts access to the
          content.
        </span>
      </p>

      <div className="flex gap-2">
        <button type="button" className="btn-ghost flex-1" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary flex-1"
          onClick={() =>
            doc &&
            void run("Encrypting", async () => {
              await api.protect(doc.id, {
                openPassword,
                ownerPassword,
                algorithm,
                permissions,
              });
              notify("success", "Encrypted copy downloaded.");
              onClose();
            })
          }
        >
          Encrypt &amp; download
        </button>
      </div>
    </Modal>
  );
}

/* ========================================================================== */
function SplitDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const run = useEditor((s) => s.run);
  const notify = useEditor((s) => s.notify);
  const [every, setEvery] = useState(1);

  return (
    <Modal title="Split document" onClose={onClose}>
      <Field label="Pages per part">
        <input
          type="number"
          min={1}
          max={doc?.pageCount ?? 1}
          className="field w-full"
          value={every}
          onChange={(event) => setEvery(Number(event.target.value))}
        />
      </Field>
      <p className="mb-3 text-2xs text-chrome-500">
        Each part opens as its own document, ready to download separately.
      </p>
      <div className="flex gap-2">
        <button type="button" className="btn-ghost flex-1" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary flex-1"
          onClick={() =>
            doc &&
            void run("Splitting", async () => {
              const result = await api.splitPages(doc.id, every);
              useEditor.setState((s) => ({ openDocs: [...s.openDocs, ...result.parts] }));
              notify("success", `Split into ${result.parts.length} document(s)`);
              onClose();
            })
          }
        >
          Split
        </button>
      </div>
    </Modal>
  );
}

/* ========================================================================== */
function NumberingDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const setDocument = useEditor((s) => s.setDocument);
  const run = useEditor((s) => s.run);

  const [position, setPosition] = useState("bottom-center");
  const [template, setTemplate] = useState("{n}");
  const [style, setStyle] = useState("arabic");
  const [startAt, setStartAt] = useState(1);
  const [fontSize, setFontSize] = useState(10);
  const [color, setColor] = useState("#000000");
  const [skipFirst, setSkipFirst] = useState(false);

  return (
    <Modal title="Add page numbers" onClose={onClose}>
      <Field label="Position">
        <select
          className="field w-full"
          value={position}
          onChange={(event) => setPosition(event.target.value)}
        >
          {["top-left", "top-center", "top-right", "bottom-left", "bottom-center", "bottom-right"].map(
            (option) => (
              <option key={option} value={option}>
                {option.replace("-", " ")}
              </option>
            ),
          )}
        </select>
      </Field>
      <Field label="Format — {n} is the number, {total} the count">
        <input
          className="field w-full"
          value={template}
          onChange={(event) => setTemplate(event.target.value)}
        />
      </Field>
      <div className="grid grid-cols-2 gap-3">
        <Field label="Numbering">
          <select
            className="field w-full"
            value={style}
            onChange={(event) => setStyle(event.target.value)}
          >
            <option value="arabic">1, 2, 3</option>
            <option value="roman">i, ii, iii</option>
            <option value="ROMAN">I, II, III</option>
            <option value="alpha">a, b, c</option>
            <option value="ALPHA">A, B, C</option>
          </select>
        </Field>
        <Field label="Start at">
          <input
            type="number"
            min={1}
            className="field w-full"
            value={startAt}
            onChange={(event) => setStartAt(Number(event.target.value))}
          />
        </Field>
        <Field label="Size">
          <input
            type="number"
            min={4}
            max={72}
            className="field w-full"
            value={fontSize}
            onChange={(event) => setFontSize(Number(event.target.value))}
          />
        </Field>
        <Field label="Color">
          <input
            type="color"
            className="h-7 w-full cursor-pointer rounded border border-chrome-700 bg-chrome-900"
            value={color}
            onChange={(event) => setColor(event.target.value)}
          />
        </Field>
      </div>
      <label className="mb-3 flex items-center gap-2 text-2xs text-chrome-300">
        <input
          type="checkbox"
          className="h-3 w-3 accent-accent"
          checked={skipFirst}
          onChange={(event) => setSkipFirst(event.target.checked)}
        />
        Skip the first page (cover)
      </label>
      <div className="flex gap-2">
        <button type="button" className="btn-ghost flex-1" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary flex-1"
          onClick={() =>
            doc &&
            void run("Numbering pages", async () => {
              const result = await api.addPageNumbers(doc.id, {
                position,
                template,
                style,
                startAt,
                fontSize,
                color,
                skipFirst,
              });
              setDocument(result.document);
              onClose();
            })
          }
        >
          Add numbers
        </button>
      </div>
    </Modal>
  );
}

/* ========================================================================== */
function CoverDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const setDocument = useEditor((s) => s.setDocument);
  const run = useEditor((s) => s.run);
  const [title, setTitle] = useState("");
  const [subtitle, setSubtitle] = useState("");
  const [atEnd, setAtEnd] = useState(false);

  return (
    <Modal title={atEnd ? "Add end page" : "Add cover page"} onClose={onClose}>
      <Field label="Title">
        <input
          className="field w-full"
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
      </Field>
      <Field label="Subtitle">
        <input
          className="field w-full"
          value={subtitle}
          onChange={(event) => setSubtitle(event.target.value)}
        />
      </Field>
      <label className="mb-3 flex items-center gap-2 text-2xs text-chrome-300">
        <input
          type="checkbox"
          className="h-3 w-3 accent-accent"
          checked={atEnd}
          onChange={(event) => setAtEnd(event.target.checked)}
        />
        Add at the end instead of the beginning
      </label>
      <div className="flex gap-2">
        <button type="button" className="btn-ghost flex-1" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary flex-1"
          onClick={() =>
            doc &&
            void run("Adding page", async () => {
              const result = await api.addCover(doc.id, title, subtitle, atEnd);
              setDocument(result.document);
              onClose();
            })
          }
        >
          Add page
        </button>
      </div>
    </Modal>
  );
}

/* ========================================================================== */
function CompressDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const setDocument = useEditor((s) => s.setDocument);
  const run = useEditor((s) => s.run);
  const notify = useEditor((s) => s.notify);
  const [quality, setQuality] = useState(75);
  const [maxDpi, setMaxDpi] = useState(200);

  return (
    <Modal title="Compress images" onClose={onClose}>
      <Field label={`JPEG quality — ${quality}`}>
        <input
          type="range"
          min={10}
          max={100}
          className="w-full accent-accent"
          value={quality}
          onChange={(event) => setQuality(Number(event.target.value))}
        />
      </Field>
      <Field label={`Maximum resolution — ${maxDpi} dpi`}>
        <input
          type="range"
          min={72}
          max={600}
          step={12}
          className="w-full accent-accent"
          value={maxDpi}
          onChange={(event) => setMaxDpi(Number(event.target.value))}
        />
      </Field>
      <p className="mb-3 flex gap-2 rounded border border-warn/40 bg-warn/10 p-2.5 text-[10px] leading-relaxed text-chrome-300">
        <Icon.Warning size={14} />
        <span>
          This is the one operation that deliberately loses quality. Text, vectors and layout are
          untouched; only raster images are downsampled. Undo restores the originals.
        </span>
      </p>
      <div className="flex gap-2">
        <button type="button" className="btn-ghost flex-1" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary flex-1"
          onClick={() =>
            doc &&
            void run("Compressing", async () => {
              const result = await api.compressImages(doc.id, quality, maxDpi);
              setDocument(result.document);
              notify(
                "success",
                `Recompressed ${result.images} image(s), saved ${(result.saved / 1024).toFixed(0)} KB`,
              );
              onClose();
            })
          }
        >
          Compress
        </button>
      </div>
    </Modal>
  );
}

/* ========================================================================== */
function ImportDialog({ onClose }: { onClose: () => void }) {
  const capabilities = useEditor((s) => s.capabilities);
  const run = useEditor((s) => s.run);
  const notify = useEditor((s) => s.notify);
  const [text, setText] = useState("");
  const [html, setHtml] = useState("");

  function adopt(document_: any) {
    useEditor.setState((s) => ({
      doc: document_,
      openDocs: [...s.openDocs, document_],
      currentPage: 0,
      layouts: {},
      images: {},
    }));
  }

  return (
    <Modal title="Create a PDF" onClose={onClose} width={480}>
      <Field label="From a file (Word, Excel, PowerPoint, images, HTML, text)">
        <input
          type="file"
          multiple
          className="field w-full py-1"
          onChange={(event) => {
            const files = Array.from(event.target.files ?? []);
            if (!files.length) return;
            void run("Converting", async () => {
              const result = await api.convertToPdf(files);
              adopt(result.document);
              notify("success", "Converted to PDF");
              onClose();
            });
          }}
        />
      </Field>
      {capabilities && !capabilities.libreOffice && (
        <p className="mb-3 flex gap-2 rounded border border-warn/40 bg-warn/10 p-2.5 text-[10px] leading-relaxed text-chrome-300">
          <Icon.Warning size={14} />
          <span>
            LibreOffice is not installed, so Word, Excel and PowerPoint files cannot be converted.
            Images, HTML and text still work.
          </span>
        </p>
      )}

      <Field label="From plain text">
        <textarea
          className="field h-24 w-full resize-none py-1"
          value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="Type or paste text…"
        />
      </Field>
      <button
        type="button"
        className="btn-ghost mb-4 w-full"
        disabled={!text.trim()}
        onClick={() =>
          void run("Creating PDF", async () => {
            const result = await api.textToPdf(text);
            adopt(result.document);
            onClose();
          })
        }
      >
        Create from text
      </button>

      <Field label="From HTML">
        <textarea
          className="field h-24 w-full resize-none py-1 font-mono"
          value={html}
          onChange={(event) => setHtml(event.target.value)}
          placeholder="<h1>Hello</h1>"
        />
      </Field>
      <button
        type="button"
        className="btn-ghost w-full"
        disabled={!html.trim()}
        onClick={() =>
          void run("Creating PDF", async () => {
            const result = await api.htmlToPdf(html);
            adopt(result.document);
            onClose();
          })
        }
      >
        Create from HTML
      </button>
    </Modal>
  );
}

/* ========================================================================== */
const MARKDOWN_MAX_MB = 50;

/**
 * Any file -> Markdown. The file is read on the server in a separate, limited
 * process and not kept; the result is shown here as text (never rendered as
 * HTML), ready to copy or download.
 */
function MarkdownDialog({ onClose }: { onClose: () => void }) {
  const doc = useEditor((s) => s.doc);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<MarkdownResult | null>(null);
  const [copied, setCopied] = useState(false);
  const [dragging, setDragging] = useState(false);

  async function convert(label: string, job: () => Promise<MarkdownResult>) {
    setBusy(label);
    setError(null);
    setResult(null);
    setCopied(false);
    try {
      setResult(await job());
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  function pick(file: File | undefined) {
    if (!file) return;
    if (file.size > MARKDOWN_MAX_MB * 1024 * 1024) {
      setResult(null);
      setError(`${file.name} is larger than ${MARKDOWN_MAX_MB} MB, the most the Markdown converter reads.`);
      return;
    }
    void convert(`Converting ${file.name}…`, () => api.fileToMarkdown(file));
  }

  function download() {
    if (!result) return;
    const name = (result.filename || "document.md").replace(/[\\/:*?"<>|\r\n]+/g, "_");
    const url = URL.createObjectURL(new Blob([result.markdown], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = name.endsWith(".md") ? name : `${name}.md`;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function copy() {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(result.markdown);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setError("The browser did not allow copying. Select the text and copy it instead.");
    }
  }

  const counts = result
    ? [
        result.stats.pages && `${result.stats.pages} page${result.stats.pages === 1 ? "" : "s"}`,
        result.stats.slides && `${result.stats.slides} slide${result.stats.slides === 1 ? "" : "s"}`,
        result.stats.sheets && `${result.stats.sheets} sheet${result.stats.sheets === 1 ? "" : "s"}`,
        result.stats.tables && `${result.stats.tables} table${result.stats.tables === 1 ? "" : "s"}`,
        `${(result.stats.words ?? 0).toLocaleString()} words`,
      ].filter(Boolean)
    : [];

  return (
    <Modal title="Convert to Markdown" onClose={onClose} width={760}>
      <div
        className={`mb-3 rounded border border-dashed p-3 transition-colors ${
          dragging ? "border-accent bg-accent/10" : "border-chrome-600"
        }`}
        onDragOver={(event) => {
          event.preventDefault();
          event.stopPropagation();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault();
          event.stopPropagation();
          setDragging(false);
          pick(event.dataTransfer.files?.[0]);
        }}
      >
        <div className="flex flex-wrap items-center gap-2">
          <label className={`btn-primary cursor-pointer ${busy ? "pointer-events-none opacity-50" : ""}`}>
            Choose a file…
            <input
              type="file"
              className="hidden"
              disabled={!!busy}
              onChange={(event) => {
                pick(event.target.files?.[0]);
                event.target.value = "";
              }}
            />
          </label>
          {doc && (
            <button
              type="button"
              className="btn-ghost"
              disabled={!!busy}
              onClick={() => void convert(`Converting ${doc.filename}…`, () => api.documentToMarkdown(doc.id))}
            >
              Use the open PDF ({doc.filename})
            </button>
          )}
          <span className="text-2xs text-chrome-400">or drop a file here</span>
        </div>
        <p className="mt-2 text-[10px] leading-relaxed text-chrome-400">
          PDF, Word, Excel, PowerPoint, OpenDocument, EPUB, HTML, RTF, CSV, text and images (text read with OCR), up
          to {MARKDOWN_MAX_MB} MB. The file is read on this server in a separate, locked-down process and is not
          stored; links and pictures in it are never opened.
        </p>
      </div>

      {busy && (
        <p className="mb-3 flex items-center gap-2 text-xs text-chrome-300">
          <span className="h-3 w-3 animate-spin rounded-full border-2 border-chrome-500 border-t-accent" />
          {busy}
        </p>
      )}
      {error && (
        <p className="mb-3 flex gap-2 rounded border border-danger/40 bg-danger/10 p-2.5 text-xs leading-relaxed text-chrome-200">
          <Icon.Warning size={14} />
          <span>{error}</span>
        </p>
      )}

      {result && (
        <>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs text-chrome-300">
              <span className="font-semibold text-white">{result.kind}</span>
              {counts.length > 0 && <> · {counts.join(" · ")}</>}
            </span>
            <span className="flex gap-1.5">
              <button type="button" className="btn-ghost h-7" onClick={() => void copy()} disabled={!result.markdown}>
                {copied ? "Copied" : "Copy"}
              </button>
              <button type="button" className="btn-primary h-7" onClick={download} disabled={!result.markdown}>
                Download .md
              </button>
            </span>
          </div>
          {result.notes.length > 0 && (
            <ul className="mb-2 space-y-1 rounded border border-warn/40 bg-warn/10 p-2.5 text-[11px] leading-relaxed text-chrome-300">
              {result.notes.map((note) => (
                <li key={note} className="flex gap-2">
                  <Icon.Warning size={12} />
                  <span>{note}</span>
                </li>
              ))}
            </ul>
          )}
          <textarea
            readOnly
            aria-label="Markdown"
            spellCheck={false}
            className="field h-[45vh] w-full resize-none whitespace-pre py-2 font-mono text-[11px] leading-relaxed"
            value={result.markdown || "(no text found)"}
          />
        </>
      )}
    </Modal>
  );
}
