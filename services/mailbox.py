"""The Email workspace's mailbox layer: folders, paged search and reading, one shape for every provider.

Every message is named by an opaque reference that the UI, routes and agent
tools all share. IMAP references are `imap:<account>:<folder>:<UIDVALIDITY>:<UID>`
(folder base64url-encoded), so a renumbered mailbox can never point an old
reference at a different message. Gmail references are `gmail:<account>:<id>`
(services/mail_gmail.py). The `a*` functions serve both: IMAP in a worker
thread, Gmail on the event loop its Google tokens belong to.

Reading never changes the mailbox: every fetch is a PEEK, so opening a message
leaves it unread until a person or agent marks it (M3).
"""
import asyncio
import base64
import email
import email.utils
import imaplib
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional

from core.secret_storage import decrypt
from services import mail_html

IMAP_TIMEOUT = 20
PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
STATUS_FOLDER_LIMIT = 80
READ_MAX_BYTES = 15 * 1024 * 1024
ATTACHMENT_MAX_BYTES = 60 * 1024 * 1024
TEXT_MAX_CHARS = 500_000
HTML_MAX_CHARS = 2_000_000
INLINE_IMAGE_MAX_BYTES = 1_000_000
QUERY_MAX_CHARS = 200
_HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
# Folder roles from RFC 6154 special-use flags, in the order the rail shows them.
ROLES = ("inbox", "drafts", "sent", "archive", "all", "flagged", "junk", "trash")
# Where a Sent folder lives when the server does not mark it \\Sent.
SENT_NAMES = {"sent", "sent items", "sent messages", "sent mail", "inbox.sent", "inbox/sent", "gesendet",
              "gesendete elemente", "gesendete objekte", "envoyés", "enviados", "inviata"}
TRASH_NAMES = {"trash", "deleted items", "deleted messages", "deleted", "bin", "inbox.trash", "papierkorb",
               "gelöschte elemente", "gelöschte objekte", "corbeille", "papelera"}
ARCHIVE_NAMES = {"archive", "archives", "archiv", "inbox.archive", "archivo", "archivio"}
# Flag changes by action, and the actions that move a message elsewhere.
FLAG_ACTIONS = {"read": ("\\Seen", True), "unread": ("\\Seen", False), "star": ("\\Flagged", True),
                "unstar": ("\\Flagged", False), "answered": ("\\Answered", True)}
MOVE_ACTIONS = ("archive", "trash", "move")
# Undo steps only Gmail needs: its message ids survive a move, so undo puts labels back.
GMAIL_ACTIONS = ("inbox", "untrash")
MAX_BATCH = 500
UNIFIED_MAX = 500
_ROLE_FLAGS = {b"\\drafts": "drafts", b"\\sent": "sent", b"\\archive": "archive", b"\\all": "all",
               b"\\flagged": "flagged", b"\\junk": "junk", b"\\trash": "trash"}


class MailboxError(Exception):
    """The mail server could not answer."""


class StaleReference(MailboxError):
    """The folder was renumbered (UIDVALIDITY changed) since the reference was made."""


class NeedsPermission(MailboxError):
    """A Google account has not allowed Kairos to read its mail yet."""


@dataclass(frozen=True)
class MessageRef:
    provider: str
    account_id: str
    folder: str
    uidvalidity: str
    uid: int

    def __str__(self) -> str:
        folder = base64.urlsafe_b64encode(self.folder.encode("utf-8")).decode().rstrip("=")
        return f"{self.provider}:{self.account_id}:{folder}:{self.uidvalidity}:{self.uid}"


@dataclass(frozen=True)
class GmailRef:
    account_id: str
    message_id: str
    provider: str = "gmail"

    def __str__(self) -> str:
        return f"gmail:{self.account_id}:{self.message_id}"


