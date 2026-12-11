"""Any file -> Markdown (app/services/to_markdown.py).

Run:  python tests/test_markdown.py

Builds one file of every supported kind in memory and checks the Markdown:
headings, lists, tables, links, emphasis, and that the document's own text
can never turn into markup. Then the safety rules: type from content not
name, refused formats, zip bombs, XML entities, encrypted parts, pixel bombs,
unsafe links, the isolated worker process, its time limit and the limit on
conversions at once. OCR is checked when the server has OCR language data.
"""
from __future__ import annotations

import io
import json
import os
import re
import struct
import sys
import zipfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fitz  # noqa: E402

from app.services import convert as convsvc  # noqa: E402
from app.services import to_markdown as md  # noqa: E402

PASSES: list[str] = []
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSES if condition else FAILURES).append(name)
    print("  {0}  {1}{2}".format("PASS" if condition else "FAIL", name, "" if condition else "  -- " + detail[:400]))


def convert(data: bytes, name: str) -> dict:
    return md.convert(data, name)


def refused(data: bytes, name: str, needle: str = "") -> tuple[bool, str]:
    try:
        md.convert(data, name)
    except md.Problem as exc:
        return (needle.lower() in str(exc).lower(), str(exc))
    return (False, "converted without complaint")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
HOSTILE = "Watch <script>alert(1)</script> and [click](javascript:alert(1)) # not a heading"


def make_pdf() -> bytes:
    html = """
    <h1>Quarterly Report</h1>
    <p>Revenue grew <b>12%</b> this quarter, driven by the new <i>Atlas</i> product line and steady renewals
    across every region we sell in, which kept churn below two percent for the third quarter running.</p>
    <h2>Highlights</h2>
    <ul><li>Shipped Atlas 2.0</li><li>Opened the Lisbon office</li></ul>
    <h2>Numbers</h2>
    """
    doc = fitz.open("pdf", convsvc.html_to_pdf(html))
    page = doc[0]
    top = max(b[3] for b in page.get_text("blocks")) + 16
    # A ruled table, drawn the way PDF tables are: lines and placed text.
    rows = [("Region", "Revenue", "Growth"), ("Europe", "4.2M", "9%"), ("Americas", "6.1M", "15%")]
    left, widths, height = 54, (120, 100, 80), 22
    for r, row in enumerate(rows):
        x = left
        for c, value in enumerate(row):
            page.insert_text((x + 5, top + r * height + 15), value, fontname="hebo" if r == 0 else "helv", fontsize=11)
            x += widths[c]
    for r in range(len(rows) + 1):
        page.draw_line((left, top + r * height), (left + sum(widths), top + r * height), width=0.8)
    x = left
    for w in (0,) + widths:
        x += w
        page.draw_line((x, top), (x, top + len(rows) * height), width=0.8)
    y = top + len(rows) * height + 30
    page.insert_text((54, y), "Contact: the report page.", fontname="helv", fontsize=12)
    hit = page.search_for("the report page")[0]
    page.insert_link({"kind": fitz.LINK_URI, "from": hit, "uri": "https://example.com/report"})
    return doc.tobytes()


