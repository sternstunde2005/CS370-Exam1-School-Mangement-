"""Project 2 Part C acceptance checks using only disposable keys and synthetic records."""
from contextlib import closing, redirect_stdout
from html.parser import HTMLParser
import io
import logging
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import app, init_db
from finance_key import create_key
from privacy import PrivateRequestHandler
from setup_demo import seed_demo


class TokenParser(HTMLParser):
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "csrf_token":
            self.token = attrs["value"]


def token(html):
    parser = TokenParser()
    parser.feed(html)
    return parser.token


class SensitiveDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.master_key = cls.root / "keys" / "base.key"
        cls.fixture = cls.root / "data" / "fixture.db"
        cls.fixture.parent.mkdir()
        cls.password = secrets.token_urlsafe(24)
        with patch.dict(os.environ, SIS_FINANCE_KEY_FILE=str(cls.master_key)):
            create_key()
            with redirect_stdout(io.StringIO()):
                seed_demo(cls.fixture, cls.password)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = root / "data" / "school.db"
        self.key = root / "keys" / "test.key"
        for src, dest in [(self.fixture, self.db), (self.master_key, self.key)]:
            dest.parent.mkdir()
            shutil.copyfile(src, dest)
        self.enterContext(patch.dict(os.environ, SIS_FINANCE_KEY_FILE=str(self.key)))
        self.enterContext(patch.dict(app.config, DATABASE=str(self.db), TESTING=True))
        self.client = app.test_client()

    def sql(self, statement, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, params).fetchall()

    def login(self, account):
        client = app.test_client()
        page = client.get("/login").get_data(as_text=True)
        r = client.post("/login", data={"email": account + "@example.test",
                        "password": self.password, "csrf_token": token(page)})
        self.assertEqual(r.status_code, 302)
        return client

    def post(self, client, page, data):
        form = client.get(page)
        self.assertEqual(form.status_code, 200)
        return client.post(page, data={**data, "csrf_token": token(form.get_data(as_text=True))})

    def test_storage_and_authorized_read(self):
        kind, sealed = self.sql("SELECT typeof(balance_sealed), balance_sealed FROM student_finance WHERE student_id=3")[0]
        self.assertEqual((kind, len(sealed)), ("blob", 36))
        raw = self.db.read_bytes()
        for clear in (b"1278.45", b"649.20", self.key.read_bytes()):
            self.assertNotIn(clear, raw)
        student = self.login("student3")
        page = student.get("/tuition/3")
        self.assertIn(b"USD 1278.45", page.data)
        self.assertIn(b"/tuition/3", student.get("/student_dashboard").data)
        api = student.get("/api/tuition/3")
        self.assertEqual(api.json, {"balance_usd": "1278.45"})
        self.assertEqual(api.headers["Cache-Control"], "no-store")
        self.assertEqual(api.headers["Referrer-Policy"], "no-referrer")

    def test_owner_and_staff_access_matrix(self):
        for account, status in [(None, 401), ("student4", 403), ("faculty2", 403),
                                ("student3", 200), ("admin1", 200)]:
            client = self.login(account) if account else self.client
            for page in ("/tuition/3", "/api/tuition/3"):
                with self.subTest(account=account, page=page):
                    result = client.get(page)
                    self.assertEqual(result.status_code, status)
                    if status != 200:
                        self.assertNotIn(b"1278.45", result.data)
            if account != "admin1":
                self.assertEqual(client.post("/tuition/3", data={"balance_usd": "1.23"}).status_code,
                                 403 if account else 401)

    def test_academic_scope_and_separation(self):
        student = self.login("student3")
        self.assertEqual(student.get("/api/student_records/4").status_code, 403)
        self.assertEqual(set(student.get("/api/student_risk/3").json), {"risk_level"})
        self.assertEqual(student.get("/export_data").status_code, 403)
        faculty = self.login("faculty2")
        academic = faculty.get("/api/student_records/3").json
        self.assertEqual(set(academic), {"records"})
        self.assertEqual([r["module"] for r in academic["records"]], ["Mathematics"])
        self.assertEqual(set(academic["records"][0]),
                         {"module", "grade", "teacher", "academic_year", "semester", "absences"})
        self.assertNotIn("balance", str(academic))
        self.assertEqual(faculty.get("/api/student_records/4").status_code, 403)
        self.assertEqual(faculty.get("/api/tuition/3").status_code, 403)

    def test_admin_update_fresh_nonce_and_round_trip(self):
        admin = self.login("admin1")
        original = self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3")[0][0]
        for value in ("1278.45", "0", "99999999.99", "20.5"):
            resp = self.post(admin, "/tuition/3", {"balance_usd": value})
            self.assertEqual((resp.status_code, resp.location), (303, "/tuition/3"))
            new = self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3")[0][0]
            self.assertNotEqual(new[:12], original[:12])
            original = new
        self.assertEqual(self.login("student3").get("/api/tuition/3").json, {"balance_usd": "20.50"})

    def test_validation_csrf_and_errors_hide_values(self):
        admin = self.login("admin1")
        original = self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3")
        marker = "SYNTHETIC-PRIVATE"
        invalid = self.post(admin, "/tuition/3", {"balance_usd": marker})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn(marker.encode(), invalid.data)
        self.assertEqual(admin.post("/tuition/3", data={"balance_usd": "18.09"}).status_code, 400)
        self.assertEqual(original, self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3"))
        with patch("app.FPDF.add_page", side_effect=ValueError(marker)):
            export = admin.get("/export_data?format=pdf")
            self.assertEqual(export.status_code, 500)
            self.assertNotIn(marker.encode(), export.data)
        with patch("tuition.read_statement", side_effect=RuntimeError(marker)), self.assertLogs(app.logger, "ERROR") as logs:
            error = admin.get("/api/tuition/3")
        self.assertEqual(error.status_code, 500)
        self.assertNotIn(marker, str(logs.output) + error.get_data(as_text=True))

    def test_missing_and_wrong_key_fail_closed(self):
        admin = self.login("admin1")
        before = self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3")
        form_token = token(admin.get("/tuition/3").get_data(as_text=True))
        self.key.unlink()
        for state in ("missing", "malformed", "different"):
            if state == "malformed":
                self.key.write_bytes(b"short")
            if state == "different":
                self.key.write_bytes(secrets.token_bytes(32))
            read = admin.get("/api/tuition/3")
            self.assertEqual((read.status_code, read.json), (503, {"error": "The tuition statement is temporarily unavailable."}))
            write = admin.post("/tuition/3", data={"balance_usd": "12.34", "csrf_token": form_token})
            self.assertEqual(write.status_code, 503)
            self.assertEqual(self.sql("SELECT balance_sealed FROM student_finance WHERE student_id=3"), before)
        shutil.copyfile(self.master_key, self.key)
        self.assertEqual(admin.get("/api/tuition/3").json["balance_usd"], "1278.45")

    def test_authenticated_record_integrity_and_owner_binding(self):
        student = self.login("student3")
        original, other = [row[0] for row in self.sql("SELECT balance_sealed FROM student_finance ORDER BY student_id")]
        damaged = original[:-1] + bytes([original[-1] ^ 1])
        for invalid in (damaged, other):
            self.sql("UPDATE student_finance SET balance_sealed=? WHERE student_id=3", (invalid,))
            resp = student.get("/api/tuition/3")
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(set(resp.json), {"error"})

    def test_existing_database_and_unposted_statement(self):
        self.sql("DROP TABLE student_finance")
        before = self.sql("SELECT * FROM grades ORDER BY id")
        with redirect_stdout(io.StringIO()):
            init_db()
            init_db()
        self.assertEqual(before, self.sql("SELECT * FROM grades ORDER BY id"))
        student = self.login("student3")
        self.assertIn(b"No statement on file", student.get("/tuition/3").data)
        self.assertEqual(student.get("/api/tuition/3").status_code, 404)
        admin = self.login("admin1")
        self.assertEqual(self.post(admin, "/tuition/3", {"balance_usd": "0"}).status_code, 303)
        self.assertEqual(student.get("/api/tuition/3").json, {"balance_usd": "0.00"})
        self.assertEqual(admin.get("/tuition/999").status_code, 404)

    def test_secrets_and_records_preserved_on_repeated_setup(self):
        key = self.key.read_bytes()
        with self.assertRaises(FileExistsError):
            create_key()
        self.assertEqual(self.key.read_bytes(), key)
        with self.assertRaises(FileExistsError):
            seed_demo(self.db, self.password)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM student_finance"), [(2,)])

    def test_form_urls_redirects_errors_and_audit_logs(self):
        seen_urls = []

        def visit(path, data=None):
            if data is None:
                response = self.client.get(path, follow_redirects=True)
            else:
                response = self.client.post(path, data=data, follow_redirects=True)
            seen_urls.extend(step.request.url for step in (*response.history, response))
            return response.status_code, response.get_data(as_text=True)

        module = "Synthetic Seminar 8R"
        amount = "1846.73"
        email = "admin1@example.test"
        _, login_page = visit("/login")
        _, invalid_login = visit("/login", {"email": email, "password": "incorrect",
                                            "csrf_token": token(login_page)})
        status, dashboard = visit("/login", {"email": email, "password": self.password,
                                             "csrf_token": token(invalid_login)})
        self.assertEqual(status, 200)
        status, _ = visit("/admin_dashboard", {"student_id": "3", "module_name": module,
                          "grade": "18.93", "absences": "0", "csrf_token": token(dashboard)})
        self.assertEqual(status, 200)
        status, filtered = visit("/admin_dashboard", {"operation": "filter", "module": module,
                                  "csrf_token": token(dashboard)})
        self.assertEqual(status, 200)
        self.assertIn(module, filtered)
        self.assertNotIn('method="GET"', filtered)
        _, page = visit("/tuition/3")
        status, page = visit("/tuition/3", {"balance_usd": amount, "csrf_token": token(page)})
        self.assertEqual(status, 200)
        self.assertIn("USD " + amount, page)
        _, login_page = visit("/logout", {"csrf_token": token(page)})
        status, _ = visit("/login", {"email": "student4@example.test", "password": self.password,
                                     "csrf_token": token(login_page)})
        self.assertEqual(status, 200)
        status, denied = visit("/api/tuition/3")
        self.assertEqual(status, 403)
        rows = self.sql("SELECT user_id, action, success, details FROM audit_logs ORDER BY id")
        self.assertIn(("1", "TUITION_UPDATED", 1, ""), rows)
        self.assertIn(("1", "LOGIN", 0, "Invalid login credentials"), rows)
        self.assertIn(("4", "UNAUTHORIZED_ACCESS", 0, "GET /api/tuition/<int:student_id>"), rows)
        for sensitive in (amount, module, "18.93", email, "student4@example.test", self.password):
            self.assertNotIn(sensitive, str(seen_urls) + str(rows) + denied)
        self.assertTrue(all("?" not in url for url in seen_urls))

    def test_development_access_log_redacts_request_target(self):
        # Exercise the same log formatter as run.py, independently of a TCP listener.
        handler = object.__new__(PrivateRequestHandler)
        handler.client_address = ("127.0.0.1", 0)
        handler.path = "/tuition/3?example=SYNTHETIC-MARKER"
        handler.requestline = "GET " + handler.path + " HTTP/1.1"
        with self.assertLogs("werkzeug", level=logging.INFO) as captured:
            handler.log_request(403)
            handler.log_error("Bad request %s", handler.requestline)
        self.assertIn("403", str(captured.output))
        self.assertNotIn("SYNTHETIC-MARKER", str(captured.output))
        self.assertNotIn("/tuition/3", str(captured.output))


if __name__ == "__main__":
    unittest.main(verbosity=2)
