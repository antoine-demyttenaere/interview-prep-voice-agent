"""Routes to create interviews and attach documents: pasted text or uploaded files.

- POST /interviews          body InterviewIn -> the new interview
- GET  /interviews/{id}     the interview, its brief status, its documents and their chunk counts
- PATCH /interviews/{id}    change company, role, type or language (the brief is then rewritten)
- POST /documents           pasted text (body DocumentIn); leave interview_id empty for your CV
- POST /documents/upload    a file (PDF, DOCX, EML, TXT, MD), sent as a multipart form
- POST /documents/from-url  a link (job post, company page): the server reads the page's text
- GET  /documents/cv        your CV documents (shared by your interviews);  DELETE /documents/{id} removes one
- POST /documents/redaction-preview  what personal details would be taken out of a text or file (saves nothing)

Everything is per user: `user` (from current_user, app/auth/deps.py) is the logged-in account.
New interviews and documents get its user_id, and an id that belongs to someone else answers
404, exactly like an id that doesn't exist (app/auth/ownership.py).

Limits (Phase 4.5, set in .env): an interview holds at most MAX_DOCUMENTS_PER_INTERVIEW (10)
documents and MAX_DOCUMENT_CHARS_PER_INTERVIEW (200,000) characters, of which at most
MAX_WEB_PAGES_PER_INTERVIEW (3) web pages; a CV holds at most MAX_CV_CHARS (50,000). All of it
is sent to Claude for the brief and embedded, so these limits keep one interview's cost bounded.
The embedding calls are recorded for the user (app/costs/usage.py).

Personal details (Phase 4.10, app/rag/redact.py): before a CV, recruiter email, note or "other"
document is stored, its personal details are taken out (phone, email, address, name...: replaced
by "[phone]", "[name]"...). The page first calls the preview and lets the user untick what to
keep, then sends the reviewed list as `remove`; without `remove` the server finds them itself,
and `remove: []` keeps everything. For a CV this is a small Haiku call, recorded for the user,
whose trace hides the CV unless the user is an admin (app/tracing.py).

Every new document is saved, then ingested: cut into chunks, embedded with Voyage and stored in
the chunks table (app/rag/ingest.py), so the interviewer can search it. If embedding fails, the
document is kept and the reply says why ("embedding_error").

InterviewIn and DocumentIn are Pydantic models: FastAPI validates each request against them, and
the allowed values (Mode, DocType, Language) come from the Literal types. `db` is a database session from
the get_db dependency; db.commit() saves the changes.
"""

import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DB

from app.auth.deps import current_user
from app.auth.ownership import owned_document, owned_interview
from app.config import get_settings
from app import tracing
from app.costs import usage
from app.costs.budget import check_budget
from app.db.models import Document, Interview, User
from app.db.session import get_db
from app.rag.embeddings import EmbeddingError
from app.rag.ingest import ingest_document
from app.rag import redact
from app.rag.parsers import ParseError, parse_file
from app.rag.webpage import fetch_page

router = APIRouter(tags=["interviews"])

Mode = Literal["behavioral", "job_post", "technical_backend", "system_design"]
DocType = Literal["cv", "job_post", "recruiter_email", "notes", "web_page", "other"]
MAX_UPLOAD_BYTES = 10_000_000
Language = Literal["en", "fr", "es"]  # interview, voice, brief and feedback language


class InterviewIn(BaseModel):
    company: str
    role: str
    interview_date: date | None = None
    interviewers: list[str] = Field(default_factory=list)
    mode: Mode = "behavioral"
    language: Language = "en"


class RemoveItem(BaseModel):
    """One piece of personal text to take out before saving, e.g. {"text": "06 12 34 56 78", "kind": "phone"}."""

    text: str = Field(min_length=1, max_length=redact.MAX_ITEM_CHARS)
    kind: redact.Kind = "personal"


RemoveList = list[RemoveItem]
REMOVE_HELP = ("The personal details to take out, as reviewed from POST /documents/redaction-preview. "
               "Leave empty to let the server find them itself; [] keeps everything.")


