"""PDF -> Word that looks like the PDF (docx_writer).

Run:  python tests/test_docx.py

Builds PDFs with an embedded TrueType font (Arial from C:\\Windows\\Fonts, so
this runs on Windows) and checks the Word file structurally: text and order,
fonts embedded and usable, bullets, tab-aligned dates, links, page colour,
page breaks, and -- simulating Word's layout of exact-height lines -- that
every paragraph's first baseline lands where the PDF has it. Rendering in
Word itself is checked by hand; this guards the structure that makes it work.
"""
from __future__ import annotations

import io
import os
import re
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fitz  # noqa: E402
from fontTools.ttLib import TTFont  # noqa: E402

from app.core.session import store  # noqa: E402
from app.services import convert as convsvc  # noqa: E402
from app.services import docx_writer  # noqa: E402

PASSES: list[str] = []
FAILURES: list[str] = []
REGULAR, BOLD = r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\arialbd.ttf"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CREAM = (1.0, 0.988, 0.957)


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSES if condition else FAILURES).append(name)
    print("  {0}  {1}{2}".format("PASS" if condition else "FAIL", name, "" if condition else "  -- " + detail))


LOREM = ("Built a serverless backend on API Gateway with DynamoDB, Cognito and SES so clinic workflows "
         "run event driven instead of on always on servers, with forms and emails handled the same way.")


def build_pdf(rotate: bool = False) -> bytes:
    doc = fitz.open()
    for number in range(2):
        page = doc.new_page(width=595, height=842)
        page.draw_rect(page.rect, color=None, fill=CREAM)
        page.insert_font(fontname="R", fontfile=REGULAR)
        page.insert_font(fontname="B", fontfile=BOLD)
        page.insert_text((40, 60), "ANIL EXAMPLE" if number == 0 else "PROJECTS", fontname="B", fontsize=18,
                         color=(0.12, 0.29, 0.6))
        page.draw_line((40, 70), (555, 70), color=(0.7, 0.75, 0.85), width=0.8)
        # A role on the left, its dates right-aligned at the margin.
        page.insert_text((40, 92), "FULL-STACK DEVELOPER", fontname="B", fontsize=10.5)
        date = "Jul 2022 - Present"
        width = fitz.Font(fontfile=REGULAR).text_length(date, 9.75)
        page.insert_text((555 - width, 92), date, fontname="R", fontsize=9.75)
        # Two wrapped bullets.
        y = 112.0
        for item in range(2):
            page.insert_text((44, y), "\u2022", fontname="R", fontsize=10.5)
            words, line = LOREM.split(), ""
            font = fitz.Font(fontfile=REGULAR)
            lines = []
            for word in words:
                trial = (line + " " + word).strip()
                if font.text_length(trial, 10.5) > 480:
                    lines.append(line)
                    line = word
                else:
                    line = trial
            lines.append(line)
            for no, text in enumerate(lines):
                page.insert_text((56, y + no * 15), text, fontname="R", fontsize=10.5)
            y += len(lines) * 15 + 4
        page.insert_text((40, y + 10), "github.com/example", fontname="R", fontsize=9.75, color=(0.3, 0.3, 0.3))
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(40, y, 160, y + 13), "uri": "https://github.com/example"})
        if rotate and number == 1:
            page.set_rotation(90)
    return doc.tobytes()


def simulate(session, document: bytes) -> list[list[tuple[float, str]]]:
    """First baselines of the Word paragraphs per page, laid out as Word lays
    out exact-height lines (baseline 80% down the line box). Line counts come
    from the writer's page model, paragraph for paragraph."""
    xml = zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml").decode("utf-8")
    top = int(re.search(r'<w:pgMar [^>]*w:top="(\d+)"', xml).group(1)) / 20
    from app.services import fonts as fontsvc

    library = fontsvc.build_library(session)
    blocks = [b for n in range(session.doc.page_count) for b in docx_writer._page_model(session, n, library).blocks]
    paras = [p for p in re.findall(r"<w:p>.*?</w:p>|<w:p [^>]*>.*?</w:p>", xml, re.S) if "<w:t" in p]
    pages: list[list[tuple[float, str]]] = []
    cursor = top
    for para, block in zip(paras, blocks):
        if "<w:pageBreakBefore" in para or not pages:
            pages.append([])
            cursor = top
        before = int((re.search(r'w:before="(\d+)"', para) or [0, "0"])[1]) / 20
        line = int(re.search(r'w:line="(\d+)"', para).group(1)) / 20
        text = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", para))
        pages[-1].append((cursor + before + 0.8 * line, text))
        cursor += before + line * block.lines
    return pages


