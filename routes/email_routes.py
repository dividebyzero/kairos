"""Email account CRUD + connection test + inbox list + send — the Email tab."""
import asyncio
import imaplib
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from core import builtin_tasks, email_send, email_triage
from core import google_workspace as google
from core.auth import auth_manager
from core.middleware import require_admin, require_user
from services import email_drafts, mailbox
from services.email_service import email_service

router = APIRouter(prefix="/api/email", tags=["email"])


class CreateAccountRequest(BaseModel):
    email: str
    password: str
    imap_host: str
    imap_port: int = 993
    smtp_host: str
    smtp_port: int = 465
    smtp_security: str = "ssl"


class SendRequest(BaseModel):
    to: str
    subject: str
    body: str


def _can_see(account: dict, user: str) -> bool:
    # Members see only accounts they added; accounts with no owner (made
    # before ownership) belong to admins. Admins, and the single local user,
    # see all.
    return auth_manager.is_admin(user) or account.get("owner") == user


def owned_account(account_id: str, user: str = Depends(require_user)) -> str:
    """Shared dependency for the /accounts/{account_id} routes: 404 when the
    account exists but is not the caller's (a missing id keeps its old answer)."""
    account = email_service.get_account(account_id)
    if account is not None and not _can_see(account, user):
        raise HTTPException(status_code=404, detail="account not found")
    return account_id


def _triage_for(user: str, payload: dict) -> dict:
    if auth_manager.is_admin(user):
        return payload
    mine = {a["email"] for a in email_service.list_accounts() if _can_see(a, user)}
    items = [i for i in payload.get("items", []) if i.get("account") in mine]
    return {**payload, "items": items}


@router.get("/accounts")
async def list_accounts(user: str = Depends(require_user)) -> list[dict]:
    return [a for a in email_service.list_accounts() if _can_see(a, user)]


# Every address agents can send from (send_email), Google sign-ins included,
# so the Email tab is where people look for and add sending accounts.
@router.get("/sending-accounts")
async def sending_accounts(user: str = Depends(require_admin)) -> dict:
    from core import email_send, google_workspace
    return {"accounts": email_send.accounts(user), "google_configured": google_workspace.status(user)["configured"]}


# Daily importance triage (David's ask 2026-09-06). Registered before the
# /accounts/{account_id} routes below so "triage" can't be captured as an
# account id by the dynamic path.
@router.get("/triage")
async def get_triage(user: str = Depends(require_user)) -> dict:
    return _triage_for(user, email_triage.load())


@router.post("/triage/run")
async def run_triage(user: str = Depends(require_user)) -> dict:
    """Run the triage pass now instead of waiting for the 05:50 task — the
    same code the scheduled task runs, so the button can't drift from it."""
    try:
        summary = await builtin_tasks.BUILTIN_TASKS["triage_email"]["run"]()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"triage failed: {str(e)[:300]}")
    return {"summary": summary, **_triage_for(user, email_triage.load())}


@router.post("/accounts")
async def create_account(body: CreateAccountRequest, user: str = Depends(require_user)) -> dict:
    return email_service.create_account(
        body.email, body.password, body.imap_host, body.imap_port,
        body.smtp_host, body.smtp_port, body.smtp_security, owner=user,
    )


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str = Depends(owned_account), user: str = Depends(require_user)) -> dict:
    email_service.delete_account(account_id)
    return {"ok": True}


@router.post("/accounts/{account_id}/test")
async def test_account(account_id: str = Depends(owned_account), user: str = Depends(require_user)) -> dict:
    try:
        return email_service.test_connection(account_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="account not found")


@router.get("/accounts/{account_id}/messages")
async def list_messages(folder: str = "INBOX", limit: int = Query(20, ge=1, le=200), account_id: str = Depends(owned_account), user: str = Depends(require_user)) -> list[dict]:
    try:
        return email_service.list_messages(account_id, folder, limit)
    except KeyError:
        raise HTTPException(status_code=404, detail="account not found")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"IMAP error: {e}")


