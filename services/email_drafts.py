"""The Email workspace's drafts: kept by Kairos, one owner each, until sent or discarded.

Drafts are local rather than in the server's Drafts folder, so autosave never
rewrites the mailbox and an agent's draft (M5) waits here for the person to
review. Reply, reply-all and forward drafts are built from the original message
here, so the composer and agents address and thread a reply the same way.
"""
import mimetypes
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Optional

from core.atomic_io import read_json, write_json_atomic
from core.constants import DATA_DIR
from core.email_send import MAX_ATTACHMENT_BYTES, PERSON_MAX_BODY, _safe_filename
from services import mail_html

DRAFTS_FILE = os.path.join(DATA_DIR, "email_drafts.json")
FILES_DIR = os.path.join(DATA_DIR, "email_drafts")
MODES = ("new", "reply", "reply_all", "forward")
MAX_DRAFTS = 500
QUOTE_MAX_CHARS = 100_000
_HEADER_UNSAFE = re.compile(r"[\r\n\x00]")
_CONTENT_TYPE = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
_ID = re.compile(r"^[a-f0-9]{16}$")
_LOCK = threading.Lock()
_SENDING: set[str] = set()


def _load() -> dict:
    return read_json(DRAFTS_FILE, {})


def _public(draft: dict) -> dict:
    return {k: v for k, v in draft.items() if k != "owner"}


def _own(data: dict, owner: str, draft_id: str) -> dict:
    draft = data.get(draft_id) if isinstance(draft_id, str) and _ID.match(draft_id) else None
    if draft is None or draft["owner"] != owner:
        raise KeyError("Draft not found")
    return draft


def list_drafts(owner: str) -> list[dict]:
    rows = [_public(d) for d in _load().values() if d["owner"] == owner]
    return sorted(rows, key=lambda d: d["updated_at"], reverse=True)


def get(owner: str, draft_id: str) -> dict:
    return _public(_own(_load(), owner, draft_id))


async def start(owner: str, mode: str = "new", ref: Optional[str] = None, from_account: Optional[str] = None,
                origin: Optional[dict] = None) -> dict:
    """A new draft, or a reply, reply-all or forward of the referenced message (which must be the owner's),
    sent from that message's account when it can send. The composer and agents both start drafts here."""
    from services import mail_access, mailbox
    choices = mail_access.senders(owner)
    source = account = None
    if ref:
        account = mail_access.owned_ref(ref, owner)
        source = await mailbox.aread_message(ref)
    sendable = [row["email"] for row in choices if row["can_send"]]
    if from_account and from_account.lower() in {e.lower() for e in sendable}:
        sender = from_account
    elif account and account["email"] in sendable:
        sender = account["email"]
    else:
        sender = sendable[0] if sendable else ""
    own = frozenset([row["email"] for row in choices] + ([account["email"]] if account else []))
    return create(owner, sender, mode, source, own, origin)


def create(owner: str, sender: str, mode: str = "new", source: Optional[dict] = None, own: frozenset = frozenset(),
           origin: Optional[dict] = None) -> dict:
    if mode not in MODES or (mode != "new") != (source is not None):
        raise ValueError("Choose new, or reply, reply all or forward with a message")
    now = time.time()
    draft = {"id": uuid.uuid4().hex[:16], "owner": owner, "from": sender, "mode": mode,
             "source_ref": source["ref"] if source else None, "to": "", "cc": "", "bcc": "", "subject": "", "body": "",
             "in_reply_to": "", "references": "", "attachments": [], "forwarded": [], "created_at": now, "updated_at": now,
             # Set when an agent prepared it, so the person sees it is for their review.
             "origin": origin}
    if source:
        draft.update(_from_source(mode, source, {a.lower() for a in own}))
    with _LOCK:
        data = _load()
        if sum(d["owner"] == owner for d in data.values()) >= MAX_DRAFTS:
            raise ValueError(f"You have {MAX_DRAFTS} drafts. Send or discard some first.")
        data[draft["id"]] = draft
        write_json_atomic(DRAFTS_FILE, data)
    return _public(draft)


def update(owner: str, draft_id: str, fields: dict) -> dict:
    """Autosave: the person's own text, checked for header safety; addresses are validated at send."""
    with _LOCK:
        data = _load()
        draft = _own(data, owner, draft_id)
        for key, limit in (("from", 320), ("to", 8000), ("cc", 8000), ("bcc", 8000), ("subject", 300)):
            if key in fields:
                value = fields[key]
                if not isinstance(value, str) or len(value) > limit or _HEADER_UNSAFE.search(value):
                    raise ValueError(f"Invalid {key}")
                draft[key] = value
        if "body" in fields:
            if not isinstance(fields["body"], str) or len(fields["body"]) > PERSON_MAX_BODY:
                raise ValueError("The message is too long")
            draft["body"] = fields["body"]
        if "forwarded" in fields:
            keep = set(fields["forwarded"]) if isinstance(fields["forwarded"], list) else None
            if keep is None or not all(isinstance(p, int) for p in keep):
                raise ValueError("Invalid forwarded attachments")
            draft["forwarded"] = [f for f in draft["forwarded"] if f["part"] in keep]
        draft["updated_at"] = time.time()
        write_json_atomic(DRAFTS_FILE, data)
        return _public(draft)


