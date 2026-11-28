"""Word -> PDF for documents laid out like docx_writer writes them.

The server has no LibreOffice (it needs more memory than the host has), and
LibreOffice would not place lines the way Word does anyway. Documents that
docx_writer produced -- and the same documents after editing in Word or in the
editor's Word view -- use a small part of Word: paragraphs with exact line
heights, spacing, indents and tab stops, runs with embedded fonts, links,
page breaks, and shapes or pictures placed on the page. This draws exactly
that, with Word's rules, so a PDF -> Word -> PDF round trip comes back as it
went out:

* a line's baseline sits 80% of the way down its exact-height line box;
* lines break greedily at spaces (and after hyphens), measured with the
  embedded fonts at the size Word uses, plus each run's character spacing;
* tab stops (left, right, centre) and the hanging indent place text as Word
  does; a paragraph that no longer fits continues on the next page.

Bullets are Word numbering with one bullet level: the dot is drawn in the
level's font, followed by its tab. ``to_pdf`` returns ``None`` for documents
using anything else (tables, numbered lists, text boxes, sections), so the caller can fall back.
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field

import fitz
from lxml import etree

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_NS = {"w": _W, "r": _R, "wp": _WP, "a": _A, "pic": _PIC, "wps": _WPS}
_EMU = 12700.0
_BASELINE = 0.8          # Word: baseline 80% down an exact-height line box
_DEFAULT_TAB = 36.0      # Word's default tab interval, 0.5in

# Body content this renderer draws; anything else means "not ours".
_BODY_OK = {"p", "sectPr", "bookmarkStart", "bookmarkEnd", "proofErr"}
_PARA_OK = {"pPr", "r", "hyperlink", "bookmarkStart", "bookmarkEnd", "proofErr", "smartTag",
            "fldSimple", "ins", "del", "permStart", "permEnd"}


def _w(tag: str) -> str:
    return "{%s}%s" % (_W, tag)


def _local(element) -> str:
    return etree.QName(element).localname


def _twips(value, default: float = 0.0) -> float:
    try:
        return float(value) / 20.0
    except (TypeError, ValueError):
        return default


def _attr(element, name: str):
    return None if element is None else element.get(_w(name))


def _on(element) -> bool:
    """A w:b / w:i style toggle: present and not switched off."""
    if element is None:
        return False
    return (element.get(_w("val")) or "1").lower() not in ("0", "false", "off", "none")


class Unsupported(Exception):
    pass


# --------------------------------------------------------------------------- #
# Reading the package
# --------------------------------------------------------------------------- #
@dataclass
class RunStyle:
    font: str = ""
    size: float = 11.0          # effective size in points (half points x horizontal scale)
    bold: bool = False
    italic: bool = False
    color: tuple = (0, 0, 0)
    spacing: float = 0.0        # extra advance per character, points
    underline: bool = False
    strike: bool = False


@dataclass
class Item:
    """One thing in a paragraph's flow."""
    kind: str                   # "text" | "tab" | "break" | "anchor"
    text: str = ""
    style: RunStyle | None = None
    link: str | None = None
    anchor: dict | None = None


@dataclass
class Para:
    items: list[Item]
    before: float = 0.0
    after: float = 0.0
    line: float | None = None   # exact line height; None = Word's single spacing
    line_auto: float = 1.0      # multiple for "auto" spacing
    left: float = 0.0
    right: float = 0.0
    first: float = 0.0          # first-line offset (negative = hanging)
    align: str = "left"
    tabs: list[tuple[str, float]] = field(default_factory=list)
    page_break: bool = False
    keep_next: bool = False
    keep_lines: bool = False


