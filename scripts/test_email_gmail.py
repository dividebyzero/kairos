"""The Email workspace (M4): Gmail through the Gmail API, and Undo for archive and trash on Gmail and IMAP.

Runs against a fake Gmail API and a fake IMAP server; never a real account.

    .venv\\Scripts\\python.exe -B -X utf8 scripts\\test_email_gmail.py
"""
import base64
import email
import email.utils
import os
import re
import sys
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test_data_support import TestDataDirectory
fixture = TestDataDirectory(prefix="email-gmail-test-")
os.environ["JARVIS_DATA_DIR"] = fixture.name

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import email_send  # noqa: E402
from core import google_workspace as google  # noqa: E402
from core.auth import auth_manager  # noqa: E402
from core.middleware import require_user  # noqa: E402
from routes import email_routes  # noqa: E402
from services import email_drafts, email_service as email_module, mail_gmail, mailbox  # noqa: E402
from services.email_service import email_service  # noqa: E402
from scripts.email_test_support import FakeImap, plain  # noqa: E402

READY, LOCKED = "acct_ready-1", "acct_locked2"


def message(ident, subject, day, labels, thread=None, html=False, attach=False):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = "Sam <sam@example.test>", "boss@gmail.test", subject
    msg["Date"] = f"{day} Nov 2026 10:00:00 +0000"
    msg["Message-ID"] = f"<{ident}@mail.gmail.test>"
    msg.set_content(f"Text of {subject}")
    if html:
        msg.add_alternative('<p onclick="x()">Hello <img src="https://track.example/p.gif"></p>', subtype="html")
    if attach:
        msg.add_attachment(b"%PDF data", maintype="application", subtype="pdf", filename="plan.pdf")
    return {"id": ident, "threadId": thread or f"t{ident}", "labels": set(labels), "raw": bytes(msg)}


class FakeGmail:
    """Enough of the Gmail API's answers, in its own shapes, including page tokens."""

    def __init__(self):
        days = ["Sun, 01", "Mon, 02", "Tue, 03", "Wed, 04", "Thu, 05", "Fri, 06", "Sat, 07"]
        self.messages = {f"m{i}": message(f"m{i}", f"Note {i}", days[i - 1], {"INBOX", "UNREAD"} if i % 2 else {"INBOX"})
                         for i in range(1, 8)}
        self.messages["m8"] = message("m8", "Re: Plans", "Sun, 08", {"INBOX", "STARRED", "Label_7"}, thread="tplans", html=True, attach=True)
        self.messages["m9"] = message("m9", "Plans", "Sat, 07", {"SENT"}, thread="tplans")
        self.messages["m10"] = message("m10", "Old junk", "Sun, 01", {"TRASH"})
        self.calls = []
        self.sent = []

    async def request(self, api, method, path, *, params=None, body=None, content=None, content_type=None, raw=False, account=None):
        assert api == "gmail" and path.startswith("/users/me/"), path
        self.calls.append((method, path, params, body, account))
        rest = path[len("/users/me"):]
        if rest == "/labels":
            return {"labels": [{"id": i, "type": "system"} for i in ("INBOX", "STARRED", "SENT", "DRAFT", "SPAM", "TRASH", "UNREAD")]
                    + [{"id": "Label_7", "name": "Projects/Garden", "type": "user"}, {"id": "Label_3", "name": "Projects", "type": "user"}]}
        label = re.fullmatch(r"/labels/([A-Za-z0-9_-]+)", rest)
        if label:
            inside = [m for m in self.messages.values() if label.group(1) in m["labels"]]
            return {"id": label.group(1), "messagesTotal": len(inside), "messagesUnread": sum("UNREAD" in m["labels"] for m in inside)}
        if rest == "/messages" and method == "GET":
            found = sorted(self.messages.values(), key=lambda m: email.utils.parsedate_to_datetime(email.message_from_bytes(m["raw"])["Date"]), reverse=True)
            if params.get("labelIds"):
                found = [m for m in found if params["labelIds"] in m["labels"]]
            if not params.get("includeSpamTrash"):
                found = [m for m in found if not m["labels"] & {"TRASH", "SPAM"}]
            if params.get("q"):
                found = [m for m in found if params["q"].lower() in m["raw"].decode().lower()]
            start = int((params.get("pageToken") or "t0")[1:])
            size = params["maxResults"]
            page = found[start:start + size]
            more = start + size < len(found)
            return {"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in page], "resultSizeEstimate": len(found) + 3,
                    **({"nextPageToken": f"t{start + size}"} if more else {})}
        if rest == "/messages/batchModify":
            for ident in body["ids"]:
                self.messages[ident]["labels"] |= set(body["addLabelIds"])
                self.messages[ident]["labels"] -= set(body["removeLabelIds"])
            return {}
        change = re.fullmatch(r"/messages/(\w+)/(trash|untrash)", rest)
        if change:
            labels = self.messages[change.group(1)]["labels"]
            if change.group(2) == "trash":
                labels.add("TRASH")
            else:
                labels.discard("TRASH")
            return {"id": change.group(1)}
        if rest == "/messages/send":
            self.sent.append(base64.urlsafe_b64decode(body["raw"]))
            return {"id": "sent1", "threadId": "tplans"}
        one = re.fullmatch(r"/messages/(\w+)", rest)
        if one:
            m = self.messages.get(one.group(1))
            if m is None:
                raise google.GoogleError("Google API: Requested entity was not found.", 404)
            return self._shape(m, params.get("format"))
        thread = re.fullmatch(r"/threads/(\w+)", rest)
        if thread:
            return {"messages": [self._shape(m, "metadata") for m in self.messages.values() if m["threadId"] == thread.group(1)]}
        raise AssertionError(f"unexpected {method} {path}")

    def _shape(self, m, form):
        base = {"id": m["id"], "threadId": m["threadId"], "labelIds": sorted(m["labels"]), "sizeEstimate": len(m["raw"]),
                "internalDate": "1793000000000", "snippet": f"Snippet of {m['id']}"}
        if form == "raw":
            return {**base, "raw": base64.urlsafe_b64encode(m["raw"]).decode().rstrip("=")}
        parsed = email.message_from_bytes(m["raw"])
        return {**base, "payload": {"mimeType": parsed.get_content_type(),
                                    "headers": [{"name": k, "value": v} for k, v in parsed.items()]}}


