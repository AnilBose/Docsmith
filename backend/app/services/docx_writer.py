"""Faithful PDF -> Word for text documents (resumes, letters, reports).

pdf2docx rebuilds a document from scratch and loses what makes it look like
itself: it does not carry the fonts along, merges bullets and table rows, and
drops the page colour. This writer starts from the editor's own model of the
page instead -- paragraphs with their exact faces, sizes, colours, bullets and
baselines -- and writes Word paragraphs that reproduce them:

* every font program the page uses is embedded, so Inter stays Inter on a
  machine without it and new text can be typed in it;
* each paragraph gets an exact line height, and the space above it is chosen
  so its first baseline lands where the PDF has it (Word puts a line's
  baseline 80% of the way down an exact-height line box);
* the wrap width is chosen between "the longest line fits" and "the next word
  would fit too", so Word breaks lines at the same words;
* bullets are hanging indents with their own glyph; text sharing a line (a
  role on the left, its dates on the right) is one paragraph with tab stops;
* links stay links, rules, boxes and pictures are placed behind the text, the
  page colour is kept, and each PDF page starts a new Word page.

Layouts this does not model (side-by-side columns of running text, rotated
pages, text outside any paragraph) return ``None`` so the caller can fall
back to pdf2docx.
"""
from __future__ import annotations

import io
import re
import statistics
import uuid
import zipfile
from dataclasses import dataclass, field

import fitz
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

from app.core.session import DocumentSession
from app.services import fonts as fontsvc
from app.services import paragraphs as parasvc
from app.services import reflow as reflowsvc
from app.services import text as textsvc

# Word puts the baseline of an exact-height line this far down its line box
# (measured: 12.86pt of 16pt, 17.66pt of 22pt, 23.98pt of 30pt).
_BASELINE = 0.8
_EMU = 12700                       # EMUs per point
_MIN_COVERAGE = 0.97               # share of the page's text the model must hold
_RENDER_ZOOM = 4.0                 # pictures and complex art, as 288 dpi PNG
# A page whose last line leaves more than this share of the page empty ended
# on purpose (a title page, the end of a chapter) and keeps a hard page break.
_NATURAL_SLACK = 0.35
# A gap this many spaces wide (min, max) is a doubled space typed by mistake:
# it is written as one normal space.
_DOUBLED_SPACE = (1.6, 4.0)

_ALIGN = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}


class Unsupported(Exception):
    """The page has a layout this writer does not reproduce faithfully."""


# --------------------------------------------------------------------------- #
# Fonts
# --------------------------------------------------------------------------- #
@dataclass
class WordFace:
    family: str          # the name Word groups faces by (name ID 1)
    bold: bool
    italic: bool


class FontBox:
    """Font programs to embed, keyed by Word family and style slot.

    One PDF can carry two builds of a font under one name (the original Inter
    and a newer Inter added by an edit) whose letters differ in width. Word
    would draw both with one of them and every line set in the other would
    change length, so programs with different widths get families of their
    own ("Inter", "Inter 2"); identical ones share.

    PDF programs are usually subsets: Chrome keeps every character slot but
    only the outlines the page used, so a letter typed later in Word would be
    blank. Each slot therefore starts from a complete installed copy of the
    font when one with the same widths is found (system font folders, the
    service's ``fonts`` folder, or folders in ``PDFE_FONT_DIRS``), otherwise
    from the PDF copy with the most outlines, and empty outlines are filled
    in from the other copies.
    """

    def __init__(self, doc: fitz.Document, library: fontsvc.FontLibrary) -> None:
        self.doc = doc
        self.library = library
        self.faces: dict[str, WordFace] = {}
        self.by_xref: dict[int, WordFace | None] = {}
        # (family as the program names it, bold, italic) -> [(widths, Word family)]
        self.variants: dict[tuple[str, bool, bool], list[tuple[dict[int, int], str]]] = {}
        # (Word family, bold, italic) -> (family as the program names it, its copies)
        self.members: dict[tuple[str, bool, bool], tuple[str, list]] = {}
        self.programs: dict[tuple[str, bool, bool], tuple[bytes, int]] = {}
        self.incomplete: set[str] = set()     # faces embedded without every letter ("Inter Bold")
        self.used: dict[tuple[str, bool, bool], set[int]] = {}

    def prepare(self, texts: dict[str, str]) -> None:
        """Resolve faces (face key -> the text drawn with it) whose programs
        Word can use first, so a subset without a character map finds its full
        sibling already registered; and note which characters each slot draws."""
        records = [(k, self.library.record_for(k)) for k in texts]
        records.sort(key=lambda kr: 0 if kr[1] is not None and self._usable(kr[1]) else 1)
        for key, _record in records:
            face = self.face(key, False, False)
            used = self.used.setdefault((face.family, face.bold, face.italic), set())
            used.update(ord(ch) for ch in texts[key] if not ch.isspace())

    def _usable(self, record: fontsvc.FontRecord) -> bool:
        try:
            return record.embeddable and _open_program(self.doc.extract_font(record.xref)[3]) is not None
        except Exception:
            return False

    def face(self, key: str, fallback_bold: bool, fallback_italic: bool) -> WordFace:
        if key in self.faces:
            return self.faces[key]
        record = self.library.record_for(key)
        face = None
        if record is not None and record.embeddable:
            face = self._load(record)
        if face is None:
            # No program Word can use (not embedded, or a subset without a
            # character map): go by the name, and embed an installed copy.
            family = re.sub(r"([-,]?(Bold|Italic|Oblique|Regular|MT|PS))+$", "", fontsvc.strip_subset_tag(key)) or "Arial"
            bold, italic = fontsvc.guess_style(key)
            bold, italic = bold or fallback_bold, italic or fallback_italic
            face = (self._sibling(family, bold, italic) or self._from_installed(family, bold, italic)
                    or WordFace(family, bold, italic))
        self.faces[key] = face
        return face

    def _load(self, record: fontsvc.FontRecord) -> WordFace | None:
        if record.xref in self.by_xref:
            return self.by_xref[record.xref]
        face = None
        named = None
        try:
            _name, _ext, _type, buffer = self.doc.extract_font(record.xref)
            font = _open_program(buffer)
            if font is None:
                named = _program_style(buffer)
        except Exception:
            font = None
        if font is not None:
            face = self._register(font)
        elif named is not None:
            face = self._sibling(*named) or self._from_installed(*named)
        self.by_xref[record.xref] = face
        return face

    def _from_installed(self, family: str, bold: bool, italic: bool) -> WordFace | None:
        """A complete installed copy, for a PDF program Word cannot use (a
        subset with no character map) when the PDF has no usable sibling."""
        from fontTools.ttLib import TTFont

        for path in _installed_index().get((family.lower(), bold, italic), []):
            data = _truetype_file(path)
            if data is not None:
                return self._register(TTFont(io.BytesIO(data), lazy=False))
        return None

    def _sibling(self, family: str, bold: bool, italic: bool) -> WordFace | None:
        """An embedded face of the same family and style, for a program that
        cannot be embedded itself (a subset without a character map)."""
        known = self.variants.get((family, bold, italic))
        if known:
            return WordFace(known[0][1], bold, italic)
        return None

    def _register(self, font) -> WordFace | None:
        names = font["name"]
        family = names.getDebugName(1) or ""
        style = (names.getDebugName(2) or "Regular").lower()
        bold, italic = "bold" in style, "italic" in style or "oblique" in style
        widths = _widths(font)
        known = self.variants.setdefault((family, bold, italic), [])
        word_family = None
        for other, name in known:
            if _same_design(widths, other):
                word_family = name
                break
        if word_family is None:
            word_family = family if not known else "{0} {1}".format(family, len(known) + 1)
            known.append((widths, word_family))
        self.members.setdefault((word_family, bold, italic), (family, []))[1].append(font)
        return WordFace(word_family, bold, italic)

    def _pool(self) -> dict[tuple[str, bool, bool], list]:
        """Every program in the PDF Word could use, by family and style, used
        on these pages or not (an edit may have left a complete copy behind)."""
        pool: dict[tuple[str, bool, bool], list] = {}
        seen: set[bytes] = set()
        for record in list(self.library.records.values()):
            if not record.embeddable or record.digest in seen:
                continue
            seen.add(record.digest)
            try:
                font = _open_program(self.doc.extract_font(record.xref)[3])
            except Exception:
                font = None
            if font is None:
                continue
            style = (font["name"].getDebugName(2) or "Regular").lower()
            key = (font["name"].getDebugName(1) or "", "bold" in style, "italic" in style or "oblique" in style)
            pool.setdefault(key, []).append(font)
        return pool

    def finish(self) -> None:
        """Build one complete program per slot, ready to embed."""
        letters = [cp for cp in range(0x21, 0x7F) if chr(cp).isalnum()]
        pool = self._pool()
        for (word_family, bold, italic), (family, copies) in self.members.items():
            widths = _widths(copies[0])
            for font in pool.get((family, bold, italic), []):
                if _same_design(widths, _widths(font)):
                    copies.append(font)
            needed = self.used.get((word_family, bold, italic), set())
            best = max(copies, key=_outline_count)
            installed = _installed(family, bold, italic, widths, needed)
            if installed is not None and _advance_match(best, installed) >= 0.995:
                # The installed font is this very design, letter for letter:
                # embed it whole, so every character can be typed in Word.
                base, donors = installed, []
            else:
                # Keep the PDF's own metrics; an installed copy of the design
                # only fills outlines whose widths agree.
                base, donors = best, [f for f in copies if f is not best]
                if installed is not None:
                    donors.append(installed)
            try:
                if "CFF " in base:
                    _cff_to_truetype(base)
                for donor in donors:
                    _fill(base, donor)
                if word_family != (base["name"].getDebugName(1) or ""):
                    _rename(base, word_family)
                out = io.BytesIO()
                base.save(out)
            except Exception:
                continue
            mapped = [cp for cp in letters if cp in (base.getBestCmap() or {})]
            if _outline_count(base, mapped) < len(mapped):
                label = family + (" Bold" if bold else "") + (" Italic" if italic else "")
                self.incomplete.add(label)
            self.programs[(word_family, bold, italic)] = (out.getvalue(), len(base.getBestCmap() or {}))