@router.post("/accounts/{account_id}/send")
async def send_message(body: SendRequest, account_id: str = Depends(owned_account), user: str = Depends(require_user)) -> dict:
    try:
        email_service.send_message(account_id, body.to, body.subject, body.body)
    except KeyError:
        raise HTTPException(status_code=404, detail="account not found")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SMTP error: {e}")
    return {"ok": True}


# -- The Email workspace: folders, a paged and searchable list, and the reader (services/mailbox.py).
# IMAP accounts belong to whoever added them; Gmail accounts are Google sign-ins, which stay admin-only.

async def _mail(work):
    """Awaits a mailbox call and names what went wrong."""
    try:
        return await work
    except (mailbox.StaleReference, mailbox.NeedsPermission) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]) if e.args else "not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except google.GoogleError as e:
        status = e.status if 400 <= e.status < 500 and e.status != 401 else 502
        raise HTTPException(status_code=status, detail=f"Gmail: {str(e)[:300]}")
    except (mailbox.MailboxError, imaplib.IMAP4.error, OSError) as e:
        raise HTTPException(status_code=502, detail=f"The mail server did not answer: {str(e)[:300]}")


def _gmail_accounts(user: str) -> list[dict]:
    """The Google accounts this admin may use, with whether each has allowed mail reading."""
    if not auth_manager.is_admin(user):
        return []
    try:
        return google.status(user)["accounts"]
    except google.GoogleError:
        return []


def _owned_mail_account(account_id: str, user: str) -> dict:
    """{"id", "email", "provider"} when the account is the caller's; checked before any server is asked."""
    account = email_service.get_account(account_id)
    if account is not None:
        if not _can_see(account, user):
            raise HTTPException(status_code=404, detail="account not found")
        return {"id": account_id, "email": account["email"], "provider": "imap"}
    match = next((a for a in _gmail_accounts(user) if a["id"] == account_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail="account not found")
    return {"id": account_id, "email": match.get("email") or "", "provider": "gmail"}


@router.get("/workspace/accounts")
async def workspace_accounts(user: str = Depends(require_user)) -> dict:
    """Every mailbox the workspace can show: Email tab accounts, and for admins their Google accounts,
    each saying whether it is ready to read (Gmail needs the person to allow it once)."""
    rows = [{"id": a["id"], "email": a["email"], "provider": "imap", "ready": True}
            for a in email_service.list_accounts() if _can_see(a, user)]
    rows += [{"id": a["id"], "email": a.get("email") or "", "provider": "gmail", "ready": bool(a.get("can_read_mail")),
              "error": a.get("error")} for a in _gmail_accounts(user)]
    return {"accounts": rows}


@router.get("/accounts/{account_id}/folders")
async def list_folders(account_id: str, user: str = Depends(require_user)) -> dict:
    _owned_mail_account(account_id, user)
    return {"folders": await _mail(mailbox.alist_folders(account_id))}


@router.get("/accounts/{account_id}/mailbox")
async def browse_folder(account_id: str, folder: str = Query("INBOX", min_length=1, max_length=1000),
                        page: int = Query(1, ge=1, le=100_000), page_size: int = Query(mailbox.PAGE_SIZE, ge=1, le=100),
                        q: str = Query("", max_length=mailbox.QUERY_MAX_CHARS), user: str = Depends(require_user)) -> dict:
    _owned_mail_account(account_id, user)
    return await _mail(mailbox.alist_messages(account_id, folder, page=page, page_size=page_size, query=q))


def _owned_ref(ref: str, user: str) -> dict:
    """The account a message reference names, when it is the caller's; checked before any mail server is asked."""
    try:
        account_id = mailbox.account_of(ref)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        return _owned_mail_account(account_id, user)
    except HTTPException:
        raise HTTPException(status_code=404, detail="Email not found")


@router.get("/message")
async def read_message(ref: str = Query(..., min_length=1, max_length=2000), user: str = Depends(require_user)) -> dict:
    """One message for the reader. The reference names its account, which must be the caller's."""
    _owned_ref(ref, user)
    return await _mail(mailbox.aread_message(ref))


@router.get("/attachment")
async def download_attachment(ref: str = Query(..., min_length=1, max_length=2000), part: int = Query(..., ge=0, le=10_000),
                              user: str = Depends(require_user)) -> Response:
    """Always a download, never rendered: an HTML or SVG attachment must not run as Kairos."""
    _owned_ref(ref, user)
    item = (await _mail(mailbox.aread_attachments(ref, [part])))[0]
    fallback = "".join(c if c.isascii() and c.isprintable() and c not in '"\\' else "_" for c in item["filename"])
    return Response(item["data"], media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(item['filename'])}",
        "Cache-Control": "private, no-store"})