_REF = re.compile(r"^imap:([A-Za-z0-9_-]{1,64}):([A-Za-z0-9_-]{0,1400}):(\d{1,20}):(\d{1,20})$")
_GMAIL_REF = re.compile(r"^gmail:([A-Za-z0-9_-]{1,64}):([A-Za-z0-9]{1,64})$")


def parse_ref(ref: str) -> "MessageRef | GmailRef":
    gmail = _GMAIL_REF.match(ref or "")
    if gmail:
        return GmailRef(gmail.group(1), gmail.group(2))
    match = _REF.match(ref or "")
    if not match or int(match.group(4)) < 1:
        raise ValueError("Invalid message reference")
    encoded = match.group(2)
    try:
        folder = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Invalid message reference")
    _check_folder(folder)
    return MessageRef("imap", match.group(1), folder, match.group(3), int(match.group(4)))


def _check_folder(folder: str) -> str:
    if not isinstance(folder, str) or not folder or len(folder) > 1000 or re.search(r"[\x00-\x1f\x7f]", folder):
        raise ValueError("Invalid folder")
    return folder


# -- public API: the same calls for every provider --------------------------------------------

def list_folders(account_id: str) -> list[dict]:
    return _provider(account_id).list_folders()


def list_messages(account_id: str, folder: str = "INBOX", page: int = 1, page_size: int = PAGE_SIZE,
                  query: str = "", unseen_only: bool = False, since: Optional[date] = None) -> dict:
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    return _provider(account_id).list_messages(_check_folder(folder), max(1, int(page)), page_size,
                                               _clean_query(query), unseen_only, since)


def read_message(ref: str) -> dict:
    parsed = parse_ref(ref)
    return _provider(parsed.account_id).read_message(parsed)


def read_attachments(ref: str, parts: list[int]) -> list[dict]:
    """{"part", "filename", "content_type", "data"} for each part index (the reader's `part`), in one fetch."""
    parsed = parse_ref(ref)
    return _provider(parsed.account_id).read_attachments(parsed, parts)


def apply(refs: list[str], action: str, folder: Optional[str] = None) -> dict:
    """The one way to change a mailbox, for the person's buttons and (M5) agents behind the permission gate:
    read/unread/star/unstar/answered, or archive/trash/move (to `folder`). Each message's account and folder
    are taken from its reference. {"done": n, "failed": [{"ref", "detail"}], "targets": {account: folder}}."""
    if action not in FLAG_ACTIONS and action not in MOVE_ACTIONS and action not in GMAIL_ACTIONS:
        raise ValueError("Unknown action")
    if action == "move":
        _check_folder(folder or "")
    parsed = list({str(r): r for r in (parse_ref(ref) for ref in refs)}.values())
    if not parsed or len(parsed) > MAX_BATCH:
        raise ValueError(f"Choose 1 to {MAX_BATCH} messages")
    done, failed, targets, undo = 0, [], {}, []
    for account_id in dict.fromkeys(r.account_id for r in parsed):
        group = [r for r in parsed if r.account_id == account_id]
        try:
            if any(isinstance(r, GmailRef) for r in group) or action in GMAIL_ACTIONS:
                raise ValueError("This change is not available for this account")
            result = _provider(account_id).apply(group, action, folder)
        except (KeyError, ValueError, MailboxError, imaplib.IMAP4.error, OSError) as e:
            failed += [{"ref": str(r), "detail": str(e.args[0] if isinstance(e, KeyError) and e.args else e)[:300]} for r in group]
            continue
        done += result["done"]
        failed += result["failed"]
        undo += result.get("undo", [])
        if result.get("target"):
            targets[account_id] = result["target"]
    return {"done": done, "failed": failed, "targets": targets, "undo": undo}


# -- async entry points: IMAP in a worker thread, Gmail on the event loop ------------------------