def make_docx() -> bytes:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    doc = Document()
    doc.add_heading("Project Plan", level=1)
    p = doc.add_paragraph("We will ship the ")
    p.add_run("first release").bold = True
    p.add_run(" in ")
    p.add_run("March").italic = True
    p.add_run(".")
    doc.add_heading("Milestones", level=2)
    doc.add_paragraph("Design review", style="List Bullet")
    doc.add_paragraph("Beta launch", style="List Bullet")
    doc.add_paragraph("Collect feedback", style="List Number")
    doc.add_paragraph("Fix issues", style="List Number")
    para = doc.add_paragraph("See ")
    rid = doc.part.relate_to("https://example.com/plan", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rid)
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "the plan"
    run.append(text)
    link.append(run)
    para._p.append(link)
    bad = doc.part.relate_to("javascript:alert(1)", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True)
    link2 = OxmlElement("w:hyperlink")
    link2.set(qn("r:id"), bad)
    run2 = OxmlElement("w:r")
    text2 = OxmlElement("w:t")
    text2.text = " evil link"
    run2.append(text2)
    link2.append(run2)
    para._p.append(link2)
    doc.add_paragraph(HOSTILE)
    table = doc.add_table(rows=3, cols=2)
    for r, row in enumerate([("Owner", "Task"), ("Ana", "Design"), ("Ben", "Build | test")]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def make_xlsx() -> bytes:
    from datetime import date

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Month", "Units", "Price"])
    ws.append(["Jan", 120, 9.5])
    ws.append(["Feb", 80, 10.25])
    ws.append([date(2026, 3, 1), 99, "<b>bold?</b>"])
    other = wb.create_sheet("Notes")
    other.append(["Remember", "the | pipe"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Roadmap"
    body = slide.placeholders[1].text_frame
    body.text = "Faster search"
    sub = body.add_paragraph()
    sub.text = "Under 100 ms"
    sub.level = 1
    slide.notes_slide.notes_text_frame.text = "Mention the benchmark."
    slide2 = prs.slides.add_slide(prs.slide_layouts[5])
    slide2.shapes.title.text = "Budget"
    table = slide2.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    table.cell(0, 0).text, table.cell(0, 1).text = "Item", "Cost"
    table.cell(1, 0).text, table.cell(1, 1).text = "Servers", "$400"
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def make_odt() -> bytes:
    content = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
 xmlns:xlink="http://www.w3.org/1999/xlink">
 <office:automatic-styles><style:style style:name="B"><style:text-properties fo:font-weight="bold"/></style:style></office:automatic-styles>
 <office:body><office:text>
  <text:h text:outline-level="1">Meeting Notes</text:h>
  <text:p>Agreed to <text:span text:style-name="B">launch</text:span> on <text:a xlink:href="https://example.com/cal">Monday</text:a>.</text:p>
  <text:list><text:list-item><text:p>Book the room</text:p></text:list-item><text:list-item><text:p>Send invites</text:p></text:list-item></text:list>
  <table:table table:name="T"><table:table-row><table:table-cell><text:p>Who</text:p></table:table-cell><table:table-cell><text:p>What</text:p></table:table-cell></table:table-row>
  <table:table-row><table:table-cell><text:p>Kim</text:p></table:table-cell><table:table-cell><text:p>Slides</text:p></table:table-cell></table:table-row></table:table>
 </office:text></office:body></office:document-content>"""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text")
        z.writestr("content.xml", content)
    return out.getvalue()


def make_epub() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")
        z.writestr("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>""")
        z.writestr("OEBPS/content.opf", """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Tiny Book</dc:title></metadata>
<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="c1"/></spine></package>""")
        z.writestr("OEBPS/ch1.xhtml", """<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h2>Chapter One</h2><p>It was a <em>quiet</em> morning.</p></body></html>""")
    return out.getvalue()


HTML = """<!doctype html><html><head><title>t</title><style>p{color:red}</style>
<script>document.write('stolen')</script></head><body>
<h1>Welcome</h1>
<p onclick="steal()">Read the <a href="https://example.com/docs">docs</a> or <a href="javascript:steal()">this</a>.
Some <strong>bold</strong> and <code>x = 1</code>.<img src="https://tracker.example/pixel.png" alt="logo"></p>
<ul><li>One<ul><li>One point one</li></ul></li><li>Two</li></ul>
<ol><li>First</li><li>Second</li></ol>
<blockquote><p>Quoted words</p></blockquote>
<pre>print("hi")
</pre>
<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>
<iframe src="https://evil.example"></iframe>
</body></html>"""


def tiny_png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 10)) + chunk(b"IEND", b"")


