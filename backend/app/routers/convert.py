"""Conversion endpoints, both directions."""
from __future__ import annotations

import io
import json
import re
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse

from app.core.session import DocumentError, store
from app.routers.documents import get_session, summarize
from app.services import convert as convsvc
from app.services import pages as pagesvc

router = APIRouter(prefix="/api/convert", tags=["convert"])


def _guard(fn):
    try:
        return fn()
    except DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/capabilities")
def capabilities():
    return convsvc.capabilities()


@router.get("/fonts")
def library_fonts():
    """Fonts the Word view can offer and embed: the server's font library."""
    from app.services import docx_writer

    return docx_writer.library_families()


@router.get("/fonts/{family}/{style}")
def library_font(family: str, style: str):
    """One style of a library font, as TrueType the browser and Word can use."""
    from fastapi.responses import Response

    from app.services import docx_writer

    data = docx_writer.library_font(family, style)
    if data is None:
        raise HTTPException(status_code=404, detail="No such font in the library.")
    return Response(content=data, media_type="font/ttf", headers={"Cache-Control": "public, max-age=86400"})


@router.post("/to-pdf")
async def to_pdf(files: list[UploadFile] = File(...), open_after: bool = Form(default=True)):
    """Convert one or more files to PDF. Several images become one document."""
    if not files:
        raise HTTPException(status_code=400, detail="No files were uploaded.")

    payloads = [(await f.read(), f.filename or "file") for f in files]
    image_exts = convsvc.IMAGE_INPUTS

    if len(payloads) > 1 and all(
        ("." + name.rsplit(".", 1)[-1].lower()) in image_exts for _d, name in payloads
    ):
        data = _guard(lambda: convsvc.images_to_pdf(payloads))
        filename = "images.pdf"
    elif len(payloads) == 1:
        blob, name = payloads[0]
        data = _guard(lambda: convsvc.to_pdf(blob, name))
        filename = name.rsplit(".", 1)[0] + ".pdf"
    else:
        # Mixed batch: convert each and merge.
        import fitz

        merged = fitz.open()
        for blob, name in payloads:
            part = _guard(lambda b=blob, n=name: convsvc.to_pdf(b, n))
            with fitz.open(stream=part, filetype="pdf") as src:
                merged.insert_pdf(src)
        data = merged.tobytes(garbage=3, deflate=True)
        merged.close()
        filename = "converted.pdf"

    if open_after:
        session = _guard(lambda: store.open(data, filename))
        return {"document": summarize(session)}

    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''{0}".format(quote(filename))},
    )


@router.post("/html-to-pdf")
async def html_to_pdf(
    html: str = Form(...),
    open_after: bool = Form(default=True),
    filename: str = Form(default="page.pdf"),
):
    # The Word and spreadsheet views convert through here, under their own name.
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", filename).strip() or "page.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    data = _guard(lambda: convsvc.html_to_pdf(html))
    if open_after:
        return {"document": summarize(_guard(lambda: store.open(data, name)))}
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="{0}"'.format(name)},
    )


@router.post("/text-to-pdf")
async def text_to_pdf(
    text: str = Form(...),
    font_size: float = Form(default=11.0),
    page_size: str = Form(default="a4"),
    open_after: bool = Form(default=True),
):
    data = _guard(lambda: convsvc.text_to_pdf(text, font_size=font_size, page_size=page_size))
    if open_after:
        return {"document": summarize(_guard(lambda: store.open(data, "text.pdf")))}
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=\"text.pdf\""},
    )


def _markdown(data: bytes, filename: str) -> dict:
    """Run the isolated Markdown converter and map its errors to HTTP."""
    from app.services import to_markdown as mdsvc

    try:
        return mdsvc.run_isolated(data, filename)
    except mdsvc.Busy as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except mdsvc.Problem as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/to-markdown")
async def file_to_markdown(file: UploadFile = File(...)):
    """Any supported file -> Markdown (PDF, Office, OpenDocument, EPUB, HTML,
    RTF, text, CSV, images through OCR). The file is read in a separate,
    limited process and is not kept."""
    from fastapi.concurrency import run_in_threadpool

    from app.services import to_markdown as mdsvc

    data = await file.read(mdsvc.MAX_INPUT + 1)
    if len(data) > mdsvc.MAX_INPUT:
        raise HTTPException(status_code=413, detail="The file is larger than {0} MB, the most the Markdown converter "
                                                    "reads.".format(mdsvc.MAX_INPUT // mdsvc.MB))
    return await run_in_threadpool(_markdown, data, file.filename or "file")


@router.post("/{doc_id}/markdown")
async def document_to_markdown(doc_id: str):
    """The open PDF (with its current edits) -> Markdown."""
    from fastapi.concurrency import run_in_threadpool

    import fitz

    session = get_session(doc_id)
    # Written without its password (it is already open), so the converter can read it.
    data = _guard(lambda: session.doc.tobytes(garbage=1, deflate=True, encryption=fitz.PDF_ENCRYPT_NONE))
    return await run_in_threadpool(_markdown, data, session.filename or "document.pdf")


@router.get("/{doc_id}/export")
def export(
    doc_id: str,
    format: str = Query(...),
    pages: str | None = Query(default=None),
    dpi: int = Query(default=200, ge=36, le=600),
):
    """PDF -> Word / Excel / PowerPoint / images / TXT / HTML / CSV."""
    session = get_session(doc_id)
    selection = None
    if pages:
        selection = _guard(lambda: pagesvc.parse_page_spec(pages, session.doc.page_count))

    notes: list[str] = []
    data, filename, mime = _guard(
        lambda: convsvc.export(session, format, pages=selection, dpi=dpi, notes=notes)
    )
    headers = {
        "Content-Disposition": "attachment; filename*=UTF-8''{0}".format(quote(filename)),
        "Content-Length": str(len(data)),
    }
    if notes:
        # What the person should know about the result (a partly embedded font).
        headers["X-Export-Notes"] = quote(json.dumps(notes))
    return StreamingResponse(io.BytesIO(data), media_type=mime, headers=headers)