def _outline_count(font, codepoints=None) -> int:
    """Characters whose glyph has an outline (not an empty subset slot)."""
    cmap = font.getBestCmap() or {}
    targets = list(cmap.items()) if codepoints is None else [(cp, cmap[cp]) for cp in codepoints if cp in cmap]
    if "glyf" in font:
        glyf = font["glyf"]
        return sum(1 for _cp, name in targets if glyf[name].numberOfContours != 0)
    from fontTools.pens.boundsPen import BoundsPen

    glyphs = font.getGlyphSet()
    count = 0
    for _cp, name in targets:
        pen = BoundsPen(glyphs)
        glyphs[name].draw(pen)
        count += pen.bounds is not None
    return count


def _fill(base, donor) -> None:
    """Copy outlines the base lacks from another copy of the same design."""
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    base_map, donor_map = base.getBestCmap() or {}, donor.getBestCmap() or {}
    glyf = base["glyf"]
    glyphs = donor.getGlyphSet()
    scale = base["head"].unitsPerEm / donor["head"].unitsPerEm
    cubic = "CFF " in donor
    donor_glyf = donor["glyf"] if "glyf" in donor else None
    for cp, name in base_map.items():
        if glyf[name].numberOfContours != 0 or cp not in donor_map:
            continue
        source = donor_map[cp]
        if donor_glyf is not None and donor_glyf[source].numberOfContours == 0:
            continue
        if abs(base["hmtx"][name][0] - donor["hmtx"][source][0] * scale) > 1:
            continue      # drawn wider or narrower in this build: keep the metrics intact
        pen = TTGlyphPen(None)
        target = Cu2QuPen(pen, 1.0, reverse_direction=True) if cubic else pen
        if scale != 1:
            target = TransformPen(target, (scale, 0, 0, scale, 0, 0))
        try:
            glyphs[source].draw(target)
            glyph = pen.glyph()
        except Exception:
            continue
        if glyph.numberOfContours:
            glyf[name] = glyph


_INSTALLED: dict[tuple[str, bool, bool], list[str]] | None = None


def _font_dirs() -> list[str]:
    import os

    dirs = [d for d in os.environ.get("PDFE_FONT_DIRS", "").split(os.pathsep) if d]
    dirs.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "fonts"))
    windir = os.environ.get("WINDIR")
    if windir:
        dirs.append(os.path.join(windir, "Fonts"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    dirs += ["/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.local/share/fonts"),
             os.path.expanduser("~/.fonts")]
    return [d for d in dirs if os.path.isdir(d)]


def _installed_index() -> dict[tuple[str, bool, bool], list[str]]:
    """Font files on this machine, by (family, bold, italic). Scanned once."""
    global _INSTALLED
    if _INSTALLED is not None:
        return _INSTALLED
    import os
    from fontTools.ttLib import TTFont

    index: dict[tuple[str, bool, bool], list[str]] = {}
    for folder in _font_dirs():
        for root, _dirs, files in os.walk(folder):
            for name in files:
                if not name.lower().endswith((".ttf", ".otf")):
                    continue
                path = os.path.join(root, name)
                try:
                    font = TTFont(path, lazy=True)
                    names = font["name"]
                    family = (names.getDebugName(1) or "").lower()
                    style = (names.getDebugName(2) or "Regular").lower()
                    font.close()
                except Exception:
                    continue
                if family:
                    key = (family, "bold" in style, "italic" in style or "oblique" in style)
                    index.setdefault(key, []).append(path)
    _INSTALLED = index
    return index



_LIBRARY: dict[tuple[str, bool, bool], list[tuple[str, str]]] | None = None
_STYLES = {"regular": (False, False), "bold": (True, False), "italic": (False, True), "bolditalic": (True, True)}


def _library_index() -> dict[tuple[str, bool, bool], list[tuple[str, str]]]:
    """The font library the Word view offers: fonts installed for the editor
    (its ``fonts`` folder, ``PDFE_FONT_DIRS``, the server's /usr/share/fonts),
    not every font of the machine it happens to run on."""
    global _LIBRARY
    if _LIBRARY is not None:
        return _LIBRARY
    import os
    from fontTools.ttLib import TTFont

    dirs = [d for d in os.environ.get("PDFE_FONT_DIRS", "").split(os.pathsep) if d]
    dirs.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "fonts"))
    dirs += ["/usr/share/fonts", "/usr/local/share/fonts"]
    index: dict[tuple[str, bool, bool], list[tuple[str, str]]] = {}
    for folder in (d for d in dirs if os.path.isdir(d)):
        for root, _dirs, files in os.walk(folder):
            for name in files:
                if not name.lower().endswith((".ttf", ".otf")):
                    continue
                path = os.path.join(root, name)
                try:
                    font = TTFont(path, lazy=True)
                    family = font["name"].getDebugName(1) or ""
                    style = (font["name"].getDebugName(2) or "Regular").lower()
                    restricted = "OS/2" in font and font["OS/2"].fsType & 0x0002
                    font.close()
                except Exception:
                    continue
                if family and not restricted:
                    key = (family.lower(), "bold" in style, "italic" in style or "oblique" in style)
                    index.setdefault(key, []).append((path, family))
    _LIBRARY = index
    return index


def library_families() -> list[dict]:
    """Library families with the styles each has, for the font list."""
    families: dict[str, dict] = {}
    for (key, bold, italic), entries in _library_index().items():
        name = entries[0][1]
        entry = families.setdefault(key, {"family": name, "styles": []})
        entry["styles"].append(next(s for s, v in _STYLES.items() if v == (bold, italic)))
    return sorted((f for f in families.values() if "regular" in f["styles"]), key=lambda f: f["family"].lower())


def library_font(family: str, style: str) -> bytes | None:
    """One style of a library family as embeddable TrueType (looked up by name only)."""
    slot = _STYLES.get(style.lower())
    if slot is None:
        return None
    for path, _name in _library_index().get((family.lower(), *slot), []):
        data = _truetype_file(path)
        if data:
            return data
    return None


def _installed(family: str, bold: bool, italic: bool, widths: dict[int, int], needed: set[int]):
    """A complete installed copy of the font with the same letter widths that
    draws every character the PDF's copies draw (a web subset without, say,
    arrows would send those to a fallback font and change the line lengths)."""
    from fontTools.ttLib import TTFont

    for path in _installed_index().get((family.lower(), bold, italic), []):
        data = _truetype_file(path)
        if data is None:
            continue
        font = TTFont(io.BytesIO(data), lazy=False)      # a fresh copy: the caller may rename it
        if _same_design(widths, _widths(font)) and needed <= set(font.getBestCmap() or {}):
            return font
    return None