def principal(request: Request) -> str:
    return request.headers.get("x-test-user", "admin")


class Base(unittest.TestCase):
    def setUp(self):
        self.gmail = FakeGmail()
        modify, send = google.GMAIL_MODIFY_SCOPE, google.GMAIL_SEND_SCOPE
        self.state = {"client_id": "cid", "accounts": {
            READY: {"id": READY, "email": "boss@gmail.test", "owner": None, "granted_scopes": [modify, send]},
            LOCKED: {"id": LOCKED, "email": "other@gmail.test", "owner": None, "granted_scopes": [send]}}}
        status = {"configured": True, "accounts": [
            {"id": READY, "email": "boss@gmail.test", "can_read_mail": True, "can_send_email": True},
            {"id": LOCKED, "email": "other@gmail.test", "can_read_mail": False, "can_send_email": True}]}
        self.imap = FakeImap({"INBOX": [plain(1, "From IMAP")], "Trash": [], "Archive": []})
        mail_gmail._TOKENS.clear()
        for item in (patch.object(google, "request", self.gmail.request), patch.object(google, "_state", lambda: self.state),
                     patch.object(google, "status", lambda user=None: status),
                     patch.object(google, "resolve_account", lambda user, account: account),
                     patch.object(mailbox.imaplib, "IMAP4_SSL", lambda *a, **k: self.imap),
                     patch.object(auth_manager, "is_admin", lambda user: user == "admin")):
            item.start()
            self.addCleanup(item.stop)
        self.account = email_service.create_account("me@example.test", "pw", "imap.example.test", 993, "smtp.example.test", 465, owner="admin")
        self.addCleanup(email_service.delete_account, self.account["id"])
        email_drafts.write_json_atomic(email_drafts.DRAFTS_FILE, {})
        app = FastAPI()
        app.include_router(email_routes.router)
        app.dependency_overrides[require_user] = principal
        self.web = TestClient(app)

    def get(self, path, user="admin", **params):
        return self.web.get(path, params=params, headers={"x-test-user": user})

    def act(self, action, refs, user="admin", **extra):
        return self.web.post("/api/email/messages/action", headers={"x-test-user": user}, json={"action": action, "refs": refs, **extra})

    def ref(self, ident):
        return f"gmail:{READY}:{ident}"