class DocumentIn(BaseModel):
    interview_id: uuid.UUID | None = Field(None, description="Leave empty for the CV, shared by all your interviews")
    doc_type: DocType
    source: str = "pasted"
    text: str = Field(min_length=1)
    remove: RemoveList | None = Field(None, description=REMOVE_HELP)


def interview_out(i: Interview) -> dict:
    return {
        "id": str(i.id),
        "company": i.company,
        "role": i.role,
        "interview_date": i.interview_date.isoformat() if i.interview_date else None,
        "interviewers": i.interviewers,
        "mode": i.mode,
        "language": i.language,
        "brief_status": i.brief_status,
        "brief": i.brief,
        "documents": [
            {"id": str(d.id), "doc_type": d.doc_type, "source": d.source,
             "chars": len(d.raw_text or ""), "chunks": len(d.chunks),
             # pasted texts come back in full, so the page can put them back in the form
             "pasted": d.source.startswith("pasted"),
             "text": d.raw_text if d.source.startswith("pasted") else None}
            for d in i.documents
        ],
    }


class InterviewUpdate(BaseModel):
    """Only the fields you send are changed."""

    company: str | None = None
    role: str | None = None
    mode: Mode | None = None
    language: Language | None = None


@router.post("/interviews", status_code=201)
def create_interview(body: InterviewIn, db: DB = Depends(get_db), user: User = Depends(current_user)) -> dict:
    interview = Interview(**body.model_dump(), user_id=user.id)
    db.add(interview)
    db.commit()
    db.refresh(interview)
    return interview_out(interview)


@router.patch("/interviews/{interview_id}")
def update_interview(interview_id: uuid.UUID, body: InterviewUpdate, db: DB = Depends(get_db),
                     user: User = Depends(current_user)) -> dict:
    """Change an interview (e.g. after going back from its brief). Its brief must be written
    again, so an approved brief is reset."""
    interview = owned_interview(db, user, interview_id)
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(interview, field, value)
    interview.brief, interview.brief_status = None, "none"
    db.commit()
    db.refresh(interview)
    return interview_out(interview)


@router.get("/interviews/{interview_id}")
def get_interview(interview_id: uuid.UUID, db: DB = Depends(get_db), user: User = Depends(current_user)) -> dict:
    return interview_out(owned_interview(db, user, interview_id))


def _check_target(db: DB, user: User, interview_id: uuid.UUID | None, doc_type: str) -> None:
    """A document can only be attached to one of your own interviews (or be your CV)."""
    if interview_id:
        owned_interview(db, user, interview_id)
    if interview_id is None and doc_type != "cv":
        raise HTTPException(422, "Only the CV can be stored without an interview_id")


def _check_room(db: DB, interview_id: uuid.UUID | None, new_chars: int, web_page: bool = False) -> None:
    """422 if this document would go over the interview's (or the CV's) limits."""
    s = get_settings()
    if interview_id is None:  # a CV
        if new_chars > s.max_cv_chars:
            raise HTTPException(422, f"This CV is too long ({new_chars:,} characters; at most {s.max_cv_chars:,}).")
        return
    count, chars = db.execute(
        select(func.count(), func.coalesce(func.sum(func.length(Document.raw_text)), 0))
        .where(Document.interview_id == interview_id)
    ).one()
    if count >= s.max_documents_per_interview:
        raise HTTPException(422, f"An interview can have at most {s.max_documents_per_interview} documents. "
                                 "Delete one, or merge your notes into one text.")
    if chars + new_chars > s.max_document_chars_per_interview:
        raise HTTPException(422, f"Too much text for one interview: at most {s.max_document_chars_per_interview:,} "
                                 f"characters in all (this one would make {chars + new_chars:,}).")
    if web_page:
        pages = db.scalar(select(func.count()).where(Document.interview_id == interview_id,
                                                     Document.source.like("http%")))
        if pages >= s.max_web_pages_per_interview:
            raise HTTPException(422, f"An interview can have at most {s.max_web_pages_per_interview} web pages.")