# Installed fonts as embeddable TrueType bytes, by path. Converting a full CFF
# font (Debian ships Inter as .otf) takes a moment, so it happens once.
_TRUETYPE: dict[str, bytes | None] = {}


def _truetype_file(path: str) -> bytes | None:
    if path not in _TRUETYPE:
        from fontTools.ttLib import TTFont

        data = None
        try:
            font = TTFont(path, lazy=False)
            if not ("OS/2" in font and font["OS/2"].fsType & 0x0002):
                if "CFF " in font:
                    _cff_to_truetype(font)
                out = io.BytesIO()
                font.save(out)
                data = out.getvalue()
        except Exception:
            data = None
        _TRUETYPE[path] = data
    return _TRUETYPE[path]


def _advance_match(a, b) -> float:
    """Share of the characters both programs map that have the same advance."""
    map_a, map_b = a.getBestCmap() or {}, b.getBestCmap() or {}
    scale_a, scale_b = 1000.0 / a["head"].unitsPerEm, 1000.0 / b["head"].unitsPerEm
    common = [cp for cp in map_a if cp in map_b]
    if not common:
        return 0.0
    same = sum(1 for cp in common
               if abs(a["hmtx"][map_a[cp]][0] * scale_a - b["hmtx"][map_b[cp]][0] * scale_b) <= 0.6)
    return same / len(common)


def _program_style(buffer: bytes) -> tuple[str, bool, bool] | None:
    """Family and style from a program's name table, even without a character map."""
    from fontTools.ttLib import TTFont

    try:
        font = TTFont(io.BytesIO(buffer), lazy=True)
        names = font["name"]
        family = names.getDebugName(1)
        style = (names.getDebugName(2) or "Regular").lower()
    except Exception:
        return None
    if not family:
        return None
    return family, "bold" in style, "italic" in style or "oblique" in style


def _open_program(buffer: bytes):
    """The program, if Word can embed it: a Unicode map, a family name, and a
    licence that allows embedding (OS/2 fsType not restricted)."""
    from fontTools.ttLib import TTFont

    font = TTFont(io.BytesIO(buffer), lazy=False)
    if "OS/2" in font and font["OS/2"].fsType & 0x0002:
        return None
    if "name" not in font or not font["name"].getDebugName(1):
        return None
    if not font.getBestCmap():
        return None          # a subset without a character map: Word cannot type with it
    return font


def _same_design(a: dict[int, int], b: dict[int, int]) -> bool:
    """Two programs are one design when nearly all letters are equally wide
    (builds of a font differ in a glyph or two, such as Inter's "5")."""
    common = [c for c in a if c in b]
    if not common:
        return False
    equal = sum(1 for c in common if abs(a[c] - b[c]) <= 1)
    return equal >= 0.95 * len(common)


def _widths(font) -> dict[int, int]:
    """Advance widths of the printable ASCII letters, by code point."""
    cmap = font.getBestCmap() or {}
    metrics = font["hmtx"].metrics
    scale = 1000.0 / font["head"].unitsPerEm
    return {cp: round(metrics[cmap[cp]][0] * scale) for cp in range(32, 127) if cp in cmap and cmap[cp] in metrics}


def _rename(font, family: str) -> None:
    """Give the program a family name of its own, so Word keeps it apart."""
    names = font["name"]
    style = names.getDebugName(2) or "Regular"
    full = family if style.lower() == "regular" else "{0} {1}".format(family, style)
    values = {1: family, 4: full, 6: re.sub(r"[^A-Za-z0-9-]", "", full.replace(" ", "-"))[:63], 16: family}
    for record in list(names.names):
        if record.nameID in values:
            names.setName(values[record.nameID], record.nameID, record.platformID, record.platEncID, record.langID)


def _word_program(buffer: bytes) -> tuple[bytes, str, bool, bool, int] | None:
    """The program as Word can embed it, with its family and style (for probes)."""
    try:
        font = _open_program(buffer)
    except Exception:
        return None
    if font is None:
        return None
    names = font["name"]
    style = (names.getDebugName(2) or "Regular").lower()
    mapped = len(font.getBestCmap())
    if "CFF " in font:
        _cff_to_truetype(font)
    out = io.BytesIO()
    font.save(out)
    return out.getvalue(), names.getDebugName(1), "bold" in style, "italic" in style, mapped


def _cff_to_truetype(font) -> None:
    """Replace CFF outlines with quadratic TrueType ones (Word embeds TrueType)."""
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib import newTable

    order = font.getGlyphOrder()
    glyphs = font.getGlyphSet()
    glyf = newTable("glyf")
    glyf.glyphOrder = order
    glyf.glyphs = {}
    for name in order:
        pen = TTGlyphPen(glyphs)
        glyphs[name].draw(Cu2QuPen(pen, 1.0, reverse_direction=True))
        glyf.glyphs[name] = pen.glyph()
    font["glyf"] = glyf
    font["loca"] = newTable("loca")
    del font["CFF "]
    if "VORG" in font:
        del font["VORG"]
    maxp = font["maxp"]
    maxp.tableVersion = 0x00010000
    for attr in ("maxZones", "maxTwilightPoints", "maxStorage", "maxFunctionDefs", "maxInstructionDefs",
                 "maxStackElements", "maxSizeOfInstructions", "maxComponentElements", "maxPoints",
                 "maxContours", "maxCompositePoints", "maxCompositeContours", "maxComponentDepth"):
        setattr(maxp, attr, 1 if attr == "maxZones" else 0)
    post = font["post"]
    post.formatType = 2.0
    post.extraNames = []
    post.mapping = {}
    font.sfntVersion = "\x00\x01\x00\x00"


def _word_size(size: float) -> tuple[int, int]:
    """Half points and horizontal scale (%) that come closest to ``size``.

    Word stores sizes in half points only, so 9.75pt is written as 9.5pt at
    103% width: the line keeps (almost) its length and wraps at the same word.
    """
    best = (max(2, int(round(size * 2))), 100)
    best_error = abs(best[0] / 2 - size)
    for half in {int(size * 2), int(size * 2) + 1}:
        if half < 2:
            continue
        scale = int(round(100 * size / (half / 2)))
        error = abs(half / 2 * scale / 100 - size)
        if scale != 100 and error < best_error - 1e-9:
            best, best_error = (half, scale), error
    return best


def _word_ratio(size: float) -> float:
    """How much wider Word sets text at ``size`` than the PDF does."""
    half, scale = _word_size(size)
    return (half / 2) * (scale / 100) / size if size > 0 else 1.0


def _obfuscate(data: bytes, key: str) -> bytes:
    """ECMA-376 font obfuscation: XOR the first 32 bytes with the reversed GUID."""
    digits = bytes.fromhex(key.strip("{}").replace("-", ""))[::-1]
    return bytes(b ^ digits[i % 16] for i, b in enumerate(data[:32])) + data[32:]


_SLOTS = {(False, False): "embedRegular", (True, False): "embedBold",
          (False, True): "embedItalic", (True, True): "embedBoldItalic"}
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_FONT_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/font"