class Package:
    def __init__(self, data: bytes) -> None:
        self.zip = zipfile.ZipFile(io.BytesIO(data))
        self.names = set(self.zip.namelist())
        self.document = etree.fromstring(self.zip.read("word/document.xml"))
        self.rels = self._rels("word/_rels/document.xml.rels")
        self.fonts = self._fonts()
        self.default_run, self.default_para = self._defaults()
        self.numbering = self._numbering()

    def _rels(self, path: str) -> dict[str, tuple[str, str]]:
        if path not in self.names:
            return {}
        root = etree.fromstring(self.zip.read(path))
        return {r.get("Id"): (r.get("Target"), r.get("TargetMode") or "") for r in root}

    def media(self, rid: str) -> bytes | None:
        target = self.rels.get(rid, ("", ""))[0]
        path = "word/" + target.lstrip("/") if not target.startswith("word/") else target
        path = re.sub(r"[^/]+/\.\./", "", path)
        return self.zip.read(path) if path in self.names else None

    def _fonts(self) -> dict[tuple[str, bool, bool], bytes]:
        """Embedded programs, de-obfuscated, by (family, bold, italic)."""
        out: dict[tuple[str, bool, bool], bytes] = {}
        if "word/fontTable.xml" not in self.names:
            return out
        table = etree.fromstring(self.zip.read("word/fontTable.xml"))
        rels = self._rels("word/_rels/fontTable.xml.rels")
        slots = {"embedRegular": (False, False), "embedBold": (True, False),
                 "embedItalic": (False, True), "embedBoldItalic": (True, True)}
        for font in table.findall("w:font", _NS):
            name = font.get(_w("name"))
            for child in font:
                slot = slots.get(_local(child))
                if slot is None:
                    continue
                rid = child.get("{%s}id" % _R)
                key = child.get(_w("fontKey")) or ""
                target = rels.get(rid, ("", ""))[0]
                path = "word/" + target
                if path not in self.names:
                    continue
                data = self.zip.read(path)
                if key:
                    digits = bytes.fromhex(key.strip("{}").replace("-", ""))[::-1]
                    data = bytes(b ^ digits[i % 16] for i, b in enumerate(data[:32])) + data[32:]
                out[(name, *slot)] = data
        return out

    def _numbering(self) -> dict[str, dict[str, etree._Element]]:
        """numId -> {ilvl: w:lvl} from word/numbering.xml (level overrides included)."""
        if "word/numbering.xml" not in self.names:
            return {}
        root = etree.fromstring(self.zip.read("word/numbering.xml"))
        abstract = {a.get(_w("abstractNumId")): {l.get(_w("ilvl")): l for l in a.findall("w:lvl", _NS)}
                    for a in root.findall("w:abstractNum", _NS)}
        out = {}
        for num in root.findall("w:num", _NS):
            levels = dict(abstract.get(_attr(num.find("w:abstractNumId", _NS), "val"), {}))
            for override in num.findall("w:lvlOverride", _NS):
                level = override.find("w:lvl", _NS)
                if level is not None:
                    levels[override.get(_w("ilvl"))] = level
            out[num.get(_w("numId"))] = levels
        return out

    def bullet(self, num_pr) -> etree._Element | None:
        """The bullet level a paragraph's w:numPr points at; None for no list."""
        num_id = _attr(num_pr.find("w:numId", _NS), "val")
        if num_id in (None, "0"):
            return None
        level = self.numbering.get(num_id, {}).get(_attr(num_pr.find("w:ilvl", _NS), "val") or "0")
        if level is None:
            raise Unsupported("missing numbering")
        if _attr(level.find("w:numFmt", _NS), "val") != "bullet":
            raise Unsupported("numbered list")
        return level

    def _defaults(self) -> tuple[RunStyle, Para]:
        run, para = RunStyle(), Para(items=[])
        if "word/styles.xml" not in self.names:
            return run, para
        styles = etree.fromstring(self.zip.read("word/styles.xml"))
        for rpr in styles.findall("w:docDefaults/w:rPrDefault/w:rPr", _NS):
            run = _run_style(rpr, run)
        for ppr in styles.findall("w:docDefaults/w:pPrDefault/w:pPr", _NS):
            _para_props(ppr, para)
        for style in styles.findall("w:style", _NS):
            if style.get(_w("type")) == "paragraph" and style.get(_w("default")) in ("1", "true"):
                rpr = style.find("w:rPr", _NS)
                if rpr is not None:
                    run = _run_style(rpr, run)
                ppr = style.find("w:pPr", _NS)
                if ppr is not None:
                    _para_props(ppr, para)
        return run, para