def kind(account_id: str) -> Optional[str]:
    """"imap", "gmail" or None, from where the account is stored."""
    from services.email_service import email_service
    if email_service.get_account(account_id) is not None:
        return "imap"
    from core import google_workspace as google
    return "gmail" if account_id in (google._state().get("accounts") or {}) else None


def _gmail(account_id: str):
    from core import google_workspace as google
    from services.mail_gmail import GmailProvider
    record = (google._state().get("accounts") or {}).get(account_id)
    if record is None:
        raise KeyError("Email account not found")
    if google.GMAIL_MODIFY_SCOPE not in (record.get("granted_scopes") or []):
        raise NeedsPermission(f"Allow Kairos to read {record.get('email') or 'this account'}'s mail first.")
    return GmailProvider(account_id)


async def alist_folders(account_id: str) -> list[dict]:
    if kind(account_id) == "gmail":
        return await _gmail(account_id).list_folders()
    return await asyncio.to_thread(list_folders, account_id)


async def alist_messages(account_id: str, folder: str = "INBOX", page: int = 1, page_size: int = PAGE_SIZE,
                         query: str = "") -> dict:
    if kind(account_id) == "gmail":
        return await _gmail(account_id).list_messages(_check_folder(folder), max(1, int(page)),
                                                      max(1, min(int(page_size), MAX_PAGE_SIZE)), _clean_query(query))
    return await asyncio.to_thread(list_messages, account_id, folder, page, page_size, query)


async def aread_message(ref: str) -> dict:
    parsed = parse_ref(ref)
    if isinstance(parsed, GmailRef):
        return await _gmail(parsed.account_id).read_message(parsed)
    return await asyncio.to_thread(read_message, ref)


async def aread_attachments(ref: str, parts: list[int]) -> list[dict]:
    parsed = parse_ref(ref)
    if isinstance(parsed, GmailRef):
        return await _gmail(parsed.account_id).read_attachments(parsed, parts)
    return await asyncio.to_thread(read_attachments, ref, parts)


async def aapply(refs: list[str], action: str, folder: Optional[str] = None) -> dict:
    """apply() for every provider. Each result carries `undo`: the steps that put moved mail back."""
    if action not in FLAG_ACTIONS and action not in MOVE_ACTIONS and action not in GMAIL_ACTIONS:
        raise ValueError("Unknown action")
    if action == "move":
        _check_folder(folder or "")
    parsed = list({str(r): r for r in (parse_ref(ref) for ref in refs)}.values())
    if not parsed or len(parsed) > MAX_BATCH:
        raise ValueError(f"Choose 1 to {MAX_BATCH} messages")
    gmail = [r for r in parsed if isinstance(r, GmailRef)]
    imap = [str(r) for r in parsed if not isinstance(r, GmailRef)]
    total = await asyncio.to_thread(apply, imap, action, folder) if imap else {"done": 0, "failed": [], "targets": {}, "undo": []}
    for account_id in dict.fromkeys(r.account_id for r in gmail):
        group = [r for r in gmail if r.account_id == account_id]
        try:
            result = await _gmail(account_id).apply(group, action, folder)
        except Exception as e:
            total["failed"] += [{"ref": str(r), "detail": str(e.args[0] if isinstance(e, KeyError) and e.args else e)[:300]} for r in group]
            continue
        total["done"] += result["done"]
        total["failed"] += result["failed"]
        total["undo"] += result.get("undo", [])
        if result.get("target"):
            total["targets"][account_id] = result["target"]
    return total