def delete(owner: str, draft_id: str) -> None:
    with _LOCK:
        data = _load()
        _own(data, owner, draft_id)
        data.pop(draft_id)
        write_json_atomic(DRAFTS_FILE, data)
    shutil.rmtree(os.path.join(FILES_DIR, draft_id), ignore_errors=True)


def add_file(owner: str, draft_id: str, filename: str, content_type: str, data: bytes) -> dict:
    content_type = (content_type or "").lower().split(";")[0].strip()
    if not _CONTENT_TYPE.match(content_type) or content_type == "application/octet-stream":
        content_type = mimetypes.guess_type(filename or "")[0] or "application/octet-stream"
    with _LOCK:
        drafts = _load()
        draft = _own(drafts, owner, draft_id)
        if _total(draft) + len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError("Attachments can total at most 25 MB")
        item = {"id": uuid.uuid4().hex[:16], "filename": _safe_filename(filename), "content_type": content_type, "size": len(data)}
        folder = os.path.join(FILES_DIR, draft_id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, item["id"]), "wb") as f:
            f.write(data)
        draft["attachments"].append(item)
        draft["updated_at"] = time.time()
        write_json_atomic(DRAFTS_FILE, drafts)
        return _public(draft)


def remove_file(owner: str, draft_id: str, file_id: str) -> dict:
    with _LOCK:
        drafts = _load()
        draft = _own(drafts, owner, draft_id)
        if not any(a["id"] == file_id for a in draft["attachments"]):
            raise KeyError("Attachment not found")
        draft["attachments"] = [a for a in draft["attachments"] if a["id"] != file_id]
        draft["updated_at"] = time.time()
        write_json_atomic(DRAFTS_FILE, drafts)
    try:
        os.remove(os.path.join(FILES_DIR, draft_id, file_id))
    except OSError:
        pass
    return _public(draft)


def file_data(owner: str, draft_id: str) -> list[dict]:
    """The uploaded files' bytes, for sending."""
    draft = _own(_load(), owner, draft_id)
    out = []
    for item in draft["attachments"]:
        with open(os.path.join(FILES_DIR, draft_id, item["id"]), "rb") as f:
            out.append({"filename": item["filename"], "content_type": item["content_type"], "data": f.read()})
    return out


@contextmanager
def sending(owner: str, draft_id: str):
    """One send at a time per draft, so a double click never sends twice."""
    with _LOCK:
        _own(_load(), owner, draft_id)
        if draft_id in _SENDING:
            raise ValueError("This draft is already being sent")
        _SENDING.add(draft_id)
    try:
        yield
    finally:
        _SENDING.discard(draft_id)


def _total(draft: dict) -> int:
    return sum(a["size"] for a in draft["attachments"]) + sum(f.get("size") or 0 for f in draft["forwarded"])


# -- reply, reply all and forward -------------------------------------------------------------------

def _address(person: dict) -> str:
    name, address = (person.get("name") or "").strip(), (person.get("address") or "").strip()
    if not name or name == address:
        return address
    return f'"{name}" <{address}>' if re.search(r'[,;<>()@":]', name) else f"{name} <{address}>"


def _prefixed(prefix: str, subject: str) -> str:
    subject = (subject or "").strip()
    known = {"Re": ("re:", "aw:"), "Fwd": ("fwd:", "fw:", "wg:")}[prefix]
    return subject if subject.lower().startswith(known) else f"{prefix}: {subject}".strip()


def _original_text(message: dict) -> str:
    text = message.get("text") or mail_html.to_text(message.get("html") or "")
    return text.replace("\r\n", "\n")[:QUOTE_MAX_CHARS]


def _from_source(mode: str, message: dict, own: set) -> dict:
    sender = message.get("from") or {}
    when = message.get("date_header") or message.get("date") or ""
    text = _original_text(message)
    if mode == "forward":
        head = [f"From: {_address(sender)}", f"Date: {when}", f"Subject: {message.get('subject') or ''}",
                f"To: {', '.join(_address(p) for p in message.get('to') or [])}"]
        if message.get("cc"):
            head.append(f"Cc: {', '.join(_address(p) for p in message['cc'])}")
        return {"subject": _prefixed("Fwd", message.get("subject")),
                "body": "\n\n---------- Forwarded message ----------\n" + "\n".join(head) + "\n\n" + text,
                "forwarded": [{k: a.get(k) for k in ("part", "filename", "content_type", "size")}
                              for a in message.get("attachments") or []]}
    # Replying to your own sent mail goes back to its recipients, as mail clients do.
    mine = (sender.get("address") or "").lower() in own
    first = (message.get("to") or []) if mine else (message.get("reply_to") or [sender])
    to = [p for p in first if p.get("address")]
    seen = {p["address"].lower() for p in to} | own
    cc = []
    if mode == "reply_all":
        for person in (message.get("to") or []) + (message.get("cc") or []):
            address = (person.get("address") or "").lower()
            if address and address not in seen:
                cc.append(person)
                seen.add(address)
    quoted = "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))
    return {"to": ", ".join(_address(p) for p in to), "cc": ", ".join(_address(p) for p in cc),
            "subject": _prefixed("Re", message.get("subject")),
            "body": f"\n\nOn {when}, {_address(sender)} wrote:\n{quoted}",
            # Without References, the parent's In-Reply-To starts the chain (RFC 5322 3.6.4).
            "in_reply_to": message.get("message_id") or "",
            "references": message.get("references") or message.get("in_reply_to") or ""}