class AccountTests(Base):
    def test_admins_see_their_gmail_with_whether_it_is_ready(self):
        rows = self.get("/api/email/workspace/accounts").json()["accounts"]
        self.assertEqual([(r["provider"], r["email"], r["ready"]) for r in rows],
                         [("imap", "me@example.test", True), ("gmail", "boss@gmail.test", True), ("gmail", "other@gmail.test", False)])
        self.assertEqual(self.get("/api/email/workspace/accounts", "member").json()["accounts"], [])

    def test_a_locked_account_asks_for_permission_and_members_never_reach_gmail(self):
        response = self.get(f"/api/email/accounts/{LOCKED}/folders")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Allow Kairos to read other@gmail.test", response.json()["detail"])
        self.assertEqual(self.get(f"/api/email/accounts/{READY}/folders", "member").status_code, 404)
        self.assertEqual(self.get("/api/email/message", "member", ref=self.ref("m1")).status_code, 404)
        self.assertEqual(self.act("trash", [self.ref("m1")], "member").status_code, 404)
        self.assertEqual(self.gmail.calls, [], "Gmail was never called for a member or a locked account")

    def test_sign_in_asks_for_mail_only_when_allowed_and_keeps_other_grants(self):
        with patch.object(google, "_state", lambda: {"client_id": "cid", "accounts": {}}):
            plain_url = google.start_sign_in("http://127.0.0.1:8000/api/google/oauth/callback", "admin")
            mail_url = google.start_sign_in("http://127.0.0.1:8000/api/google/oauth/callback", "admin", mail=True)
        scope = lambda url: parse_qs(urlparse(url).query)["scope"][0].split()
        self.assertNotIn(google.GMAIL_MODIFY_SCOPE, scope(plain_url))
        self.assertIn(google.GMAIL_MODIFY_SCOPE, scope(mail_url))
        self.assertEqual(parse_qs(urlparse(mail_url).query)["include_granted_scopes"], ["true"])


