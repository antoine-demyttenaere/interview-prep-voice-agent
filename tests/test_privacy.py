"""Tests of the privacy features: personal details taken out of documents, and masked traces.

- test_patterns_*: emails, phones, IBANs and LinkedIn links are found; years and percentages are not.
- test_apply_*: only whole words are replaced, longest first.
- test_cv_*: a saved CV has its personal details taken out (patterns + the fake Claude check),
  `remove` gives the reviewed list instead, and [] keeps everything; a job post is left alone.
- test_preview_*: POST /documents/redaction-preview lists what would go and saves nothing.
- test_traces_*: other users' graph runs use the masking LangSmith client (checked from inside
  a node, so it reaches the graph's threads), a shared session or an admin's uses the normal one.
- test_mask_*: texts are hidden, numbers, booleans and technical fields stay.

The fake Claude check (conftest.py FakePersonalDetails) lists "Name:" and "Address:" lines.

    docker compose exec api pytest -q tests/test_privacy.py
"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from langsmith.run_helpers import get_tracing_context
from sqlalchemy import select
from sqlalchemy.orm import Session as DB

from app import tracing
from app.auth.deps import current_user
from app.db.models import Chunk, Document, User
from app.db.session import get_engine
from app.main import app
from app.rag import redact

CV = """Name: Anna Martin
Address: 12 rue des Lilas, 75011 Paris
anna.martin@example.com | +33 6 12 34 56 78 | linkedin.com/in/anna-martin
Backend engineer at Acme (2019 - 2021), grew revenue by +15%.
Anna led the Kafka migration. Annual review: excellent.
IBAN FR76 3000 6000 0112 3456 7890 189"""


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# ---------- patterns and replacement ----------

def test_patterns_find_contact_details():
    found = {(i["kind"], i["text"]) for i in redact.find_with_patterns(CV)}
    assert ("email", "anna.martin@example.com") in found
    assert ("phone", "+33 6 12 34 56 78") in found
    assert ("link", "linkedin.com/in/anna-martin") in found
    assert ("id_number", "FR76 3000 6000 0112 3456 7890 189") in found


def test_patterns_leave_years_and_numbers_alone():
    texts = [i["text"] for i in redact.find_with_patterns("2019 - 2021, +15%, 1200 users, 06/2020")]
    assert texts == []
    assert [i["text"] for i in redact.find_with_patterns("Call 612 345 678")] == ["612 345 678"]


def test_apply_replaces_whole_words_longest_first():
    items = [{"text": "Anna", "kind": "name"}, {"text": "Anna Martin", "kind": "name"}]
    out = redact.apply("Anna Martin. Anna led it. Annual review.", items)
    assert out == "[name]. [name] led it. Annual review."


def test_apply_ignores_items_not_in_the_text():
    assert redact.apply("Hello", [{"text": "Bob", "kind": "name"}]) == "Hello"


# ---------- saving documents ----------

def _stored(doc_id: str) -> tuple[str, list[str]]:
    with DB(get_engine()) as db:
        doc = db.get(Document, uuid.UUID(doc_id))
        chunks = db.scalars(select(Chunk.text).where(Chunk.document_id == doc.id)).all()
        return doc.raw_text, list(chunks)


def test_cv_personal_details_are_never_stored(client, fake_redactor):
    reply = client.post("/documents", json={"doc_type": "cv", "text": CV})
    assert reply.status_code == 201, reply.text
    assert reply.json()["removed"] >= 6
    text, chunks = _stored(reply.json()["id"])
    for secret in ("Anna", "Martin", "rue des Lilas", "anna.martin@", "+33 6", "linkedin", "FR76"):
        assert secret not in text and not any(secret in c for c in chunks), secret
    assert "Kafka migration" in text and "Acme (2019 - 2021)" in text and "Annual review" in text
    assert "[phone]" in text and "[name]" in text and "[address]" in text
    assert fake_redactor.calls == 1


def test_cv_with_a_reviewed_list_removes_exactly_that(client, fake_redactor):
    remove = [{"text": "+33 6 12 34 56 78", "kind": "phone"}]
    doc = client.post("/documents", json={"doc_type": "cv", "text": CV, "remove": remove}).json()
    text, _ = _stored(doc["id"])
    assert "+33 6" not in text and "[phone]" in text
    assert "anna.martin@example.com" in text  # kept: the user unticked it
    assert fake_redactor.calls == 0  # no second Claude call: the list was already reviewed
    kept = client.post("/documents", json={"doc_type": "cv", "text": CV, "remove": []}).json()
    assert _stored(kept["id"])[0] == CV


def test_cv_upload_takes_the_list_as_json(client):
    remove = json.dumps([{"text": "anna.martin@example.com", "kind": "email"}])
    reply = client.post("/documents/upload", files={"file": ("cv.txt", CV.encode())},
                        data={"doc_type": "cv", "remove": remove})
    assert reply.status_code == 201, reply.text
    text, _ = _stored(reply.json()["id"])
    assert "anna.martin@" not in text and "[email]" in text and "+33 6" in text
    bad = client.post("/documents/upload", files={"file": ("cv.txt", CV.encode())},
                      data={"doc_type": "cv", "remove": "not json"})
    assert bad.status_code == 422


def test_cv_check_failure_still_removes_contact_details(client, fake_redactor):
    fake_redactor.fail = True
    reply = client.post("/documents", json={"doc_type": "cv", "text": CV}).json()
    assert "could not be checked" in reply["redaction_warning"]
    text, _ = _stored(reply["id"])
    assert "+33 6" not in text and "anna.martin@" not in text
    assert "Anna Martin" in text  # names need Claude


def test_job_post_is_left_alone(client, fake_redactor):
    iv = client.post("/interviews", json={"company": "Acme", "role": "Eng"}).json()
    post = "Apply at jobs@acme.example or call +33 1 23 45 67 89.\nName: Acme Careers"
    doc = client.post("/documents", json={"interview_id": iv["id"], "doc_type": "job_post", "text": post}).json()
    assert _stored(doc["id"])[0] == post and "removed" not in doc
    assert fake_redactor.calls == 0


def test_recruiter_email_loses_contacts_but_keeps_names(client, fake_redactor):
    iv = client.post("/interviews", json={"company": "Acme", "role": "Eng"}).json()
    email = "Hi, you'll meet Name: Paul Durand. Reach me at +33 6 98 76 54 32."
    doc = client.post("/documents", json={"interview_id": iv["id"], "doc_type": "recruiter_email", "text": email}).json()
    text = _stored(doc["id"])[0]
    assert "Paul Durand" in text and "+33 6 98" not in text
    assert fake_redactor.calls == 0  # only a CV is sent to Claude for the check


# ---------- preview ----------

def test_preview_lists_and_saves_nothing(client, test_user):
    with DB(get_engine()) as db:
        before = db.query(Document).filter(Document.user_id == test_user.id).count()
    reply = client.post("/documents/redaction-preview", data={"text": CV, "doc_type": "cv"})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["text"] == CV and body["warning"] is None
    kinds = {i["kind"] for i in body["found"]}
    assert {"name", "address", "email", "phone", "link", "id_number"} <= kinds
    with DB(get_engine()) as db:
        assert db.query(Document).filter(Document.user_id == test_user.id).count() == before
    assert client.post("/documents/redaction-preview", data={"doc_type": "cv"}).status_code == 422


def test_preview_reads_a_file(client):
    reply = client.post("/documents/redaction-preview", files={"file": ("cv.txt", CV.encode())})
    assert reply.status_code == 200 and "Kafka" in reply.json()["text"]


# ---------- traces ----------

MASKED = object()  # stands in for the masking LangSmith client


@pytest.fixture
def seen_clients(fake, monkeypatch):
    """The LangSmith client in effect inside each Claude call made by the graph's nodes."""
    monkeypatch.setattr(tracing, "masking_client", lambda: MASKED)
    seen = []
    real = fake.structured

    def spy(**kwargs):
        seen.append(get_tracing_context()["client"])
        return real(**kwargs)

    monkeypatch.setattr("app.graph.nodes.structured", spy)
    return seen