def _embed_fonts(docx: bytes, programs: dict[tuple[str, bool, bool], tuple[bytes, int]]) -> bytes:
    """Add the programs to the package (word/fonts/*.odttf) and the font table."""
    if not programs:
        return docx
    source = zipfile.ZipFile(io.BytesIO(docx))
    out = io.BytesIO()
    target = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    rels, entries, files = [], {}, {}
    for no, ((family, bold, italic), (data, _mapped)) in enumerate(sorted(programs.items()), start=1):
        key = "{" + str(uuid.uuid4()).upper() + "}"
        rid = "rIdFont{0}".format(no)
        files["word/fonts/font{0}.odttf".format(no)] = _obfuscate(data, key)
        rels.append('<Relationship Id="{0}" Type="{1}" Target="fonts/font{2}.odttf"/>'.format(rid, _FONT_REL, no))
        entries.setdefault(family, []).append('<w:{0} r:id="{1}" w:fontKey="{2}"/>'.format(_SLOTS[(bold, italic)], rid, key))
    for item in source.infolist():
        data = source.read(item.filename)
        if item.filename == "word/fontTable.xml":
            text = data.decode("utf-8")
            for family in entries:
                text = re.sub(r'<w:font w:name="{0}">.*?</w:font>'.format(re.escape(family)), "", text, flags=re.S)
            blocks = "".join(
                '<w:font w:name="{0}"><w:charset w:val="00"/><w:family w:val="auto"/><w:pitch w:val="variable"/>{1}</w:font>'
                .format(_xml_attr(family), "".join(slots)) for family, slots in entries.items()
            )
            if 'xmlns:r="' not in text[:600]:
                text = text.replace("<w:fonts ", '<w:fonts xmlns:r="{0}" '.format(_R), 1)
            data = text.replace("</w:fonts>", blocks + "</w:fonts>").encode("utf-8")
        elif item.filename == "[Content_Types].xml":
            text = data.decode("utf-8")
            if 'Extension="odttf"' not in text:
                text = text.replace(
                    "</Types>",
                    '<Default Extension="odttf" ContentType="application/vnd.openxmlformats-officedocument.obfuscatedFont"/></Types>',
                )
            data = text.encode("utf-8")
        target.writestr(item, data)
    target.writestr(
        "word/_rels/fontTable.xml.rels",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{0}</Relationships>'
        .format("".join(rels)),
    )
    for name, data in files.items():
        target.writestr(name, data)
    target.close()
    return out.getvalue()


def _xml_attr(text: str) -> str:
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


# --------------------------------------------------------------------------- #
# Page model
# --------------------------------------------------------------------------- #
@dataclass
class Piece:
    """One run of text: same face, size, colour and link."""
    text: str
    face: str
    size: float
    color: str
    bold: bool
    italic: bool
    link: str | None = None
    spacing: int = 0          # extra width per character, in twentieths of a point


@dataclass
class Segment:
    """A paragraph, or one single-line part of a shared line."""
    para: parasvc.Paragraph
    pieces: list[Piece]
    marker: Piece | None
    marker_x: float | None
    x0: float           # where the first line's text starts
    box_x0: float       # where the other lines start
    left: float         # the paragraph's left edge in Word
    right: float        # its right (wrap) edge in Word; None-like inf = the column edge
    end: float          # where the first line's ink ends
    align: str
    baseline: float = 0.0       # first baseline
    last_baseline: float = 0.0
    lines: int = 1


@dataclass
class Block:
    segments: list[Segment]
    baseline: float
    pitch: float
    lines: int
    size: float
    page: int
    first_on_page: bool = False


@dataclass
class Art:
    rect: fitz.Rect
    kind: str                       # "fill" | "picture"
    color: str | None = None
    png: bytes | None = None


@dataclass
class PageModel:
    number: int
    width: float
    height: float
    blocks: list[Block] = field(default_factory=list)
    art: list[Art] = field(default_factory=list)
    background: str | None = None


def _hex(color) -> str:
    if isinstance(color, int):
        return "{0:06X}".format(color & 0xFFFFFF)
    r, g, b = (max(0, min(255, round(c * 255))) for c in (color or (0, 0, 0))[:3])
    return "{0:02X}{1:02X}{2:02X}".format(r, g, b)


def _page_model(session: DocumentSession, pno: int, library: fontsvc.FontLibrary) -> PageModel:
    page = session.doc[pno]
    if page.rotation:
        raise Unsupported("rotated page")
    index = textsvc.build_index(session, pno)
    paras = parasvc.build(index, page)
    model = PageModel(pno, page.rect.width, page.rect.height)

    links = [(fitz.Rect(l["from"]), l["uri"]) for l in page.get_links() if l.get("uri")]
    elements, _bg_image = reflowsvc._elements(page)
    background = reflowsvc.page_background(page)
    model.background = None if background.lower() == "#ffffff" else background.lstrip("#").upper()

    # Everything the model will write must account for (almost) all the text.
    covered = set()
    for para in paras:
        for no in range(len(para.lines)):
            covered.update(id(c) for c in para.lines[no].chars)
    visible = [c for c in index.chars if not c.bbox.is_empty and not c.ch.isspace()]
    stray = [c for c in visible if id(c) not in covered]
    marker_chars = {id(c) for para in paras if para.marker is not None and not para.marker.inline
                    for c in visible if para.marker.bbox.contains(fitz.Point((c.bbox.x0 + c.bbox.x1) / 2, (c.bbox.y0 + c.bbox.y1) / 2))}
    stray = [c for c in stray if id(c) not in marker_chars]
    if visible and len(stray) > (1 - _MIN_COVERAGE) * len(visible):
        raise Unsupported("text outside paragraphs")

    drawings = page.get_drawings()

    def colour_of(rect: fitz.Rect) -> str | None:
        for path in drawings:
            if _close(fitz.Rect(path["rect"]), rect, 1.5) and (path.get("fill") or path.get("color")):
                return _hex(path.get("fill") or path.get("color"))
        return None

    spaces: dict[str, float] = {}

    def space_of(span: textsvc.Span) -> float:
        """The font's own space advance at 1pt (a PDF may stretch spaces)."""
        key = span.face or span.font
        if key not in spaces:
            width = 0.28
            record = library.record_for(key)
            try:
                if record is not None:
                    width = fitz.Font(fontbuffer=session.doc.extract_font(record.xref)[3]).text_length(" ", fontsize=1)
            except Exception:
                pass
            spaces[key] = width or 0.28
        return spaces[key] * span.size

    bullets_art: list[reflowsvc.Element] = []
    art_of: dict[int, list] = {}
    segments: list[Segment] = []
    for para in paras:
        art = reflowsvc._marker_art(elements, para) if para.marker is None else []
        bullets_art += art
        art_of[id(para)] = art
        segments.append(_segment(para, index, links, art, colour_of, space_of))

    # Segments that share lines become one Word paragraph with tab stops. When
    # a wrapped paragraph has pieces beside it (a contact line whose links were
    # drawn separately), the tangle is written line by line instead: each row
    # one paragraph, so it still looks the same, though it no longer re-wraps.
    rows: list[list[Segment]] = []
    for group in _share_lines(segments):
        if len(group) > 1 and any(s.lines > 1 for s in group):
            lines = [_segment(s.para, index, links, art_of[id(s.para)], colour_of, space_of, only=no)
                     for s in group for no in range(len(s.para.lines))]
            rows += _share_lines([s for s in lines if s.pieces or s.marker is not None])
        else:
            rows.append(group)
    for group in rows:
        group.sort(key=lambda s: s.x0)
        lead = group[0]
        size = max(s.para.size for s in group)
        pitch = lead.para.pitch if lead.lines > 1 else max(lead.para.pitch, size * 1.25)
        pitch = max(pitch, size * 1.22)      # room above the baseline for the tallest glyphs
        model.blocks.append(Block(group, lead.baseline, pitch, lead.lines, size, pno))
    model.blocks.sort(key=lambda b: b.baseline)

    # Shapes and pictures: filled boxes and rules become Word shapes, anything
    # more intricate (icons, photos) is drawn into a picture.
    bullet_ids = {id(e) for e in bullets_art}
    art = [e for e in elements if e.kind != "text" and id(e) not in bullet_ids]
    fills = _simple_fills(page)
    picture_rects: list[fitz.Rect] = []
    for element in art:
        match = next((f for f in fills if _close(f[0], element.rect)), None)
        if match is not None:
            model.art.append(Art(fitz.Rect(match[0]), "fill", match[1]))
        else:
            picture_rects.append(fitz.Rect(element.rect))
    if picture_rects:
        model.art += _pictures(page, _merge_rects(picture_rects))
    return model


def _share_lines(segments: list[Segment]) -> list[list[Segment]]:
    """Group segments whose lines overlap vertically."""
    groups: list[list[Segment]] = []
    for seg in sorted(segments, key=lambda s: (round(s.baseline, 1), s.x0)):
        for group in groups:
            if any(abs(other.baseline - seg.baseline) < 1.5
                   or (other.baseline - 1 <= seg.last_baseline and seg.baseline <= other.last_baseline + 1)
                   for other in group):
                group.append(seg)
                break
        else:
            groups.append([seg])
    return groups


