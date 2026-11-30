"""The Email workspace (M3): read/unread, star, archive, trash, move, bulk changes and the unified inbox.

Runs against fake IMAP and SMTP servers; never a real mailbox.

    .venv\\Scripts\\python.exe -B -X utf8 scripts\\test_email_manage.py
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test_data_support import TestDataDirectory
fixture = TestDataDirectory(prefix="email-manage-test-")
os.environ["JARVIS_DATA_DIR"] = fixture.name

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import email_send  # noqa: E402
from core.auth import auth_manager  # noqa: E402
from core.middleware import require_user  # noqa: E402
from routes import email_routes  # noqa: E402
from services import email_drafts, email_service as email_module, mailbox  # noqa: E402
from services.email_service import email_service  # noqa: E402
from scripts.email_test_support import FakeImap, plain  # noqa: E402


def dated(uid, subject, day):
    message = plain(uid, subject, seen=False)
    message["raw"] = message["raw"].replace(b"Mon, 02 Nov 2026 10:00:00 +0100", f"{day} Nov 2026 10:00:00 +0000".encode())
    return message


def principal(request: Request) -> str:
    return request.headers.get("x-test-user", "ann")


class Base(unittest.TestCase):
    def setUp(self):
        self.server = FakeImap({"INBOX": [dated(1, "Old", "Sun, 01"), dated(2, "Middle", "Tue, 03"), dated(3, "New", "Thu, 05")],
                                "Archive": [], "Trash": [], "[Gmail]/Sent Mail": [], "Entw&APw-rfe": [], 'Odd "Name"': []})
        self.other = FakeImap({"INBOX": [dated(7, "Second account", "Wed, 04")], "Archive": [], "Trash": []})
        self.servers = {"imap.example.test": self.server, "imap.other.test": self.other}
        for item in (patch.object(mailbox.imaplib, "IMAP4_SSL", lambda host, *a, **k: self.servers[host]),
                     patch.object(email_module.smtplib, "SMTP_SSL", lambda *a, **k: _Smtp()),
                     patch.object(email_send.google, "status", lambda user=None: {"accounts": [], "configured": False}),
                     patch.object(auth_manager, "is_admin", lambda user: user == "admin")):
            item.start()
            self.addCleanup(item.stop)
        self.account = email_service.create_account("me@example.test", "pw", "imap.example.test", 993, "smtp.example.test", 465, owner="ann")
        self.second = email_service.create_account("me@other.test", "pw", "imap.other.test", 993, "smtp.other.test", 465, owner="ann")
        for account in (self.account, self.second):
            self.addCleanup(email_service.delete_account, account["id"])
        email_drafts.write_json_atomic(email_drafts.DRAFTS_FILE, {})
        app = FastAPI()
        app.include_router(email_routes.router)
        app.dependency_overrides[require_user] = principal
        self.web = TestClient(app)

    def ref(self, uid, folder="INBOX", account=None):
        return str(mailbox.MessageRef("imap", (account or self.account)["id"], folder, "7", uid))

    def act(self, action, refs, user="ann", **extra):
        return self.web.post("/api/email/messages/action", headers={"x-test-user": user},
                             json={"action": action, "refs": refs, **extra})

    def inbox(self):
        return {m["uid"]: m for m in self.server.folders["INBOX"]}


class _Smtp:
    def login(self, *a): pass
    def send_message(self, *a, **k): pass
    def quit(self): pass


class FlagTests(Base):
    def test_read_unread_star_and_unstar_in_bulk(self):
        result = self.act("read", [self.ref(1), self.ref(2)]).json()
        self.assertEqual((result["done"], result["failed"]), (2, []))
        self.assertEqual([self.inbox()[u]["seen"] for u in (1, 2, 3)], [True, True, False])
        self.act("star", [self.ref(3)])
        rows = {m["uid"]: m for m in mailbox.list_messages(self.account["id"])["messages"]}
        self.assertTrue(rows[3]["flagged"] and rows[1]["seen"] and not rows[3]["seen"])
        self.act("unread", [self.ref(1)])
        self.act("unstar", [self.ref(3)])
        self.assertEqual((self.inbox()[1]["seen"], self.inbox()[3]["flagged"]), (False, False))
        store = [c for c in self.server.commands if c[:2] == ("UID", "STORE")][0]
        self.assertEqual(store[2], ("1,2", "+FLAGS.SILENT", "(\\Seen)"))
        self.assertIn(("SELECT", '"INBOX"', False), self.server.commands, "changes select read-write")

    def test_a_renumbered_folder_refuses_its_old_references(self):
        self.server.validity = "8"
        result = self.act("read", [self.ref(1)]).json()
        self.assertEqual((result["done"], len(result["failed"])), (0, 1))
        self.assertIn("folder changed", result["failed"][0]["detail"])
        self.assertFalse(self.inbox()[1]["seen"])

    def test_bad_requests_are_refused(self):
        self.assertEqual(self.act("explode", [self.ref(1)]).status_code, 400)
        self.assertEqual(self.act("read", []).status_code, 422)
        self.assertEqual(self.act("read", [self.ref(1)] * 501).status_code, 422)
        self.assertEqual(self.act("move", [self.ref(1)], folder="INBOX\r\nA1 DELETE INBOX").status_code, 400)

    def test_nobody_changes_someone_elses_mail(self):
        before = len(self.server.commands)
        self.assertEqual(self.act("trash", [self.ref(1)], "bob").status_code, 404)
        self.assertEqual(self.act("read", [self.ref(1), self.ref(7, account=self.second)], "bob").status_code, 404)
        self.assertEqual(len(self.server.commands), before, "the server was never contacted")


class MoveTests(Base):
    def test_trash_archive_and_move_use_the_servers_move(self):
        self.assertEqual(self.act("trash", [self.ref(1)]).json()["targets"], {self.account["id"]: "Trash"})
        self.assertEqual(self.act("archive", [self.ref(2)]).json()["targets"], {self.account["id"]: "Archive"})
        self.assertEqual(self.act("move", [self.ref(3)], folder='Odd "Name"').json()["done"], 1)
        self.assertEqual(self.server.folders["INBOX"], [])
        self.assertEqual([m["uid"] for m in self.server.folders["Trash"]], [1])
        self.assertEqual(len(self.server.folders['Odd "Name"']), 1)
        self.assertIn(("UID", "MOVE", ("1", '"Trash"'), None), self.server.commands)

    def test_already_there_and_unknown_folders_fail_without_changing_anything(self):
        self.act("trash", [self.ref(1)])
        result = self.act("trash", [self.ref(1, "Trash")]).json()
        self.assertEqual(result["failed"][0]["detail"], "Already in Trash")
        result = self.act("move", [self.ref(2)], folder="Nowhere").json()
        self.assertEqual((result["done"], result["failed"][0]["detail"]), (0, "Folder not found"))
        self.assertEqual(len(self.server.folders["INBOX"]), 2)

    def test_gmail_archives_to_all_mail(self):
        gmail = FakeImap({"INBOX": [dated(5, "Hi", "Thu, 05")], "[Gmail]/All Mail": [], "[Gmail]/Trash": []})
        gmail.list = lambda: ("OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Noselect) "/" "[Gmail]"',
                                      b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"', b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"'])
        self.servers["imap.example.test"] = gmail
        self.assertEqual(self.act("archive", [self.ref(5)]).json()["targets"], {self.account["id"]: "[Gmail]/All Mail"})
        self.assertEqual(len(gmail.folders["[Gmail]/All Mail"]), 1)

    def test_no_archive_folder_is_said_plainly(self):
        self.other.list = lambda: ("OK", [b'(\\HasNoChildren) "/" "INBOX"'])
        result = self.act("archive", [self.ref(7, account=self.second)]).json()
        self.assertIn("no Archive folder", result["failed"][0]["detail"])

    def test_without_move_only_these_messages_are_expunged(self):
        self.server.caps = {"IMAP4REV1", "UIDPLUS"}
        self.server.folders["INBOX"].append({**dated(9, "Someone else's deletion", "Fri, 06"), "deleted": True})
        self.assertEqual(self.act("trash", [self.ref(1)]).json()["done"], 1)
        self.assertEqual(sorted(self.inbox()), [2, 3, 9], "message 9 stays: only UID 1 was expunged")
        self.assertIn(("UID", "EXPUNGE", ("1",), None), self.server.commands)

    def test_without_uidplus_the_originals_stay_marked_never_a_folder_wide_expunge(self):
        self.server.caps = {"IMAP4REV1"}
        self.assertEqual(self.act("trash", [self.ref(1)]).json()["done"], 1)
        self.assertTrue(self.inbox()[1]["deleted"])
        self.assertEqual(len(self.server.folders["Trash"]), 1)
        self.assertFalse(any(c[:2] == ("UID", "EXPUNGE") for c in self.server.commands))

    def test_one_batch_can_span_accounts(self):
        result = self.act("archive", [self.ref(1), self.ref(7, account=self.second)]).json()
        self.assertEqual(result["done"], 2)
        self.assertEqual((len(self.server.folders["Archive"]), len(self.other.folders["Archive"])), (1, 1))


class UnifiedTests(Base):
    def get(self, user="ann", **params):
        return self.web.get("/api/email/unified", params=params, headers={"x-test-user": user})

    def test_every_inbox_merges_newest_first_with_its_account(self):
        page = self.get().json()
        self.assertEqual([m["subject"] for m in page["messages"]], ["New", "Second account", "Middle", "Old"])
        self.assertEqual(page["messages"][1]["account_id"], self.second["id"])
        self.assertEqual((page["total"], page["errors"]), (4, []))
        self.assertEqual([m["subject"] for m in self.get(page=2, page_size=3).json()["messages"]], ["Old"])

    def test_one_failing_account_is_named_and_the_rest_still_show(self):
        with patch.object(self.other, "login", side_effect=OSError("connection refused")):
            page = self.get().json()
        self.assertEqual([e["account_id"] for e in page["errors"]], [self.second["id"]])
        self.assertEqual(len(page["messages"]), 3)

    def test_only_your_own_accounts(self):
        self.assertEqual(self.get("bob").json()["messages"], [])


class AnsweredTests(Base):
    def test_a_sent_reply_marks_the_original_answered(self):
        draft = self.web.post("/api/email/drafts", headers={"x-test-user": "ann"}, json={"mode": "reply", "ref": self.ref(2)}).json()
        sent = self.web.post(f"/api/email/drafts/{draft['id']}/send", headers={"x-test-user": "ann"})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertTrue(self.inbox()[2]["answered"])
        self.assertFalse(self.inbox()[2]["seen"], "answering does not mark it read")


def tearDownModule():
    fixture.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