def _run_style(rpr, base: RunStyle) -> RunStyle:
    style = RunStyle(**base.__dict__)
    if rpr is None:
        return style
    fonts = rpr.find("w:rFonts", _NS)
    if fonts is not None and (fonts.get(_w("ascii")) or fonts.get(_w("hAnsi"))):
        style.font = fonts.get(_w("ascii")) or fonts.get(_w("hAnsi"))
    half = _attr(rpr.find("w:sz", _NS), "val")
    scale = _attr(rpr.find("w:w", _NS), "val")
    if half:
        style.size = float(half) / 2
    if scale:
        style.size = style.size * float(scale) / 100       # draw the width Word draws
    if rpr.find("w:b", _NS) is not None:
        style.bold = _on(rpr.find("w:b", _NS))
    if rpr.find("w:i", _NS) is not None:
        style.italic = _on(rpr.find("w:i", _NS))
    color = _attr(rpr.find("w:color", _NS), "val")
    if color and re.fullmatch(r"[0-9A-Fa-f]{6}", color):
        style.color = tuple(int(color[i:i + 2], 16) / 255 for i in (0, 2, 4))
    spacing = _attr(rpr.find("w:spacing", _NS), "val")
    if spacing:
        style.spacing = _twips(spacing)
    underline = _attr(rpr.find("w:u", _NS), "val")
    if rpr.find("w:u", _NS) is not None:
        style.underline = (underline or "single") != "none"
    if rpr.find("w:strike", _NS) is not None:
        style.strike = _on(rpr.find("w:strike", _NS))
    return style


def _para_props(ppr, para: Para) -> None:
    if ppr is None:
        return
    for child in ppr:
        name = _local(child)
        if name == "pageBreakBefore":
            para.page_break = _on(child)
        elif name == "keepNext":
            para.keep_next = _on(child)
        elif name == "keepLines":
            para.keep_lines = _on(child)
        elif name == "spacing":
            if child.get(_w("before")) is not None:
                para.before = _twips(child.get(_w("before")))
            if child.get(_w("after")) is not None:
                para.after = _twips(child.get(_w("after")))
            line, rule = child.get(_w("line")), child.get(_w("lineRule")) or "auto"
            if line is not None:
                if rule in ("exact", "atLeast"):
                    para.line = _twips(line)
                else:
                    para.line, para.line_auto = None, float(line) / 240
        elif name == "ind":
            left = child.get(_w("left")) or child.get(_w("start"))
            right = child.get(_w("right")) or child.get(_w("end"))
            if left is not None:
                para.left = _twips(left)
            if right is not None:
                para.right = _twips(right)
            if child.get(_w("hanging")) is not None:
                para.first = -_twips(child.get(_w("hanging")))
            elif child.get(_w("firstLine")) is not None:
                para.first = _twips(child.get(_w("firstLine")))
        elif name == "jc":
            value = child.get(_w("val")) or "left"
            para.align = {"both": "justify", "distribute": "justify", "start": "left", "end": "right"}.get(value, value)
        elif name == "tabs":
            para.tabs = sorted(
                ((tab.get(_w("val")) or "left", _twips(tab.get(_w("pos"))))
                 for tab in child.findall("w:tab", _NS) if tab.get(_w("val")) != "clear"),
                key=lambda t: t[1],
            )
        elif name in ("framePr", "sectPr"):
            raise Unsupported(name)


