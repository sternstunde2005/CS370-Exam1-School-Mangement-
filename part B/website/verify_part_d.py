"""Defensive checks against a disposable database containing fictional users."""
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
import os
import re
import runpy
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pyotp

from app import app, hash_password, init_db
from security_mfa import generate_secret, store_enrollment


class PartDTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        original = dict(app.config)
        cls.addClassCleanup(app.config.update, original)
        database = Path(scratch.name) / 'test.db'
        app.config.update(DATABASE=str(database), DEBUG=False, TESTING=False)
        init_db()
        cls.password = secrets.token_urlsafe(24)
        digest = hash_password(cls.password)
        cls.faculty_totp = pyotp.TOTP(generate_secret())
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.executemany(
                'INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)',
                [(role.title(), f'{role}@example.test', digest, role)
                 for role in ('student', 'faculty', 'admin')],
            )
            faculty_id, = connection.execute(
                'SELECT id FROM users WHERE email = ?', ('faculty@example.test',)
            ).fetchone()
            store_enrollment(connection, faculty_id, cls.faculty_totp.secret, 0, 'test fixture')

    def test_launcher_uses_loopback_and_disables_debug(self):
        with patch('app.init_db'), patch.object(app, 'run') as run:
            runpy.run_path(str(Path(__file__).with_name('run.py')), run_name='__main__')
        run.assert_called_once_with(host='127.0.0.1', port=5000, debug=False)

    def test_signing_key_is_generated_without_configuration(self):
        with patch.dict('os.environ'):
            os.environ.pop('SECRET_KEY', None)
            first = runpy.run_path(str(Path(__file__).with_name('app.py')))['app']
            second = runpy.run_path(str(Path(__file__).with_name('app.py')))['app']
        self.assertGreaterEqual(len(first.secret_key), 32)
        self.assertNotEqual(first.secret_key, second.secret_key)

    def test_signing_key_honors_environment_configuration(self):
        key = secrets.token_urlsafe(32)
        with patch.dict('os.environ', SECRET_KEY=key):
            configured = runpy.run_path(str(Path(__file__).with_name('app.py')))['app']
        self.assertTrue(configured.secret_key == key)

    def test_signing_key_rejects_short_environment_value(self):
        with patch.dict('os.environ', SECRET_KEY='short'):
            with self.assertRaisesRegex(RuntimeError, 'at least 32 characters'):
                runpy.run_path(str(Path(__file__).with_name('app.py')))

    def test_generic_error_response(self):
        with patch('app.render_template', side_effect=RuntimeError('internal-test-marker')):
            with self.assertLogs(app.logger, level='ERROR'):
                response = app.test_client().get('/login')
        self.assertEqual(response.status_code, 500)
        self.assertIn(b'Internal Server Error', response.data)
        self.assertNotIn(b'internal-test-marker', response.data)
        self.assertNotIn(b'Traceback', response.data)

    def test_flask_is_outside_the_advisory_affected_range(self):
        self.assertEqual(version('Flask'), '3.1.3')

    def submit_form(self, client, path, **fields):
        form = client.get(path)
        self.assertEqual(form.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', form.get_data(as_text=True))
        self.assertIsNotNone(match)
        return client.post(path, data={'csrf_token': match.group(1), **fields})

    def check_dashboard(self, role):
        client = app.test_client()
        login = self.submit_form(
            client, '/login', email=f'{role}@example.test', password=self.password
        )
        self.assertEqual(login.status_code, 302)
        if role == 'faculty':
            self.assertEqual(login.location, '/login/mfa')
            login = self.submit_form(client, login.location, code=self.faculty_totp.now())
            self.assertEqual(login.status_code, 302)
        self.assertEqual(login.location, f'/{role}_dashboard')
        self.assertEqual(client.get(login.location).status_code, 200)

    def test_student_dashboard(self):
        self.check_dashboard('student')

    def test_faculty_dashboard(self):
        self.check_dashboard('faculty')

    def test_admin_dashboard(self):
        self.check_dashboard('admin')


if __name__ == '__main__':
    print(f'Installed Flask: {version("Flask")}', flush=True)
    unittest.main(verbosity=2)