async def aunified_inbox(account_ids: list[str], page: int = 1, page_size: int = PAGE_SIZE, query: str = "") -> dict:
    """Every account's INBOX, newest first by date, asked in parallel; one that fails is named in `errors`
    rather than emptying the list. Only the newest UNIFIED_MAX per account are merged."""
    page, page_size, query = max(1, int(page)), max(1, min(int(page_size), MAX_PAGE_SIZE)), _clean_query(query)
    need = min(page * page_size, UNIFIED_MAX)
    results = await asyncio.gather(*(alist_messages(a, "INBOX", 1, need, query) for a in account_ids), return_exceptions=True)
    rows, total, errors = [], 0, []
    for account_id, result in zip(account_ids, results):
        if isinstance(result, BaseException):
            errors.append({"account_id": account_id, "detail": str(result)[:300]})
            continue
        total += result["total"]
        rows += [{**m, "account_id": account_id} for m in result["messages"]]
    rows.sort(key=lambda m: m.get("ts") or 0, reverse=True)
    return {"folder": "INBOX", "page": page, "page_size": page_size, "total": min(total, UNIFIED_MAX * max(1, len(account_ids))),
            "query": query, "messages": rows[(page - 1) * page_size: page * page_size], "errors": errors}




def append_to_sent(account_id: str, raw: bytes) -> bool:
    return _provider(account_id).append_to_sent(raw)


def account_of(ref: str) -> str:
    """The account a reference belongs to, for the caller's ownership check before anything is read."""
    return parse_ref(ref).account_id


def _provider(account_id: str) -> "ImapProvider":
    from services.email_service import email_service
    account = email_service.get_account(account_id, decrypted=True)
    if account is None:
        raise KeyError("Email account not found")
    return ImapProvider(account)


def _clean_query(query: str) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", query or "").split())[:QUERY_MAX_CHARS]


# -- IMAP ----------------------------------------------------------------------------------------