def _start(client) -> str:
    iv = client.post("/interviews", json={"company": f"Fake {uuid.uuid4().hex[:6]}", "role": "Eng"}).json()
    client.post("/documents", json={"interview_id": iv["id"], "doc_type": "job_post", "text": "Python"})
    return client.post(f"/interviews/{iv['id']}/sessions", json={"num_questions": 3}).json()["session_id"]


def test_traces_of_other_users_are_masked_until_shared(client, seen_clients):
    sid = _start(client)
    assert seen_clients and all(c is MASKED for c in seen_clients)  # the brief, in the graph's thread

    view = client.put(f"/sessions/{sid}/sharing", json={"share": True}).json()
    assert view["share_for_debugging"] is True
    seen_clients.clear()
    client.post(f"/sessions/{sid}/resume", json={"value": {"action": "approve"}})
    assert seen_clients and all(c is None for c in seen_clients)  # full traces from now on

    client.put(f"/sessions/{sid}/sharing", json={"share": False})
    seen_clients.clear()
    client.post(f"/sessions/{sid}/resume", json={"value": "an answer"})
    assert seen_clients and all(c is MASKED for c in seen_clients)


def test_traces_of_an_admin_are_full(client, seen_clients):
    with DB(get_engine(), expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid.uuid4().hex[:8]}@example.com", is_admin=True)
        db.add(admin)
        db.commit()
    app.dependency_overrides[current_user] = lambda: admin
    _start(client)
    assert seen_clients and all(c is None for c in seen_clients)


def test_traces_cv_check_is_masked(client, fake_redactor, monkeypatch):
    monkeypatch.setattr(tracing, "masking_client", lambda: MASKED)
    seen = []
    real = fake_redactor.structured
    monkeypatch.setattr(redact, "structured", lambda **kw: (seen.append(get_tracing_context()["client"]), real(**kw))[1])
    client.post("/documents/redaction-preview", data={"text": CV})
    assert seen == [MASKED]


# ---------- the masking function ----------

def test_mask_hides_text_and_keeps_the_shape():
    run = {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "Anna's CV"}],
           "max_tokens": 4000, "follow_up": True, "overall": 4, "summary": "Strong answer", "x": None}
    assert tracing.mask(run) == {
        "model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "[hidden: 9 chars]"}],
        "max_tokens": 4000, "follow_up": True, "overall": 4, "summary": "[hidden: 13 chars]", "x": None,
    }


def test_mask_hides_a_long_visible_field():
    assert tracing.mask({"model": "x" * 500}) == {"model": "[hidden: 500 chars]"}
