"""The default model for new chats, and a chat's context surviving model changes.

    .venv\\Scripts\\python.exe -B -X utf8 scripts\\test_default_model.py
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test_data_support import TestDataDirectory
fixture = TestDataDirectory(prefix="default-model-test-")
os.environ["JARVIS_DATA_DIR"] = fixture.name

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import model_endpoints, settings  # noqa: E402
from core.middleware import require_admin, require_user  # noqa: E402
from core.session_manager import sent_text, session_manager  # noqa: E402
from routes import model_routes, session_routes, settings_routes  # noqa: E402
from services import chat_service  # noqa: E402


class DefaultModelTests(unittest.TestCase):
    def setUp(self):
        self.local = model_endpoints.create_endpoint("Local", "http://127.0.0.1:8080/v1", "qwen", None, "local", 8192)
        self.api = model_endpoints.create_endpoint("Hosted", "https://api.example.com/v1", "big", "sk-x", "api")
        self.addCleanup(lambda: [model_endpoints.delete_endpoint(e["id"]) for e in (self.local, self.api)])
        self.addCleanup(lambda: settings.update_settings(default_model_endpoint_id=None))
        app = FastAPI()
        for router in (model_routes.router, session_routes.router, settings_routes.router):
            app.include_router(router)
        app.dependency_overrides[require_admin] = lambda: "admin"
        app.dependency_overrides[require_user] = lambda: "admin"
        self.web = TestClient(app)

    def set_default(self, endpoint_id):
        return self.web.post("/api/settings/default-model", json={"endpoint_id": endpoint_id})

    def new_chat(self):
        session = self.web.post("/api/sessions", json={}).json()
        self.addCleanup(session_manager.delete_session, session["id"])
        return session

    def test_without_a_default_a_new_chat_has_no_model(self):
        self.assertIsNone(self.new_chat()["model_endpoint_id"])
        self.assertFalse(any(c["default"] for c in self.web.get("/api/models/choices").json()))

    def test_a_new_chat_starts_on_the_default(self):
        self.assertEqual(self.set_default(self.local["id"]).status_code, 200)
        session = self.new_chat()
        self.assertEqual(session["model_endpoint_id"], self.local["id"])
        self.assertEqual(session_manager.get_session(session["id"])["model_endpoint_id"], self.local["id"])
        self.assertEqual(chat_service._resolve_endpoint(session["id"])["id"], self.local["id"])
        flagged = [c["id"] for c in self.web.get("/api/models/choices").json() if c["default"]]
        self.assertEqual(flagged, [self.local["id"]])
        self.assertEqual(self.web.get("/api/settings").json()["default_model_endpoint_id"], self.local["id"])

    def test_an_unknown_default_is_refused_and_clearing_it_works(self):
        self.assertEqual(self.set_default("nope").status_code, 400)
        self.set_default(self.api["id"])
        self.assertEqual(self.set_default(None).status_code, 200)
        self.assertIsNone(self.new_chat()["model_endpoint_id"])

    def test_a_removed_default_is_ignored(self):
        gone = model_endpoints.create_endpoint("Gone", "http://127.0.0.1:9/v1", "x", None, "local")
        self.set_default(gone["id"])
        model_endpoints.delete_endpoint(gone["id"])
        self.assertIsNone(self.new_chat()["model_endpoint_id"])
        self.assertIsNone(self.web.get("/api/settings").json()["default_model_endpoint_id"])

    def test_email_context_survives_a_model_change_after_sending(self):
        self.set_default(self.local["id"])
        sid = self.new_chat()["id"]
        email = "\n\n<<<UNTRUSTED-email>>>\nSubject: Invoice 42 due Friday\n<<<END-UNTRUSTED-email>>>"
        index = session_manager.append_message(sid, "user", "Summarize this email")
        chat_service._prepare_sent_text(sid, index, "Summarize this email", None, email)
        switched = self.web.post(f"/api/sessions/{sid}/model", json={"model_endpoint_id": self.api["id"]})
        self.assertEqual(switched.status_code, 200)
        message = session_manager.get_session(sid)["messages"][index]
        self.assertEqual(message["content"], "Summarize this email")
        self.assertIn("Invoice 42 due Friday", sent_text(message))
        self.assertIn("UNTRUSTED", sent_text(message))  # still fenced for the next model


if __name__ == "__main__":
    unittest.main()