def _paragraphs(pkg: Package) -> list[Para]:
    body = pkg.document.find("w:body", _NS)
    if body is None:
        raise Unsupported("no body")
    out = []
    for child in body:
        name = _local(child)
        if name not in _BODY_OK:
            raise Unsupported(name)
        if name != "p":
            continue
        base = pkg.default_para
        para = Para(items=[], before=base.before, after=base.after, line=base.line, line_auto=base.line_auto,
                    left=base.left, right=base.right, first=base.first, align=base.align, tabs=list(base.tabs),
                    keep_next=base.keep_next, keep_lines=base.keep_lines)
        ppr = child.find("w:pPr", _NS)
        if ppr is not None and ppr.find("w:pStyle", _NS) is not None:
            raise Unsupported("paragraph style")
        num_pr = ppr.find("w:numPr", _NS) if ppr is not None else None
        level = pkg.bullet(num_pr) if num_pr is not None else None
        if level is not None:
            _para_props(level.find("w:pPr", _NS), para)
        _para_props(ppr, para)
        for element in child:
            if _local(element) not in _PARA_OK:
                raise Unsupported(_local(element))
        if level is not None:
            # The dot: the paragraph mark's look with the level's own on top.
            mark = _run_style(ppr.find("w:rPr", _NS), pkg.default_run)
            style = _run_style(level.find("w:rPr", _NS), mark)
            text = _attr(level.find("w:lvlText", _NS), "val") or ""
            if text:
                para.items.append(Item("text", text, style))
            suffix = _attr(level.find("w:suff", _NS), "val") or "tab"
            if suffix == "tab":
                para.items.append(Item("tab", style=style))
            elif suffix == "space":
                para.items.append(Item("text", " ", style))
        _collect(pkg, child, para.items, None)
        out.append(para)
    return out


def _collect(pkg: Package, parent, items: list[Item], link: str | None) -> None:
    for element in parent:
        name = _local(element)
        if name == "r":
            _run(pkg, element, items, link)
        elif name == "hyperlink":
            target = pkg.rels.get(element.get("{%s}id" % _R), ("", ""))[0] or None
            _collect(pkg, element, items, target)
        elif name in ("ins", "smartTag", "fldSimple"):
            _collect(pkg, element, items, link)


def _run(pkg: Package, run, items: list[Item], link: str | None) -> None:
    style = _run_style(run.find("w:rPr", _NS), pkg.default_run)
    for element in run:
        name = _local(element)
        if name == "t":
            text = element.text or ""
            if text:
                items.append(Item("text", text, style, link))
        elif name == "tab":
            items.append(Item("tab", style=style, link=link))
        elif name in ("br", "cr"):
            if element.get(_w("type")) in ("page", "column"):
                raise Unsupported("page break in a run")
            items.append(Item("break", style=style))
        elif name in ("drawing", "AlternateContent"):
            # Word saves shapes as mc:AlternateContent: a DrawingML choice and
            # an old VML fallback. The choice is the same w:drawing.
            drawings = [element] if name == "drawing" else [
                d for choice in element if _local(choice) == "Choice" for d in choice if _local(d) == "drawing"]
            if not drawings:
                raise Unsupported("alternate content without a drawing")
            for drawing in drawings:
                for anchor in drawing:
                    if _local(anchor) == "inline":
                        raise Unsupported("inline picture")
                    items.append(Item("anchor", anchor=_anchor(pkg, anchor)))
        elif name in ("rPr", "lastRenderedPageBreak", "softHyphen", "noBreakHyphen"):
            if name == "noBreakHyphen":
                items.append(Item("text", "-", style, link))
        elif name in ("fldChar", "instrText"):
            continue
        else:
            raise Unsupported(name)