# -- Managing mail: flags, moves and the unified inbox (services/mailbox.aapply) -----------------------

class MessageAction(BaseModel):
    action: str = Field(..., max_length=20)
    refs: list[str] = Field(..., min_length=1, max_length=mailbox.MAX_BATCH)
    folder: Optional[str] = Field(None, max_length=1000)


@router.post("/messages/action")
async def message_action(body: MessageAction, user: str = Depends(require_user)) -> dict:
    """The person's own change, applied directly; every message must be in one of the caller's accounts.
    The answer's `undo` lists the steps that put archived or trashed mail back."""
    for ref in body.refs:
        if len(ref) > 2000:
            raise HTTPException(status_code=400, detail="Invalid message reference")
        _owned_ref(ref, user)
    return await _mail(mailbox.aapply(body.refs, body.action, body.folder))


@router.get("/unified")
async def unified_inbox(page: int = Query(1, ge=1, le=100), page_size: int = Query(mailbox.PAGE_SIZE, ge=1, le=100),
                        q: str = Query("", max_length=mailbox.QUERY_MAX_CHARS), user: str = Depends(require_user)) -> dict:
    accounts = [a["id"] for a in email_service.list_accounts() if _can_see(a, user)]
    accounts += [a["id"] for a in _gmail_accounts(user) if a.get("can_read_mail")]
    return await _mail(mailbox.aunified_inbox(accounts, page, page_size, q))


# -- Composing: sending accounts, drafts and Send (services/email_drafts.py, core/email_send.py) ----------

def _compose_accounts(user: str) -> list[dict]:
    """Who the composer may send as: the caller's own Email tab accounts, and Google accounts for admins only."""
    admin = auth_manager.is_admin(user)
    rows = []
    for row in email_send.accounts(user):
        if row["via"] == "Google":
            if admin:
                rows.append(row)
            continue
        account = email_service.get_account(row["id"])
        if account is not None and _can_see(account, user):
            rows.append(row)
    return rows


def _draft_call(call, *args):
    try:
        return call(*args)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]) if e.args else "Draft not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class NewDraftRequest(BaseModel):
    mode: str = Field("new", max_length=20)
    ref: Optional[str] = Field(None, max_length=2000)
    from_account: Optional[str] = Field(None, max_length=320)


class DraftUpdate(BaseModel):
    from_account: Optional[str] = Field(None, max_length=320)
    to: Optional[str] = Field(None, max_length=8000)
    cc: Optional[str] = Field(None, max_length=8000)
    bcc: Optional[str] = Field(None, max_length=8000)
    subject: Optional[str] = Field(None, max_length=300)
    body: Optional[str] = Field(None, max_length=email_send.PERSON_MAX_BODY)
    forwarded: Optional[list[int]] = Field(None, max_length=200)


@router.get("/compose/accounts")
async def compose_accounts(user: str = Depends(require_user)) -> dict:
    return {"accounts": [{k: row[k] for k in ("email", "via", "can_send", "note")} for row in _compose_accounts(user)]}


@router.get("/drafts")
async def list_drafts(user: str = Depends(require_user)) -> dict:
    return {"drafts": email_drafts.list_drafts(user)}


