"""Personal details removal: takes phone numbers, addresses, names... out of a document before it is stored.

Why: friends and other users upload their CV. Interview practice needs their experience, not
their phone number, home address or date of birth. Whatever is removed here is never stored,
embedded, sent to Claude for the brief, or seen in a LangSmith trace, so every later step is
safer without having to think about it.

How it works, in two steps:
1. find(text, doc_type) lists what to remove, as {text, kind} items:
   - patterns (regular expressions) catch the predictable formats in every private document:
     email addresses, phone numbers, IBANs and LinkedIn profile links;
   - for a CV only, Haiku (MODEL_TURN, prompts/find_personal_details.md) also points at names,
     addresses, birth dates, ID numbers and other personal facts, which no pattern can find.
     Claude only lists the exact strings; it never rewrites the CV. Each part of a full name it
     finds is added too ("Anna Martin" -> "Anna"), in case "Anna" alone was missed. If the call
     fails, the patterns' list is still returned, with `claude_error` set so the page can say so.
2. apply(text, items) replaces each listed string with a placeholder such as "[phone]".

Which documents: cv, recruiter_email, notes and other (PRIVATE_TYPES). Job posts and web pages
are public texts and are left as they are. A recruiter email keeps its names, since the brief
uses the interviewers' names; only contact details are removed from it.

Used by app/api/interviews.py: POST /documents/redaction-preview shows the list before saving
(the user can keep any item), and the save routes take the reviewed list as `remove`, or call
find() themselves when it is not given. The Claude call is recorded for the user like any other
(app/llm.py -> app/costs/usage.py). Tests replace `structured` with a fake (tests/conftest.py).
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from app.config import get_settings
from app.graph import prompts
from app.llm import structured

log = logging.getLogger(__name__)

PRIVATE_TYPES = {"cv", "recruiter_email", "notes", "other"}
MAX_ITEMS = 200  # more than any real document; bounds the work for a strange request
MAX_ITEM_CHARS = 300

Kind = Literal["name", "address", "birth_date", "id_number", "personal", "phone", "email", "link"]


class PersonalDetail(BaseModel):
    text: str = Field(description="The exact text, copied character for character from the CV")
    kind: Kind


class PersonalDetails(BaseModel):
    """What Claude returns: every piece of personal text it found (empty list if none)."""

    items: list[PersonalDetail]


@dataclass
class Findings:
    items: list[dict] = field(default_factory=list)  # [{"text": ..., "kind": ...}]
    claude_error: str | None = None  # set when Claude could not check names and addresses


# ---------- patterns ----------

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# A long run of digits with spaces, dots, dashes or brackets; checked by _looks_like_phone().
PHONE_CANDIDATE = re.compile(r"(?<![\w+])\+?\(?\d[\d\s().-]{7,}\d(?!\w)")
NINE_DIGITS = re.compile(r"^\d{3}[\s.-]\d{2,3}[\s.-]\d{2,3}(?:[\s.-]\d{2,3})?$")  # Spain: 612 345 678
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")
LINKEDIN = re.compile(r"(?:https?://)?(?:[\w-]+\.)?linkedin\.com/in/[\w%-]+/?", re.IGNORECASE)


def _looks_like_phone(s: str) -> bool:
    """9 to 15 digits, starting like a phone number: '+', '0', '(' or a 3-3-3 group.

    This leaves out years ("2019 - 2021" has 8 digits) and most other numbers in a CV.
    """
    s = s.strip()
    digits = sum(c.isdigit() for c in s)
    if not 9 <= digits <= 15:
        return False
    return s[0] in "+0(" or bool(NINE_DIGITS.match(s))


def find_with_patterns(text: str) -> list[dict]:
    found = [{"text": m.group(), "kind": "email"} for m in EMAIL.finditer(text)]
    found += [{"text": m.group(), "kind": "link"} for m in LINKEDIN.finditer(text)]
    found += [{"text": m.group().strip(), "kind": "id_number"} for m in IBAN.finditer(text)]
    found += [{"text": m.group().strip(), "kind": "phone"} for m in PHONE_CANDIDATE.finditer(text)
              if _looks_like_phone(m.group())]
    return found


# ---------- Claude ----------

def find_with_claude(text: str) -> list[dict]:
    """Haiku lists the personal details of a CV (names, address, birth date...). Raises LLMError."""
    answer = structured(
        model=get_settings().model_turn,
        system=prompts.render("find_personal_details"),
        user=f"<cv>\n{text}\n</cv>",
        schema=PersonalDetails,
        max_tokens=3000,
        effort="low",
    )
    return [item.model_dump() for item in answer.items]


# ---------- find, then apply ----------

def clean_items(text: str, items: list[dict]) -> list[dict]:
    """Keeps items that really are in the text, once each, longest first (so "Anna Martin" is
    replaced before "Anna"). Claude may list a string that is not in the CV: it is dropped."""
    seen, kept = set(), []
    for item in sorted(items, key=lambda i: -len(i["text"])):
        s = item["text"].strip()
        if len(s) < 2 or len(s) > MAX_ITEM_CHARS or s in seen or s not in text:
            continue
        seen.add(s)
        kept.append({"text": s, "kind": item.get("kind") or "personal"})
    return kept[:MAX_ITEMS]


def find(text: str, doc_type: str) -> Findings:
    """What to remove from this document (nothing for a job post or a web page)."""
    if doc_type not in PRIVATE_TYPES or not text.strip():
        return Findings()
    items = find_with_patterns(text)
    claude_error = None
    if doc_type == "cv":
        try:
            items += find_with_claude(text)
        except Exception as exc:  # LLMError, network, missing key...: the patterns still apply
            log.warning("Could not check the CV for names and addresses: %s", exc)
            claude_error = "Names and addresses could not be checked automatically. Look at your CV before saving it."
    return Findings(items=clean_items(text, items + name_parts(text, items)), claude_error=claude_error)


def name_parts(text: str, items: list[dict]) -> list[dict]:
    """Each part of a full name found ("Anna Martin" -> "Anna", "Martin"), when it also stands
    alone in the text. Claude is asked to list every form of the name, but may miss one; the
    user sees these in the list and can keep any of them."""
    parts = []
    for item in items:
        if item.get("kind") != "name":
            continue
        for word in re.findall(r"[^\W\d_][\w'-]*", item["text"]):
            if len(word) >= 3 and word[0].isupper() and re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text):
                parts.append({"text": word, "kind": "name"})
    return parts


def apply(text: str, items: list[dict]) -> str:
    """Replaces each item with "[kind]". Only whole words are replaced: removing the name "Ann"
    leaves "Annual" alone."""
    for item in clean_items(text, items):
        pattern = r"(?<!\w)" + re.escape(item["text"]) + r"(?!\w)"
        text = re.sub(pattern, f"[{item['kind']}]", text)
    return text