class ImapProvider:
    def __init__(self, account: dict):
        self.account = account

    def _connect(self):
        account = self.account
        imap = imaplib.IMAP4_SSL(account["imap_host"], account["imap_port"], timeout=IMAP_TIMEOUT)
        try:
            imap.login(account["email"], decrypt(account["password_encrypted"]))
        except Exception:
            imap.logout()
            raise
        return imap

    def _select(self, imap, folder: str) -> str:
        status, _ = imap.select(_quote(folder), readonly=True)
        if status != "OK":
            raise KeyError("Folder not found")
        from services.email_service import _uidvalidity
        return _uidvalidity(imap)

    def list_folders(self) -> list[dict]:
        with self._connect() as imap:
            status, data = imap.list()
            if status != "OK":
                raise MailboxError("Could not list folders")
            folders = [f for f in (_parse_list_line(item) for item in data or []) if f]
            for index, folder in enumerate(f for f in folders if f["selectable"]):
                if index >= STATUS_FOLDER_LIMIT:
                    break
                status, info = imap.status(_quote(folder["path"]), "(MESSAGES UNSEEN)")
                text = b" ".join(i for i in info or [] if isinstance(i, bytes)) if status == "OK" else b""
                total, unread = re.search(rb"MESSAGES (\d+)", text), re.search(rb"UNSEEN (\d+)", text)
                folder["total"] = int(total.group(1)) if total else None
                folder["unread"] = int(unread.group(1)) if unread else None
        order = {role: i for i, role in enumerate(ROLES)}
        folders.sort(key=lambda f: (order.get(f["role"], len(ROLES)), f["path"].lower()))
        return folders

    def list_messages(self, folder: str, page: int, page_size: int, query: str,
                      unseen_only: bool, since: Optional[date]) -> dict:
        with self._connect() as imap:
            validity = self._select(imap, folder)
            uids = self._search(imap, query, unseen_only, since)
            chosen = uids[(page - 1) * page_size: page * page_size]
            messages = self._envelopes(imap, folder, validity, chosen) if chosen else []
        return {"folder": folder, "page": page, "page_size": page_size, "total": len(uids), "query": query,
                "messages": messages}

    def _search(self, imap, query: str, unseen_only: bool, since: Optional[date]) -> list[int]:
        criteria: list[str] = []
        if unseen_only:
            criteria.append("UNSEEN")
        if since is not None:
            criteria += ["SINCE", since.strftime("%d-%b-%Y")]
        if query and query.isascii():
            for word in query.split():
                criteria += ["TEXT", _quote(word)]
            status, data = imap.uid("SEARCH", *criteria)
        elif query:
            # One UTF-8 literal: imaplib sends it after the command line.
            imap.literal = query.encode("utf-8")
            status, data = imap.uid("SEARCH", "CHARSET", "UTF-8", *criteria, "TEXT")
        else:
            status, data = imap.uid("SEARCH", *(criteria or ["ALL"]))
        if status != "OK":
            raise MailboxError("The mail server refused the search")
        return sorted((int(u) for u in (data[0] or b"").split() if u.isdigit()), reverse=True)

    def _envelopes(self, imap, folder: str, validity: str, uids: list[int]) -> list[dict]:
        status, data = imap.uid("FETCH", ",".join(map(str, uids)),
                                f"(UID FLAGS RFC822.SIZE INTERNALDATE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS})])")
        if status != "OK":
            raise MailboxError("Could not read the message list")
        found = {}
        for meta, header in _fetch_records(data):
            uid = re.search(rb"\bUID (\d+)", meta)
            if not uid:
                continue
            msg = email.message_from_bytes(header or b"")
            summary = _summary(msg, meta)
            summary["uid"] = int(uid.group(1))
            summary["ref"] = str(MessageRef("imap", self.account["id"], folder, validity, summary["uid"]))
            found[summary["uid"]] = summary
        return [found[uid] for uid in uids if uid in found]

    def read_message(self, ref: MessageRef) -> dict:
        with self._connect() as imap:
            validity = self._select(imap, ref.folder)
            if validity != ref.uidvalidity:
                raise StaleReference("This folder changed since the list was loaded. Reload it.")
            status, data = imap.uid("FETCH", str(ref.uid), f"(UID FLAGS RFC822.SIZE BODY.PEEK[]<0.{READ_MAX_BYTES}>)")
            records = _fetch_records(data) if status == "OK" else []
            if not records:
                raise KeyError("Email not found")
            meta, raw = records[0]
        msg = email.message_from_bytes(raw or b"")
        size = re.search(rb"RFC822\.SIZE (\d+)", meta)
        size = int(size.group(1)) if size else len(raw or b"")
        return {**_summary(msg, meta), **_content(msg), "uid": ref.uid, "ref": str(ref), "account_id": ref.account_id, "folder": ref.folder,
                "size": size, "truncated": size > READ_MAX_BYTES}


    def _raw(self, imap, ref: MessageRef, limit: int) -> tuple[bytes, int]:
        validity = self._select(imap, ref.folder)
        if validity != ref.uidvalidity:
            raise StaleReference("This folder changed since the list was loaded. Reload it.")
        status, data = imap.uid("FETCH", str(ref.uid), f"(UID RFC822.SIZE BODY.PEEK[]<0.{limit}>)")
        records = _fetch_records(data) if status == "OK" else []
        if not records:
            raise KeyError("Email not found")
        meta, raw = records[0]
        size = re.search(rb"RFC822\.SIZE (\d+)", meta)
        return raw or b"", int(size.group(1)) if size else len(raw or b"")

    def read_attachments(self, ref: MessageRef, parts: list[int]) -> list[dict]:
        with self._connect() as imap:
            raw, size = self._raw(imap, ref, ATTACHMENT_MAX_BYTES)
        if size > ATTACHMENT_MAX_BYTES:
            raise MailboxError("This message is too large to download its attachments here.")
        return message_parts(raw, parts)

    def append_to_sent(self, raw: bytes) -> bool:
        with self._connect() as imap:
            target = _find(self._folders(imap), "sent", SENT_NAMES)
            if target is None:
                return False
            status, _ = imap.append(_quote(target["path"]), "(\\Seen)", imaplib.Time2Internaldate(time.time()), raw)
            return status == "OK"


    def _folders(self, imap) -> list[dict]:
        status, data = imap.list()
        return [f for f in (_parse_list_line(item) for item in data or []) if f and f["selectable"]] if status == "OK" else []

    def _destination(self, imap, action: str, folder: Optional[str]) -> str:
        folders = self._folders(imap)
        if action == "move":
            if not any(f["path"] == folder for f in folders):
                raise KeyError("Folder not found")
            return folder
        found = _find(folders, "trash", TRASH_NAMES) if action == "trash" else (
            _find(folders, "archive", ARCHIVE_NAMES) or _find(folders, "all", set()))
        if found is None:
            raise ValueError(f"This account has no {'Trash' if action == 'trash' else 'Archive'} folder. Move the message to a folder instead.")
        return found["path"]

    def apply(self, refs: list[MessageRef], action: str, folder: Optional[str]) -> dict:
        done, failed, undo = 0, [], []
        with self._connect() as imap:
            target = self._destination(imap, action, folder) if action in MOVE_ACTIONS else None
            caps = set()
            if target:
                status, data = imap.capability()
                caps = set((data[0] or b"").decode("ascii", "replace").upper().split()) if status == "OK" and data else set()
            for path in dict.fromkeys(r.folder for r in refs):
                group = [r for r in refs if r.folder == path]
                status, _ = imap.select(_quote(path))
                if status != "OK":
                    failed += [{"ref": str(r), "detail": "Folder not found"} for r in group]
                    continue
                from services.email_service import _uidvalidity
                validity = _uidvalidity(imap)
                stale = [r for r in group if r.uidvalidity != validity]
                failed += [{"ref": str(r), "detail": "This folder changed since the list was loaded. Reload it."} for r in stale]
                group = [r for r in group if r.uidvalidity == validity]
                if not group:
                    continue
                if target == path:
                    failed += [{"ref": str(r), "detail": f"Already in {path}"} for r in group]
                    continue
                uids = ",".join(str(r.uid) for r in group)
                imap.response("COPYUID")  # clear any earlier answer
                if target is None:
                    flag, on = FLAG_ACTIONS[action]
                    status, _ = imap.uid("STORE", uids, "+FLAGS.SILENT" if on else "-FLAGS.SILENT", f"({flag})")
                elif "MOVE" in caps:
                    status, _ = imap.uid("MOVE", uids, _quote(target))
                else:
                    status = self._copy_and_remove(imap, uids, target, "UIDPLUS" in caps)
                if status == "OK":
                    done += len(group)
                    if target:
                        undo += _undo_from_copyuid(imap, self.account["id"], group, path, target)
                else:
                    failed += [{"ref": str(r), "detail": "The mail server refused the change"} for r in group]
        return {"done": done, "failed": failed, "target": target, "undo": undo}

    def _copy_and_remove(self, imap, uids: str, target: str, uidplus: bool) -> str:
        """For servers without MOVE: copy, then mark and expunge exactly these UIDs. Without UIDPLUS a plain
        EXPUNGE would also purge other messages someone marked deleted, so the originals stay marked instead."""
        status, _ = imap.uid("COPY", uids, _quote(target))
        if status != "OK":
            return status
        status, _ = imap.uid("STORE", uids, "+FLAGS.SILENT", "(\\Deleted)")
        if status == "OK" and uidplus:
            status, _ = imap.uid("EXPUNGE", uids)
        return status