def _close(a: fitz.Rect, b: fitz.Rect, tol: float = 1.0) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _simple_fills(page: fitz.Page) -> list[tuple[fitz.Rect, str]]:
    """Axis-aligned filled rectangles and straight horizontal/vertical rules."""
    out = []
    area = page.rect.get_area()
    for path in page.get_drawings():
        rect = fitz.Rect(path["rect"])
        if rect.get_area() >= 0.9 * area:
            continue           # the page colour; written as the page background
        items = path.get("items", [])
        fill, stroke = path.get("fill"), path.get("color")
        if fill and items and all(i[0] in ("re", "qu") for i in items):
            out.append((rect, _hex(fill)))
        elif stroke and items and all(i[0] == "l" for i in items) and (rect.height < 0.5 or rect.width < 0.5):
            half = (path.get("width") or 1.0) / 2
            if rect.height < 0.5:
                rect = fitz.Rect(rect.x0, rect.y0 - half, rect.x1, rect.y1 + half)
            else:
                rect = fitz.Rect(rect.x0 - half, rect.y0, rect.x1 + half, rect.y1)
            out.append((rect, _hex(stroke)))
    return out


def _merge_rects(rects: list[fitz.Rect]) -> list[fitz.Rect]:
    merged: list[fitz.Rect] = []
    for rect in sorted(rects, key=lambda r: (r.y0, r.x0)):
        for no, other in enumerate(merged):
            if (other + (-2, -2, 2, 2)).intersects(rect):
                merged[no] = other | rect
                break
        else:
            merged.append(fitz.Rect(rect))
    return merged


def _pictures(page: fitz.Page, rects: list[fitz.Rect]) -> list[Art]:
    """Draw regions of the page, without its text and page colour, into PNGs."""
    copy = fitz.open()
    copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
    clean = copy[0]
    clean.add_redact_annot(clean.rect)
    clean.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                           text=fitz.PDF_REDACT_TEXT_REMOVE)
    out = []
    for rect in rects:
        rect = (rect + (-0.5, -0.5, 0.5, 0.5)) & page.rect
        if rect.is_empty or rect.width < 1 or rect.height < 1:
            continue
        pix = clean.get_pixmap(matrix=fitz.Matrix(_RENDER_ZOOM, _RENDER_ZOOM), clip=rect, alpha=True)
        out.append(Art(rect, "picture", png=pix.tobytes("png")))
    copy.close()
    return out


def _plain_spacing(chars, index: textsvc.PageIndex, space_of) -> bool:
    """Whether most gaps between words on this line are single spaces."""
    ratios = []
    for i, char in enumerate(chars):
        if not char.ch.isspace() or i == 0 or chars[i - 1].ch.isspace():
            continue
        end = i
        while end + 1 < len(chars) and chars[end + 1].ch.isspace():
            end += 1
        span = index.spans.get(char.span_id)
        if end + 1 >= len(chars) or span is None or chars[i - 1].bbox.is_empty or chars[end + 1].bbox.is_empty:
            continue
        space = space_of(span)
        if space > 0:
            ratios.append((chars[end + 1].bbox.x0 - chars[i - 1].bbox.x1) / space)
    return bool(ratios) and statistics.median(ratios) <= _DOUBLED_SPACE[0] * 0.8


def _doubled_run(chars, i: int, index: textsvc.PageIndex, space_of) -> bool:
    """Whether the run of spaces around ``chars[i]`` is a doubled space between
    two words (not an alignment gap), so all but its first space can go."""
    start = i
    while start > 0 and chars[start - 1].ch.isspace():
        start -= 1
    end = i
    while end + 1 < len(chars) and chars[end + 1].ch.isspace():
        end += 1
    if start == 0 or end + 1 >= len(chars):
        return False
    before, after = chars[start - 1], chars[end + 1]
    span = index.spans.get(chars[start].span_id)
    if span is None or before.bbox.is_empty or after.bbox.is_empty:
        return False
    space = space_of(span)
    gap = after.bbox.x0 - before.bbox.x1
    return space > 0 and gap <= _DOUBLED_SPACE[1] * space


def _segment(para: parasvc.Paragraph, index: textsvc.PageIndex, links, bullet_art, colour_of, space_of,
             only: int | None = None) -> Segment:
    """``para`` as Word text; ``only`` limits it to one of its lines."""
    pieces: list[Piece] = []

    def push(text: str, span: textsvc.Span, link: str | None, spacing: int = 0) -> None:
        style = (span.face or span.font, round(span.size, 2), textsvc.rgb_to_hex(span.color).lstrip("#").upper(),
                 bool(span.bold), bool(span.italic), link, spacing)
        last = pieces[-1] if pieces else None
        if last is not None and not spacing and (last.face, last.size, last.color, last.bold, last.italic,
                                                 last.link, last.spacing) == style:
            last.text += text
        else:
            pieces.append(Piece(text, *style))

    def link_at(char: textsvc.Char) -> str | None:
        centre = fitz.Point((char.bbox.x0 + char.bbox.x1) / 2, (char.bbox.y0 + char.bbox.y1) / 2)
        return next((uri for rect, uri in links if rect.contains(centre)), None)

    starts, ends = [], []
    for no, line in enumerate(para.lines):
        if only is not None and no != only:
            continue
        chars = para.editable_chars(no)
        if not chars:
            continue
        if no > 0 and pieces and not pieces[-1].text.endswith((" ", "-", "‐")):
            pieces[-1].text += " "
        ink = [c for c in chars if not c.bbox.is_empty and not c.ch.isspace()]
        if ink:
            starts.append(ink[0].bbox.x0)
            ends.append(ink[-1].bbox.x1)
        # Word cannot store every size exactly and sets text a fraction wider
        # or narrower; each space takes up the difference (in 0.05pt steps) so
        # every word starts where the PDF has it. A gap that is plainly a
        # doubled space (up to a few spaces wide) becomes one normal space and
        # the rest of the line moves up; wider gaps (alignment) keep their width.
        # A doubled space is a slip only where single spaces are the rule on the
        # line; evenly wide gaps (" | " separators, spread-out text) are design.
        tidy = _plain_spacing(chars, index, space_of)
        # Several spaces in a row between words count as one gap (decided below).
        if tidy:
            chars = [c for i, c in enumerate(chars)
                     if not (c.ch.isspace() and 0 < i < len(chars) - 1 and chars[i - 1].ch.isspace()
                             and _doubled_run(chars, i, index, space_of))]
        cursor = ink[0].bbox.x0 if ink else 0.0
        shift = 0.0                                # how far collapsed gaps moved the rest of the line
        for position, char in enumerate(chars):
            span = index.spans.get(char.span_id)
            if span is None:
                continue
            advance = (space_of(span) if char.ch.isspace() else char.bbox.x1 - char.bbox.x0) * _word_ratio(span.size)
            following = chars[position + 1] if position + 1 < len(chars) else None
            spacing = 0
            if (char.ch.isspace() and following is not None and not following.ch.isspace()
                    and not following.bbox.is_empty and para.align != "justify"):
                delta = following.bbox.x0 - shift - (cursor + advance)
                if tidy and advance > 0 and _DOUBLED_SPACE[0] * advance <= advance + delta <= _DOUBLED_SPACE[1] * advance:
                    shift += delta
                    delta = 0.0
                if abs(delta) >= 0.04:
                    spacing = max(int(round(delta * 20)), -int(advance * 20))
            push(char.ch.replace(" ", " "), span, link_at(char), spacing)
            cursor += advance + spacing / 20.0
    if pieces:
        pieces[0].text = pieces[0].text.lstrip()
        pieces[-1].text = pieces[-1].text.rstrip()
    pieces = [p for p in pieces if p.text]

    marker, marker_x = None, None
    if only not in (None, 0):
        pass                                   # a later line of a list item has no bullet
    elif para.marker is not None:
        span = para.marker.span
        marker = Piece(para.marker.text, span.face or span.font, round(span.size, 2),
                       textsvc.rgb_to_hex(span.color).lstrip("#").upper(), bool(span.bold), bool(span.italic))
        marker_x = para.marker.bbox.x0
    elif bullet_art:
        dot = bullet_art[0]
        lead = pieces[0] if pieces else None
        marker = Piece("•", lead.face if lead else "", lead.size if lead else para.size, "000000", False, False)
        marker_x = dot.rect.x0 - dot.rect.width * 0.15
        marker.color = colour_of(dot.rect) or (lead.color if lead else "000000")

    x0 = starts[0] if starts else para.box_x0
    box_x0 = min(starts[1:]) if len(starts) > 1 else x0
    multi = only is None and len(para.lines) > 1
    left, right = _edges(para, starts, ends, x0, box_x0, multi)
    end = ends[0] if ends else x0
    if only is None:
        baseline, last, count = para.first_baseline, para.last_baseline, len(para.lines)
    else:
        baseline = last = _line_baseline(para, only)
        count = 1
    return Segment(para, pieces, marker, marker_x, x0, box_x0, left, right, end, para.align, baseline, last, count)


