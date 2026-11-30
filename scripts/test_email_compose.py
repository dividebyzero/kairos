"""The Email workspace (M2): drafts, reply/reply-all/forward, Send and attachments.

Runs against fake IMAP and SMTP servers and a fake Gmail; never a real mailbox.

    .venv\\Scripts\\python.exe -B -X utf8 scripts\\test_email_compose.py
"""
import asyncio
import base64
import email
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test_data_support import TestDataDirectory
fixture = TestDataDirectory(prefix="email-compose-test-")
os.environ["JARVIS_DATA_DIR"] = fixture.name

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import email_send  # noqa: E402
from core import google_workspace as google  # noqa: E402
from core.auth import auth_manager  # noqa: E402
from core.middleware import require_user  # noqa: E402
from routes import email_routes  # noqa: E402
from services import email_drafts, email_service as email_module, mailbox  # noqa: E402
from services.email_service import email_service  # noqa: E402
from scripts.email_test_support import FakeImap, plain, rich  # noqa: E402


class FakeSmtp:
    def __init__(self):
        self.sent = []

    def login(self, user, password):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((msg, from_addr, list(to_addrs)))

    def quit(self):
        pass


def principal(request: Request) -> str:
    return request.headers.get("x-test-user", "ann")


class Base(unittest.TestCase):
    def setUp(self):
        mine = plain(4, "Our plan", sender="Me <me@example.test>")
        mine["raw"] = mine["raw"].replace(b"To: me@example.test", b"To: Kim <kim@example.test>, lee@example.test")
        self.server = FakeImap({"INBOX": [plain(1, "Lunch?"), rich(3)], "Sent": [mine],
                                "[Gmail]/Sent Mail": [], "Trash": []})
        self.smtp = FakeSmtp()
        self.google = {"accounts": [{"id": "g1", "email": "boss@gmail.test", "can_send_email": True}], "configured": True}
        for item in (patch.object(mailbox.imaplib, "IMAP4_SSL", lambda *a, **k: self.server),
                     patch.object(email_module.smtplib, "SMTP_SSL", lambda *a, **k: self.smtp),
                     patch.object(email_send.google, "status", lambda user=None: self.google),
                     patch.object(auth_manager, "is_admin", lambda user: user == "admin")):
            item.start()
            self.addCleanup(item.stop)
        self.account = email_service.create_account("me@example.test", "pw", "imap.example.test", 993,
                                                    "smtp.example.test", 465, owner="ann")
        self.addCleanup(email_service.delete_account, self.account["id"])
        email_drafts.write_json_atomic(email_drafts.DRAFTS_FILE, {})  # a clean store per test
        app = FastAPI()
        app.include_router(email_routes.router)
        app.dependency_overrides[require_user] = principal
        self.web = TestClient(app)

    def call(self, method, path, user="ann", **kw):
        return getattr(self.web, method)(path, headers={"x-test-user": user}, **kw)

    def ref(self, folder="INBOX", uid=3):
        return str(mailbox.MessageRef("imap", self.account["id"], folder, "7", uid))

    def draft(self, mode="new", ref=None, user="ann"):
        response = self.call("post", "/api/email/drafts", user, json={"mode": mode, **({"ref": ref} if ref else {})})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class DraftTests(Base):
    def test_reply_addresses_the_sender_quotes_and_threads(self):
        draft = self.draft("reply", self.ref())
        self.assertEqual((draft["from"], draft["to"], draft["cc"]), ("me@example.test", '"Smith, Jo" <jo@example.test>', ""))
        self.assertEqual(draft["subject"], "Re: Grüße and invoice")
        self.assertIn("wrote:\n> Plain version", draft["body"])
        self.assertEqual((draft["in_reply_to"], draft["references"]), ("<rich@example.test>", "<earlier@example.test>"))
        self.assertEqual(self.draft("reply", self.ref(uid=1))["subject"], "Re: Lunch?")

    def test_reply_all_copies_everyone_else_but_never_me(self):
        draft = self.draft("reply_all", self.ref())
        self.assertEqual(draft["cc"], "Jürgen <j@example.test>, team@example.test")
        self.assertNotIn("me@example.test", draft["to"] + draft["cc"])

    def test_replying_to_my_own_sent_mail_goes_to_its_recipients(self):
        draft = self.draft("reply_all", self.ref("Sent", 4))
        self.assertEqual((draft["to"], draft["cc"]), ("Kim <kim@example.test>, lee@example.test", ""))

    def test_forward_keeps_the_attachments_and_a_header_block(self):
        draft = self.draft("forward", self.ref())
        self.assertEqual((draft["to"], draft["subject"]), ("", "Fwd: Grüße and invoice"))
        self.assertIn("---------- Forwarded message ----------\nFrom: \"Smith, Jo\" <jo@example.test>", draft["body"])
        self.assertEqual([f["filename"] for f in draft["forwarded"]], ["invoice.pdf"])
        self.assertEqual(draft["in_reply_to"], "")

    def test_drafts_are_their_owners_alone(self):
        draft = self.draft()
        self.assertEqual([d["id"] for d in self.call("get", "/api/email/drafts").json()["drafts"]], [draft["id"]])
        self.assertEqual(self.call("get", "/api/email/drafts", "bob").json()["drafts"], [])
        for method, path in (("get", ""), ("put", ""), ("delete", ""), ("post", "/send")):
            kwargs = {"json": {"subject": "x"}} if method == "put" else {}
            self.assertEqual(self.call(method, f"/api/email/drafts/{draft['id']}{path}", "bob", **kwargs).status_code, 404)
        self.assertEqual(self.call("post", "/api/email/drafts", "bob", json={"mode": "reply", "ref": self.ref()}).status_code, 404)

    def test_autosave_refuses_header_injection_and_keeps_text(self):
        draft = self.draft()
        saved = self.call("put", f"/api/email/drafts/{draft['id']}", json={"to": "a@b.test", "body": "Hi\n\nthere"}).json()
        self.assertEqual((saved["to"], saved["body"]), ("a@b.test", "Hi\n\nthere"))
        self.assertEqual(self.call("put", f"/api/email/drafts/{draft['id']}", json={"subject": "x\r\nBcc: z@z.test"}).status_code, 400)

    def test_uploads_are_named_safely_and_capped(self):
        draft = self.draft()
        files = {"file": ("../../evil\r\n.html", b"<script>x</script>", "text/html")}
        saved = self.call("post", f"/api/email/drafts/{draft['id']}/attachments", files=files).json()
        name = saved["attachments"][0]["filename"]
        self.assertFalse(any(c in name for c in "/\\\r\n"), name)
        self.assertTrue(name.endswith(".html"))
        big = {"file": ("big.bin", b"0" * (email_send.MAX_ATTACHMENT_BYTES + 1), "application/octet-stream")}
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/attachments", files=big).status_code, 413)
        removed = self.call("delete", f"/api/email/drafts/{draft['id']}/attachments/{saved['attachments'][0]['id']}").json()
        self.assertEqual(removed["attachments"], [])