def _anchor(pkg: Package, anchor) -> dict:
    def position(axis: str) -> tuple[str, float]:
        element = anchor.find("wp:position%s" % axis, _NS)
        if element is None:
            raise Unsupported("anchor without position")
        offset = element.find("wp:posOffset", _NS)
        if offset is None:
            raise Unsupported("aligned anchor")
        return element.get("relativeFrom") or "page", float(offset.text) / _EMU

    (rel_x, x), (rel_y, y) = position("H"), position("V")
    extent = anchor.find("wp:extent", _NS)
    width, height = float(extent.get("cx")) / _EMU, float(extent.get("cy")) / _EMU
    out = {"x": x, "y": y, "rel_x": rel_x, "rel_y": rel_y, "w": width, "h": height,
           "behind": anchor.get("behindDoc") in ("1", "true")}
    fill = anchor.find(".//wps:spPr/a:solidFill/a:srgbClr", _NS)
    blip = anchor.find(".//pic:blipFill/a:blip", _NS)
    if fill is not None:
        out["fill"] = tuple(int(fill.get("val")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    elif blip is not None:
        image = pkg.media(blip.get("{%s}embed" % _R))
        colour = _solid(image)
        if colour is not None:
            out["fill"] = colour      # a rule saved as a stretched one-pixel picture
        else:
            out["image"] = image
    else:
        raise Unsupported("shape kind")
    return out


def _solid(image: bytes | None) -> tuple | None:
    """The colour of a one-pixel picture (how the editor saves rules and boxes).

    Drawn as a filled rectangle it stays as crisp as the PDF's own rule; a
    picture half a point tall would print as a full dark pixel row.
    """
    if not image:
        return None
    try:
        pix = fitz.Pixmap(image)
    except Exception:
        return None
    if pix.width * pix.height != 1:
        return None
    rgb = pix.pixel(0, 0)[:3]
    return tuple(c / 255 for c in rgb)


# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #
class Fonts:
    """fitz fonts for runs: the embedded program, an installed copy, or Helvetica."""

    def __init__(self, pkg: Package) -> None:
        self.pkg = pkg
        self.cache: dict[tuple[str, bool, bool], tuple[fitz.Font, str]] = {}

    def get(self, style: RunStyle) -> tuple[fitz.Font, str]:
        key = (style.font, style.bold, style.italic)
        if key in self.cache:
            return self.cache[key]
        data = None
        for slot in (key, (style.font, style.bold, False), (style.font, False, style.italic), (style.font, False, False)):
            data = self.pkg.fonts.get(slot)
            if data:
                break
        if data is None:
            from app.services import docx_writer

            for path in docx_writer._installed_index().get((style.font.lower(), style.bold, style.italic), []):
                data = docx_writer._truetype_file(path)
                if data:
                    break
        if data:
            font = fitz.Font(fontbuffer=data)
            name = "F{0}".format(len(self.cache))
        else:
            base = {(False, False): "helv", (True, False): "hebo", (False, True): "heit", (True, True): "hebi"}[
                (style.bold, style.italic)]
            font, name = fitz.Font(base), base
        self.cache[key] = (font, name)
        return font, name


@dataclass
class Glyphs:
    """A piece of a line drawn in one go."""
    text: str
    style: RunStyle
    link: str | None
    x: float = 0.0
    width: float = 0.0


@dataclass
class Line:
    pieces: list[Glyphs]
    top: float
    height: float
    page: int


def _advance(fonts: Fonts, style: RunStyle, text: str) -> float:
    font, _name = fonts.get(style)
    return font.text_length(text, fontsize=style.size) + style.spacing * len(text)


_TOKEN = re.compile(r"[  ]+|[^  ]+?-(?=[A-Za-z])|[^  ]+")


def _words(items: list[Item]) -> list[list[Item]]:
    """Split the flow into unbreakable units: a word (with any run changes
    inside it) and the spaces after it. A line may break after spaces and
    after a hyphen between letters, as in Word."""
    units: list[list[Item]] = []
    current: list[Item] = []
    closed = False
    for item in items:
        if item.kind != "text":
            if current:
                units.append(current)
            units.append([item])
            current, closed = [], False
            continue
        for token in _TOKEN.findall(item.text):
            piece = Item("text", token, item.style, item.link)
            if token[0] in "  ":
                current.append(piece)
                closed = True
                continue
            if closed and current:
                units.append(current)
                current = []
            current.append(piece)
            closed = token.endswith("-")
    if current:
        units.append(current)
    return units


class Layout:
    def __init__(self, pkg: Package) -> None:
        self.pkg = pkg
        self.fonts = Fonts(pkg)
        section = pkg.document.find("w:body/w:sectPr", _NS)
        size = section.find("w:pgSz", _NS) if section is not None else None
        margin = section.find("w:pgMar", _NS) if section is not None else None
        self.width = _twips(_attr(size, "w"), 612)
        self.height = _twips(_attr(size, "h"), 792)
        self.top = _twips(_attr(margin, "top"), 72)
        self.bottom = _twips(_attr(margin, "bottom"), 72)
        self.left = _twips(_attr(margin, "left"), 72)
        self.right = _twips(_attr(margin, "right"), 72)
        self.lines: list[Line] = []
        self.anchors: list[tuple[int, dict, float]] = []     # (page, anchor, paragraph top)
        self.page = 0
        self.y = self.top

    def run(self, paragraphs: list[Para]) -> None:
        broken = [self._break(para) for para in paragraphs]
        heights = [[self._line_height(para, pieces) for pieces in lines] for para, lines in zip(paragraphs, broken)]
        self.flowed = False      # this page began because the last one was full
        for no, para in enumerate(paragraphs):
            if para.page_break and no > 0:
                self.page += 1
                self.y = self.top
                self.flowed = False
            elif self.y > self.top + 0.01:
                # Keep with next / keep lines together: if what must stay on
                # one page does not fit in what is left of this one, the
                # paragraph starts the next page.
                need = self._kept(paragraphs, heights, no)
                limit = self.height - self.bottom
                if need is not None and self.y + need > limit + 0.01 and need <= limit - self.top:
                    self.page += 1
                    self.y = self.top
                    self.flowed = True
            self.paragraph(para, broken[no], heights[no])

    def _kept(self, paragraphs: list[Para], heights: list[list[float]], no: int) -> float | None:
        """Height that has to fit on the page for paragraph ``no`` to start here."""
        para = paragraphs[no]
        if not (para.keep_next or para.keep_lines):
            return None
        need = para.before + (sum(heights[no]) if para.keep_lines or para.keep_next else heights[no][0])
        k = no
        while paragraphs[k].keep_next and k + 1 < len(paragraphs):
            k += 1
            nxt = paragraphs[k]
            need += nxt.before + (sum(heights[k]) if nxt.keep_lines else (heights[k][0] if heights[k] else 0))
            if not nxt.keep_next:
                break
        return need

    def _line_height(self, para: Para, pieces: list[Glyphs]) -> float:
        if para.line is not None:
            return para.line
        size = max((p.style.size for p in pieces), default=self.pkg.default_run.size)
        font, _name = self.fonts.get(pieces[0].style) if pieces else self.fonts.get(self.pkg.default_run)
        natural = (font.ascender - font.descender) * size
        return natural * max(para.line_auto, 0.5)

    def paragraph(self, para: Para, lines: list[list[Glyphs]], heights: list[float]) -> None:
        # Word ignores the space above a paragraph that pagination put at the
        # top of a page (not one after a page break).
        at_top = self.flowed and self.y <= self.top + 0.01
        before = 0.0 if at_top else para.before
        origin = (self.page, self.y if not at_top else self.top)
        top = self.y + before
        first_top = None
        if para.keep_lines and top + sum(heights) > self.height - self.bottom + 0.01 and top > self.top + 0.01:
            self.page += 1
            self.flowed = True
            top = self.top
            origin = (self.page, self.top)
        for no, pieces in enumerate(lines):
            height = heights[no]
            if top + height > self.height - self.bottom + 0.01 and top > self.top + 0.01:
                self.page += 1
                self.flowed = True
                top = self.top
                if no == 0:
                    origin = (self.page, self.top)
            if first_top is None:
                first_top = (self.page, top)
            self.lines.append(Line(pieces, top, height, self.page))
            top += height
        for item in para.items:
            if item.kind == "anchor":
                # Word measures "relative to paragraph" from where its space above begins.
                self.anchors.append((origin[0], item.anchor, origin[1]))
        self.y = top + para.after

    def _break(self, para: Para) -> list[list[Glyphs]]:
        """Greedy line breaking with tab stops, as Word does it."""
        column_left, column_right = self.left + para.left, self.width - self.right - para.right
        units = _words([i for i in para.items if i.kind != "anchor"])
        lines: list[list[Glyphs]] = []
        line: list[Glyphs] = []
        start = column_left + para.first
        x = start

        def finish(next_start: float) -> float:
            nonlocal line
            lines.append(line)
            line = []
            return next_start

        for unit in units:
            first = unit[0]
            if first.kind == "break":
                x = finish(column_left)
                continue
            if first.kind == "tab":
                x = self._tab(para, line, x, column_left)
                continue
            width = sum(_advance(self.fonts, i.style, i.text) for i in unit)
            trailing = sum(_advance(self.fonts, i.style, i.text) - _advance(self.fonts, i.style, i.text.rstrip("  "))
                           for i in unit[-1:])
            if line and x + width - trailing > column_right + 0.01:
                x = finish(column_left)
            for item in unit:
                w = _advance(self.fonts, item.style, item.text)
                line.append(Glyphs(item.text, item.style, item.link, x, w))
                x += w
        lines.append(line)
        for pieces in lines:
            self._align(para, pieces, column_left, column_right, pieces is lines[-1])
        return lines

    def _tab(self, para: Para, line: list[Glyphs], x: float, column_left: float) -> float:
        """Advance to the next tab stop; right and centre stops are resolved later."""
        stops = [(kind, self.left + pos) for kind, pos in para.tabs]
        if para.first < 0:
            stops.append(("left", column_left))          # the hanging indent is a stop too
        stops.sort(key=lambda s: s[1])
        for kind, pos in stops:
            if pos > x + 0.01:
                line.append(Glyphs("", RunStyle(), None, x, 0.0))
                line[-1].tab = (kind, pos)               # type: ignore[attr-defined]
                # Text after a right or centre stop is placed once its width is known.
                return pos if kind == "left" else x
        nxt = self.left + (int((x - self.left) / _DEFAULT_TAB) + 1) * _DEFAULT_TAB
        return nxt

    def _align(self, para: Para, pieces: list[Glyphs], left: float, right: float, last: bool) -> None:
        # Right and centre tabs: the text after the tab ends at (or centres on) the stop.
        for no, piece in enumerate(pieces):
            tab = getattr(piece, "tab", None)
            if tab is None or tab[0] == "left":
                continue
            following = []
            for other in pieces[no + 1:]:
                if getattr(other, "tab", None) is not None:
                    break
                following.append(other)
            width = sum(p.width for p in following)
            if following:
                width -= following[-1].width - _advance(self.fonts, following[-1].style, following[-1].text.rstrip())
            shift = (tab[1] - width) - (following[0].x if following else tab[1])
            if tab[0] == "center":
                shift += width / 2
            for other in following:
                other.x += shift
        content = [p for p in pieces if p.text]
        if not content or para.align == "left":
            return
        end = max(p.x + _advance(self.fonts, p.style, p.text.rstrip("  ")) for p in content)
        spare = right - end
        if para.align == "right":
            for p in pieces:
                p.x += spare
        elif para.align == "center":
            for p in pieces:
                p.x += spare / 2
        elif para.align == "justify" and not last:
            gaps = {id(p) for p in content[:-1] if p.text.endswith(" ")}
            if gaps:
                extra = spare / len(gaps)
                shift = 0.0
                for p in pieces:
                    p.x += shift
                    if id(p) in gaps:
                        shift += extra


# --------------------------------------------------------------------------- #
# Drawing
# --------------------------------------------------------------------------- #
def _draw(layout: Layout, pkg: Package) -> bytes:
    pages = max([line.page for line in layout.lines] + [page for page, _a, _t in layout.anchors] + [0]) + 1
    doc = fitz.open()
    background = pkg.document.find("w:background", _NS)
    colour = background.get(_w("color")) if background is not None else None
    fill = tuple(int(colour[i:i + 2], 16) / 255 for i in (0, 2, 4)) if colour and re.fullmatch(r"[0-9A-Fa-f]{6}", colour) else None
    for _ in range(pages):
        page = doc.new_page(width=layout.width, height=layout.height)
        if fill:
            page.draw_rect(page.rect, color=None, fill=fill, overlay=False)

    def art(behind: bool) -> None:
        for number, anchor, paragraph_top in layout.anchors:
            if anchor["behind"] != behind:
                continue
            page = doc[number]
            x = anchor["x"] if anchor["rel_x"] == "page" else layout.left + anchor["x"]
            y = anchor["y"] if anchor["rel_y"] == "page" else (
                layout.top + anchor["y"] if anchor["rel_y"] == "margin" else paragraph_top + anchor["y"])
            rect = fitz.Rect(x, y, x + anchor["w"], y + anchor["h"])
            if "fill" in anchor:
                page.draw_rect(rect, color=None, fill=anchor["fill"])
            elif anchor.get("image"):
                try:
                    page.insert_image(rect, stream=anchor["image"], keep_proportion=False)
                except Exception:
                    pass

    art(True)
    writers: dict[tuple[int, tuple], fitz.TextWriter] = {}
    links: dict[int, list[tuple[fitz.Rect, str]]] = {}
    for line in layout.lines:
        page = doc[line.page]
        baseline = line.top + _BASELINE * line.height
        for piece in line.pieces:
            text = piece.text.rstrip("  ") if piece is line.pieces[-1] else piece.text
            if not text:
                continue        # spaces are drawn too, so copied text keeps them
            font, _name = layout.fonts.get(piece.style)
            key = (line.page, piece.style.color)
            writer = writers.setdefault(key, fitz.TextWriter(page.rect))
            if piece.style.spacing and len(text.strip()) > 1:
                x = piece.x
                for ch in text:
                    writer.append((x, baseline), ch, font=font, fontsize=piece.style.size)
                    x += _advance(layout.fonts, piece.style, ch)
            else:
                writer.append((piece.x, baseline), text, font=font, fontsize=piece.style.size)
            end = piece.x + _advance(layout.fonts, piece.style, text)
            if piece.style.underline:
                y = baseline + piece.style.size * 0.12
                page.draw_line((piece.x, y), (end, y), color=piece.style.color, width=max(0.5, piece.style.size * 0.06))
            if piece.style.strike:
                y = baseline - piece.style.size * 0.28
                page.draw_line((piece.x, y), (end, y), color=piece.style.color, width=max(0.5, piece.style.size * 0.06))
            if piece.link:
                rect = fitz.Rect(piece.x, line.top, end, line.top + line.height)
                spans = links.setdefault(line.page, [])
                if spans and spans[-1][1] == piece.link and abs(spans[-1][0].x1 - rect.x0) < 3 and abs(spans[-1][0].y0 - rect.y0) < 0.5:
                    spans[-1] = (spans[-1][0] | rect, piece.link)
                else:
                    spans.append((rect, piece.link))
    for (number, colour), writer in writers.items():
        writer.write_text(doc[number], color=colour)
    art(False)
    for number, spans in links.items():
        for rect, uri in spans:
            if uri.startswith(("http:", "https:", "mailto:", "tel:")):
                doc[number].insert_link({"kind": fitz.LINK_URI, "from": rect, "uri": uri})
    doc.subset_fonts()
    return doc.tobytes(garbage=3, deflate=True)


def to_pdf(data: bytes) -> bytes | None:
    """Draw the document as PDF, or ``None`` when it uses what this does not draw."""
    try:
        pkg = Package(data)
        paragraphs = _paragraphs(pkg)
    except (Unsupported, KeyError, etree.XMLSyntaxError, zipfile.BadZipFile):
        return None
    if not any(i.kind in ("text", "anchor") for p in paragraphs for i in p.items):
        return None
    layout = Layout(pkg)
    layout.run(paragraphs)
    return _draw(layout, pkg)
