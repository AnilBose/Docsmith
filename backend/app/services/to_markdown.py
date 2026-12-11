"""Any file -> Markdown, safely.

Supported: PDF (text, tables, scanned pages through OCR), Word (.docx), Excel
(.xlsx), PowerPoint (.pptx), OpenDocument (.odt/.ods/.odp), EPUB, HTML, RTF,
CSV/TSV, Markdown, plain text, JSON/XML/YAML/code, and images (PNG, JPEG,
GIF, BMP, TIFF, WebP) through OCR.

How it stays safe with files from anywhere:

* The type comes from the file's bytes, never from its name, so a renamed
  file is read as what it really is; old binary Office files, encrypted
  files and unknown binaries are refused with a clear message.
* Each conversion runs in its own short-lived process (``run_isolated``) that
  limits its own memory, CPU time, open files and file writes before it reads
  a byte of the upload, and is killed when it takes too long. A hostile file
  can at worst fail its own conversion; the editor keeps running.
* Nothing is fetched: links and pictures in HTML, Word or EPUB are never
  followed, and no network library is used.
* Archives (.docx, .xlsx, .pptx, ODF, EPUB) are checked for zip bombs (entry
  count, total size, compression ratio) and encrypted entries before
  parsing; XML with a DOCTYPE or entity declarations is refused (no XXE, no
  "billion laughs"); images are checked for pixel bombs before decoding.
* Macros, scripts, embedded objects and form actions are never run; their
  parts are not even read.
* The output is plain Markdown with the document's text escaped, so text that
  looks like HTML or Markdown stays text; links keep only http(s), mailto
  and tel addresses.
* Pages, sheets, rows, slides, OCR pages and the output size are capped; what
  was cut is reported in the notes.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import warnings
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path, PurePosixPath

log = logging.getLogger("docsmith")

MB = 1024 * 1024
MAX_INPUT = int(os.getenv("PDFE_MD_MAX_MB", "50")) * MB
MAX_OUTPUT = 5_000_000                       # characters of Markdown
TIMEOUT = int(os.getenv("PDFE_MD_TIMEOUT", "240"))
MEMORY = int(os.getenv("PDFE_MD_MEMORY_MB", "384")) * MB   # the API container has 600 MB in all
CPU_SECONDS = int(os.getenv("PDFE_MD_CPU_SECONDS", "200"))
PARALLEL = int(os.getenv("PDFE_MD_PARALLEL", "1"))
OCR_LANG = os.getenv("PDFE_OCR_LANG", "eng")

MAX_PAGES = 500
MAX_OCR_PAGES = 20
MAX_SHEETS = 50
MAX_ROWS = 2000
MAX_COLS = 50
MAX_SLIDES = 500
MAX_CHAPTERS = 300
MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_TOTAL = 400 * MB
MAX_ZIP_ENTRY = 150 * MB
MAX_ZIP_RATIO = 250
MAX_IMAGE_PIXELS = 60_000_000
MAX_OCR_PIXELS = 20_000_000


class Problem(Exception):
    """A file this converter will not or cannot read; the message is for people."""


class Busy(Exception):
    pass


# --------------------------------------------------------------------------- #
# Running in a separate, limited process
# --------------------------------------------------------------------------- #
_slots = threading.BoundedSemaphore(max(1, PARALLEL))
_ROOT = Path(__file__).resolve().parents[2]          # the folder holding "app"


def safe_name(filename: str) -> str:
    name = PurePosixPath((filename or "file").replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ()&+,]", "_", name).strip(" .") or "file"
    return name[:120]


def run_isolated(data: bytes, filename: str) -> dict:
    """Convert in a child process with its own limits (see the module notes)."""
    if len(data) > MAX_INPUT:
        raise Problem("The file is larger than {0} MB, the most this converter reads.".format(MAX_INPUT // MB))
    if not data:
        raise Problem("The file is empty.")
    if not _slots.acquire(timeout=0):
        raise Busy("Other files are being converted. Try again in a moment.")
    try:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": os.environ.get("PDFE_SCRATCH", "/tmp"),
            "PDFE_OCR_LANG": OCR_LANG,
            "PDFE_MD_MEMORY_MB": str(MEMORY // MB),
            "PDFE_MD_CPU_SECONDS": str(CPU_SECONDS),
        }
        for key in ("TESSDATA_PREFIX",):
            if os.environ.get(key):
                env[key] = os.environ[key]
        try:
            proc = subprocess.run(
                [sys.executable, "-E", "-s", "-B", "-m", "app.services.to_markdown", safe_name(filename)],
                input=data, capture_output=True, timeout=TIMEOUT, cwd=str(_ROOT), env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise Problem("Converting this file took longer than {0} seconds, so it was stopped.".format(TIMEOUT)) from exc
    finally:
        _slots.release()
    if proc.stderr:
        log.debug("markdown worker: %s", proc.stderr[-2000:].decode("utf-8", "replace"))
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except Exception:
        result = None
    if not isinstance(result, dict):
        if proc.returncode != 0:
            raise Problem("This file needed more memory or time than a conversion is allowed, so it was stopped.")
        raise Problem("This file could not be converted.")
    if result.get("error"):
        raise Problem(str(result["error"]))
    return result


def _limit_self() -> None:
    """Called first thing in the child: cap memory, CPU, files and writes."""
    try:
        import resource
    except ImportError:                              # Windows (development): no limits to set
        return
    memory = int(os.getenv("PDFE_MD_MEMORY_MB", "384")) * MB
    cpu = int(os.getenv("PDFE_MD_CPU_SECONDS", "200"))
    for limit, value in ((resource.RLIMIT_DATA, memory), (resource.RLIMIT_CPU, cpu),
                         (resource.RLIMIT_FSIZE, 32 * MB), (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_CORE, 0)):
        try:
            soft, hard = resource.getrlimit(limit)
            value = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(limit, (value, value if hard == resource.RLIM_INFINITY else hard))
        except (ValueError, OSError):
            pass
    try:
        # If memory runs out anyway, the kernel stops this worker, not the editor.
        with open("/proc/self/oom_score_adj", "w") as handle:
            handle.write("1000")
    except OSError:
        pass


def _worker() -> int:
    _limit_self()
    # Anything a library prints goes to stderr; the result has its own channel.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    name = sys.argv[1] if len(sys.argv) > 1 else "file"
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        result = convert(data, name)
    except Problem as exc:
        result = {"error": str(exc)}
    except MemoryError:
        result = {"error": "This file needed more memory than a conversion is allowed."}
    except Exception:
        log.exception("markdown conversion failed")
        result = {"error": "This file could not be read. It may be damaged or use a feature this converter does not support."}
    out.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    out.flush()
    return 0


# --------------------------------------------------------------------------- #
# Detecting what a file is
# --------------------------------------------------------------------------- #
TEXT_LANGS = {
    ".json": "json", ".xml": "xml", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini",
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "tsx", ".jsx": "jsx", ".java": "java",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cs": "csharp", ".go": "go", ".rs": "rust", ".rb": "ruby",
    ".php": "php", ".sh": "bash", ".ps1": "powershell", ".sql": "sql", ".css": "css", ".kt": "kotlin",
    ".swift": "swift", ".r": "r", ".lua": "lua", ".dart": "dart", ".scala": "scala", ".svg": "xml",
}


def sniff(data: bytes, filename: str) -> str:
    head = data[:4096]
    ext = PurePosixPath(filename.lower()).suffix
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head.startswith(b"BM") and len(data) > 26:
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise Problem("This is an old binary Office file (.doc, .xls or .ppt) or a password-protected one. "
                      "Save it as .docx, .xlsx or .pptx (without a password) and try again.")
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return _sniff_zip(data)
    if head.lstrip(b"\xef\xbb\xbf").startswith(b"{\\rtf"):
        return "rtf"
    text = _decode(data)
    if text is None:
        raise Problem("This file type is not supported. Markdown can be made from PDF, Word, Excel, PowerPoint, "
                      "OpenDocument, EPUB, HTML, RTF, text and image files.")
    start = text.lstrip()[:200].lower()
    if ext in (".html", ".htm", ".xhtml") or start.startswith(("<!doctype html", "<html")):
        return "html"
    if ext in (".md", ".markdown", ".mdown"):
        return "markdown"
    if ext in (".csv",):
        return "csv"
    if ext in (".tsv", ".tab"):
        return "tsv"
    if ext in TEXT_LANGS:
        return "code"
    return "text"


def _sniff_zip(data: bytes) -> str:
    zf = _open_zip(data)
    names = set(zf.namelist())
    if "mimetype" in names:
        kind = zf.read("mimetype")[:100].decode("ascii", "ignore").strip()
        for mime, name in (("application/vnd.oasis.opendocument.text", "odt"),
                           ("application/vnd.oasis.opendocument.spreadsheet", "ods"),
                           ("application/vnd.oasis.opendocument.presentation", "odp"),
                           ("application/epub+zip", "epub")):
            if kind.startswith(mime):
                return name
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    raise Problem("This is a zip archive this converter does not read. Unzip it and convert the files inside.")


def _decode(data: bytes) -> str | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    sample = data[:65536]
    if b"\x00" in sample:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    controls = sum(1 for b in sample if b < 9 or 13 < b < 32)
    if controls > len(sample) * 0.01:
        return None
    return data.decode("cp1252", errors="replace")


# --------------------------------------------------------------------------- #
# Safe archives and XML
# --------------------------------------------------------------------------- #
def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise Problem("The file is damaged (its zip structure cannot be read).") from exc
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise Problem("The file holds too many parts to convert safely.")
    total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise Problem("The file is encrypted. Remove its password and try again.")
        total += info.file_size
        ratio = info.file_size / max(info.compress_size, 1)
        if info.file_size > MAX_ZIP_ENTRY or (info.file_size > 5 * MB and ratio > MAX_ZIP_RATIO):
            raise Problem("Part of the file expands to an unsafe size (a possible zip bomb), so it was not read.")
    if total > MAX_ZIP_TOTAL:
        raise Problem("The file expands to more than {0} MB, the most this converter unpacks.".format(MAX_ZIP_TOTAL // MB))
    return zf


def _xml(data: bytes):
    from lxml import etree

    prolog = data[:65536]
    if b"<!DOCTYPE" in prolog or b"<!ENTITY" in prolog:
        raise Problem("The file contains XML declarations that are not allowed (they can be used for attacks).")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False,
                             remove_comments=True, remove_pis=True)
    try:
        return etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise Problem("Part of the file is damaged (invalid XML).") from exc


def _read_xml(zf: zipfile.ZipFile, name: str):
    try:
        return _xml(zf.read(name))
    except KeyError:
        return None


def _guard_ooxml(zf: zipfile.ZipFile) -> None:
    """Refuse DOCTYPE/ENTITY in any XML part (the libraries parse them too)."""
    for info in zf.infolist():
        if info.filename.lower().endswith((".xml", ".rels")) and info.file_size:
            with zf.open(info) as part:
                head = part.read(65536)
            if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
                raise Problem("The file contains XML declarations that are not allowed (they can be used for attacks).")


# --------------------------------------------------------------------------- #
# Writing Markdown
# --------------------------------------------------------------------------- #
class _Full(Exception):
    pass


@dataclass
class Out:
    blocks: list[tuple[str, str]] = field(default_factory=list)     # (kind, text)
    notes: list[str] = field(default_factory=list)
    stats: Counter = field(default_factory=Counter)
    size: int = 0
    verbatim: str | None = None

    def add(self, text: str, kind: str = "p") -> None:
        text = text.rstrip()
        if not text.strip():
            return
        self.size += len(text) + 2
        if self.size > MAX_OUTPUT:
            raise _Full()
        self.blocks.append((kind, text))

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def markdown(self) -> str:
        if self.verbatim is not None:
            return self.verbatim
        parts: list[str] = []
        previous = None
        for kind, text in self.blocks:
            if parts:
                parts.append("\n" if kind == "li" and previous == "li" else "\n\n")
            parts.append(text)
            previous = kind
        md = "".join(parts)
        md = re.sub(r"[ \t]+\n", "\n", md)
        md = re.sub(r"\n{3,}", "\n\n", md)
        return md.strip() + "\n" if md.strip() else ""


_ESCAPE = re.compile(r"([\\`*\[\]<>])")
_UNDERSCORE = re.compile(r"(?<![0-9A-Za-z])_|_(?![0-9A-Za-z])")
_BLOCK_START = re.compile(r"^(\s*)(#{1,6}(?=\s|$)|>|[-+](?=\s)|={3,}\s*$|-{3,}\s*$|\|)")
_ORDERED_START = re.compile(r"^(\s*\d{1,9})([.)])(?=\s)")
SAFE_SCHEMES = ("http://", "https://", "mailto:", "tel:")


def esc(text: str) -> str:
    """Document text as Markdown text: nothing in it is read as markup."""
    text = _ESCAPE.sub(r"\\\1", text)
    text = _UNDERSCORE.sub(r"\\_", text)
    return text.replace("~~", "\\~\\~")


def guard_start(text: str) -> str:
    """Keep a paragraph that starts like a heading, list or quote a paragraph."""
    text = _ORDERED_START.sub(lambda m: m.group(1) + "\\" + m.group(2), text, count=1)
    return _BLOCK_START.sub(lambda m: m.group(1) + "\\" + m.group(2), text, count=1)


def safe_url(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    if not url.lower().startswith(SAFE_SCHEMES):
        return None
    url = "".join(ch for ch in url if ch >= " " and ch != "\x7f")
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")


def code_span(text: str) -> str:
    ticks = max((len(m) for m in re.findall(r"`+", text)), default=0) + 1
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return "`" * ticks + pad + text + pad + "`" * ticks


def fence(text: str, lang: str = "") -> str:
    ticks = max(3, max((len(m) for m in re.findall(r"`{3,}", text)), default=0) + 1)
    return "`" * ticks + lang + "\n" + text.rstrip("\n") + "\n" + "`" * ticks


@dataclass
class Seg:
    text: str
    bold: bool = False
    italic: bool = False
    strike: bool = False
    code: bool = False
    link: str | None = None
    x0: float | None = None

    def look(self):
        return (self.bold, self.italic, self.strike, self.code, self.link)


def inline(segs: list[Seg]) -> str:
    merged: list[Seg] = []
    for seg in segs:
        if not seg.text:
            continue
        if merged and merged[-1].look() == seg.look():
            merged[-1].text += seg.text
        else:
            merged.append(Seg(seg.text, seg.bold, seg.italic, seg.strike, seg.code, seg.link))
    out = []
    for seg in merged:
        text = seg.text.replace("\n", " ")
        core = text.strip()
        if not core:
            out.append(" " if text else "")
            continue
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        if seg.code:
            body = code_span(core)
        else:
            body = esc(core)
            if seg.strike:
                body = "~~" + body + "~~"
            if seg.italic:
                body = "*" + body + "*"
            if seg.bold:
                body = "**" + body + "**"
        url = safe_url(seg.link)
        if url:
            body = "[" + body + "](" + url + ")"
        out.append((" " if lead else "") + body + (" " if trail else ""))
    return re.sub(r" {2,}", " ", "".join(out)).strip()


def table_md(rows: list[list[str]]) -> str:
    """Rows of already-inline-formatted cells as a Markdown table."""
    rows = [[(c or "").replace("\n", " ").replace("|", "\\|").strip() for c in row] for row in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    keep = [i for i in range(width) if any(r[i] for r in rows)]
    rows = [[r[i] for i in keep] for r in rows]
    if not keep:
        return ""
    if len(rows) == 1:
        rows = [[" "] * len(keep)] + rows
    lines = ["| " + " | ".join(c or " " for c in rows[0]) + " |",
             "| " + " | ".join("---" for _ in keep) + " |"]
    lines += ["| " + " | ".join(c or " " for c in r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return "%.10g" % value
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def heading(level: int, text: str) -> str:
    return "#" * max(1, min(level, 6)) + " " + text.strip()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
KIND_LABELS = {
    "pdf": "PDF", "docx": "Word document", "xlsx": "Excel workbook", "pptx": "PowerPoint presentation",
    "odt": "OpenDocument text", "ods": "OpenDocument spreadsheet", "odp": "OpenDocument presentation",
    "epub": "EPUB book", "html": "HTML page", "rtf": "RTF document", "csv": "CSV table", "tsv": "TSV table",
    "markdown": "Markdown", "text": "Text file", "code": "Code / data file",
    "png": "PNG image", "jpeg": "JPEG image", "gif": "GIF image", "bmp": "BMP image", "tiff": "TIFF image",
    "webp": "WebP image",
}


def convert(data: bytes, filename: str) -> dict:
    """In-process conversion. Call ``run_isolated`` from the web app instead."""
    if len(data) > MAX_INPUT:
        raise Problem("The file is larger than {0} MB.".format(MAX_INPUT // MB))
    if not data:
        raise Problem("The file is empty.")
    warnings.simplefilter("ignore")
    kind = sniff(data, filename)
    out = Out()
    handlers = {
        "pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "pptx": _pptx, "odt": _odf, "ods": _odf, "odp": _odf,
        "epub": _epub, "html": _html_file, "rtf": _rtf, "csv": _csv, "tsv": _csv, "markdown": _markdown,
        "text": _text, "code": _code,
    }
    try:
        if kind in handlers:
            handlers[kind](data, out, kind=kind, filename=filename)
        else:
            _image(data, out, kind=kind, filename=filename)
    except _Full:
        out.note("The Markdown was cut off at {0:,} characters; the rest of the document is not included.".format(MAX_OUTPUT))
    markdown = out.markdown()
    if not markdown.strip():
        out.note("No text was found in this file.")
    stats = dict(out.stats)
    stats["words"] = len(re.findall(r"\w+", markdown))
    stats["characters"] = len(markdown)
    return {
        "markdown": markdown,
        "kind": KIND_LABELS.get(kind, kind),
        "notes": out.notes,
        "stats": stats,
        "filename": (Path(safe_name(filename)).stem or "document") + ".md",
    }


# --------------------------------------------------------------------------- #
# PDF (and images, through OCR)
# --------------------------------------------------------------------------- #
BULLETS = "•◦▪▫‣⁃●○■□◆◇–—·∙➢➤►▶✓✔❖"
_NUMBERED = re.compile(r"^\s*(\(?\d{1,3}[.)]|\(?[a-z][)]|\([a-z]\)|\(?[ivx]{1,5}[)])\s+")
_MONO = re.compile(r"mono|courier|consol|menlo|code|inconsolata", re.I)
_BOLD_NAME = re.compile(r"bold|black|heavy|semibold|demi", re.I)
_ITALIC_NAME = re.compile(r"italic|oblique", re.I)


@dataclass
class _Line:
    page: int
    block: int
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    segs: list[Seg]
    bold: bool
    marker: str | None = None          # "-", "1." ... for list items
    text_x: float = 0.0
    closed: bool = False               # ends in a right-aligned part (a date): its paragraph ends

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.segs).strip()

    @property
    def height(self) -> float:
        return max(self.y1 - self.y0, 1.0)


def _ocr_available() -> bool:
    try:
        import fitz

        return bool(fitz.get_tessdata())
    except Exception:
        return False


def _pdf(data: bytes, out: Out, **_) -> None:
    import fitz

    fitz.TOOLS.mupdf_display_errors(False)
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise Problem("The PDF is damaged and cannot be read.") from exc
    if doc.needs_pass:
        raise Problem("The PDF is password-protected. Open it in the editor, remove the password, then convert it.")
    _pages(doc, out, force_ocr=False)


def _image(data: bytes, out: Out, kind: str, **_) -> None:
    import fitz

    fitz.TOOLS.mupdf_display_errors(False)
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise Problem("The image is too large ({0}×{1} pixels) to read safely.".format(img.width, img.height))
            frames = getattr(img, "n_frames", 1)
    except Problem:
        raise
    except Exception as exc:
        raise Problem("The image is damaged or uses a format variant that cannot be read.") from exc
    if not _ocr_available():
        raise Problem("Reading text from images needs OCR, which is not installed on this server.")
    try:
        if kind in ("png", "jpeg", "bmp", "tiff", "gif") and frames == 1:
            source = fitz.open(stream=data, filetype=kind)
        else:
            source = _via_pillow(data)
        pdf = fitz.open("pdf", source.convert_to_pdf())
    except Problem:
        raise
    except Exception as exc:
        raise Problem("The image could not be decoded.") from exc
    if frames > 1:
        out.note("Each frame of the image was read as its own page.")
    _pages(pdf, out, force_ocr=True)
    out.stats.pop("pages", None)


def _via_pillow(data: bytes):
    """Images MuPDF does not open directly (WebP, multi-frame): as PNG pages."""
    import fitz
    from PIL import Image, ImageSequence

    doc = fitz.open()
    with Image.open(io.BytesIO(data)) as img:
        for no, frame in enumerate(ImageSequence.Iterator(img)):
            if no >= MAX_OCR_PAGES:
                break
            buf = io.BytesIO()
            frame.convert("RGB").save(buf, format="PNG")
            page_doc = fitz.open(stream=buf.getvalue(), filetype="png")
            doc.insert_pdf(fitz.open("pdf", page_doc.convert_to_pdf()))
    return doc


def _ocr_page(page, out: Out):
    """An OCR text page, at a resolution that keeps the bitmap a safe size."""
    import fitz

    images = page.get_images(full=True)
    dpi = 300
    if images:
        try:
            info = page.get_image_info()
            widest = max(info, key=lambda i: i["width"] * i["height"])
            rect = fitz.Rect(widest["bbox"])
            if rect.width > 0:
                dpi = int(72 * widest["width"] / rect.width)       # the image's own resolution
        except Exception:
            pass
    dpi = max(150, min(dpi, 400))
    pixels = (page.rect.width * dpi / 72) * (page.rect.height * dpi / 72)
    if pixels > MAX_OCR_PIXELS:
        dpi = int(dpi * (MAX_OCR_PIXELS / pixels) ** 0.5)
    try:
        return page.get_textpage_ocr(flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_LIGATURES, language=OCR_LANG, dpi=max(dpi, 72), full=True)
    except Exception as exc:
        out.note("OCR failed on page {0}: {1}".format(page.number + 1, str(exc)[:120]))
        return None


def _pages(doc, out: Out, force_ocr: bool) -> None:
    import fitz

    count = min(doc.page_count, MAX_PAGES)
    if doc.page_count > MAX_PAGES:
        out.note("Only the first {0} of {1} pages were converted.".format(MAX_PAGES, doc.page_count))
    out.stats["pages"] = count
    ocr_ok = None
    ocr_used = 0
    scanned_skipped = 0
    pictures = 0
    per_page: list[tuple[list[_Line], list[tuple[object, str]]]] = []
    for pno in range(count):
        page = doc[pno]
        textpage = None
        quick = page.get_text("text").strip()
        if force_ocr or (len(quick) < 20 and page.get_images()):
            if ocr_ok is None:
                ocr_ok = _ocr_available()
            if ocr_ok and ocr_used < MAX_OCR_PAGES:
                textpage = _ocr_page(page, out)
                ocr_used += textpage is not None
            elif ocr_ok:
                scanned_skipped += 1
            elif not force_ocr:
                out.note("Some pages are scanned pictures of text. Reading them needs OCR, which is not installed "
                         "on this server, so their text is missing.")
        else:
            pictures += len(page.get_images())
        tables = [] if textpage is not None else _tables(page)
        lines = _lines(page, textpage, [t for t, _ in tables])
        per_page.append((lines, tables))
    if ocr_used:
        out.stats["ocrPages"] = ocr_used
        out.note("Text on {0} page(s) was read with OCR; check it for recognition mistakes.".format(ocr_used))
    if scanned_skipped:
        out.note("OCR is limited to {0} pages per file; {1} more scanned page(s) were skipped.".format(
            MAX_OCR_PAGES, scanned_skipped))
    if pictures:
        out.stats["picturesSkipped"] = pictures
        out.note("{0} picture(s) are not included; Markdown keeps the text.".format(pictures))
    _drop_running_lines(per_page, doc)
    _emit_pdf(per_page, out)


def _tables(page) -> list[tuple[object, str]]:
    import fitz

    found = []
    try:
        tabs = page.find_tables()
    except Exception:
        return found
    for tab in tabs.tables:
        try:
            rows = tab.extract()
        except Exception:
            continue
        cells = [[esc(" ".join((c or "").split())) for c in row] for row in rows]
        if len(cells) < 2 or max(len(r) for r in cells) < 2:
            continue
        md = table_md(cells)
        if md:
            found.append((fitz.Rect(tab.bbox), md))
    return found


def _span_segs(span: dict, links) -> list[Seg]:
    """A span as text pieces; where a link covers only part of it, only that
    part is linked (letters are matched one by one)."""
    import fitz

    font = span.get("font", "")
    flags = span.get("flags", 0)
    look = dict(
        bold=bool(flags & 16) or bool(_BOLD_NAME.search(font)),
        italic=bool(flags & 2) or bool(_ITALIC_NAME.search(font)),
        code=bool(flags & 8) or bool(_MONO.search(font)),
    )
    chars = span.get("chars")
    if chars is None:
        box = fitz.Rect(span["bbox"])
        return [Seg(span.get("text", ""), x0=box.x0, **look)]
    segs: list[Seg] = []
    for ch in chars:
        box = fitz.Rect(ch["bbox"])
        centre = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
        link = next((uri for rect, uri in links if rect.contains(centre)), None) if links else None
        if segs and segs[-1].link == link:
            segs[-1].text += ch["c"]
        else:
            segs.append(Seg(ch["c"], link=link, x0=box.x0, **look))
    return segs


def _lines(page, textpage, table_rects) -> list[_Line]:
    import fitz

    links = [(fitz.Rect(l["from"]), l.get("uri")) for l in page.get_links() if l.get("uri")]
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_LIGATURES & ~fitz.TEXT_PRESERVE_IMAGES
    try:
        data = page.get_text("rawdict", textpage=textpage, sort=True) if textpage is not None else \
            page.get_text("rawdict", sort=True, flags=flags)
    except Exception:
        return []
    dots = _bullet_art(page) if textpage is None else []
    lines: list[_Line] = []
    for bno, block in enumerate(data.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            direction = line.get("dir", (1, 0))
            if abs(direction[1]) > 0.2:                   # rotated text (margin labels)
                continue
            spans = line.get("spans", [])
            for span in spans:
                if "chars" in span:
                    span["text"] = "".join(ch["c"] for ch in span["chars"])
            spans = [sp for sp in spans if sp.get("text")]
            if not spans or not "".join(sp["text"] for sp in spans).strip():
                continue
            box = fitz.Rect(line["bbox"])
            centre = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
            if any(r.contains(centre) for r in table_rects):
                continue
            segs = [sg for sp in spans for sg in _span_segs(sp, links)]
            weights = Counter()
            for s in spans:
                weights[round(s.get("size", 0) * 2) / 2] += len(s["text"].strip())
            size = weights.most_common(1)[0][0] if weights else 0
            letters = [sg for sg in segs if sg.text.strip()]
            bold = bool(letters) and all(sg.bold for sg in letters)
            lines.append(_Line(page.number, bno, box.x0, box.y0, box.x1, box.y1, size, segs, bold, text_x=box.x0))
            if dots:
                for dot in dots:
                    if dot.x1 <= box.x0 + 1 and box.x0 - dot.x1 < 20 and box.y0 - 1 <= (dot.y0 + dot.y1) / 2 <= box.y1 + 1:
                        lines[-1].marker = "-"
                        lines[-1].text_x = box.x0
                        lines[-1].x0 = dot.x0
                        break
    lines = _join_same_baseline(lines)
    for ln in lines:
        _list_marker(ln)
    return lines


def _bullet_art(page):
    """Small filled shapes used as bullets (drawn, not typed)."""
    import fitz

    out = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return out
    if len(drawings) > 5000:
        return out
    for d in drawings:
        r = fitz.Rect(d.get("rect"))
        if d.get("fill") is not None and 1 <= r.width <= 7 and 1 <= r.height <= 7 and abs(r.width - r.height) < 1.5:
            out.append(r)
    return out


def _join_same_baseline(lines: list[_Line]) -> list[_Line]:
    """A one-line block on the same baseline to the right of another line (a
    date, a place, a page reference) joins that line, after a dash."""
    if not lines:
        return lines
    per_block = Counter(ln.block for ln in lines)
    attached: set[int] = set()
    for idx, ln in enumerate(lines):
        if per_block[ln.block] != 1:
            continue
        target = None
        for other_idx, other in enumerate(lines):
            if other_idx == idx or other_idx in attached or other.block == ln.block:
                continue
            if abs(other.y1 - ln.y1) < 2.5 and ln.x0 > other.x1 and (target is None or other.x1 > target[1].x1):
                target = (other_idx, other)
        if target is None:
            continue
        other = target[1]
        gap = ln.x0 - other.x1
        other.segs = other.segs + [Seg(" — " if gap > 3 * max(ln.size, 1) else " ")] + ln.segs
        other.x1 = ln.x1
        other.bold = other.bold and ln.bold
        other.closed = True
        attached.add(idx)
    return [ln for idx, ln in enumerate(lines) if idx not in attached]


def _list_marker(ln: _Line) -> None:
    if ln.marker:
        return
    first = ln.segs[0].text.lstrip() if ln.segs else ""
    joined = ln.text
    if first[:1] in BULLETS or (first[:1] in "-*+" and (len(first) == 1 or first[1:2] == " ")):
        if first[:1] in "–—-" and len(joined) > 1 and joined[1:2] != " " and len(ln.segs[0].text.strip()) > 1:
            return
        ln.marker = "-"
        _strip_prefix(ln, len(first[:1]))
        return
    m = _NUMBERED.match(joined)
    if m:
        token = m.group(1).strip("()").rstrip(".)")
        ln.marker = token + "." if token.isdigit() else "- (" + token + ")"
        _strip_prefix(ln, m.end())


def _strip_prefix(ln: _Line, count: int) -> None:
    """Remove the list marker (the first ``count`` visible characters)."""
    strip_segs(ln.segs, count)
    text_seg = next((sg for sg in ln.segs if sg.text.strip()), None)
    if text_seg is not None and text_seg.x0 is not None and text_seg.x0 > ln.x0 + 2:
        ln.text_x = text_seg.x0
    else:
        ln.text_x = ln.x0 + max(ln.size, 6) * 0.8


def _lstrip_segs(segs: list[Seg]) -> None:
    for seg in segs:
        stripped = seg.text.lstrip()
        if stripped:
            seg.text = stripped
            return
        seg.text = ""


def strip_segs(segs: list[Seg], count: int) -> None:
    """Drop leading blanks, then ``count`` characters, then blanks again."""
    _lstrip_segs(segs)
    remaining = count
    for seg in segs:
        if remaining <= 0:
            break
        take = min(len(seg.text), remaining)
        seg.text = seg.text[take:]
        remaining -= take
    _lstrip_segs(segs)


def _drop_running_lines(per_page, doc) -> None:
    """Headers and footers repeated on most pages (page numbers, titles)."""
    if len(per_page) < 3:
        return
    seen: Counter = Counter()
    for pno, (lines, _t) in enumerate(per_page):
        height = doc[pno].rect.height
        keys = {re.sub(r"\d+", "#", ln.text.lower()) for ln in lines
                if ln.y1 < height * 0.08 or ln.y0 > height * 0.92}
        seen.update(keys)
    running = {k for k, n in seen.items() if n >= max(3, len(per_page) // 2)}
    if not running:
        return
    for pno, (lines, _t) in enumerate(per_page):
        height = doc[pno].rect.height
        lines[:] = [ln for ln in lines if not ((ln.y1 < height * 0.08 or ln.y0 > height * 0.92)
                                               and re.sub(r"\d+", "#", ln.text.lower()) in running)]


def _emit_pdf(per_page, out: Out) -> None:
    every = [ln for lines, _ in per_page for ln in lines]
    if not every:
        for _lines, tables in per_page:
            for _rect, md in tables:
                out.add(md, "table")
                out.stats["tables"] += 1
        return
    sizes = Counter()
    bold_chars = total_chars = 0
    for ln in every:
        n = len(ln.text)
        sizes[ln.size] += n
        total_chars += n
        bold_chars += n if ln.bold else 0
    body = sizes.most_common(1)[0][0]
    big = sorted({s for s in sizes if s >= body * 1.15}, reverse=True)
    levels: dict[float, int] = {}
    for s in big:
        near = next((t for t in levels if abs(t - s) < 0.75), None)
        levels[s] = levels[near] if near is not None else min(len(set(levels.values())) + 1, 3)
    bold_level = min(len(set(levels.values())) + 1, 4)
    bold_headings = bold_chars < total_chars * 0.4

    def heading_level(ln: _Line) -> int | None:
        text = ln.text
        if ln.marker or not re.search(r"[^\W\d_]", text) or len(text) > 120:
            return None
        if ln.size in levels:
            return levels[ln.size]
        if bold_headings and ln.bold and len(text) <= 80 and not text.endswith((":", ",", ";", ".")):
            return bold_level if text.upper() == text else min(bold_level + 1, 5)
        return None

    current: dict | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        if current["kind"] == "h":
            current["segs"] = [Seg(sg.text, False, sg.italic, sg.strike, sg.code, sg.link) for sg in current["segs"]]
        text = inline(current["segs"])
        if text:
            if current["kind"] == "h":
                out.add(heading(current["level"], text), "h")
            elif current["kind"] == "li":
                indent = "  " * current["depth"]
                out.add(indent + current["marker"] + " " + guard_start(text), "li")
            else:
                out.add(guard_start(text), "p")
        current = None

    def join(segs: list[Seg], more: list[Seg]) -> list[Seg]:
        before = "".join(s.text for s in segs).rstrip()
        if before.endswith("-") and len(before) > 1 and before[-2].isalpha() and more and more[0].text[:1].islower():
            segs[-1].text = segs[-1].text.rstrip()
            return segs + more
        return segs + [Seg(" ")] + more

    list_xs: list[float] = []
    prev: _Line | None = None
    for lines, tables in per_page:
        pending = sorted(tables, key=lambda t: t[0].y0)
        ends = sorted(l.x1 for l in lines)
        right = ends[int(len(ends) * 0.9)] if ends else 0.0
        left = min((l.x0 for l in lines), default=0.0)
        short = max(40.0, (right - left) * 0.12)

        def ended(line: _Line | None) -> bool:
            """The line stops well short of the margin: its paragraph ends there."""
            return line is not None and (line.closed or (line.page == lines[0].page and line.x1 < right - short))

        for ln in lines:
            while pending and pending[0][0].y0 <= ln.y0:
                flush()
                out.add(pending.pop(0)[1], "table")
                out.stats["tables"] += 1
                prev = None
            level = heading_level(ln)
            gap = (ln.y0 - prev.y1) if prev is not None and prev.page == ln.page else 0.0
            if level is not None:
                if current and current["kind"] == "h" and current["level"] == level and prev is not None \
                        and 0 <= gap < ln.height * 0.8:
                    current["segs"] = join(current["segs"], ln.segs)
                else:
                    flush()
                    current = {"kind": "h", "level": level, "segs": list(ln.segs)}
            elif ln.marker:
                flush()
                xs = [x for x in list_xs if abs(x - ln.x0) < 4]
                if not xs:
                    list_xs.append(ln.x0)
                    list_xs.sort()
                left = [x for x in list_xs if x < ln.x0 - 4]
                depth = min(len(left), 3) if left and ln.x0 - min(list_xs) > 6 else 0
                current = {"kind": "li", "marker": ln.marker, "depth": depth, "segs": list(ln.segs),
                           "x": ln.text_x}
            else:
                continues = False
                if current is not None and prev is not None and current["kind"] in ("li", "p"):
                    close = (gap < ln.height * 0.9) if prev.page == ln.page else True
                    if current["kind"] == "li":
                        continues = close and ln.x0 >= current["x"] - 3 and not ended(prev)
                    else:
                        continues = close and not ended(prev) and (
                            ln.block == prev.block or abs(ln.x0 - current["x"]) < 15 or prev.page != ln.page)
                if prev is not None and prev.page != ln.page and current is not None:
                    ending = "".join(s.text for s in current["segs"]).rstrip()
                    continues = continues and not ending.endswith((".", "!", "?", ":"))
                if continues:
                    current["segs"] = join(current["segs"], ln.segs)
                else:
                    flush()
                    current = {"kind": "p", "segs": list(ln.segs), "x": ln.x0}
            prev = ln
        if pending:
            flush()
            for _rect, md in pending:
                out.add(md, "table")
                out.stats["tables"] += 1
    flush()


# --------------------------------------------------------------------------- #
# Word (.docx)
# --------------------------------------------------------------------------- #
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"


def _on(el) -> bool:
    if el is None:
        return False
    return (el.get(W + "val") or "true").lower() not in ("0", "false", "off", "none")


def _rels(zf, path: str) -> dict[str, str]:
    root = _read_xml(zf, path)
    if root is None:
        return {}
    return {r.get("Id"): r.get("Target") or "" for r in root.iter(REL + "Relationship")
            if (r.get("TargetMode") or "").lower() == "external"}


class _Docx:
    def __init__(self, zf: zipfile.ZipFile, out: Out) -> None:
        self.zf, self.out = zf, out
        self.links = _rels(zf, "word/_rels/document.xml.rels")
        self.styles: dict[str, dict] = {}
        self.numbering: dict[str, dict[str, tuple[str, str]]] = {}
        self.default_size = 11.0
        self._read_styles()
        self._read_numbering()
        self.pictures = 0
        self.has_heading_styles = False

    def _read_styles(self) -> None:
        root = _read_xml(self.zf, "word/styles.xml")
        if root is None:
            return
        sz = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr/{W}sz")
        if sz is not None and (sz.get(W + "val") or "").isdigit():
            self.default_size = int(sz.get(W + "val")) / 2
        for st in root.iter(W + "style"):
            sid = st.get(W + "styleId") or ""
            name = st.find(W + "name")
            ppr = st.find(W + "pPr")
            rpr = st.find(W + "rPr")
            num = ppr.find(W + "numPr") if ppr is not None else None
            outline = ppr.find(W + "outlineLvl") if ppr is not None else None
            based = st.find(W + "basedOn")
            self.styles[sid] = {
                "name": (name.get(W + "val") if name is not None else sid).lower(),
                "based": based.get(W + "val") if based is not None else None,
                "num": (num.find(W + "numId").get(W + "val") if num is not None and num.find(W + "numId") is not None else None,
                        num.find(W + "ilvl").get(W + "val") if num is not None and num.find(W + "ilvl") is not None else "0"),
                "outline": int(outline.get(W + "val")) if outline is not None and (outline.get(W + "val") or "").isdigit() else None,
                "bold": _on(rpr.find(W + "b")) if rpr is not None and rpr.find(W + "b") is not None else None,
                "italic": _on(rpr.find(W + "i")) if rpr is not None and rpr.find(W + "i") is not None else None,
            }

    def _style(self, sid: str | None, key: str):
        seen = 0
        while sid and sid in self.styles and seen < 20:
            value = self.styles[sid].get(key)
            if value not in (None, (None, "0")):
                return value
            sid = self.styles[sid]["based"]
            seen += 1
        return None

    def _read_numbering(self) -> None:
        root = _read_xml(self.zf, "word/numbering.xml")
        if root is None:
            return
        abstract = {}
        for a in root.iter(W + "abstractNum"):
            levels = {}
            for lvl in a.iter(W + "lvl"):
                fmt = lvl.find(W + "numFmt")
                text = lvl.find(W + "lvlText")
                levels[lvl.get(W + "ilvl") or "0"] = ((fmt.get(W + "val") if fmt is not None else "decimal"),
                                                     (text.get(W + "val") if text is not None else ""))
            abstract[a.get(W + "abstractNumId")] = levels
        for num in root.iter(W + "num"):
            aid = num.find(W + "abstractNumId")
            self.numbering[num.get(W + "numId")] = dict(abstract.get(aid.get(W + "val") if aid is not None else "", {}))

    # ---- content
    def body(self) -> None:
        root = _read_xml(self.zf, "word/document.xml")
        body = root.find(W + "body") if root is not None else None
        if body is None:
            raise Problem("The Word document has no body.")
        self.has_heading_styles = any(
            "heading" in (self.styles.get(p.get(W + "val") or "", {}).get("name", "")) or
            (self.styles.get(p.get(W + "val") or "", {}).get("name", "") == "title")
            for p in body.iter(W + "pStyle"))
        sizes = Counter()
        for r in body.iter(W + "r"):
            sz = r.find(f"{W}rPr/{W}sz")
            size = int(sz.get(W + "val")) / 2 if sz is not None and (sz.get(W + "val") or "").isdigit() else self.default_size
            sizes[size] += sum(len(t.text or "") for t in r.iter(W + "t"))
        self.body_size = sizes.most_common(1)[0][0] if sizes else self.default_size
        big = sorted({s for s in sizes if s >= self.body_size * 1.25 and sizes[s] < sum(sizes.values()) * 0.3}, reverse=True)
        self.size_levels = {s: min(i + 1, 3) for i, s in enumerate(big)}
        self.blocks(body)
        if self.pictures:
            self.out.stats["picturesSkipped"] = self.pictures
            self.out.note("{0} picture(s) are not included; Markdown keeps the text.".format(self.pictures))

    def blocks(self, parent) -> None:
        for el in parent:
            tag = el.tag
            if tag == W + "p":
                self.paragraph(el)
            elif tag == W + "tbl":
                self.table(el)
            elif tag in (W + "sdt",):
                content = el.find(W + "sdtContent")
                if content is not None:
                    self.blocks(content)
            elif tag in (W + "customXml", W + "ins"):
                self.blocks(el)
            elif tag == MC + "AlternateContent":
                choice = el.find(MC + "Choice")
                if choice is not None:
                    self.blocks(choice)

    def runs(self, parent, segs: list[Seg], link: str | None = None, boxes: list | None = None) -> None:
        for el in parent:
            tag = el.tag
            if tag == W + "r":
                self.run(el, segs, link, boxes)
            elif tag == W + "hyperlink":
                target = self.links.get(el.get(R_ID) or "")
                self.runs(el, segs, target or link, boxes)
            elif tag in (W + "ins", W + "smartTag", W + "customXml", W + "fldSimple", W + "sdtContent"):
                self.runs(el, segs, link, boxes)
            elif tag == W + "sdt":
                content = el.find(W + "sdtContent")
                if content is not None:
                    self.runs(content, segs, link, boxes)
            elif tag == MC + "AlternateContent":
                choice = el.find(MC + "Choice")
                if choice is not None:
                    self.runs(choice, segs, link, boxes)

    def run(self, r, segs: list[Seg], link: str | None, boxes: list | None) -> None:
        rpr = r.find(W + "rPr")
        style = rpr.find(W + "rStyle").get(W + "val") if rpr is not None and rpr.find(W + "rStyle") is not None else ""
        bold = _on(rpr.find(W + "b")) if rpr is not None and rpr.find(W + "b") is not None else style.lower() in ("strong",)
        italic = _on(rpr.find(W + "i")) if rpr is not None and rpr.find(W + "i") is not None else style.lower() in ("emphasis",)
        strike = rpr is not None and (_on(rpr.find(W + "strike")) or _on(rpr.find(W + "dstrike")))
        fonts = rpr.find(W + "rFonts") if rpr is not None else None
        family = (fonts.get(W + "ascii") or "") if fonts is not None else ""
        code = bool(_MONO.search(family))
        for el in r:
            tag = el.tag
            if tag == W + "t":
                segs.append(Seg(el.text or "", bold, italic, strike, code, link))
            elif tag in (W + "tab", W + "ptab"):
                segs.append(Seg("\t"))
            elif tag in (W + "br", W + "cr"):
                if (el.get(W + "type") or "") != "page":
                    segs.append(Seg("\n"))
            elif tag in (W + "noBreakHyphen",):
                segs.append(Seg("-", bold, italic, strike, code, link))
            elif tag in (W + "drawing", W + "pict", MC + "AlternateContent"):
                found = [b for b in el.iter(W + "txbxContent")]
                if el.tag == MC + "AlternateContent":
                    choice = el.find(MC + "Choice")
                    found = list(choice.iter(W + "txbxContent")) if choice is not None else []
                if found and boxes is not None:
                    boxes.extend(found)
                elif not found:
                    self.pictures += 1

    def paragraph(self, p, as_cell: bool = False) -> str | None:
        ppr = p.find(W + "pPr")
        sid = ""
        if ppr is not None and ppr.find(W + "pStyle") is not None:
            sid = ppr.find(W + "pStyle").get(W + "val") or ""
        segs: list[Seg] = []
        boxes: list = []
        self.runs(p, segs, None, boxes)
        if as_cell:
            return self._inline_with_breaks(segs)
        # A typed bullet: "•" and a tab (the PDF -> Word export's older style).
        marker = None
        first = "".join(s.text for s in segs[:2]).lstrip()
        if first[:1] in BULLETS and (first[1:2] in ("\t", " ") or len(first) == 1):
            marker = "-"
            strip_segs(segs, 1)
        level = None
        name = self.styles.get(sid, {}).get("name", "")
        m = re.match(r"heading\s*(\d)", name)
        if m:
            level = int(m.group(1))
        elif name == "title":
            level = 1
        elif name == "subtitle":
            level = 2
        else:
            outline = ppr.find(W + "outlineLvl") if ppr is not None else None
            value = outline.get(W + "val") if outline is not None else None
            if value is None:
                styled = self._style(sid, "outline")
                value = str(styled) if styled is not None else None
            if value is not None and value.isdigit() and int(value) < 9:
                level = int(value) + 1
        num_id, ilvl = None, "0"
        num = ppr.find(W + "numPr") if ppr is not None else None
        if num is not None and num.find(W + "numId") is not None:
            num_id = num.find(W + "numId").get(W + "val")
            ilvl = num.find(W + "ilvl").get(W + "val") if num.find(W + "ilvl") is not None else "0"
        elif sid:
            styled = self._style(sid, "num")
            if styled:
                num_id, ilvl = styled
        text = self._inline_with_breaks(segs)
        if num_id not in (None, "0") and level is None:
            fmt = self.numbering.get(num_id, {}).get(ilvl or "0", ("bullet", ""))[0]
            marker = "-" if fmt in ("bullet", "none") else "1."
        elif marker is None and level is None and re.match(r"list (bullet|number)", name):
            marker = "-" if "bullet" in name else "1."
        depth = int(ilvl) if (ilvl or "0").isdigit() else 0
        if text:
            if level is None and marker is None and not self.has_heading_styles:
                level = self._guess_heading(p, segs, text)
            if level is not None:
                self.out.add(heading(level, text), "h")
            elif marker:
                self.out.add("  " * min(depth, 5) * (2 if marker == "1." else 1) + marker + " " + guard_start(text), "li")
            else:
                self.out.add(guard_start(text), "p")
        for box in boxes:
            self.blocks(box)
        return None

    def _guess_heading(self, p, segs: list[Seg], text: str) -> int | None:
        letters = [s for s in segs if s.text.strip()]
        if not letters or len(text) > 100 or not re.search(r"[^\W\d_]", text):
            return None
        sizes = []
        for r in p.iter(W + "r"):
            sz = r.find(f"{W}rPr/{W}sz")
            if sz is not None and (sz.get(W + "val") or "").isdigit() and "".join(t.text or "" for t in r.iter(W + "t")).strip():
                sizes.append(int(sz.get(W + "val")) / 2)
        size = max(sizes) if sizes else self.body_size
        for big, level in self.size_levels.items():
            if abs(size - big) < 0.6:
                return level
        plain = "".join(s.text for s in letters).strip()
        if all(s.bold for s in letters) and len(plain) <= 80 and not plain.endswith((":", ",", ";", ".")):
            base = len(set(self.size_levels.values())) + 1
            return min(base if plain.upper() == plain else base + 1, 5)
        return None

    @staticmethod
    def _inline_with_breaks(segs: list[Seg]) -> str:
        parts, current = [], []
        for seg in segs:
            if seg.text == "\n":
                parts.append(current)
                current = []
            else:
                if seg.text == "\t":
                    seg = Seg(" ")
                current.append(seg)
        parts.append(current)
        lines = [inline(part) for part in parts]
        return "\\\n".join(l for l in lines if l)

    def table(self, tbl) -> None:
        rows = []
        for tr in tbl.findall(W + "tr"):
            row = []
            for tc in tr.findall(W + "tc"):
                tcpr = tc.find(W + "tcPr")
                merged = tcpr is not None and tcpr.find(W + "vMerge") is not None and \
                    (tcpr.find(W + "vMerge").get(W + "val") or "continue") == "continue"
                texts = []
                if not merged:
                    for p in tc.iter(W + "p"):
                        t = self.paragraph(p, as_cell=True)
                        if t:
                            texts.append(t.replace("\\\n", " "))
                row.append(" ".join(texts))
                span = tcpr.find(W + "gridSpan") if tcpr is not None else None
                if span is not None and (span.get(W + "val") or "").isdigit():
                    row.extend([""] * (min(int(span.get(W + "val")), MAX_COLS) - 1))
            rows.append(row[:MAX_COLS])
        md = table_md(rows)
        if md:
            self.out.add(md, "table")
            self.out.stats["tables"] += 1


def _docx(data: bytes, out: Out, **_) -> None:
    zf = _open_zip(data)
    _guard_ooxml(zf)
    if any(n.lower().endswith("vbaproject.bin") for n in zf.namelist()):
        out.note("The document contains macros; they were not run or read.")
    _Docx(zf, out).body()


# --------------------------------------------------------------------------- #
# Excel (.xlsx), CSV / TSV
# --------------------------------------------------------------------------- #
def _sheet_rows(rows_iter, out: Out, label: str) -> list[list[str]]:
    rows: list[list[str]] = []
    more = False
    for no, row in enumerate(rows_iter):
        if no >= MAX_ROWS:
            more = True
            break
        rows.append([esc(cell_text(v)) for v in list(row)[:MAX_COLS]])
    while rows and not any(rows[-1]):
        rows.pop()
    if more:
        out.note("{0}: only the first {1:,} rows were converted.".format(label, MAX_ROWS))
    return rows


def _xlsx(data: bytes, out: Out, **_) -> None:
    zf = _open_zip(data)
    _guard_ooxml(zf)
    if any(n.lower().endswith("vbaproject.bin") for n in zf.namelist()):
        out.note("The workbook contains macros; they were not run or read.")
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except Exception as exc:
        raise Problem("The workbook could not be read.") from exc
    sheets = wb.worksheets[:MAX_SHEETS]
    if len(wb.worksheets) > MAX_SHEETS:
        out.note("Only the first {0} sheets were converted.".format(MAX_SHEETS))
    for ws in sheets:
        try:
            rows = _sheet_rows(ws.iter_rows(values_only=True), out, ws.title)
        except Exception:
            out.note("Sheet “{0}” could not be read.".format(ws.title))
            continue
        hidden = getattr(ws, "sheet_state", "visible") != "visible"
        if len(sheets) > 1 or hidden:
            out.add(heading(2, esc(ws.title) + (" (hidden)" if hidden else "")), "h")
        md = table_md(rows)
        if md:
            out.add(md, "table")
            out.stats["tables"] += 1
        else:
            out.add("*(empty sheet)*")
    out.stats["sheets"] = len(sheets)
    wb.close()


def _csv(data: bytes, out: Out, kind: str, **_) -> None:
    text = _decode(data) or ""
    sample = text[:20000]
    delimiter = "\t" if kind == "tsv" else ","
    if kind == "csv":
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            pass
    csv.field_size_limit(1_000_000)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = _sheet_rows(reader, out, "The table")
    md = table_md(rows)
    if md:
        out.add(md, "table")
        out.stats["tables"] = 1


# --------------------------------------------------------------------------- #
# PowerPoint (.pptx)
# --------------------------------------------------------------------------- #
def _pptx(data: bytes, out: Out, **_) -> None:
    zf = _open_zip(data)
    _guard_ooxml(zf)
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:
        raise Problem("The presentation could not be read.") from exc
    slides = list(prs.slides)[:MAX_SLIDES]
    if len(prs.slides) > MAX_SLIDES:
        out.note("Only the first {0} slides were converted.".format(MAX_SLIDES))
    pictures = 0

    def runs_of(paragraph) -> list[Seg]:
        segs = []
        for run in paragraph.runs:
            font = run.font
            link = None
            try:
                link = run.hyperlink.address
            except Exception:
                pass
            segs.append(Seg(run.text or "", bool(font.bold), bool(font.italic), False,
                            bool(font.name and _MONO.search(font.name)), link))
        return segs

    def shapes_in(shapes):
        items = []
        for shape in shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                items.extend(shapes_in(shape.shapes))
            else:
                items.append(shape)
        return items

    for no, slide in enumerate(slides, 1):
        title_shape = slide.shapes.title
        title = title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
        out.add(heading(2, "Slide {0}".format(no) + (": " + esc(" ".join(title.split())) if title else "")), "h")
        shapes = shapes_in(slide.shapes)
        shapes.sort(key=lambda s: ((s.top or 0) // 20000, s.left or 0))
        for shape in shapes:
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                pictures += 1
                continue
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[inline([Seg(" ".join(cell.text.split()))]) for cell in row.cells][:MAX_COLS]
                        for row in list(shape.table.rows)[:MAX_ROWS]]
                md = table_md(rows)
                if md:
                    out.add(md, "table")
                    out.stats["tables"] += 1
                continue
            if getattr(shape, "has_chart", False) and shape.has_chart:
                out.note("Charts are not included; their data stays in the presentation.")
                continue
            if not shape.has_text_frame:
                continue
            bullets = False
            if shape.is_placeholder:
                try:
                    bullets = shape.placeholder_format.type in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT)
                except Exception:
                    bullets = False
            for paragraph in shape.text_frame.paragraphs:
                text = inline(runs_of(paragraph))
                if not text:
                    continue
                if bullets or paragraph.level > 0:
                    out.add("  " * min(paragraph.level, 5) + "- " + guard_start(text), "li")
                else:
                    out.add(guard_start(text), "p")
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip() if slide.notes_slide.notes_text_frame else ""
            if notes:
                lines = ["> **Notes:**"] + ["> " + esc(line.strip()) if line.strip() else ">" for line in notes.splitlines()]
                out.add("\n".join(lines), "quote")
    out.stats["slides"] = len(slides)
    if pictures:
        out.stats["picturesSkipped"] = pictures
        out.note("{0} picture(s) are not included; Markdown keeps the text.".format(pictures))


# --------------------------------------------------------------------------- #
# OpenDocument (.odt, .ods, .odp)
# --------------------------------------------------------------------------- #
ODF = {
    "text": "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}",
    "table": "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}",
    "office": "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}",
    "style": "{urn:oasis:names:tc:opendocument:xmlns:style:1.0}",
    "fo": "{urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0}",
    "draw": "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}",
    "xlink": "{http://www.w3.org/1999/xlink}",
}
T, TB, OF, ST, FO, DR, XL = (ODF[k] for k in ("text", "table", "office", "style", "fo", "draw", "xlink"))


class _Odf:
    def __init__(self, root, out: Out) -> None:
        self.out = out
        self.looks: dict[str, tuple[bool, bool]] = {}
        for st in root.iter(ST + "style"):
            props = st.find(ST + "text-properties")
            if props is not None:
                self.looks[st.get(ST + "name") or ""] = (
                    (props.get(FO + "font-weight") or "") == "bold",
                    (props.get(FO + "font-style") or "") == "italic",
                )

    def segs(self, el, bold=False, italic=False, link=None) -> list[Seg]:
        out: list[Seg] = []
        if el.text:
            out.append(Seg(el.text, bold, italic, link=link))
        for child in el:
            tag = child.tag
            if tag == T + "span":
                b, i = self.looks.get(child.get(T + "style-name") or "", (False, False))
                out += self.segs(child, bold or b, italic or i, link)
            elif tag == T + "a":
                out += self.segs(child, bold, italic, child.get(XL + "href"))
            elif tag == T + "s":
                count = child.get(T + "c") or "1"
                out.append(Seg(" " * min(int(count) if count.isdigit() else 1, 10)))
            elif tag in (T + "tab",):
                out.append(Seg(" "))
            elif tag == T + "line-break":
                out.append(Seg("\n"))
            elif tag in (T + "note", T + "soft-page-break", T + "bookmark", T + "bookmark-start", T + "bookmark-end"):
                pass
            else:
                out += self.segs(child, bold, italic, link)
            if child.tail:
                out.append(Seg(child.tail, bold, italic, link=link))
        return out

    def text_of(self, el) -> str:
        return _Docx._inline_with_breaks(self.segs(el))

    def blocks(self, parent, depth: int = 0) -> None:
        for el in parent:
            tag = el.tag
            if tag == T + "h":
                level = el.get(T + "outline-level") or "1"
                text = self.text_of(el)
                if text:
                    self.out.add(heading(int(level) if level.isdigit() else 1, text), "h")
            elif tag == T + "p":
                text = self.text_of(el)
                if text:
                    self.out.add(guard_start(text), "p")
                for frame in el.iter(DR + "text-box"):
                    self.blocks(frame, depth)
            elif tag == T + "list":
                self.list(el, depth)
            elif tag == TB + "table":
                self.table(el)
            elif tag in (T + "section", OF + "text", DR + "frame", DR + "text-box", T + "index-body"):
                self.blocks(el, depth)

    def list(self, lst, depth: int) -> None:
        for item in lst:
            if item.tag not in (T + "list-item", T + "list-header"):
                continue
            first = True
            for child in item:
                if child.tag in (T + "p", T + "h"):
                    text = self.text_of(child)
                    if text:
                        prefix = "  " * min(depth, 5) + ("- " if first else "  ")
                        self.out.add(prefix + guard_start(text), "li")
                        first = False
                elif child.tag == T + "list":
                    self.list(child, depth + 1)

    def table(self, tbl, name: str | None = None) -> None:
        rows: list[list[str]] = []
        for row in tbl.iter(TB + "table-row"):
            repeat = row.get(TB + "number-rows-repeated") or "1"
            cells: list[str] = []
            for cell in row:
                if cell.tag not in (TB + "table-cell", TB + "covered-table-cell"):
                    continue
                text = " ".join(self.text_of(p).replace("\\\n", " ") for p in cell.findall(T + "p"))
                times = cell.get(TB + "number-columns-repeated") or "1"
                cells.extend([text] * min(int(times) if times.isdigit() else 1, MAX_COLS))
                if len(cells) >= MAX_COLS:
                    break
            for _ in range(min(int(repeat) if repeat.isdigit() else 1, 50)):
                rows.append(cells[:MAX_COLS])
                if len(rows) >= MAX_ROWS:
                    break
            if len(rows) >= MAX_ROWS:
                self.out.note("{0}: only the first {1:,} rows were converted.".format(name or "A table", MAX_ROWS))
                break
        while rows and not any(rows[-1]):
            rows.pop()
        md = table_md(rows)
        if md:
            self.out.add(md, "table")
            self.out.stats["tables"] += 1


def _odf(data: bytes, out: Out, kind: str, **_) -> None:
    zf = _open_zip(data)
    root = _read_xml(zf, "content.xml")
    if root is None:
        raise Problem("The OpenDocument file has no content.")
    reader = _Odf(root, out)
    body = root.find(OF + "body")
    if body is None:
        return
    if kind == "odt":
        text = body.find(OF + "text")
        reader.blocks(text if text is not None else body)
    elif kind == "ods":
        sheets = list(body.iter(TB + "table"))[:MAX_SHEETS]
        for sheet in sheets:
            if len(sheets) > 1:
                out.add(heading(2, esc(sheet.get(TB + "name") or "Sheet")), "h")
            reader.table(sheet, sheet.get(TB + "name"))
        out.stats["sheets"] = len(sheets)
    else:
        for no, page in enumerate(list(body.iter(DR + "page"))[:MAX_SLIDES], 1):
            out.add(heading(2, "Slide {0}".format(no)), "h")
            for frame in page.iter(DR + "text-box"):
                reader.blocks(frame)
            out.stats["slides"] = no


# --------------------------------------------------------------------------- #
# HTML and EPUB
# --------------------------------------------------------------------------- #
_SKIP_TAGS = {"script", "style", "noscript", "template", "iframe", "object", "embed", "svg", "math", "head",
              "button", "select", "option", "input", "textarea", "form", "nav", "canvas", "video", "audio", "map"}
_BLOCK_TAGS = {"p", "div", "section", "article", "main", "header", "footer", "aside", "figure", "figcaption",
               "address", "details", "summary", "dl", "dt", "dd", "center", "body", "html"}


class _Html:
    def __init__(self, out: Out) -> None:
        self.out = out
        self.pictures = 0

    def segs(self, el, bold=False, italic=False, strike=False, code=False, link=None) -> list[Seg]:
        out: list[Seg] = []
        tag = el.tag.lower() if isinstance(el.tag, str) else ""
        if tag in _SKIP_TAGS:
            return out
        if el.text:
            out.append(Seg(el.text, bold, italic, strike, code, link))
        for child in el:
            ctag = child.tag.lower() if isinstance(child.tag, str) else ""
            if ctag in _SKIP_TAGS:
                pass
            elif ctag == "br":
                out.append(Seg("\n"))
            elif ctag == "img":
                self.pictures += 1
                alt = (child.get("alt") or "").strip()
                if alt:
                    out.append(Seg("[" + alt + "]", italic=True))
            elif ctag in ("b", "strong"):
                out += self.segs(child, True, italic, strike, code, link)
            elif ctag in ("i", "em", "cite", "dfn"):
                out += self.segs(child, bold, True, strike, code, link)
            elif ctag in ("s", "del", "strike"):
                out += self.segs(child, bold, italic, True, code, link)
            elif ctag in ("code", "kbd", "samp", "tt"):
                out += self.segs(child, bold, italic, strike, True, link)
            elif ctag == "a":
                out += self.segs(child, bold, italic, strike, code, child.get("href"))
            else:
                out += self.segs(child, bold, italic, strike, code, link)
            if child.tail:
                out.append(Seg(child.tail, bold, italic, strike, code, link))
        return out

    def text(self, el) -> str:
        segs = self.segs(el)
        for s in segs:
            if s.text != "\n":
                s.text = re.sub(r"\s+", " ", s.text)
        return _Docx._inline_with_breaks(segs)

    def blocks(self, el, depth: int = 0, quote: bool = False) -> None:
        inline_run: list = []

        def flush_inline():
            if not inline_run:
                return
            holder = _holder(inline_run)
            text = self.text(holder)
            if text:
                self.emit(guard_start(text), "p", quote)
            inline_run.clear()

        if el.text and el.text.strip():
            inline_run.append(el.text)
        for child in el:
            tag = child.tag.lower() if isinstance(child.tag, str) else ""
            if tag in _SKIP_TAGS or not tag:
                if child.tail and child.tail.strip():
                    inline_run.append(child.tail)
                continue
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                flush_inline()
                text = self.text(child).replace("\\\n", " ")
                if text:
                    self.emit(heading(int(tag[1]), text), "h", quote)
            elif tag in ("ul", "ol"):
                flush_inline()
                self.list(child, depth, tag == "ol", quote)
            elif tag == "pre":
                flush_inline()
                self.emit(fence(child.text_content()), "code", quote)
            elif tag == "blockquote":
                flush_inline()
                self.blocks(child, depth, True)
            elif tag == "table":
                flush_inline()
                self.table(child)
            elif tag == "hr":
                flush_inline()
                self.emit("---", "hr", quote)
            elif tag in _BLOCK_TAGS or tag == "li":
                flush_inline()
                self.blocks(child, depth, quote)
            else:
                inline_run.append(child)
                if child.tail:
                    inline_run.append(child.tail)
                continue
            if child.tail and child.tail.strip():
                inline_run.append(child.tail)
        flush_inline()

    def emit(self, text: str, kind: str, quote: bool) -> None:
        if quote:
            text = "\n".join("> " + line if line else ">" for line in text.split("\n"))
        self.out.add(text, kind)

    def list(self, lst, depth: int, ordered: bool, quote: bool) -> None:
        number = 1
        for item in lst:
            if not isinstance(item.tag, str) or item.tag.lower() != "li":
                continue
            nested = [c for c in item if isinstance(c.tag, str) and c.tag.lower() in ("ul", "ol")]
            for c in nested:
                item.remove(c)
            text = self.text(item).replace("\\\n", " ")
            marker = "{0}.".format(number) if ordered else "-"
            if text:
                self.emit("   " * min(depth, 5) + marker + " " + guard_start(text), "li", quote)
            number += 1
            for c in nested:
                self.list(c, depth + 1, c.tag.lower() == "ol", quote)

    def table(self, tbl) -> None:
        rows = []
        for tr in tbl.iter("tr"):
            row = []
            for cell in tr:
                if not isinstance(cell.tag, str) or cell.tag.lower() not in ("td", "th"):
                    continue
                row.append(self.text(cell).replace("\\\n", " "))
                span = cell.get("colspan") or "1"
                row.extend([""] * (min(int(span), MAX_COLS) - 1 if span.isdigit() and int(span) > 1 else 0))
            rows.append(row[:MAX_COLS])
            if len(rows) >= MAX_ROWS:
                break
        md = table_md(rows)
        if md:
            self.out.add(md, "table")
            self.out.stats["tables"] += 1


def _holder(items):
    from lxml import html as lhtml

    holder = lhtml.Element("span")
    last = None
    for item in items:
        if isinstance(item, str):
            if last is None:
                holder.text = (holder.text or "") + item
            else:
                last.tail = (last.tail or "") + item
        else:
            import copy

            clone = copy.deepcopy(item)
            clone.tail = None
            holder.append(clone)
            last = clone
    return holder


def _html_root(text: str):
    from lxml import html as lhtml

    parser = lhtml.HTMLParser(no_network=True, remove_comments=True, remove_pis=True, recover=True,
                              huge_tree=False, default_doctype=False)
    text = re.sub(r"<!DOCTYPE[^>]*>", "", text[: MAX_INPUT], count=1, flags=re.I)
    if re.search(r"<!ENTITY", text[:65536], re.I):
        raise Problem("The file contains XML declarations that are not allowed (they can be used for attacks).")
    try:
        return lhtml.document_fromstring(text, parser=parser)
    except Exception as exc:
        raise Problem("The HTML could not be read.") from exc


def _html_into(text: str, out: Out) -> None:
    root = _html_root(text)
    reader = _Html(out)
    body = root.find("body")
    reader.blocks(body if body is not None else root)
    if reader.pictures:
        out.stats["picturesSkipped"] = out.stats.get("picturesSkipped", 0) + reader.pictures
        out.note("Pictures are not included (their descriptions are kept where present).")


def _html_file(data: bytes, out: Out, **_) -> None:
    _html_into(_decode(data) or "", out)


def _epub(data: bytes, out: Out, **_) -> None:
    zf = _open_zip(data)
    container = _read_xml(zf, "META-INF/container.xml")
    if container is None:
        raise Problem("The EPUB has no table of contents.")
    rootfile = next((el.get("full-path") for el in container.iter() if el.tag.endswith("rootfile")), None)
    opf = _read_xml(zf, rootfile) if rootfile else None
    if opf is None:
        raise Problem("The EPUB's package file is missing.")
    base = PurePosixPath(rootfile).parent
    manifest = {el.get("id"): (el.get("href") or "", el.get("media-type") or "") for el in opf.iter()
                if isinstance(el.tag, str) and el.tag.endswith("item")}
    spine = [el.get("idref") for el in opf.iter() if isinstance(el.tag, str) and el.tag.endswith("itemref")]
    title = next((el.text for el in opf.iter() if isinstance(el.tag, str) and el.tag.endswith("}title") and el.text), None)
    if title:
        out.add(heading(1, esc(title.strip())), "h")
    chapters = 0
    for idref in spine[:MAX_CHAPTERS]:
        href, mime = manifest.get(idref, ("", ""))
        if "html" not in mime and not href.lower().endswith((".html", ".xhtml", ".htm")):
            continue
        path = str((base / href).as_posix()).lstrip("/")
        path = re.sub(r"[^/]+/\.\./", "", path)
        try:
            raw = zf.read(path)
        except KeyError:
            continue
        _html_into(raw.decode("utf-8", "replace"), out)
        chapters += 1
    if len(spine) > MAX_CHAPTERS:
        out.note("Only the first {0} chapters were converted.".format(MAX_CHAPTERS))
    out.stats["chapters"] = chapters


# --------------------------------------------------------------------------- #
# RTF, text, Markdown, code
# --------------------------------------------------------------------------- #
_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer", "headerl",
             "headerr", "footerl", "footerr", "listtable", "listoverridetable", "rsidtbl", "generator",
             "xmlnstbl", "themedata", "colorschememapping", "latentstyles", "datastore", "mmathPr"}


def _rtf(data: bytes, out: Out, **_) -> None:
    text = data.decode("latin-1")
    result: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip, uc, pending_skip = False, 1, 0
    i, n = 0, len(text)
    token = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|([^\\{}\r\n]+)|[\r\n]+", re.S)
    for m in token.finditer(text):
        word, arg, hexa, sym, brace, chunk = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            continue
        if brace == "}":
            skip, uc = stack.pop() if stack else (False, 1)
            continue
        if pending_skip and (chunk or hexa):
            if chunk:
                take = min(pending_skip, len(chunk))
                chunk = chunk[take:]
                pending_skip -= take
            else:
                pending_skip -= 1
                continue
        if skip:
            continue
        if word:
            if word in _RTF_SKIP:
                skip = True
            elif word in ("par", "line", "sect", "row"):
                result.append("\n")
            elif word in ("tab", "cell"):
                result.append(" ")
            elif word == "uc":
                uc = int(arg or 1)
            elif word == "u" and arg:
                code = int(arg)
                result.append(chr(code + 65536 if code < 0 else code))
                pending_skip = uc
            elif word in ("emdash",):
                result.append("—")
            elif word in ("endash",):
                result.append("–")
            elif word in ("bullet",):
                result.append("•")
        elif hexa:
            result.append(bytes([int(hexa, 16)]).decode("cp1252", "replace"))
        elif sym:
            if sym == "*":
                skip = True
            elif sym in "\\{}":
                result.append(sym)
            elif sym == "~":
                result.append(" ")
        elif chunk:
            result.append(chunk)
    _paragraphs("".join(result), out)


def _paragraphs(text: str, out: Out) -> None:
    for para in re.split(r"\n\s*\n|\n", text):
        para = " ".join(para.split())
        if not para:
            continue
        if para[:1] in BULLETS:
            out.add("- " + guard_start(esc(para[1:].strip())), "li")
        else:
            out.add(guard_start(esc(para)), "p")


def _text(data: bytes, out: Out, **_) -> None:
    text = (_decode(data) or "").replace("\r\n", "\n").replace("\r", "\n")
    for para in re.split(r"\n\s*\n", text):
        lines = [l.rstrip() for l in para.split("\n") if l.strip()]
        if not lines:
            continue
        out.add("\\\n".join(guard_start(esc(l.strip())) for l in lines))


def _markdown(data: bytes, out: Out, **_) -> None:
    text = (_decode(data) or "").replace("\r\n", "\n").replace("\r", "\n")
    out.note("The file is already Markdown; it is shown as it is.")
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT]
        out.note("The Markdown was cut off at {0:,} characters.".format(MAX_OUTPUT))
    out.verbatim = text


def _code(data: bytes, out: Out, filename: str, **_) -> None:
    text = (_decode(data) or "").replace("\r\n", "\n")
    lang = TEXT_LANGS.get(PurePosixPath(filename.lower()).suffix, "")
    if lang == "json":
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except Exception:
            pass
    out.add(fence(text, lang), "code")


if __name__ == "__main__":
    sys.exit(_worker())