@router.post("/drafts")
async def create_draft(body: NewDraftRequest, user: str = Depends(require_user)) -> dict:
    """A new message, or a reply, reply-all or forward built from the referenced message."""
    choices = _compose_accounts(user)
    source = account = None
    if body.ref:
        account = _owned_ref(body.ref, user)
        source = await _mail(mailbox.aread_message(body.ref))
    sendable = [row["email"] for row in choices if row["can_send"]]
    if body.from_account and body.from_account.lower() in {e.lower() for e in sendable}:
        sender = body.from_account
    elif account and account["email"] in sendable:
        sender = account["email"]
    else:
        sender = sendable[0] if sendable else ""
    own = frozenset([row["email"] for row in choices] + ([account["email"]] if account else []))
    return _draft_call(email_drafts.create, user, sender, body.mode, source, own)


@router.get("/drafts/{draft_id}")
async def get_draft(draft_id: str, user: str = Depends(require_user)) -> dict:
    return _draft_call(email_drafts.get, user, draft_id)


@router.put("/drafts/{draft_id}")
async def save_draft(draft_id: str, body: DraftUpdate, user: str = Depends(require_user)) -> dict:
    fields = body.model_dump(exclude_none=True)
    if "from_account" in fields:
        fields["from"] = fields.pop("from_account")
    return _draft_call(email_drafts.update, user, draft_id, fields)


@router.delete("/drafts/{draft_id}")
async def discard_draft(draft_id: str, user: str = Depends(require_user)) -> dict:
    _draft_call(email_drafts.delete, user, draft_id)
    return {"ok": True}


@router.post("/drafts/{draft_id}/attachments")
async def attach_file(draft_id: str, file: UploadFile, user: str = Depends(require_user)) -> dict:
    data = await file.read(email_send.MAX_ATTACHMENT_BYTES + 1)
    if len(data) > email_send.MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="Attachments can total at most 25 MB")
    return _draft_call(email_drafts.add_file, user, draft_id, file.filename or "attachment", file.content_type or "", data)


@router.delete("/drafts/{draft_id}/attachments/{file_id}")
async def remove_file(draft_id: str, file_id: str, user: str = Depends(require_user)) -> dict:
    return _draft_call(email_drafts.remove_file, user, draft_id, file_id)


@router.post("/drafts/{draft_id}/send")
async def send_draft(draft_id: str, user: str = Depends(require_user)) -> dict:
    """The person's Send button is the authorization, as in any mail client; the draft is deleted once sent."""
    draft = _draft_call(email_drafts.get, user, draft_id)
    uploads = _draft_call(email_drafts.file_data, user, draft_id)
    message = _draft_call(lambda: email_send.validate(
        {"from_account": draft["from"], "to": draft["to"], "cc": draft["cc"], "bcc": draft["bcc"],
         "subject": draft["subject"], "body": draft["body"], "in_reply_to": draft["in_reply_to"] or None,
         "references": draft["references"]},
        user, person=True, choices=_compose_accounts(user), has_attachments=bool(uploads or draft["forwarded"])))
    forwarded = []
    if draft["forwarded"]:
        _owned_ref(draft["source_ref"], user)
        forwarded = await _mail(mailbox.aread_attachments(draft["source_ref"], [f["part"] for f in draft["forwarded"]]))
    try:
        with email_drafts.sending(user, draft_id):
            result = await email_send.send(message, user, attachments=uploads + forwarded)
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e.args[0]) if e.args else "Not sent")
    except Exception as e:
        status = getattr(e, "status", None)
        raise HTTPException(status_code=status if isinstance(status, int) and 400 <= status < 500 else 502,
                            detail=f"Not sent: {str(e)[:300]}")
    email_drafts.delete(user, draft_id)
    if draft["mode"] in ("reply", "reply_all") and draft["source_ref"]:
        # Mark the original answered, as mail clients do; the reply is already sent, so this never fails it.
        try:
            _owned_ref(draft["source_ref"], user)
            await mailbox.aapply([draft["source_ref"]], "answered")
        except Exception:
            pass
    return {"ok": True, "from": result.get("from"), "message_id": result.get("message_id"),
            "sent_copy": result.get("sent_copy")}