def _find_personal(user: User, text: str, doc_type: str) -> redact.Findings:
    """The personal details in this text (app/rag/redact.py). For a CV this asks Haiku, so the
    call is recorded for the user and its trace hides the CV unless the user is an admin."""
    with usage.attribute(user.id), tracing.private_unless(tracing.may_show(user)):
        return redact.find(text, doc_type)


def _without_personal(user: User, doc: Document, remove: list[RemoveItem] | None) -> dict:
    """Takes the personal details out of doc.raw_text before it is stored (private types only).

    `remove` is the list the user reviewed on the page; when it is not given (the CLI, the API
    docs), the server finds them itself. Returns what to add to the reply.
    """
    if doc.doc_type not in redact.PRIVATE_TYPES:
        return {}
    warning = None
    if remove is None:
        found = _find_personal(user, doc.raw_text or "", doc.doc_type)
        items, warning = found.items, found.claude_error
    else:
        if len(remove) > redact.MAX_ITEMS:
            raise HTTPException(422, f"'remove' has more than {redact.MAX_ITEMS} items")
        items = [r.model_dump() for r in remove]
    before = doc.raw_text or ""
    doc.raw_text = redact.apply(before, items)
    if not doc.raw_text.strip():
        raise HTTPException(422, "Nothing would be left of this document once the personal details are removed.")
    out = {"removed": len(redact.clean_items(before, items))}
    if warning:
        out["redaction_warning"] = warning
    return out


def _save_and_ingest(db: DB, doc: Document, user: User | None = None, remove: list[RemoveItem] | None = None) -> dict:
    """Take out personal details, save the document, then chunk + embed it. An embedding failure
    keeps the document."""
    # The limits are checked first, so a document that is too long costs no Claude call.
    _check_room(db, doc.interview_id, len(doc.raw_text or ""), web_page=doc.source.startswith("http"))
    extra = _without_personal(user, doc, remove) if user else {}
    db.add(doc)
    db.commit()
    result = {"id": str(doc.id), "interview_id": str(doc.interview_id) if doc.interview_id else None,
              "doc_type": doc.doc_type, "source": doc.source, "chars": len(doc.raw_text or ""), **extra}
    try:
        with usage.attribute(doc.user_id):  # the embedding calls are this user's
            result["chunks"] = ingest_document(db, doc)
    except EmbeddingError as exc:
        db.rollback()
        result.update(chunks=0, embedding_error=f"{exc}. Run scripts/embed_documents.py once it is fixed.")
    return result


@router.post("/documents", status_code=201)
def add_document(body: DocumentIn, db: DB = Depends(get_db), user: User = Depends(current_user)) -> dict:
    """Pasted text."""
    _check_target(db, user, body.interview_id, body.doc_type)
    return _save_and_ingest(db, Document(
        user_id=user.id, interview_id=body.interview_id, doc_type=body.doc_type, source=body.source, raw_text=body.text,
    ), user, body.remove)


@router.post("/documents/upload", status_code=201)
def upload_document(
    file: UploadFile = File(..., description="PDF, DOCX, EML, TXT or MD"),
    doc_type: DocType | None = Form(None, description="Guessed from the file if empty (.eml -> recruiter_email)"),
    interview_id: uuid.UUID | None = Form(None, description="Leave empty for your CV"),
    remove: str | None = Form(None, description=REMOVE_HELP + " Sent as JSON text: [{\"text\": ..., \"kind\": ...}]"),
    db: DB = Depends(get_db),
    user: User = Depends(current_user),
) -> dict:
    """An uploaded file: its text is extracted, cleared of personal details, stored, then chunked and embedded."""
    parsed = _read_upload(file)
    doc_type = doc_type or parsed.doc_type_guess
    _check_target(db, user, interview_id, doc_type)
    return _save_and_ingest(db, Document(
        user_id=user.id, interview_id=interview_id, doc_type=doc_type, source=file.filename or "upload", raw_text=parsed.text,
    ), user, _remove_list(remove))