class BrowseTests(Base):
    def test_labels_become_folders_with_counts(self):
        folders = self.get(f"/api/email/accounts/{READY}/folders").json()["folders"]
        self.assertEqual([f["name"] for f in folders], ["Inbox", "Starred", "Sent", "Drafts", "All Mail", "Spam", "Trash", "Projects", "Garden"])
        inbox = folders[0]
        self.assertEqual((inbox["path"], inbox["role"], inbox["unread"], inbox["total"]), ("INBOX", "inbox", 4, 8))
        self.assertEqual(next(f for f in folders if f["name"] == "Garden")["depth"], 1)

    def test_pages_follow_gmails_tokens_and_search_uses_gmail_queries(self):
        first = self.get(f"/api/email/accounts/{READY}/mailbox", folder="INBOX", page_size=3).json()
        self.assertEqual([m["subject"] for m in first["messages"]], ["Re: Plans", "Note 7", "Note 6"])
        self.assertGreater(first["total"], 3)
        self.assertEqual(first["messages"][0]["ref"], self.ref("m8"))
        self.assertTrue(first["messages"][0]["flagged"] and first["messages"][0]["seen"])
        self.assertFalse(first["messages"][1]["seen"])
        last = self.get(f"/api/email/accounts/{READY}/mailbox", folder="INBOX", page=3, page_size=3).json()
        self.assertEqual(([m["subject"] for m in last["messages"]], last["total"]), (["Note 2", "Note 1"], 8))
        found = self.get(f"/api/email/accounts/{READY}/mailbox", folder="ALL", q="Note 3").json()
        self.assertEqual([m["subject"] for m in found["messages"]], ["Note 3"])
        self.assertEqual(self.get(f"/api/email/accounts/{READY}/mailbox", folder="TRASH").json()["messages"][0]["subject"], "Old junk")

    def test_reading_parses_the_raw_message_and_shows_the_conversation(self):
        msg = self.get("/api/email/message", ref=self.ref("m8")).json()
        self.assertEqual((msg["subject"], msg["folder"], msg["account_id"]), ("Re: Plans", "INBOX", READY))
        self.assertNotIn("onclick", msg["html"])
        self.assertEqual(msg["remote_images"], 1)
        self.assertEqual([(t["subject"], t["current"]) for t in msg["thread"]], [("Re: Plans", True), ("Plans", False)])
        part = msg["attachments"][0]["part"]
        download = self.get("/api/email/attachment", ref=self.ref("m8"), part=part)
        self.assertEqual((download.content, download.headers["content-type"]), (b"%PDF data", "application/octet-stream"))
        self.assertEqual(self.get("/api/email/message", ref=self.ref("nope")).status_code, 404)

    def test_all_inboxes_mix_imap_and_gmail_by_date(self):
        page = self.get("/api/email/unified").json()
        self.assertEqual({m["account_id"] for m in page["messages"]}, {READY, self.account["id"]})
        dates = [m["ts"] for m in page["messages"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertEqual(page["errors"], [])


class ChangeTests(Base):
    def labels(self, ident):
        return self.gmail.messages[ident]["labels"]

    def test_flags_and_moves_are_label_changes(self):
        self.assertEqual(self.act("read", [self.ref("m1"), self.ref("m3")]).json()["done"], 2)
        self.assertNotIn("UNREAD", self.labels("m1") | self.labels("m3"))
        self.act("star", [self.ref("m2")])
        self.assertIn("STARRED", self.labels("m2"))
        self.act("move", [self.ref("m4")], folder="Label_7")
        self.assertEqual(self.labels("m4") & {"INBOX", "Label_7"}, {"Label_7"})
        batch = [c for c in self.gmail.calls if c[1].endswith("batchModify")][0]
        self.assertEqual(batch[3], {"ids": ["m1", "m3"], "addLabelIds": [], "removeLabelIds": ["UNREAD"]})

    def test_archive_and_trash_come_with_an_undo_that_works(self):
        archived = self.act("archive", [self.ref("m5")]).json()
        self.assertNotIn("INBOX", self.labels("m5"))
        self.assertEqual(archived["undo"], [{"action": "inbox", "refs": [self.ref("m5")], "account_id": READY}])
        step = archived["undo"][0]
        self.assertEqual(self.act(step["action"], step["refs"]).json()["done"], 1)
        self.assertIn("INBOX", self.labels("m5"))
        trashed = self.act("trash", [self.ref("m6")]).json()
        self.assertIn("TRASH", self.labels("m6"))
        step = trashed["undo"][0]
        self.assertEqual(step["action"], "untrash")
        self.act(step["action"], step["refs"])
        self.assertNotIn("TRASH", self.labels("m6"))

    def test_gmail_only_undo_steps_are_refused_for_imap(self):
        ref = str(mailbox.MessageRef("imap", self.account["id"], "INBOX", "7", 1))
        result = self.act("untrash", [ref]).json()
        self.assertEqual((result["done"], result["failed"][0]["detail"]), (0, "This change is not available for this account"))

    def test_a_reply_to_gmail_goes_out_through_gmail_and_threads(self):
        draft = self.web.post("/api/email/drafts", headers={"x-test-user": "admin"}, json={"mode": "reply", "ref": self.ref("m8")}).json()
        self.assertEqual((draft["from"], draft["in_reply_to"]), ("boss@gmail.test", "<m8@mail.gmail.test>"))
        self.assertEqual(self.web.post(f"/api/email/drafts/{draft['id']}/send", headers={"x-test-user": "admin"}).status_code, 200)
        sent = email.message_from_bytes(self.gmail.sent[0])
        self.assertEqual((sent["From"], sent["In-Reply-To"]), ("boss@gmail.test", "<m8@mail.gmail.test>"))


class ImapUndoTests(Base):
    def imap_ref(self, uid, folder="INBOX"):
        return str(mailbox.MessageRef("imap", self.account["id"], folder, "7", uid))

    def test_imap_undo_moves_the_message_back_from_its_new_uid(self):
        result = self.act("trash", [self.imap_ref(1)]).json()
        step = result["undo"][0]
        self.assertEqual((step["action"], step["folder"], step["refs"]), ("move", "INBOX", [self.imap_ref(1, "Trash")]))
        self.assertEqual(self.act(step["action"], step["refs"], folder=step["folder"]).json()["done"], 1)
        self.assertEqual([m["subject"] if "subject" in m else m["uid"] for m in self.imap.folders["Trash"]], [])
        self.assertEqual(len(self.imap.folders["INBOX"]), 1)

    def test_without_uidplus_there_is_no_undo_rather_than_a_wrong_one(self):
        self.imap.caps = {"IMAP4REV1", "MOVE"}
        result = self.act("archive", [self.imap_ref(1)]).json()
        self.assertEqual((result["done"], result["undo"]), (1, []))


def tearDownModule():
    fixture.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