class SendTests(Base):
    def fill(self, draft, **fields):
        response = self.call("put", f"/api/email/drafts/{draft['id']}", json=fields)
        self.assertEqual(response.status_code, 200, response.text)

    def test_a_reply_goes_out_threaded_with_bcc_on_the_envelope_only(self):
        draft = self.draft("reply", self.ref())
        self.fill(draft, cc="Kim <kim@example.test>", bcc="secret@example.test", body="Thanks!\n" + draft["body"])
        result = self.call("post", f"/api/email/drafts/{draft['id']}/send").json()
        self.assertTrue(result["ok"])
        mime, sender, recipients = self.smtp.sent[0]
        self.assertEqual((sender, recipients), ("me@example.test", ["jo@example.test", "kim@example.test", "secret@example.test"]))
        self.assertIsNone(mime["Bcc"])
        self.assertEqual(mime["In-Reply-To"], "<rich@example.test>")
        self.assertEqual(mime["References"], "<earlier@example.test> <rich@example.test>")
        self.assertTrue(mime["Message-ID"].endswith("@example.test>"))
        self.assertEqual(result["message_id"], mime["Message-ID"])
        self.assertEqual(self.call("get", f"/api/email/drafts/{draft['id']}").status_code, 404, "sent drafts are gone")

    def test_a_copy_lands_in_sent_unless_the_server_files_it(self):
        draft = self.draft()
        self.fill(draft, to="x@example.test", subject="Hi", body="Hello")
        self.assertTrue(self.call("post", f"/api/email/drafts/{draft['id']}/send").json()["sent_copy"])
        # The special-use \\Sent flag wins over a folder merely named Sent.
        self.assertEqual(self.server.appended[0][0], "[Gmail]/Sent Mail")
        self.assertIn(("APPEND", '"[Gmail]/Sent Mail"', "(\\Seen)"), self.server.commands)
        self.assertNotIn(b"Bcc", self.server.appended[0][1])
        email_service._accounts[self.account["id"]]["imap_host"] = "imap.gmail.com"
        draft = self.draft()
        self.fill(draft, to="x@example.test", subject="Hi", body="Hello")
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send").json()["sent_copy"], "provider")
        self.assertEqual(len(self.server.appended), 1)

    def test_forward_sends_the_original_attachment_and_uploads(self):
        draft = self.draft("forward", self.ref())
        self.fill(draft, to="x@example.test")
        self.call("post", f"/api/email/drafts/{draft['id']}/attachments", files={"file": ("notes.txt", b"my notes", "text/plain")})
        self.assertTrue(self.call("post", f"/api/email/drafts/{draft['id']}/send").json()["ok"])
        mime = self.smtp.sent[0][0]
        files = {part.get_filename(): part.get_payload(decode=True) for part in mime.iter_attachments()}
        self.assertEqual(files, {"notes.txt": b"my notes", "invoice.pdf": b"%PDF-1.4 data"})

    def test_dropping_a_forwarded_attachment_leaves_it_out(self):
        draft = self.draft("forward", self.ref())
        self.fill(draft, to="x@example.test", forwarded=[])
        self.call("post", f"/api/email/drafts/{draft['id']}/send")
        self.assertEqual(list(self.smtp.sent[0][0].iter_attachments()), [])

    def test_a_person_may_send_only_files_but_not_nothing(self):
        draft = self.draft()
        self.fill(draft, to="x@example.test", subject="Files")
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send").status_code, 400)
        self.call("post", f"/api/email/drafts/{draft['id']}/attachments", files={"file": ("a.txt", b"a", "text/plain")})
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send").status_code, 200)

    def test_only_owned_accounts_and_admin_google_can_send(self):
        self.assertEqual([a["email"] for a in self.call("get", "/api/email/compose/accounts").json()["accounts"]], ["me@example.test"])
        # An admin may read a member's account but never send as it.
        self.assertEqual([a["email"] for a in self.call("get", "/api/email/compose/accounts", "admin").json()["accounts"]],
                         ["boss@gmail.test"])
        self.assertEqual(self.call("get", "/api/email/compose/accounts", "bob").json()["accounts"], [])
        draft = self.draft(user="bob")
        self.call("put", f"/api/email/drafts/{draft['id']}", "bob", json={"from_account": "me@example.test", "to": "x@example.test", "body": "x"})
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send", "bob").status_code, 400)
        draft = self.draft()
        self.fill(draft, from_account="boss@gmail.test", to="x@example.test", body="x")
        self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send").status_code, 400, "Google is for admins")
        self.assertEqual(self.smtp.sent, [])

    def test_gmail_gets_the_raw_message_with_bcc_and_its_own_from(self):
        sent = {}

        async def request(api, method, path, body=None, account=None):
            sent.update(raw=base64.urlsafe_b64decode(body["raw"]), account=account)
            return {"id": "gm1", "threadId": "t1"}
        state = {"accounts": {"g1": {"email": "boss@gmail.test", "granted_scopes": [google.GMAIL_SEND_SCOPE]}}}
        with patch.object(google, "request", request), patch.object(google, "_state", lambda: state), \
             patch.object(google, "resolve_account", lambda user, account: account):
            draft = self.draft(user="admin")
            self.call("put", f"/api/email/drafts/{draft['id']}", "admin",
                      json={"from_account": "boss@gmail.test", "to": "x@example.test", "bcc": "y@example.test", "body": "Hi"})
            result = self.call("post", f"/api/email/drafts/{draft['id']}/send", "admin").json()
        mime = email.message_from_bytes(sent["raw"])
        self.assertEqual((mime["From"], mime["Bcc"], sent["account"]), ("boss@gmail.test", "y@example.test", "g1"))
        self.assertEqual(result["sent_copy"], "provider")

    def test_one_send_at_a_time(self):
        draft = self.draft()
        self.fill(draft, to="x@example.test", body="x")
        with email_drafts.sending("ann", draft["id"]):
            self.assertEqual(self.call("post", f"/api/email/drafts/{draft['id']}/send").status_code, 400)
        self.assertEqual(self.smtp.sent, [])

    def test_a_failed_send_keeps_the_draft(self):
        draft = self.draft()
        self.fill(draft, to="x@example.test", body="x")
        with patch.object(self.smtp, "send_message", side_effect=OSError("connection refused")):
            response = self.call("post", f"/api/email/drafts/{draft['id']}/send")
        self.assertEqual(response.status_code, 502)
        self.assertIn("connection refused", response.json()["detail"])
        self.assertEqual(self.call("get", f"/api/email/drafts/{draft['id']}").status_code, 200)

    def test_the_agent_tool_path_still_sends_plain_text(self):
        message = email_send.validate({"from_account": "me@example.test", "to": "x@example.test", "subject": "s",
                                       "body": "b", "bcc": "ignored@example.test", "references": "<x@y>"}, "ann")
        self.assertEqual((message["bcc"], message["references"]), ([], ""), "models get neither")
        asyncio.run(email_send.send(message, "ann"))
        self.assertEqual(self.smtp.sent[0][2], ["x@example.test"])


class DownloadTests(Base):
    def test_attachments_download_and_never_render(self):
        message = self.call("get", "/api/email/message", params={"ref": self.ref()}).json()
        part = message["attachments"][0]["part"]
        response = self.call("get", "/api/email/attachment", params={"ref": self.ref(), "part": part})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"%PDF-1.4 data")
        self.assertEqual(response.headers["content-type"], "application/octet-stream")
        self.assertTrue(response.headers["content-disposition"].startswith('attachment; filename="invoice.pdf"'))
        self.assertEqual(self.call("get", "/api/email/attachment", params={"ref": self.ref(), "part": 999}).status_code, 404)
        self.assertEqual(self.call("get", "/api/email/attachment", "bob", params={"ref": self.ref(), "part": part}).status_code, 404)


def tearDownModule():
    fixture.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
