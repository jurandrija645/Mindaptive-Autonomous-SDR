import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main
from app.config import settings


class AuthRoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(settings, "db_path", str(Path(self.tmp.name) / "t.db")),
            patch.object(settings, "app_password", "shared-pass"),
        ]
        for p in self.patches:
            p.start()
        db.init_db()
        auth._FAILS.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def add_user(self, username, role, password="correct-horse-1"):
        with db.db_session() as conn:
            conn.execute(
                "INSERT INTO users (username, role, pw_hash, created_at) VALUES (?, ?, ?, ?)",
                (username, role, auth.hash_password(password), db.now_iso()),
            )

    def login(self, username, password):
        return self.client.post("/login", data={"username": username, "password": password}, follow_redirects=False)

    def test_password_hash_round_trip(self):
        h = auth.hash_password("s3cret-value")
        self.assertTrue(auth.verify_password("s3cret-value", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertFalse(auth.verify_password("x", "garbage"))

    def test_shared_password_is_admin_until_users_exist(self):
        self.assertEqual(self.login("", "shared-pass").status_code, 303)
        # Read-only admin route: an admin call that *acts* (rescan) would start
        # a real background scan from inside the test.
        self.assertEqual(self.client.get("/api/metrics").status_code, 200)
        self.add_user("andrija", "admin")
        # The old shared login stops working the moment a real user exists.
        self.assertEqual(self.client.get("/api/followup-settings").status_code, 401)
        self.assertEqual(self.login("", "shared-pass").status_code, 401)

    def test_client_is_refused_admin_routes_but_keeps_work_routes(self):
        self.add_user("sarah", "client")
        self.assertEqual(self.login("sarah", "correct-horse-1").status_code, 303)
        for method, path in (
            ("post", "/api/scan/trigger"),
            ("post", "/api/models/default"),
            ("post", "/api/followup-settings"),
            ("get", "/api/campaigns"),
            ("get", "/api/metrics"),
            ("get", "/api/deliverability-health"),
            ("get", "/api/daily-review/days"),
        ):
            r = getattr(self.client, method)(path)
            self.assertIn(r.status_code, (401, 403), path)
        self.assertEqual(self.client.get("/api/followup-settings").status_code, 200)
        page = self.client.get("/dashboard")
        self.assertEqual(page.status_code, 200)
        self.assertIn("role-client", page.text)

    def test_wrong_password_then_lockout(self):
        self.add_user("sarah", "client")
        for _ in range(auth._MAX_FAILS):
            self.assertEqual(self.login("sarah", "nope").status_code, 401)
        self.assertEqual(self.login("sarah", "correct-horse-1").status_code, 429)

    def test_disabling_a_user_signs_them_out(self):
        self.add_user("sarah", "client")
        self.login("sarah", "correct-horse-1")
        self.assertEqual(self.client.get("/api/followup-settings").status_code, 200)
        with db.db_session() as conn:
            conn.execute("UPDATE users SET disabled = 1, session_version = session_version + 1")
        self.assertEqual(self.client.get("/api/followup-settings").status_code, 401)


if __name__ == "__main__":
    unittest.main()
