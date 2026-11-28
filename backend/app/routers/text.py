"""Text layout, editing, search/replace, case changes and spell checking."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from app.core.session import DocumentError
from app.routers.documents import get_session, summarize
from app.services import fonts as fontsvc
from app.services import paragraphs as parasvc
from app.services import reflow as reflowsvc
from app.services import spell as spellsvc
from app.services import text as textsvc

router = APIRouter(prefix="/api/documents/{doc_id}/text", tags=["text"])


class StylePayload(BaseModel):
    font: str | None = None
    size: float | None = Field(default=None, gt=0, le=1600)
    color: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strike: bool | None = None
    align: str | None = None
    lineHeight: float | None = Field(default=None, gt=0, le=10)
    letterSpacing: float | None = Field(default=None, ge=-20, le=200)
    background: str | None = None


class EditPayload(BaseModel):
    page: int = Field(ge=0)
    action: str = "replace"           # replace | delete | insert
    spanId: str | None = None
    spanIds: list[str] | None = None
    rect: list[float] | None = None
    text: str = ""
    style: StylePayload | None = None


class EditBatch(BaseModel):
    edits: list[EditPayload]


class RunPayload(BaseModel):
    text: str = Field(max_length=20000)
    font: str | None = None
    size: float | None = Field(default=None, gt=0, le=400)
    color: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strike: bool | None = None


class ParagraphPayload(BaseModel):
    page: int = Field(ge=0)
    paragraphId: str
    # The document version the client's layout came from; paragraph ids are
    # only meaningful for that version.
    version: int | None = None
    # One list of runs per paragraph: Enter in the editor starts a new item.
    items: list[list[RunPayload]] = Field(max_length=500)
    align: Literal["left", "center", "right", "justify"] | None = None
    reflow: bool = True
    # Points to move the paragraph up into the space above it (Backspace at
    # its start); the server limits it to the space actually there.
    lift: float = Field(default=0.0, ge=0, le=2000)


class RestylePayload(BaseModel):
    page: int = Field(ge=0)
    spanIds: list[str] = Field(min_length=1, max_length=5000)
    # Only the properties the user changed; the rest stay as the runs have them.
    style: StylePayload | None = None
    case: Literal["upper", "lower", "title", "sentence", "toggle"] | None = None
    version: int | None = None


class DeletePayload(BaseModel):
    page: int = Field(ge=0)
    spanIds: list[str] = Field(min_length=1, max_length=5000)
    # Move the content below up into the space the text leaves; off erases the
    # text and leaves the space empty.
    closeGap: bool = True
    version: int | None = None


class SearchPayload(BaseModel):
    query: str
    regex: bool = False
    caseSensitive: bool = False
    wholeWord: bool = False
    pages: list[int] | None = None


class ReplacePayload(SearchPayload):
    replacement: str = ""
    matchIds: list[str] | None = None


class SpellPayload(BaseModel):
    pages: list[int] | None = None
    language: str = "en"
    customWords: list[str] = Field(default_factory=list)


def _guard(fn):
    try:
        return fn()
    except DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/layout/{page}")
def layout(doc_id: str, page: int):
    session = get_session(doc_id)

    def build():
        with session.lock:
            data = textsvc.serialize_layout(session, page)
            pdf_page = session.doc[page]
            index = textsvc.build_index(session, page)
            elements = reflowsvc.page_elements(pdf_page)
            library = fontsvc.build_library(session)
            data["paragraphs"] = [
                {**parasvc.serialize(p, library), "spaceAbove": reflowsvc.liftable(elements, p)}
                for p in parasvc.build(index, pdf_page)
            ]
            data["background"] = reflowsvc.page_background(pdf_page)
            data["version"] = session.version
            return data

    return _guard(build)


@router.post("/paragraph")
def edit_paragraph(doc_id: str, payload: ParagraphPayload = Body(...)):
    """Rewrite a whole paragraph and reflow the content after it."""
    session = get_session(doc_id)
    if payload.version is not None and payload.version != session.version:
        raise HTTPException(
            status_code=409, detail="The document changed since this page was loaded. Try again."
        )
    items = [[run.model_dump(exclude_none=True) for run in item] for item in payload.items]
    result = _guard(
        lambda: reflowsvc.edit_paragraph(
            session,
            payload.page,
            payload.paragraphId,
            items,
            align=payload.align,
            reflow=payload.reflow,
            lift=payload.lift,
        )
    )
    return {**result, "document": summarize(session)}


@router.post("/edit")
def edit(doc_id: str, payload: EditBatch = Body(...)):
    session = get_session(doc_id)
    edits = [e.model_dump(exclude_none=False) for e in payload.edits]
    for e in edits:
        if e.get("style"):
            e["style"] = {k: v for k, v in e["style"].items() if v is not None}
    result = _guard(lambda: textsvc.apply_edits(session, edits))
    return {**result, "document": summarize(session)}


@router.post("/search")
def search(doc_id: str, payload: SearchPayload = Body(...)):
    session = get_session(doc_id)
    hits = _guard(
        lambda: textsvc.search(
            session,
            payload.query,
            regex=payload.regex,
            case=payload.caseSensitive,
            whole_word=payload.wholeWord,
            pages=payload.pages,
        )
    )
    return {"count": len(hits), "matches": hits}


@router.post("/replace")
def replace(doc_id: str, payload: ReplacePayload = Body(...)):
    session = get_session(doc_id)
    result = _guard(
        lambda: textsvc.replace(
            session,
            payload.query,
            payload.replacement,
            regex=payload.regex,
            case=payload.caseSensitive,
            whole_word=payload.wholeWord,
            pages=payload.pages,
            match_ids=payload.matchIds,
        )
    )
    return {**result, "document": summarize(session)}


def _restyle_runs(session, page: int, span_ids: list[str], style: dict, case: str | None) -> dict:
    """Restyle runs; inside one paragraph the whole line is rewritten as one piece."""
    with session.lock:
        result = reflowsvc.restyle_spans(session, page, span_ids, style, case)
        if result is not None:
            return result
        # Runs spread over several paragraphs (or loose text): edit them one by one.
        index = textsvc.build_index(session, page)
        edits = []
        for sid in span_ids:
            span = index.spans.get(sid)
            if span is None:
                continue
            text = textsvc.change_case(span.text, case) if case else span.text
            edits.append({"page": page, "action": "replace", "spanIds": [sid], "text": text, "style": style or None})
        if not edits:
            raise DocumentError("This text has changed. Reload the page and try again.")
        return textsvc.apply_edits(session, edits)


@router.post("/restyle")
def restyle(doc_id: str, payload: RestylePayload = Body(...)):
    """Change the style or case of selected runs, keeping their line in one piece."""
    session = get_session(doc_id)
    if payload.version is not None and payload.version != session.version:
        raise HTTPException(
            status_code=409, detail="The document changed since this page was loaded. Try again."
        )
    style = payload.style.model_dump(exclude_none=True) if payload.style else {}
    result = _guard(lambda: _restyle_runs(session, payload.page, payload.spanIds, style, payload.case))
    return {**result, "document": summarize(session)}


def _delete_runs(session, page: int, span_ids: list[str], close_gap: bool) -> dict:
    """Delete runs; with ``close_gap`` the text below moves up into the space."""
    with session.lock:
        if close_gap:
            result = reflowsvc.delete_spans(session, page, span_ids)
            if result is not None:
                return result
        result = textsvc.apply_edits(session, [{"page": page, "action": "delete", "spanIds": span_ids}])
        if close_gap:
            result["warnings"] = [
                "This text is not part of one paragraph, so it was erased and the space it used is left empty."
            ]
        return result


@router.post("/delete")
def delete(doc_id: str, payload: DeletePayload = Body(...)):
    """Delete selected runs, closing the space they leave like a word processor."""
    session = get_session(doc_id)
    if payload.version is not None and payload.version != session.version:
        raise HTTPException(
            status_code=409, detail="The document changed since this page was loaded. Try again."
        )
    result = _guard(lambda: _delete_runs(session, payload.page, payload.spanIds, payload.closeGap))
    return {**result, "document": summarize(session)}


@router.post("/case")
def change_case(doc_id: str, payload: dict = Body(...)):
    """Apply a capitalisation change to a set of existing text runs."""
    session = get_session(doc_id)
    mode = payload.get("mode", "upper")
    page = int(payload.get("page", 0))
    span_ids = payload.get("spanIds") or []
    if not span_ids:
        raise HTTPException(status_code=400, detail="Select some text first.")

    if mode in ("upper", "lower", "title", "sentence", "toggle"):
        result = _guard(lambda: _restyle_runs(session, page, span_ids, {}, mode))
        return {**result, "document": summarize(session)}

    index = _guard(lambda: textsvc.build_index(session, page))
    edits = []
    for sid in span_ids:
        span = index.spans.get(sid)
        if span is None:
            continue
        edits.append(
            {
                "page": page,
                "action": "replace",
                "spanIds": [sid],
                "text": textsvc.change_case(span.text, mode),
                "style": None,
            }
        )
    result = _guard(lambda: textsvc.apply_edits(session, edits))
    return {**result, "document": summarize(session)}


@router.get("/extract")
def extract(doc_id: str, pages: str | None = None):
    session = get_session(doc_id)
    selection = None
    if pages:
        from app.services.pages import parse_page_spec

        selection = _guard(lambda: parse_page_spec(pages, session.doc.page_count))
    return {"text": textsvc.extract_text(session, selection)}


@router.post("/spell")
def spell(doc_id: str, payload: SpellPayload = Body(...)):
    session = get_session(doc_id)
    findings = _guard(
        lambda: spellsvc.check(
            session,
            pages=payload.pages,
            language=payload.language,
            custom_words=payload.customWords,
        )
    )
    return {"count": len(findings), "issues": findings}


@router.get("/spell/languages")
def spell_languages(doc_id: str):
    return spellsvc.languages()