def _line_baseline(para: parasvc.Paragraph, no: int) -> float:
    line = para.lines[no]
    value = getattr(line, "baseline", None)
    if value is not None:
        return value
    return para.first_baseline + no * para.pitch


def _edges(para: parasvc.Paragraph, starts: list[float], ends: list[float], x0: float, box_x0: float,
           multi: bool) -> tuple[float, float]:
    """The paragraph's left and right edges in Word.

    A wrapped paragraph must break at the same words: every line has to fit,
    and no line may have room for the first word of the next one. The edge
    goes inside that window, a little past the longest line.
    """
    if not ends:
        return box_x0, float("inf")
    # Word sets sizes it cannot store exactly a fraction wider or narrower;
    # widths are measured as Word will lay them out.
    ratio = _word_ratio(para.size)
    widths = [(e - s) * ratio for s, e in zip(starts, ends)]
    low, high = _window(para, starts, ends, ratio) if multi else (max(s + w for s, w in zip(starts, widths)) + 0.2, float("inf"))
    slack = min(2.0, (high - low) / 2) if high != float("inf") else (2.0 if multi else 40.0)
    slack = max(0.0, slack)
    if para.align == "center":
        centre = statistics.mean((s + e) / 2 for s, e in zip(starts, ends))
        half = max(widths) / 2 + 0.1 + slack
        return centre - half, centre + half
    if para.align == "right":
        right = max(ends) + 0.3
        return right - max(widths) - 0.2 - 2 * slack, right
    if para.align == "justify":
        return box_x0, max(ends) + 0.3
    return box_x0, (low + slack) if multi else float("inf")


def _window(para: parasvc.Paragraph, starts: list[float], ends: list[float], ratio: float) -> tuple[float, float]:
    """Where the wrap edge may go: past every line, short of every next word.

    Spaces put each word where the PDF has it, so only a line's last word is
    a fraction longer or shorter in Word.
    """
    space = (para.space_width or 0.28 * para.size) * ratio

    def line_end(no: int) -> float | None:
        chars = [c for c in para.editable_chars(no) if not c.bbox.is_empty]
        ink = [c for c in chars if not c.ch.isspace()]
        if not ink:
            return None
        last_start = ink[0].bbox.x0
        for previous, char in zip(chars, chars[1:]):
            if previous.ch.isspace() and not char.ch.isspace():
                last_start = char.bbox.x0
        return last_start + (ink[-1].bbox.x1 - last_start) * ratio

    ends_word = [e for e in (line_end(no) for no in range(len(para.lines))) if e is not None]
    low = (max(ends_word) if ends_word else max(ends)) + 0.2
    high = float("inf")
    for no in range(len(para.lines) - 1):
        word = []
        for char in para.editable_chars(no + 1):
            if char.bbox.is_empty:
                continue
            if char.ch.isspace():
                break
            word.append(char)
        end = line_end(no)
        if not word or end is None:
            continue
        high = min(high, end + space + (word[-1].bbox.x1 - word[0].bbox.x0) * ratio)
    return low, high


# --------------------------------------------------------------------------- #
# Writing Word
# --------------------------------------------------------------------------- #
def _twips(points: float) -> int:
    return int(round(points * 20))


def _set(parent, tag: str, **attrs):
    element = parent.find(qn(tag))
    if element is None:
        element = OxmlElement(tag)
        parent.append(element)
    for key, value in attrs.items():
        element.set(qn(key), str(value))
    return element


def _ppr_order(ppr) -> None:
    """Put pPr children in schema order (Word is strict about it)."""
    order = ["w:pStyle", "w:keepNext", "w:keepLines", "w:pageBreakBefore", "w:widowControl", "w:numPr",
             "w:tabs", "w:spacing", "w:ind", "w:jc"]
    children = list(ppr)
    children.sort(key=lambda e: order.index(e.tag.replace("{" + _W + "}", "w:")) if e.tag.replace("{" + _W + "}", "w:") in order else len(order))
    for child in children:
        ppr.remove(child)
        ppr.append(child)