def main() -> int:
    if not (os.path.exists(REGULAR) and os.path.exists(BOLD)):
        print("  SKIP  needs Arial regular and bold from C:\\Windows\\Fonts")
        return 0

    print("\n[1] A text document becomes faithful Word")
    session = store.open(build_pdf(), "doc.pdf")
    notes: list[str] = []
    data = docx_writer.to_docx(session, notes=notes)
    check("the page model handles it", data is not None, str(notes))
    if data is None:
        return 1
    package = zipfile.ZipFile(io.BytesIO(data))
    xml = package.read("word/document.xml").decode("utf-8")
    paragraphs = re.findall(r"<w:p>.*?</w:p>|<w:p [^>]*>.*?</w:p>", xml, re.S)
    # Tabs separate words just as spaces do.
    text = " ".join("".join(t if t or not tab else " " for t, tab in re.findall(r"<w:t[^>]*>([^<]*)</w:t>|(<w:tab/>)", p))
                    for p in paragraphs)
    pdf_words = [w[4] for page in session.doc for w in sorted(page.get_text("words"), key=lambda w: (round(w[3]), w[0]))
                 if w[4] != "\u2022"]
    word_words = [w for w in text.replace("\u2022", " ").split()]
    check("every word kept, in order", word_words == pdf_words,
          str([(a, b) for a, b in zip(word_words, pdf_words) if a != b][:3]))

    print("\n[2] Fonts travel with the file")
    fonts = [n for n in package.namelist() if n.startswith("word/fonts/") and n.endswith(".odttf")]
    check("regular and bold programs embedded", len(fonts) == 2, str(fonts))
    table = package.read("word/fontTable.xml").decode("utf-8")
    arial = re.search(r'<w:font w:name="Arial">(.*?)</w:font>', table, re.S)
    check("font table points Word at them", arial is not None and "embedRegular" in arial.group(1)
          and "embedBold" in arial.group(1))
    settings = package.read("word/settings.xml").decode("utf-8")
    check("Word told to use embedded fonts", "<w:embedTrueTypeFonts/>" in settings)
    key = re.search(r'embedRegular r:id="[^"]+" w:fontKey="([^"]+)"', arial.group(1)).group(1) if arial else ""
    rels = package.read("word/_rels/fontTable.xml.rels").decode("utf-8")
    rid = re.search(r'embedRegular r:id="([^"]+)"', arial.group(1)).group(1) if arial else ""
    target = re.search(r'Id="{0}"[^>]*Target="([^"]+)"'.format(rid), rels)
    program = docx_writer._obfuscate(package.read("word/" + target.group(1)), key) if target else b""
    try:
        font = TTFont(io.BytesIO(program))
        readable = font["name"].getDebugName(1) == "Arial" and "glyf" in font
    except Exception:
        readable = False
    check("embedded program decodes to a usable TrueType font", readable)

    print("\n[3] Layout")
    check("page colour kept", '<w:background w:color="FFFCF4"' in xml or '<w:background w:color="FFFCF3"' in xml,
          re.search(r"<w:background[^>]*>", xml).group(0) if "<w:background" in xml else "none")
    check("each PDF page starts a new Word page", xml.count("<w:pageBreakBefore/>") == 1)
    numbering = package.read("word/numbering.xml").decode("utf-8") if "word/numbering.xml" in package.namelist() else ""
    bullet_level = re.search(r'<w:lvl w:ilvl="0">(?:(?!</w:lvl>).)*?<w:lvlText w:val="\u2022"/>(?:(?!</w:lvl>).)*</w:lvl>',
                             numbering, re.S)
    check("bullets are real Word bullets (Enter in Word continues the list)",
          xml.count("<w:numPr>") == 4 and xml.count('w:hanging=') >= 4 and "\u2022" not in text
          and bullet_level is not None and '<w:numFmt w:val="bullet"/>' in bullet_level.group(0))
    check("the bullet keeps the PDF's font and size", bullet_level is not None
          and 'w:ascii="Arial"' in bullet_level.group(0) and "<w:sz " in bullet_level.group(0))
    bulleted = next((p for p in paragraphs if "<w:numPr>" in p), "")
    stop = re.search(r'<w:tab w:val="left" w:pos="(\d+)"', bulleted)
    left = re.search(r'w:left="(\d+)"', bulleted)
    check("the text after the dot starts at the PDF's indent", stop is not None and left is not None
          and stop.group(1) == left.group(1))
    role = next(p for p in paragraphs if "STACK DEVELOPER" in p)
    check("dates sit on a right tab on the role's line", 'w:val="right"' in role and "Present" in role and "<w:tab/>" in role)
    check("link kept", "<w:hyperlink" in xml and "https://github.com/example" in
          package.read("word/_rels/document.xml.rels").decode("utf-8"))
    check("rules drawn as shapes", xml.count("<wps:wsp>") >= 2 or xml.count("wps:wsp") >= 2)
    check("9.75pt is written as 9.5pt at 103% width", docx_writer._word_size(9.75) == (19, 103))

    pdf_first = []
    for page in session.doc:
        firsts = []
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                span = next((s for s in line["spans"] if s["text"].strip()), None)
                if span:
                    firsts.append(round(span["origin"][1], 2))
        pdf_first.append(sorted(set(firsts)))
    simulated = simulate(session, data)
    misses = []
    for no, page in enumerate(simulated):
        for baseline, words in page:
            if not any(abs(baseline - b) < 0.3 for b in pdf_first[no]):
                misses.append((no, round(baseline, 2), words[:30]))
    check("every paragraph's first baseline lands where the PDF has it (simulated)", not misses, str(misses[:3]))

    print("\n[4] Layouts it does not model fall back")
    session = store.open(build_pdf(rotate=True), "rotated.pdf")
    notes = []
    check("a rotated page is left to the general converter", docx_writer.to_docx(session, notes=notes) is None)
    check("with a note saying so", any("general converter" in n for n in notes), str(notes))
    fallback = convsvc.to_docx(session)
    check("the export still produces a Word file", fallback[:2] == b"PK")

    print("\n[5] Word -> PDF: the round trip comes back as it went out")
    from app.services import docx_render

    session = store.open(build_pdf(), "doc.pdf")
    original = session.doc
    pdf = docx_render.to_pdf(docx_writer.to_docx(session))
    check("the Word file is drawn", pdf is not None)
    if pdf is not None:
        back = fitz.open("pdf", pdf)
        check("same number of pages", back.page_count == original.page_count, str(back.page_count))

        def positions(doc):
            return [(page.number, round(w[0], 1), round(w[3], 1), w[4]) for page in doc
                    for w in sorted(page.get_text("words"), key=lambda w: (round(w[3]), w[0])) if w[4] != "•"]

        a, b = positions(original), positions(back)
        same_words = [w[3] for w in a] == [w[3] for w in b]
        check("every word comes back, in order", same_words)
        worst = max((max(abs(p[1] - q[1]), abs(p[2] - q[2])) for p, q in zip(a, b)), default=99)
        check("every word within 1pt of where it was", same_words and worst <= 1.0, str(worst))
        check("the fonts are the document's own", {"Arial", "Arial,Bold"} <= {
            f[3].split("+")[-1].replace("-BoldMT", ",Bold").replace("MT", "") for p in back for f in p.get_fonts()}
            or any("Arial" in f[3] for p in back for f in p.get_fonts()))
        dots = lambda doc: [(round(w[0], 1), round(w[3], 1)) for page in doc for w in page.get_text("words") if w[4] == "•"]
        check("the bullets are drawn where they were", len(dots(back)) == len(dots(original)) == 4 and max(
            max(abs(p[0] - q[0]), abs(p[1] - q[1])) for p, q in zip(sorted(dots(original)), sorted(dots(back)))) <= 1.0,
            str((dots(original), dots(back))))
        check("the link comes back", any(l.get("uri") == "https://github.com/example" for p in back for l in p.get_links()))
        check("the page colour comes back", any(d.get("fill") and fitz.Rect(d["rect"]).get_area() > 0.9 * back[0].rect.get_area()
                                                for d in back[0].get_drawings()))
        check("the app's Word -> PDF uses it (no LibreOffice needed)", convsvc.to_pdf(docx_writer.to_docx(session), "cv.docx")[:4] == b"%PDF")

    # Word wraps shapes in mc:AlternateContent when it saves; the drawing inside is the same.
    data = docx_writer.to_docx(session)
    package = zipfile.ZipFile(io.BytesIO(data))
    xml = package.read("word/document.xml").decode("utf-8")
    wrapped = re.sub(
        r"(<w:r [^>]*>|<w:r>)(<w:drawing>.*?</w:drawing>)(</w:r>)",
        lambda m: m.group(1) + '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
                  '<mc:Choice Requires="wps">' + m.group(2) + '</mc:Choice><mc:Fallback/></mc:AlternateContent>' + m.group(3),
        xml, flags=re.S)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in package.infolist():
            z.writestr(item.filename, wrapped if item.filename == "word/document.xml" else package.read(item.filename))
    check("shapes saved the way Word saves them are drawn too", docx_render.to_pdf(out.getvalue()) is not None)

    # A document using what the renderer does not draw is left to LibreOffice.
    table = xml.replace("<w:body>", "<w:body><w:tbl/>", 1)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in package.infolist():
            z.writestr(item.filename, table if item.filename == "word/document.xml" else package.read(item.filename))
    check("a table is not drawn here", docx_render.to_pdf(out.getvalue()) is None)

    print("\n[6] A page that ran full flows: deleted text lets the next page move up")
    doc = fitz.open()
    font = fitz.Font(fontfile=REGULAR)
    for number, (title, count) in enumerate((("FIRST", 44), ("SECOND", 6))):
        page = doc.new_page(width=595, height=842)
        page.insert_font(fontname="R", fontfile=REGULAR)
        page.insert_font(fontname="B", fontfile=BOLD)
        page.insert_text((40, 50), title, fontname="B", fontsize=13)
        y = 72.0
        for n in range(count):
            page.insert_text((40, y), "{0} item {1:02d}: the quick brown fox jumps over the lazy dog".format(title, n),
                             fontname="R", fontsize=10.5)
            y += 16
    session = store.open(doc.tobytes(), "full.pdf")
    data = docx_writer.to_docx(session)
    xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8")
    check("a full page ends without a hard page break", "<w:pageBreakBefore/>" not in xml)
    check("the next page's opening is kept together", "<w:keepLines/>" in xml)
    pdf = docx_render.to_pdf(data)
    back = fitz.open("pdf", pdf) if pdf else None
    check("it still opens with the same pages", back is not None and back.page_count == 2
          and "SECOND" in back[1].get_text() and "SECOND" not in back[0].get_text())
    # Delete five lines from page 1, as a person would in Word.
    package = zipfile.ZipFile(io.BytesIO(data))
    paras = re.findall(r"<w:p>.*?</w:p>|<w:p [^>]*>.*?</w:p>", xml, re.S)
    shorter = xml
    for para in [p for p in paras if "FIRST item 1" in "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p))][:5]:
        shorter = shorter.replace(para, "", 1)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in package.infolist():
            z.writestr(item.filename, shorter if item.filename == "word/document.xml" else package.read(item.filename))
    pdf = docx_render.to_pdf(out.getvalue())
    back = fitz.open("pdf", pdf) if pdf else None
    check("after deleting text above, the next page's heading moves up", back is not None and "SECOND" in back[0].get_text(),
          back[0].get_text()[-80:] if back else "")

    # A page that ends early on purpose keeps its break.
    session = store.open(build_pdf(), "doc.pdf")
    xml = zipfile.ZipFile(io.BytesIO(docx_writer.to_docx(session))).read("word/document.xml").decode("utf-8")
    check("a page that ended early keeps a hard page break", "<w:pageBreakBefore/>" in xml)

    print("\n[7] The font library the Word view offers (Inter on the server)")
    import shutil
    import tempfile

    folder = tempfile.mkdtemp(prefix="fontlib-")
    try:
        shutil.copy(REGULAR, os.path.join(folder, "lib-regular.ttf"))
        shutil.copy(BOLD, os.path.join(folder, "lib-bold.ttf"))
        old = os.environ.get("PDFE_FONT_DIRS")
        os.environ["PDFE_FONT_DIRS"] = folder
        docx_writer._LIBRARY = None
        families = docx_writer.library_families()
        arial = next((f for f in families if f["family"] == "Arial"), None)
        check("the library lists its families with their styles", arial is not None and {"regular", "bold"} <= set(arial["styles"]),
              str(families))
        data = docx_writer.library_font("Arial", "bold")
        check("a style is served as TrueType", bool(data) and TTFont(io.BytesIO(data))["name"].getDebugName(2) == "Bold")
        check("only library names are served", docx_writer.library_font("../../etc/passwd", "regular") is None
              and docx_writer.library_font("Arial", "heavy") is None)
    finally:
        if old is None:
            os.environ.pop("PDFE_FONT_DIRS", None)
        else:
            os.environ["PDFE_FONT_DIRS"] = old
        docx_writer._LIBRARY = None
        shutil.rmtree(folder, ignore_errors=True)

    print("\n[8] A doubled space between words becomes one normal space")
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_font(fontname="R", fontfile=REGULAR)
    slip = "Skills: alpha, beta,  gamma, delta, epsilon, zeta, eta, theta."
    design = "mail@example.com  |  +1 555 0100  |  Springfield"
    page.insert_text((40, 100), slip, fontname="R", fontsize=10.5)
    page.insert_text((40, 140), design, fontname="R", fontsize=10.5)
    session = store.open(doc.tobytes(), "spaces.pdf")
    original = session.doc
    back = docx_render.to_pdf(docx_writer.to_docx(session))
    check("the document is drawn", back is not None)
    if back is not None:
        back = fitz.open("pdf", back)
        space = fitz.Font(fontfile=REGULAR).text_length(" ", 10.5)

        def gaps(doc, baseline):
            words = sorted((w for w in doc[0].get_text("words") if abs(w[3] - baseline) < 4), key=lambda w: w[0])
            return {words[i][4] + " " + words[i + 1][4]: words[i + 1][0] - words[i][2] for i in range(len(words) - 1)}

        slip_gaps, design_before, design_after = gaps(back, 100), gaps(original, 140), gaps(back, 140)
        check("every word comes back", [w[4] for w in original[0].get_text("words")] == [w[4] for w in back[0].get_text("words")])
        check("the doubled space is a normal space", abs(slip_gaps.get("beta, gamma,", 99) - space) < 0.5,
              "{0:.2f} vs {1:.2f}".format(slip_gaps.get("beta, gamma,", 99), space))
        check("the other spaces on that line are untouched", all(abs(g - space) < 0.5 for g in slip_gaps.values()))
        check("evenly wide gaps (separators) keep their width",
              design_before.keys() == design_after.keys()
              and all(abs(design_before[k] - design_after[k]) < 0.6 for k in design_before),
              str((design_before, design_after)))

    print("\n" + "=" * 62)
    print("PASSED {0}   FAILED {1}".format(len(PASSES), len(FAILURES)))
    print("=" * 62)
    for failure in FAILURES:
        print("  - " + failure)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