def _uid_set(text: str) -> list[int]:
    out = []
    for piece in text.split(","):
        low, _, high = piece.partition(":")
        out += list(range(int(low), int(high or low) + 1)) if low.isdigit() and (not high or high.isdigit()) else []
    return out


def _undo_from_copyuid(imap, account_id: str, group: list[MessageRef], source: str, target: str) -> list[dict]:
    """The step that moves these messages back: the server's COPYUID names their new UIDs (UIDPLUS).
    Without it there is no reliable undo, so none is offered."""
    _, data = imap.response("COPYUID")
    answer = next((d for d in data or [] if isinstance(d, bytes)), b"").decode("ascii", "replace").split()
    if len(answer) != 3 or not answer[0].isdigit():
        return []
    old, new = _uid_set(answer[1]), _uid_set(answer[2])
    moved = dict(zip(old, new)) if len(old) == len(new) else {}
    refs = [str(MessageRef("imap", account_id, target, answer[0], moved[r.uid])) for r in group if r.uid in moved]
    return [{"action": "move", "refs": refs, "folder": source, "account_id": account_id}] if len(refs) == len(group) else []


def message_parts(raw: bytes, parts: list[int]) -> list[dict]:
    """{"part", "filename", "content_type", "data"} for each part index of a raw message, as the reader numbers them."""
    wanted, found = set(parts), {}
    for index, part in enumerate(email.message_from_bytes(raw).walk()):
        if index in wanted and not part.is_multipart():
            found[index] = {"part": index, "content_type": part.get_content_type(),
                            "filename": _decode(part.get_filename() or "")[:300] or f"attachment-{index}",
                            "data": part.get_payload(decode=True) or b""}
    if set(found) != wanted:
        raise KeyError("Attachment not found")
    return [found[p] for p in parts]


