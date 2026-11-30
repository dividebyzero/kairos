"""Gmail for the Email workspace, through the Gmail API with the account's existing Google sign-in.

Labels are its folders (plus All Mail), Gmail's own search is the folder search,
and a conversation is shown beside each message. Reading parses the raw message
with services/mailbox.py's code, so the HTML allowlist and attachment numbering
are the same as IMAP. A Gmail message id never changes, so undoing an archive or
a trash only puts labels back. Needs the gmail.modify scope (core/google_workspace.py).
"""
import asyncio
import base64
import email
import re
from datetime import datetime, timezone

from core import google_workspace as google
from services import mailbox

CONCURRENCY = 8
LABEL_LIMIT = 100
# System labels the rail shows, in this order, with the role the workspace knows them by.
SYSTEM_LABELS = (("INBOX", "Inbox", "inbox"), ("STARRED", "Starred", "flagged"), ("IMPORTANT", "Important", None),
                 ("SENT", "Sent", "sent"), ("DRAFT", "Drafts", "drafts"), ("ALL", "All Mail", "all"),
                 ("SPAM", "Spam", "junk"), ("TRASH", "Trash", "trash"))
LIST_HEADERS = ["From", "To", "Cc", "Subject", "Date", "Message-ID"]
_LABEL = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
# Page tokens behind the page numbers the UI uses, per account, folder, query and page size.
_TOKENS: dict[tuple, dict[int, str | None]] = {}