class _Writer:
    def __init__(self, session: DocumentSession, models: list[PageModel], fonts: FontBox) -> None:
        self.session = session
        self.models = models
        self.fonts = fonts
        self.doc = Document()
        self.body = self.doc.element.body
        for p in list(self.body.iterchildren(qn("w:p"))):
            self.body.remove(p)
        first = models[0]
        texts = [b for m in models for b in m.blocks]
        lefts = [min(s.left, s.x0, s.box_x0, s.marker_x if s.marker_x is not None else s.x0)
                 for b in texts for s in b.segments]
        rights = [r for b in texts for s in b.segments for r in (s.right, s.end) if r != float("inf")]
        rights += [max((c.bbox.x1 for no in range(len(s.para.lines)) for c in s.para.editable_chars(no)
                        if not c.bbox.is_empty), default=0) for b in texts for s in b.segments]
        tops = [b.baseline - _BASELINE * b.pitch for m in models for b in m.blocks[:1]]
        bottoms = [b.baseline - _BASELINE * b.pitch + b.pitch * b.lines for b in texts]
        self.left = max(0.0, min(lefts, default=36.0) - 0.5)
        self.right = max(0.0, first.width - max(rights, default=first.width - 36.0) - 0.5)
        self.top = max(0.0, min(tops, default=36.0) - 0.5)
        self.bottom = max(0.0, min(first.height - max(bottoms, default=first.height - 36.0) - 1.0, 36.0))
        self.column_right = first.width - self.right
        section = self.doc.sections[0]
        section.page_width, section.page_height = Pt(first.width), Pt(first.height)
        section.left_margin, section.right_margin = Pt(self.left), Pt(self.right)
        section.top_margin, section.bottom_margin = Pt(self.top), Pt(self.bottom)
        section.header_distance = section.footer_distance = Pt(0)
        self._image_no = 0
        self._bullets: dict[tuple, int] = {}

    # -------------------------------------------------------------- document
    def build(self) -> bytes:
        for pno, model in enumerate(self.models):
            cursor = self.top
            # A page that ran full continues by Word's own pagination, so text
            # deleted later lets what follows move up; a page that ended early
            # on purpose keeps a hard page break.
            natural = pno > 0 and self._natural(pno - 1)
            chain = self._chain(pno) if natural else 0
            placed: list[tuple] = []
            for no, block in enumerate(model.blocks):
                origin = cursor
                # Word ignores space above a paragraph that pagination puts at
                # the top of a page; give it the space its kind of paragraph
                # has elsewhere, which it shows once text above is deleted
                # and it moves up into the page before.
                flow_gap = self._flow_gap(block) if natural and no == 0 else None
                paragraph, cursor, top = self._block(
                    block, cursor, page_break=(no == 0 and pno > 0 and not natural),
                    keep_next=no < chain - 1, keep_lines=no < chain, before=flow_gap,
                )
                # Word measures "relative to paragraph" from where the
                # paragraph's space above begins, not from its first line.
                placed.append((paragraph, top, origin))
            if not model.blocks:
                placed.append((self._empty(page_break=pno > 0), self.top, self.top))
            if model.art:
                self._art(placed, model)
        self._background()
        self._default_font()
        out = io.BytesIO()
        self.doc.save(out)
        return out.getvalue()

    def _body(self, block: Block) -> tuple[float, float]:
        """Top and bottom of a block's lines, as Word lays them out."""
        top = block.baseline - _BASELINE * block.pitch
        return top, top + block.pitch * block.lines

    def _natural(self, pno: int) -> bool:
        """Whether page ``pno`` ended because it was full (not on purpose)."""
        blocks = self.models[pno].blocks
        if not blocks:
            return False
        height = self.models[pno].height
        if len(blocks) > 1:
            top, _bottom = self._body(blocks[-1])
            if top >= height * 0.88 and top - self._body(blocks[-2])[1] >= 12:
                # A footer drawn as text: it would float up with the text if
                # the page flowed, so this page keeps its hard break.
                return False
        limit = self.models[pno].height - self.bottom
        free = limit - self._body(blocks[-1])[1]
        return free <= _NATURAL_SLACK * (limit - self.top)

    def _chain(self, pno: int) -> int:
        """How many paragraphs at the top of page ``pno`` must stay together.

        The shortest run that would not fit into the space left at the end of
        the page before: kept together ("keep with next", "keep lines
        together"), it cannot move up when the file is opened, so Word starts
        the page where the PDF did; delete text above it and it moves up.
        """
        blocks = self.models[pno].blocks
        previous = self.models[pno - 1].blocks
        if not blocks:
            return 0
        free = (self.models[pno - 1].height - self.bottom) - self._body(previous[-1])[1] if previous else 0.0
        gaps = [self._body(b)[0] - self._body(a)[1] for a, b in zip(previous, previous[1:])]
        needed = statistics.median(gaps) if gaps else 0.0
        for no, block in enumerate(blocks):
            top, bottom = self._body(block)
            if no > 0:
                needed += top - self._body(blocks[no - 1])[1]
            needed += bottom - top
            if needed > free + 0.5:
                return no + 1
        return len(blocks)

    def _flow_gap(self, block: Block) -> float:
        """The space above paragraphs that look like ``block``, where they
        follow other text: a heading's usual gap, an item's usual gap."""
        def look(b: Block):
            piece = next((pc for seg in b.segments for pc in seg.pieces), None)
            return (piece.face, piece.size, piece.bold, b.segments[0].marker is not None) if piece else None

        mine = look(block)
        same, every = [], []
        for model in self.models:
            for previous, current in zip(model.blocks, model.blocks[1:]):
                gap = self._body(current)[0] - self._body(previous)[1]
                if gap < 0:
                    continue
                every.append(gap)
                if mine is not None and look(current) == mine:
                    same.append(gap)
        pool = same or every
        return statistics.median(pool) if pool else 0.0

    def _empty(self, page_break: bool):
        p = OxmlElement("w:p")
        ppr = _set(p, "w:pPr")
        if page_break:
            _set(ppr, "w:pageBreakBefore")
        self.body.insert(len(self.body) - 1, p)
        return p

    # ---------------------------------------------------------------- blocks
    def _block(self, block: Block, cursor: float, page_break: bool, keep_next: bool = False, keep_lines: bool = False,
               before: float | None = None):
        top = block.baseline - _BASELINE * block.pitch
        at_page_top = before is not None
        before = max(0, _twips(before if at_page_top else top - cursor))
        p = OxmlElement("w:p")
        ppr = _set(p, "w:pPr")
        if keep_next:
            _set(ppr, "w:keepNext")
        if keep_lines:
            _set(ppr, "w:keepLines")
        if page_break:
            _set(ppr, "w:pageBreakBefore")
        _set(ppr, "w:widowControl", **{"w:val": "0"})
        _set(ppr, "w:spacing", **{"w:before": before, "w:after": 0, "w:line": _twips(block.pitch),
                                  "w:lineRule": "exact", "w:beforeAutospacing": 0, "w:afterAutospacing": 0})
        lead = block.segments[0]
        shared = len(block.segments) > 1
        right_edge = self.column_right if shared or lead.right == float("inf") else min(lead.right, self.column_right)
        right_indent = max(0, _twips(self.column_right - right_edge))
        if lead.marker is not None:
            text_x = lead.box_x0 if lead.lines > 1 else lead.x0
            _set(ppr, "w:ind", **{"w:left": _twips(text_x - self.left), "w:hanging": _twips(text_x - lead.marker_x),
                                  "w:right": right_indent})
        elif lead.align in ("center", "right") and not shared:
            _set(ppr, "w:ind", **{"w:left": max(0, _twips(lead.left - self.left)), "w:right": right_indent})
        else:
            offset = lead.x0 - lead.box_x0
            _set(ppr, "w:ind", **{"w:left": _twips(lead.box_x0 - self.left),
                                  ("w:firstLine" if offset >= 0 else "w:hanging"): _twips(abs(offset)),
                                  "w:right": right_indent})
        if not shared and lead.align in ("center", "right", "justify"):
            _set(ppr, "w:jc", **{"w:val": {"center": "center", "right": "right", "justify": "both"}[lead.align]})
        tabs = []
        if lead.marker is not None:
            text_x = lead.box_x0 if lead.lines > 1 else lead.x0
            tabs.append(("left", text_x))
        for seg in block.segments[1:]:
            right_aligned = seg.para.align == "right" or abs(seg.end - self._text_right()) < 3
            tabs.append(("right", min(seg.end + 0.3, self.column_right)) if right_aligned else ("left", seg.x0))
        if tabs:
            tab_el = _set(ppr, "w:tabs")
            for kind, x in tabs:
                tab = OxmlElement("w:tab")
                tab.set(qn("w:val"), kind)
                tab.set(qn("w:pos"), str(_twips(x - self.left)))
                tab_el.append(tab)
        _ppr_order(ppr)

        if lead.marker is not None:
            # A real Word bullet, not a typed one: Enter at the end of the item
            # starts the next with the same dot in the same place.
            num = _set(ppr, "w:numPr")
            _set(num, "w:ilvl", **{"w:val": 0})
            _set(num, "w:numId", **{"w:val": self._bullet(lead.marker)})
            _ppr_order(ppr)
        for no, seg in enumerate(block.segments):
            if no > 0:
                self._tab(p)
            self._pieces(p, seg.pieces)
        self.body.insert(len(self.body) - 1, p)
        # At the top of a page Word ignores the space above: the line starts at the margin.
        actual_top = cursor if at_page_top else cursor + before / 20.0
        return p, actual_top + block.pitch * block.lines, actual_top

    def _text_right(self) -> float:
        """The right edge of the text column: where right-aligned dates end."""
        if not hasattr(self, "_right_edge"):
            self._right_edge = max((s.end for m in self.models for b in m.blocks for s in b.segments), default=0)
        return self._right_edge

    # ------------------------------------------------------------------ runs
    def _pieces(self, p, pieces: list[Piece]) -> None:
        for piece in pieces:
            if piece.link:
                rid = self.doc.part.relate_to(piece.link, RT.HYPERLINK, is_external=True)
                link = OxmlElement("w:hyperlink")
                link.set(qn("r:id"), rid)
                self._run(link, piece)
                p.append(link)
            else:
                self._run(p, piece)

    def _bullet(self, marker: Piece) -> int:
        """The numbering (one bullet level) that draws ``marker`` as it is in the PDF."""
        key = (marker.text, marker.face, marker.bold, marker.italic, marker.color, marker.size, marker.spacing)
        if key in self._bullets:
            return self._bullets[key]
        numbering = self.doc.part.numbering_part.element
        abstract_id = 1 + max((int(a.get(qn("w:abstractNumId"))) for a in numbering.findall(qn("w:abstractNum"))),
                              default=-1)
        abstract = OxmlElement("w:abstractNum")
        abstract.set(qn("w:abstractNumId"), str(abstract_id))
        _set(abstract, "w:multiLevelType", **{"w:val": "singleLevel"})
        level = _set(abstract, "w:lvl", **{"w:ilvl": 0})
        _set(level, "w:start", **{"w:val": 1})
        _set(level, "w:numFmt", **{"w:val": "bullet"})
        _set(level, "w:lvlText", **{"w:val": marker.text})
        _set(level, "w:lvlJc", **{"w:val": "left"})
        self._rpr(level, marker)
        nums = numbering.findall(qn("w:num"))
        if nums:
            nums[0].addprevious(abstract)
        else:
            numbering.append(abstract)
        num = numbering.add_num(abstract_id)
        self._bullets[key] = num.numId
        return num.numId

    def _run(self, parent, piece: Piece) -> None:
        r = OxmlElement("w:r")
        self._rpr(r, piece)
        t = OxmlElement("w:t")
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        t.text = piece.text
        r.append(t)
        parent.append(r)

    def _rpr(self, parent, piece: Piece) -> None:
        face = self.fonts.face(piece.face, piece.bold, piece.italic)
        rpr = _set(parent, "w:rPr")
        fonts = _set(rpr, "w:rFonts")
        for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
            fonts.set(qn(attr), face.family)
        if face.bold:
            _set(rpr, "w:b")
            _set(rpr, "w:bCs")
        if face.italic:
            _set(rpr, "w:i")
            _set(rpr, "w:iCs")
        _set(rpr, "w:color", **{"w:val": piece.color or "000000"})
        if piece.spacing:
            _set(rpr, "w:spacing", **{"w:val": piece.spacing})
        half, scale = _word_size(piece.size)
        if scale != 100:
            _set(rpr, "w:w", **{"w:val": scale})
        _set(rpr, "w:kern", **{"w:val": 2})
        _set(rpr, "w:sz", **{"w:val": half})
        _set(rpr, "w:szCs", **{"w:val": half})

    def _tab(self, p) -> None:
        r = OxmlElement("w:r")
        r.append(OxmlElement("w:tab"))
        p.append(r)

    # ------------------------------------------------------------ shapes, art
    def _art(self, placed: list[tuple], model: PageModel) -> None:
        """Shapes and pictures behind the text, each anchored to the paragraph
        it sits under (a heading's rule, a box behind a section), so it moves
        with the text when an edit moves the paragraph."""
        for art in model.art:
            paragraph, _top, origin = placed[0]
            for candidate, candidate_top, candidate_origin in placed:
                if candidate_top <= art.rect.y0 + 0.5:
                    paragraph, origin = candidate, candidate_origin
            offset = art.rect.y0 - origin
            if art.kind == "fill":
                self._shape(paragraph, art, offset)
            elif art.png:
                self._picture(paragraph, art, offset)

    def _anchor(self, rect: fitz.Rect, name: str, graphic: str, offset: float) -> str:
        self._image_no += 1
        return (
            '<w:r xmlns:w="{W}" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
            'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
            'xmlns:r="{R}"><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="{z}" behindDoc="1" '
            'locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="page"><wp:posOffset>{x}</wp:posOffset></wp:positionH>'
            '<wp:positionV relativeFrom="paragraph"><wp:posOffset>{y}</wp:posOffset></wp:positionV>'
            '<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            '<wp:docPr id="{id}" name="{name} {id}"/><wp:cNvGraphicFramePr/>'
            '{graphic}</wp:anchor></w:drawing></w:r>'
        ).format(W=_W, R=_R, z=251658240 + self._image_no, x=int(rect.x0 * _EMU), y=int(round(offset * _EMU)),
                 cx=max(1, int(rect.width * _EMU)), cy=max(1, int(rect.height * _EMU)),
                 id=self._image_no, name=name, graphic=graphic)

    def _shape(self, paragraph, art: Art, offset: float) -> None:
        rect = art.rect
        graphic = (
            '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
            '<wps:wsp><wps:cNvSpPr/><wps:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
            '<a:ln><a:noFill/></a:ln></wps:spPr><wps:bodyPr/></wps:wsp></a:graphicData></a:graphic>'
        ).format(cx=max(1, int(rect.width * _EMU)), cy=max(1, int(rect.height * _EMU)), color=art.color or "000000")
        self._insert(paragraph, self._anchor(rect, "Shape", graphic, offset))

    def _picture(self, paragraph, art: Art, offset: float) -> None:
        from docx.opc.part import Part
        from docx.opc.packuri import PackURI

        self._picture_no = getattr(self, "_picture_no", 0) + 1
        part = Part(PackURI("/word/media/art{0}.png".format(self._picture_no)), "image/png", art.png, self.doc.part.package)
        rid = self.doc.part.relate_to(part, RT.IMAGE)
        rect = art.rect
        graphic = (
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="art.png"/><pic:cNvPicPr/></pic:nvPicPr>'
            '<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>'
        ).format(rid=rid, cx=max(1, int(rect.width * _EMU)), cy=max(1, int(rect.height * _EMU)))
        self._insert(paragraph, self._anchor(rect, "Picture", graphic, offset))

    def _insert(self, paragraph, xml: str) -> None:
        from lxml import etree

        run = etree.fromstring(xml)
        ppr = paragraph.find(qn("w:pPr"))
        position = list(paragraph).index(ppr) + 1 if ppr is not None else 0
        paragraph.insert(position, run)

    def _default_font(self) -> None:
        """The body font as the document default: tabs, paragraph marks and
        text typed into an empty paragraph use it instead of Calibri."""
        families = [face.family for face in self.fonts.faces.values() if not face.bold and not face.italic]
        if not families:
            return
        family = statistics.mode(families)
        normal = self.doc.styles["Normal"]
        normal.font.name = family
        fonts = normal.element.get_or_add_rPr().get_or_add_rFonts()
        for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
            fonts.set(qn(attr), family)
        for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:cstheme", "w:eastAsiaTheme"):
            fonts.attrib.pop(qn(attr), None)
        sizes = [p.size for m in self.models for b in m.blocks for s in b.segments for p in s.pieces]
        if sizes:
            half, _scale = _word_size(statistics.mode(sizes))
            normal.font.size = Pt(half / 2)

    def _background(self) -> None:
        colours = [m.background for m in self.models if m.background]
        if not colours:
            return
        colour = statistics.mode(colours)
        background = OxmlElement("w:background")
        background.set(qn("w:color"), colour)
        self.doc.element.insert(0, background)
        _settings_flag(self.doc.settings.element, "w:displayBackgroundShape")