def _find(folders: list[dict], role: str, names: set) -> Optional[dict]:
    return next((f for f in folders if f["role"] == role), None) or next(
        (f for f in folders if f["path"].lower() in names or f["name"].lower() in names), None)


# -- parsing ------------------------------------------------------------------------------------

def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$', re.S)


def _parse_list_line(item) -> Optional[dict]:
    line, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
    if not isinstance(line, bytes):
        return None
    match = _LIST_LINE.match(line.strip())
    if not match:
        return None
    flags = match.group("flags").lower().split()
    delim = match.group("delim")
    delim = "" if delim == b"NIL" else _unquote(delim).decode("utf-8", "replace")
    raw = literal if isinstance(literal, bytes) else _unquote(match.group("name").strip())
    path = raw.decode("utf-8", "replace")
    if not path or re.search(r"[\x00-\x1f\x7f]", path):
        return None
    role = "inbox" if path.upper() == "INBOX" else next((_ROLE_FLAGS[f] for f in flags if f in _ROLE_FLAGS), None)
    parts = path.split(delim) if delim else [path]
    return {"path": path, "name": "Inbox" if role == "inbox" else imap_utf7_decode(parts[-1]),
            "depth": len(parts) - 1, "delimiter": delim, "role": role,
            "selectable": b"\\noselect" not in flags and b"\\nonexistent" not in flags,
            "unread": None, "total": None}


def _unquote(value: bytes) -> bytes:
    if len(value) >= 2 and value[:1] == b'"' and value[-1:] == b'"':
        return re.sub(rb'\\(.)', rb"\1", value[1:-1])
    return value


