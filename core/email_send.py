"""One way for models to send email from any connected account.

Google accounts connected in Library send through the Gmail API; Email tab
accounts send over SMTP. The caller names the sending address, so a person
with several accounts decides which one each message comes from.
"""
from __future__ import annotations

import asyncio
import re
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from core import google_workspace as google

_HEADER_UNSAFE = re.compile(r"[\r\n\x00]")
MAX_RECIPIENTS = 20
# The Email workspace's composer: a person writes to more people, and longer, than a model may.
PERSON_MAX_RECIPIENTS = 100
PERSON_MAX_BODY = 500_000
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_REFERENCES_KEPT = 20


def accounts(user: str) -> list[dict]:
    from services.email_service import email_service
    rows = []
    for account in google.status(user)["accounts"]:
        rows.append({"email": account["email"], "via": "Google", "id": account["id"],
                     "can_send": account["can_send_email"],
                     "note": "" if account["can_send_email"] else "reconnect it in Library to allow sending"})
    seen = {r["email"].lower() for r in rows if r["can_send"]}
    for account in email_service.list_accounts():
        if account.get("owner") in (None, user) and account["email"].lower() not in seen:
            rows.append({"email": account["email"], "via": "Email tab", "id": account["id"], "can_send": True, "note": ""})
    return rows


def _addresses(value, label: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, str) or _HEADER_UNSAFE.search(value):
        raise ValueError(f"Invalid {label} addresses")
    found = []
    # getaddresses keeps a quoted display name's comma ("Smith, Jo" <jo@x>) inside its address.
    value = re.sub(r",(\s*,)+", ",", value).strip().strip(",").strip()  # "a@b.co, " is a finished list
    for name, address in getaddresses([value]) if value else []:
        if "@" not in address or not re.fullmatch(r"[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+", address):
            raise ValueError(f"'{address or name}' is not a valid {label} address")
        found.append(address)
    return found


def validate(args: dict, user: str, *, person: bool = False, choices: list[dict] | None = None,
             has_attachments: bool = False) -> dict:
    """`person` is the composer's Send (bcc, longer mail, an empty body beside files); `choices` narrows the senders."""
    sender = args.get("from_account")
    subject, body = args.get("subject"), args.get("body")
    if not isinstance(sender, str) or not sender.strip():
        raise ValueError("Choose from_account from list_email_accounts")
    to, cc = _addresses(args.get("to"), "recipient"), _addresses(args.get("cc"), "CC")
    bcc = _addresses(args.get("bcc"), "BCC") if person else []
    if not (to or (person and (cc or bcc))):
        raise ValueError("Enter at least one recipient")
    limit = PERSON_MAX_RECIPIENTS if person else MAX_RECIPIENTS
    if len(to) + len(cc) + len(bcc) > limit:
        raise ValueError(f"Send to at most {limit} addresses at once")
    reply = args.get("in_reply_to") or None
    references = (args.get("references") or "") if person else ""
    for value in (subject, reply or "", references):
        if not isinstance(value, str) or _HEADER_UNSAFE.search(value) or len(value) > 8000:
            raise ValueError("Invalid subject or reply header")
    longest = PERSON_MAX_BODY if person else 50_000
    empty_ok = person and has_attachments
    if not isinstance(body, str) or (not body.strip() and not empty_ok) or len(body) > longest:
        raise ValueError(f"The message must be 1 to {longest:,} characters")
    wanted = sender.strip().lower()
    match = next((a for a in (accounts(user) if choices is None else choices) if a["email"].lower() == wanted), None)
    if match is None:
        raise ValueError(f"{sender} is not a connected account. Use list_email_accounts")
    if not match["can_send"]:
        raise ValueError(f"{match['email']} cannot send yet: {match['note']}")
    return {"from": match["email"], "via": match["via"], "account_id": match["id"], "to": to, "cc": cc, "bcc": bcc,
            "subject": subject[:300], "body": body, "in_reply_to": reply, "references": references}


def _safe_filename(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", str(name or "")).strip(" .")
    return name[:200] or "attachment"


def build_mime(message: dict, attachments: list[dict] | None = None, *, bcc_header: bool = False) -> EmailMessage:
    """The one MIME shape every sender uses: threading headers, a fresh Message-ID and any attachments.
    Bcc goes in the header only for Gmail, which removes it; SMTP carries it on the envelope alone."""
    mime = EmailMessage()
    mime["From"] = message["from"]
    if message["to"]:
        mime["To"] = ", ".join(message["to"])
    if message.get("cc"):
        mime["Cc"] = ", ".join(message["cc"])
    if bcc_header and message.get("bcc"):
        mime["Bcc"] = ", ".join(message["bcc"])
    mime["Subject"] = message["subject"]
    mime["Date"] = formatdate(localtime=True)
    mime["Message-ID"] = make_msgid(domain=message["from"].rsplit("@", 1)[-1] or None)
    reply = message.get("in_reply_to")
    if reply:
        mime["In-Reply-To"] = reply
        chain = (message.get("references") or "").split()
        mime["References"] = " ".join((chain + ([] if reply in chain else [reply]))[-_REFERENCES_KEPT:])
    mime.set_content(message["body"] or "")
    for item in attachments or []:
        maintype, _, subtype = str(item.get("content_type") or "").partition("/")
        if not re.fullmatch(r"[a-z0-9.+-]+", maintype.lower()) or not re.fullmatch(r"[a-z0-9.+-]+", subtype.lower()):
            maintype, subtype = "application", "octet-stream"
        mime.add_attachment(item["data"], maintype=maintype.lower(), subtype=subtype.lower(),
                            filename=_safe_filename(item.get("filename")))
    return mime


async def send(message: dict, user: str, attachments: list[dict] | None = None) -> dict:
    if sum(len(a["data"]) for a in attachments or []) > MAX_ATTACHMENT_BYTES:
        raise ValueError("Attachments can total at most 25 MB")
    if message["via"] == "Google":
        result = await google.send_gmail_mime(message["account_id"], build_mime(message, attachments, bcc_header=True), user=user)
        return {**result, "sent_copy": "provider"}
    # Approval may have waited while the account was removed or changed.
    if not any(a["id"] == message["account_id"] and a["via"] == "Email tab"
               and a["email"] == message["from"] for a in accounts(user)):
        raise ValueError("That sending account is no longer available")
    from services.email_service import email_service
    mime = build_mime(message, attachments)
    recipients = message["to"] + message.get("cc", []) + message.get("bcc", [])
    await asyncio.to_thread(email_service.send_mime, message["account_id"], mime, recipients)
    copy = await asyncio.to_thread(email_service.save_sent_copy, message["account_id"], mime)
    return {"from": message["from"], "message_id": mime["Message-ID"], "sent_copy": copy}