def _read_upload(file: UploadFile):
    """The text of an uploaded file (413 if too big, 422 if it can't be read)."""
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File too large (max {MAX_UPLOAD_BYTES // 1_000_000} MB)")
    try:
        return parse_file(file.filename or "upload.txt", data)
    except ParseError as exc:
        raise HTTPException(422, str(exc))


def _remove_list(raw: str | None) -> list[RemoveItem] | None:
    """The `remove` form field (JSON text) as a list, or None when it was not sent."""
    if raw is None or raw == "":
        return None
    try:
        items = TypeAdapter(RemoveList).validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(422, f"'remove' must be a JSON list of {{text, kind}}: {exc.errors()[0]['msg']}")
    if len(items) > redact.MAX_ITEMS:
        raise HTTPException(422, f"'remove' has more than {redact.MAX_ITEMS} items")
    return items


@router.post("/documents/redaction-preview")
def redaction_preview(
    file: UploadFile | None = File(None, description="A file (PDF, DOCX, EML, TXT, MD), or send `text`"),
    text: str | None = Form(None, description="Pasted text, when there is no file"),
    doc_type: DocType = Form("cv"),
    db: DB = Depends(get_db),
    user: User = Depends(current_user),
) -> dict:
    """What would be taken out of this document before saving it, without saving anything.

    The page shows the list; the user unticks what to keep, then saves with the reviewed list as
    `remove`. Returns the document's text (so the page can show the result), the items found
    ({text, kind}) and a warning if names and addresses could not be checked.
    """
    if file is not None:
        content = _read_upload(file).text
    elif text and text.strip():
        content = text
    else:
        raise HTTPException(422, "Send a file or a text")
    if len(content) > get_settings().max_cv_chars and doc_type == "cv":
        raise HTTPException(422, f"This CV is too long ({len(content):,} characters; at most {get_settings().max_cv_chars:,}).")
    if doc_type == "cv":
        check_budget(db)  # checking a CV is a (small) Claude call
    found = _find_personal(user, content, doc_type)
    return {"text": content, "found": found.items, "warning": found.claude_error}


class LinkIn(BaseModel):
    interview_id: uuid.UUID
    url: str = Field(min_length=8, description="A job post or company page, starting with http(s)://")
    doc_type: DocType = "web_page"


@router.post("/documents/from-url", status_code=201)
def add_document_from_url(body: LinkIn, db: DB = Depends(get_db), user: User = Depends(current_user)) -> dict:
    """A web page: the server downloads it, keeps its readable text, then chunks and embeds it."""
    _check_target(db, user, body.interview_id, body.doc_type)
    _check_room(db, body.interview_id, 0, web_page=True)  # before downloading anything
    try:
        title, text = fetch_page(body.url)
    except ParseError as exc:
        raise HTTPException(422, str(exc))
    header = f"{title}\n{body.url}\n\n" if title else f"{body.url}\n\n"
    return _save_and_ingest(db, Document(
        user_id=user.id, interview_id=body.interview_id, doc_type=body.doc_type, source=body.url[:300], raw_text=header + text,
    ), user)


@router.get("/documents/cv")
def list_cv(db: DB = Depends(get_db), user: User = Depends(current_user)) -> list[dict]:
    """Your CV documents (used by every one of your interviews)."""
    docs = db.scalars(
        select(Document)
        .where(Document.user_id == user.id, Document.interview_id.is_(None))
        .order_by(Document.created_at)
    ).all()
    return [{"id": str(d.id), "source": d.source, "chars": len(d.raw_text or ""), "chunks": len(d.chunks)} for d in docs]


@router.delete("/documents/{document_id}", status_code=204)
def delete_document(document_id: uuid.UUID, db: DB = Depends(get_db), user: User = Depends(current_user)) -> None:
    """Remove a document and its chunks (e.g. an old CV). Briefs already written are not changed."""
    db.delete(owned_document(db, user, document_id))
    db.commit()