def imap_utf7_decode(name: str) -> str:
    """IMAP's modified UTF-7 folder names (RFC 3501 5.1.3) as text."""
    out, i = [], 0
    while i < len(name):
        if name[i] != "&":
            out.append(name[i])
            i += 1
            continue
        end = name.find("-", i)
        if end == -1:
            out.append(name[i:])
            break
        chunk = name[i + 1:end]
        if not chunk:
            out.append("&")
        else:
            try:
                b64 = chunk.replace(",", "/")
                out.append(base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-16-be"))
            except (ValueError, UnicodeDecodeError):
                out.append(name[i:end + 1])
        i = end + 1
    return "".join(out)


def _fetch_records(data) -> list[tuple[bytes, bytes]]:
    """(metadata, literal) per message from imaplib's FETCH response, metadata after the literal included."""
    records: list[list[bytes]] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            records.append([item[0] or b"", item[1] if isinstance(item[1], bytes) else b""])
        elif isinstance(item, bytes) and records:
            records[-1][0] += b" " + item
    return [(meta, literal) for meta, literal in records]


def _decode(raw) -> str:
    from services.email_service import _decode_header
    try:
        return _decode_header(str(raw or ""))
    except (LookupError, ValueError):
        return str(raw or "")


def _addresses(msg, field: str) -> list[dict]:
    # Split first, then decode each name: a decoded name may itself contain a comma.
    values = [str(v) for v in msg.get_all(field, [])]
    return [{"name": _decode(name)[:300], "address": _decode(address)[:320]}
            for name, address in email.utils.getaddresses(values) if name or address][:100]


def _summary(msg, meta: bytes) -> dict:
    flags = re.search(rb"FLAGS \(([^)]*)\)", meta)
    flags = flags.group(1).lower().split() if flags else []
    when = None
    try:
        when = email.utils.parsedate_to_datetime(msg.get("Date", "")) if msg.get("Date") else None
    except (TypeError, ValueError, IndexError):
        when = None
    if when is None:
        internal = imaplib.Internaldate2tuple(meta) if b"INTERNALDATE" in meta else None
        when = datetime.fromtimestamp(time.mktime(internal), timezone.utc) if internal else None
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    sender = _addresses(msg, "From")
    size = re.search(rb"RFC822\.SIZE (\d+)", meta)
    return {
        "from": sender[0] if sender else {"name": "", "address": ""},
        "from_header": _decode(msg.get("From", ""))[:1000],
        "to": _addresses(msg, "To"), "cc": _addresses(msg, "Cc"),
        "subject": _decode(msg.get("Subject", ""))[:1000],
        "date": when.isoformat() if when else None, "ts": when.timestamp() if when else None,
        "date_header": str(msg.get("Date", ""))[:200],
        "message_id": str(msg.get("Message-ID", "")).strip()[:1000],
        "seen": b"\\seen" in flags, "flagged": b"\\flagged" in flags, "answered": b"\\answered" in flags,
        "has_attachments": b'"attachment"' in meta.lower(),
        "size": int(size.group(1)) if size else None,
    }


def _text(part) -> str:
    payload = part.get_payload(decode=True) or b""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _content(msg) -> dict:
    """The reader's body: plain text, cleaned HTML and attachment metadata."""
    text = raw_html = None
    inline: dict[str, str] = {}
    files = []
    for index, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disposition = part.get_content_disposition()
        filename = _decode(part.get_filename() or "")[:300]
        cid = str(part.get("Content-ID", "")).strip().strip("<>").lower()
        if disposition != "attachment" and not filename and ctype == "text/plain" and text is None:
            text = _text(part)[:TEXT_MAX_CHARS]
        elif disposition != "attachment" and not filename and ctype == "text/html" and raw_html is None:
            raw_html = _text(part)[:HTML_MAX_CHARS]
        else:
            payload = part.get_payload(decode=True) or b""
            if cid and ctype.startswith("image/") and len(payload) <= INLINE_IMAGE_MAX_BYTES:
                inline[cid] = f"data:{ctype};base64,{base64.b64encode(payload).decode()}"
            files.append({"part": index, "filename": filename, "content_type": ctype, "size": len(payload),
                          "content_id": cid, "inline": disposition == "inline"})
    clean, remote = mail_html.clean_html(raw_html, inline) if raw_html else (None, 0)
    used = {cid for cid in inline if raw_html and f"cid:{cid}" in raw_html.lower()}
    attachments = [{k: v for k, v in f.items() if k != "content_id"} for f in files
                   if not (f["content_id"] in used and not f["filename"])]
    return {"text": text, "html": clean, "remote_images": remote, "attachments": attachments,
            "reply_to": _addresses(msg, "Reply-To"),
            "in_reply_to": str(msg.get("In-Reply-To", "")).strip()[:1000],
            "references": " ".join(str(msg.get("References", "")).split())[:4000]}