# --------------------------------------------------------------------------- #
def main() -> int:
    print("\n[1] PDF")
    r = convert(make_pdf(), "report.pdf")
    m = r["markdown"]
    check("the title is a top heading", "# Quarterly Report" in m, m[:300])
    check("sections are smaller headings", "## Highlights" in m and "## Numbers" in m, m[:600])
    check("bold and italic are kept", "**12%**" in m and "*Atlas*" in m, m[:600])
    check("bullets are a list (ligatures as letters)", "- Shipped Atlas 2.0" in m and "- Opened the Lisbon office" in m, m)
    check("the table is a Markdown table", "| Region | Revenue | Growth |" in m and "| Europe | 4.2M | 9% |" in m, m)
    check("the link is kept", "[the report page](https://example.com/report)" in m, m)
    check("a wrapped paragraph is one paragraph", "kept churn below two percent" in m and
          "\n\n" not in m[m.find("Revenue grew"):m.find("running")], m[:900])

    print("\n[2] Word")
    r = convert(make_docx(), "plan.docx")
    m = r["markdown"]
    check("headings from Word's heading styles", "# Project Plan" in m and "## Milestones" in m, m)
    check("bold and italic runs", "**first release**" in m and "*March*" in m, m)
    check("bullet list", "- Design review\n- Beta launch" in m, m)
    check("numbered list", "1. Collect feedback\n1. Fix issues" in m, m)
    check("safe link kept", "[the plan](https://example.com/plan)" in m, m)
    check("javascript: link dropped, its text kept", not re.search(r"(?<!\\)\]\(javascript", m) and "evil link" in m, m)
    check("document text never becomes HTML or markup",
          "<script>" not in m and "\\<script\\>" in m and "\\[click\\]" in m and "\n# not a heading" not in m, m)
    check("table, with a pipe in a cell escaped", "| Owner | Task |" in m and "Build \\| test" in m, m)

    print("\n[3] Excel, CSV, TSV")
    r = convert(make_xlsx(), "sales.xlsx")
    m = r["markdown"]
    check("each sheet has a heading and a table", "## Sales" in m and "## Notes" in m and "| Month | Units | Price |" in m, m)
    check("numbers and dates read as text", "| Feb | 80 | 10.25 |" in m and "2026-03-01" in m, m)
    check("cell text is escaped", "\\<b\\>bold?\\</b\\>" in m and "the \\| pipe" in m, m)
    r = convert(b"name;age\nAna;31\nBen;40\n", "people.csv")
    check("CSV with semicolons becomes a table", "| name | age |" in r["markdown"] and "| Ben | 40 |" in r["markdown"], r["markdown"])
    r = convert(b"a\tb\n1\t2\n", "t.tsv")
    check("TSV becomes a table", "| a | b |" in r["markdown"], r["markdown"])

    print("\n[4] PowerPoint")
    r = convert(make_pptx(), "deck.pptx")
    m = r["markdown"]
    check("each slide is a section named by its title", "## Slide 1: Roadmap" in m and "## Slide 2: Budget" in m, m)
    check("body text is a list with levels", "- Faster search\n  - Under 100 ms" in m, m)
    check("speaker notes are a quote", "> **Notes:**\n> Mention the benchmark." in m, m)
    check("slide tables become tables", "| Item | Cost |" in m and "| Servers | $400 |" in m, m)

    print("\n[5] OpenDocument, EPUB, HTML, RTF, text")
    m = convert(make_odt(), "notes.odt")["markdown"]
    check("ODT: heading, bold, link, list and table",
          "# Meeting Notes" in m and "**launch**" in m and "[Monday](https://example.com/cal)" in m
          and "- Book the room" in m and "| Who | What |" in m, m)
    m = convert(make_epub(), "book.epub")["markdown"]
    check("EPUB: title and chapters", "# Tiny Book" in m and "## Chapter One" in m and "*quiet*" in m, m)
    r = convert(HTML.encode(), "page.html")
    m = r["markdown"]
    check("HTML: scripts, styles and frames are dropped", "stolen" not in m and "color:red" not in m and "evil" not in m, m)
    check("HTML: javascript: links dropped, safe ones kept", "javascript" not in m and "[docs](https://example.com/docs)" in m, m)
    check("HTML: pictures are not fetched or linked", "tracker.example" not in m and "logo" in m, m)
    check("HTML: lists, nested lists, numbers", "- One\n   - One point one\n- Two" in m and "1. First\n2. Second" in m, m)
    check("HTML: quote, code block, table", "> Quoted words" in m and "```\nprint(\"hi\")\n```" in m and "| A | B |" in m, m)
    m = convert(b"{\\rtf1\\ansi{\\fonttbl{\\f0 Arial;}}\\f0 Hello \\b bold\\b0  world\\par Second\\u8212?line\\par}", "x.rtf")["markdown"]
    check("RTF: text without control words", "Hello bold world" in m and "Second—line" in m and "Arial" not in m, m)
    m = convert(b"Plain <b>text</b>\n# hash\n\nNext paragraph", "notes.txt")["markdown"]
    check("text: markup in plain text stays text", "\\<b\\>text\\</b\\>" in m and "\\# hash" in m and "Next paragraph" in m, m)
    source = "# Title\n\nSome *markdown*  \nwith a hard break.\n"
    check("Markdown passes through unchanged", convert(source.encode(), "readme.md")["markdown"] == source)
    m = convert(b'{"b":1,"a":[1,2]}', "data.json")["markdown"]
    check("JSON becomes a formatted code block", m.startswith("```json\n{\n  \"b\": 1") and m.rstrip().endswith("```"), m)

    print("\n[6] Type comes from the content, not the name")
    pdf = make_pdf()
    check("a PDF named .docx is read as a PDF", convert(pdf, "renamed.docx")["kind"] == "PDF")
    check("HTML named .txt is text, so its tags stay text", "\\<h1\\>" in convert(b"<h1>x</h1>", "a.txt")["markdown"])
    ok, why = refused(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, "old.doc", "old binary office")
    check("old binary Office files are refused with advice", ok, why)
    ok, why = refused(os.urandom(4096).replace(b"%PDF", b"xxxx"), "mystery.bin", "not supported")
    check("unknown binary files are refused", ok, why)
    ok, why = refused(b"", "empty.pdf", "empty")
    check("empty files are refused", ok, why)

    print("\n[7] Hostile archives, XML and images")
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"\0" * (8 * 1024 * 1024))
    ok, why = refused(bomb.getvalue(), "bomb.docx", "zip bomb")
    check("a zip bomb is refused before it is unpacked", ok, why)
    xxe = io.BytesIO()
    with zipfile.ZipFile(xxe, "w") as z:
        z.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                                        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                        '<w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>')
    ok, why = refused(xxe.getvalue(), "xxe.docx", "not allowed")
    check("XML entities (XXE, billion laughs) are refused", ok, why)
    laughs = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><html><body>&b;</body></html>'
    ok, why = refused(laughs, "laughs.html", "not allowed")
    check("entity declarations in HTML are refused too", ok, why)
    locked = io.BytesIO()
    with zipfile.ZipFile(locked, "w") as z:
        z.writestr("word/document.xml", b"secret")
    raw = bytearray(locked.getvalue())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):   # set the "encrypted" flag
        at = raw.find(signature)
        raw[at + offset] |= 0x1
    ok, why = refused(bytes(raw), "locked.docx", "encrypted")
    check("encrypted archive parts are refused", ok, why)
    ok, why = refused(tiny_png(100_000, 100_000), "huge.png", "")
    check("a pixel bomb image is refused before decoding", ok, why)
    macro = io.BytesIO()
    with zipfile.ZipFile(macro, "w") as z, zipfile.ZipFile(io.BytesIO(make_docx())) as src:
        for item in src.infolist():
            z.writestr(item, src.read(item.filename))
        z.writestr("word/vbaProject.bin", b"\x00macro")
    r = convert(macro.getvalue(), "macro.docm")
    check("macros are noted, never run", any("macro" in n for n in r["notes"]) and "# Project Plan" in r["markdown"], str(r["notes"]))

    print("\n[8] The isolated worker process")
    data = make_docx()
    inside = md.convert(data, "plan.docx")
    try:
        apart = md.run_isolated(data, "plan.docx")
    except Exception as exc:  # noqa: BLE001
        apart = {"markdown": "", "error": repr(exc)}
    check("the worker gives the same Markdown", apart.get("markdown") == inside["markdown"], str(apart)[:300])
    try:
        md.run_isolated(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, "old.doc")
        relayed = False
    except md.Problem as exc:
        relayed = "old binary" in str(exc).lower()
    check("the worker's refusal reaches the caller", relayed)
    old_limit = md.MAX_INPUT
    md.MAX_INPUT = 1000
    try:
        md.run_isolated(b"x" * 2000, "big.txt")
        capped = False
    except md.Problem:
        capped = True
    finally:
        md.MAX_INPUT = old_limit
    check("files over the size limit are refused before a worker starts", capped)
    old_timeout = md.TIMEOUT
    md.TIMEOUT = 0.01
    try:
        md.run_isolated(data, "plan.docx")
        stopped = False
    except md.Problem as exc:
        stopped = "longer than" in str(exc)
    finally:
        md.TIMEOUT = old_timeout
    check("a conversion over the time limit is stopped", stopped)
    held = []
    while md._slots.acquire(timeout=0):
        held.append(1)
    try:
        md.run_isolated(data, "plan.docx")
        busy = False
    except md.Busy:
        busy = True
    finally:
        for _ in held:
            md._slots.release()
    check("conversions at once are limited", busy and len(held) == md.PARALLEL)
    check("upload names cannot reach the file system", md.safe_name("../../etc/passwd") == "passwd"
          and md.safe_name("a\\b\\..\\c.pdf") == "c.pdf" and md.safe_name("") == "file")

    print("\n[9] Scanned pages and images (OCR)")
    page_doc = fitz.open()
    page = page_doc.new_page(width=420, height=200)
    page.insert_text((30, 80), "Invoice Number 4471", fontsize=28)
    page.insert_text((30, 140), "Total due 1250 EUR", fontsize=28)
    png = page.get_pixmap(dpi=200).tobytes("png")
    scanned = fitz.open()
    scanned.new_page(width=420, height=200).insert_image(fitz.Rect(0, 0, 420, 200), stream=png)
    if md._ocr_available():
        m = convert(png, "photo.png")["markdown"]
        check("text in an image is read with OCR", "Invoice Number 4471" in m and "1250" in m, m)
        r = convert(scanned.tobytes(), "scan.pdf")
        check("a scanned PDF page is read with OCR", "Invoice Number 4471" in r["markdown"] and r["stats"].get("ocrPages") == 1,
              json.dumps(r)[:400])
        m = convert(fitz.open("png", png).convert_to_pdf() and png, "renamed.pdf")["markdown"]
        check("an image named .pdf is still an image", "Invoice" in m, m)
    else:
        ok, why = refused(png, "photo.png", "OCR")
        check("without OCR data, images are refused with a reason", ok, why)
        r = convert(scanned.tobytes(), "scan.pdf")
        check("without OCR data, scanned PDFs say why text is missing", any("OCR" in n for n in r["notes"]), str(r["notes"]))
        print("  (OCR language data not installed here: OCR checks run in the server image)")

    print("\n" + "=" * 62)
    print("PASSED {0}   FAILED {1}".format(len(PASSES), len(FAILURES)))
    print("=" * 62)
    for failure in FAILURES:
        print("  - " + failure)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