class GmailProvider:
    def __init__(self, account_id: str):
        self.account = account_id

    async def _call(self, method: str, path: str, **kwargs):
        return await google.request("gmail", method, "/users/me" + path, account=self.account, **kwargs)

    async def list_folders(self) -> list[dict]:
        labels = {label["id"]: label for label in (await self._call("GET", "/labels")).get("labels", [])}
        rows = [_folder(ident, name, role) for ident, name, role in SYSTEM_LABELS if ident == "ALL" or ident in labels]
        own = sorted((label for label in labels.values() if label.get("type") == "user"), key=lambda l: l["name"].lower())
        for label in own[:LABEL_LIMIT]:
            parts = label["name"].split("/")
            rows.append({**_folder(label["id"], parts[-1], None), "depth": len(parts) - 1})
        limit = asyncio.Semaphore(CONCURRENCY)

        async def count(row):
            if row["path"] == "ALL":
                return
            async with limit:
                info = await self._call("GET", f"/labels/{row['path']}")
            row.update(unread=info.get("messagesUnread"), total=info.get("messagesTotal"))
        await asyncio.gather(*(count(row) for row in rows), return_exceptions=True)
        return rows

    async def list_messages(self, folder: str, page: int, page_size: int, query: str) -> dict:
        if folder != "ALL" and not _LABEL.match(folder):
            raise KeyError("Folder not found")
        params = {"maxResults": page_size}
        if folder != "ALL":
            params["labelIds"] = folder
        if folder in ("SPAM", "TRASH"):
            params["includeSpamTrash"] = "true"
        if query:
            params["q"] = query
        key = (self.account, folder, query, page_size)
        if len(_TOKENS) > 500:
            _TOKENS.clear()
        tokens = _TOKENS.setdefault(key, {1: None})
        # Walk forward from the nearest page whose token is known; Newer/Older only ever step by one.
        at = max(p for p in tokens if p <= page)
        data = {}
        while True:
            token = tokens[at]
            data = await self._call("GET", "/messages", params={**params, **({"pageToken": token} if token else {})})
            nxt = data.get("nextPageToken")
            if nxt:
                tokens[at + 1] = nxt
            if at == page or not nxt:
                break
            at += 1
        ids = [m["id"] for m in data.get("messages", [])] if at == page else []
        shown = (page - 1) * page_size + len(ids)
        total = max(int(data.get("resultSizeEstimate") or 0), shown + 1) if data.get("nextPageToken") and at == page else shown
        return {"folder": folder, "page": page, "page_size": page_size, "total": total, "query": query,
                "messages": await self._summaries(ids)}

    async def _summaries(self, ids: list[str]) -> list[dict]:
        limit = asyncio.Semaphore(CONCURRENCY)

        async def one(ident):
            async with limit:
                data = await self._call("GET", f"/messages/{ident}", params={"format": "metadata", "metadataHeaders": LIST_HEADERS})
            return self._summary(data)
        found = await asyncio.gather(*(one(i) for i in ids), return_exceptions=True)
        return [row for row in found if isinstance(row, dict)]

    def _summary(self, data: dict) -> dict:
        payload = data.get("payload") or {}
        lines = []
        for header in payload.get("headers") or []:
            if re.fullmatch(r"[A-Za-z0-9-]{1,80}", header.get("name") or ""):
                value = re.sub(r"[\r\n]+", " ", header.get("value") or "")
                lines.append(f"{header['name']}: {value}\n")
        headers = "".join(lines)
        row = mailbox._summary(email.message_from_string(headers + "\n"), b"")
        return {**row, **_labels(data), "has_attachments": payload.get("mimeType") == "multipart/mixed",
                "ref": str(mailbox.GmailRef(self.account, data["id"])), "uid": None,
                **({} if row["date"] else _internal_date(data))}

    async def read_message(self, ref: "mailbox.GmailRef") -> dict:
        data = await self._call("GET", f"/messages/{ref.message_id}", params={"format": "raw"})
        raw = base64.urlsafe_b64decode(data["raw"] + "=" * (-len(data["raw"]) % 4))
        msg = email.message_from_bytes(raw)
        labels = set(data.get("labelIds") or [])
        result = {**mailbox._summary(msg, b""), **mailbox._content(msg), **_labels(data),
                  "ref": str(ref), "uid": None, "account_id": self.account,
                  "folder": next((l for l in ("INBOX", "SENT", "DRAFT", "TRASH", "SPAM") if l in labels), "ALL"),
                  "truncated": False, "thread": []}
        if not result["date"]:
            result.update(_internal_date(data))
        if data.get("threadId"):
            thread = await self._call("GET", f"/threads/{data['threadId']}",
                                      params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]})
            messages = thread.get("messages") or []
            if len(messages) > 1:
                result["thread"] = [{**self._summary(m), "snippet": (m.get("snippet") or "")[:200],
                                     "current": m["id"] == ref.message_id} for m in messages]
        return result

    async def read_attachments(self, ref: "mailbox.GmailRef", parts: list[int]) -> list[dict]:
        data = await self._call("GET", f"/messages/{ref.message_id}", params={"format": "raw"})
        return mailbox.message_parts(base64.urlsafe_b64decode(data["raw"] + "=" * (-len(data["raw"]) % 4)), parts)

    async def apply(self, refs: list["mailbox.GmailRef"], action: str, folder: str | None) -> dict:
        ids = [r.message_id for r in refs]
        same = [str(r) for r in refs]
        labels = {"read": ([], ["UNREAD"]), "unread": (["UNREAD"], []), "star": (["STARRED"], []),
                  "unstar": ([], ["STARRED"]), "archive": ([], ["INBOX"]), "inbox": (["INBOX"], [])}
        if action == "answered":
            return {"done": len(ids), "failed": []}  # Gmail keeps no answered mark; its thread shows the reply.
        if action == "move" and folder == "TRASH":
            action = "trash"
        if action == "move":
            if folder == "ALL":
                action = "archive"
            elif folder == "INBOX":
                action = "inbox"
            elif not folder or not _LABEL.match(folder):
                raise KeyError("Folder not found")
            else:
                labels["move"] = ([folder], ["INBOX"])
        if action in ("trash", "untrash"):
            return await self._trash(refs, action)
        if action not in labels:
            raise ValueError("Unknown action")
        add, remove = labels[action]
        await self._call("POST", "/messages/batchModify", body={"ids": ids, "addLabelIds": add, "removeLabelIds": remove})
        undo = [{"action": "inbox", "refs": same, "account_id": self.account}] if action == "archive" else []
        return {"done": len(ids), "failed": [], "undo": undo,
                "target": {"archive": "ALL", "inbox": "INBOX", "move": folder}.get(action)}

    async def _trash(self, refs: list["mailbox.GmailRef"], action: str) -> dict:
        limit = asyncio.Semaphore(CONCURRENCY)

        async def one(ref):
            async with limit:
                await self._call("POST", f"/messages/{ref.message_id}/{action}")
        results = await asyncio.gather(*(one(r) for r in refs), return_exceptions=True)
        failed = [{"ref": str(r), "detail": str(e)[:300]} for r, e in zip(refs, results) if isinstance(e, BaseException)]
        done = [str(r) for r, e in zip(refs, results) if not isinstance(e, BaseException)]
        undo = [{"action": "untrash", "refs": done, "account_id": self.account}] if action == "trash" and done else []
        return {"done": len(done), "failed": failed, "undo": undo, "target": "TRASH" if action == "trash" else "INBOX"}


def _folder(ident: str, name: str, role) -> dict:
    return {"path": ident, "name": name, "depth": 0, "delimiter": "/", "role": role, "selectable": True,
            "unread": None, "total": None}


def _labels(data: dict) -> dict:
    labels = set(data.get("labelIds") or [])
    return {"seen": "UNREAD" not in labels, "flagged": "STARRED" in labels, "answered": False,
            "size": data.get("sizeEstimate"), "thread_id": data.get("threadId"), "labels": sorted(labels)}


def _internal_date(data: dict) -> dict:
    try:
        when = datetime.fromtimestamp(int(data.get("internalDate")) / 1000, timezone.utc)
    except (TypeError, ValueError):
        return {}
    return {"date": when.isoformat(), "ts": when.timestamp()}