# Children of w:settings that come before the flags we add, in schema order.
_SETTINGS_BEFORE = ["w:writeProtection", "w:view", "w:zoom", "w:removePersonalInformation",
                    "w:removeDateAndTime", "w:doNotDisplayPageBoundaries", "w:displayBackgroundShape",
                    "w:printPostScriptOverText", "w:printFractionalCharacterWidth", "w:printFormsData"]


def _settings_flag(settings, tag: str) -> None:
    """Add an empty flag element to w:settings at its place in the schema."""
    if settings.find(qn(tag)) is not None:
        return
    allowed = _SETTINGS_BEFORE[: _SETTINGS_BEFORE.index(tag)] if tag in _SETTINGS_BEFORE else _SETTINGS_BEFORE
    position = 0
    for no, child in enumerate(settings):
        if child.tag in {qn(t) for t in allowed}:
            position = no + 1
    settings.insert(position, OxmlElement(tag))


def to_docx(session: DocumentSession, pages: list[int] | None = None, notes: list[str] | None = None) -> bytes | None:
    """Write the document as Word, or ``None`` when its layout needs pdf2docx.

    ``notes`` collects what the person should know about the result, such as
    a font the PDF only carries part of.
    """
    with session.lock:
        doc = session.doc
        numbers = list(pages) if pages else list(range(doc.page_count))
        if not numbers:
            return None
        sizes = {(round(doc[n].rect.width), round(doc[n].rect.height)) for n in numbers}
        if len(sizes) != 1:
            if notes is not None:
                notes.append("Pages of different sizes were converted with the general converter, so they may "
                             "not match the PDF exactly.")
            return None
        library = fontsvc.build_library(session)
        try:
            models = [_page_model(session, n, library) for n in numbers]
        except Unsupported as exc:
            if notes is not None:
                notes.append("This layout ({0}) was converted with the general converter, so it may not "
                             "match the PDF exactly.".format(exc))
            return None
        if not any(m.blocks for m in models):
            return None
        fonts = FontBox(doc, library)
        texts: dict[str, str] = {}
        for piece in (piece for m in models for b in m.blocks for seg in b.segments
                      for piece in seg.pieces + ([seg.marker] if seg.marker else [])):
            texts[piece.face] = texts.get(piece.face, "") + piece.text
        fonts.prepare(texts)
        writer = _Writer(session, models, fonts)
        _settings_flag(writer.doc.settings.element, "w:embedTrueTypeFonts")
        data = writer.build()
        fonts.finish()
        if notes is not None:
            for label in sorted(fonts.incomplete):
                family = label.split(" Bold")[0].split(" Italic")[0]
                notes.append(
                    "{0} is only partly embedded in this PDF: letters it never used will not show if you type "
                    "them in Word. Install the free {1} font on the computer you edit on (or add it to the "
                    "editor's fonts folder) to type anything in it.".format(label, family)
                )
        return _embed_fonts(data, fonts.programs)
