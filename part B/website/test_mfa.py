"""Part 2-A: TOTP multi-factor authentication for faculty accounts.

Real Flask test clients, real SQLite, CSRF enabled. The MFA clock is frozen in
the middle of a 30-second TOTP step so boundary crossings cannot cause flakes.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import pyotp

import test_permissions
from test_permissions import FACULTY_SECRETS, totp_code
from app import app, hash_password
from security_mfa import generate_secret, match_code, provisioning_uri

RFC_SECRET = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'  # ASCII "12345678901234567890", RFC 6238 App. B


class TotpPrimitiveTests(unittest.TestCase):
    def test_rfc6238_sha1_test_vectors(self):
        # RFC 6238 publishes 8-digit codes; 6-digit codes are their last six digits.
        for when, code in [(59, '287082'), (1111111109, '081804'), (1111111111, '050471'),
                           (1234567890, '005924'), (2000000000, '279037')]:
            with self.subTest(when=when):
                self.assertEqual(match_code(RFC_SECRET, code, 0, when), when // 30)

    def test_clock_drift_window_and_expired_codes(self):
        now, step = 1111111109, 1111111109 // 30
        totp = pyotp.TOTP(RFC_SECRET)
        self.assertEqual(match_code(RFC_SECRET, totp.generate_otp(step - 1), 0, now), step - 1)
        self.assertEqual(match_code(RFC_SECRET, totp.generate_otp(step + 1), 0, now), step + 1)
        for offset in (-20, -3, -2, 2, 3):
            with self.subTest(offset=offset):
                self.assertIsNone(match_code(RFC_SECRET, totp.generate_otp(step + offset), 0, now))

    def test_used_step_cannot_be_replayed(self):
        self.assertIsNone(match_code(RFC_SECRET, '081804', 1111111109 // 30, 1111111109))
        self.assertIsNone(match_code(RFC_SECRET, '081804', 1111111109 // 30 + 1, 1111111109))

    def test_malformed_codes_rejected_and_spaces_tolerated(self):
        for code in ['', '28708', '2870820', 'abcdef', '28708a', None, 287082,
                     '２８７０８２', ' ' * 6, '1' * 10000]:
            with self.subTest(code=repr(code)[:20]):
                self.assertIsNone(match_code(RFC_SECRET, code, 0, 59))
        self.assertEqual(match_code(RFC_SECRET, ' 287 082 ', 0, 59), 1)

    def test_generated_secrets_are_160_bit_and_unique(self):
        generated = {generate_secret() for _ in range(50)}
        self.assertEqual(len(generated), 50)
        for secret in generated:
            self.assertRegex(secret, r'^[A-Z2-7]{32}$')

    def test_provisioning_uri_for_authenticator_apps(self):
        uri = provisioning_uri(RFC_SECRET, 'faculty2@example.test', 'CS370 School')
        self.assertTrue(uri.startswith('otpauth://totp/'))
        self.assertIn('secret=' + RFC_SECRET, uri)
        self.assertIn('issuer=CS370', uri)


class SessionMigrationTests(unittest.TestCase):
    def test_pre_mfa_sessions_are_migrated_as_unverified(self):
        from contextlib import closing
        import sqlite3
        import tempfile
        from security_b import init_auth_tables
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'old.db')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('''CREATE TABLE auth_sessions (token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL, password_hash TEXT NOT NULL, expires REAL NOT NULL)''')
                conn.execute("INSERT INTO auth_sessions VALUES ('old', 2, 'hash', 9e12)")
                init_auth_tables(conn)
                init_auth_tables(conn)  # idempotent
                rows = conn.execute('SELECT token_hash, mfa_verified FROM auth_sessions').fetchall()
        self.assertEqual(rows, [('old', 0)])


class MfaFixture(unittest.TestCase):
    setUp_permissions = test_permissions.PermissionTests.setUp
    restore_config = test_permissions.PermissionTests.restore_config
    db = test_permissions.PermissionTests.db
    login = test_permissions.PermissionTests.login
    complete_mfa = test_permissions.PermissionTests.complete_mfa
    post = test_permissions.PermissionTests.post
    record = test_permissions.PermissionTests.record
    snapshot = test_permissions.PermissionTests.snapshot
    reject = test_permissions.PermissionTests.reject
    reject_unchanged = test_permissions.PermissionTests.reject_unchanged

    def setUp(self):
        self.setUp_permissions()
        self.frozen = (int(time.time()) // 30) * 30 + 15
        clock = patch('security_mfa.current_time', return_value=self.frozen)
        clock.start()
        self.addCleanup(clock.stop)

    def password_step(self, uid=2):
        self.client.get('/login')
        return self.post('/login', email=f'user{uid}@example.test', password='password')

    def mfa_step(self, code):
        self.client.get('/login/mfa')
        return self.post('/login/mfa', code=code)

    def wrong_code(self, uid=2):
        valid = {totp_code(uid, offset) for offset in (-1, 0, 1)}
        return next(c for c in ('000000', '111111', '222222', '333333') if c not in valid)

    def count(self, table):
        with self.db() as conn:
            return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


class MfaLoginTests(MfaFixture):
    def test_password_alone_creates_challenge_but_no_session(self):
        response = self.password_step()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/login/mfa')
        with self.client.session_transaction() as sess:
            self.assertNotIn('user_id', sess)
            self.assertNotIn('auth_token', sess)
            self.assertIn('mfa_challenge', sess)
        self.assertEqual(self.count('auth_sessions'), 0)
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT user_id FROM mfa_challenges').fetchall(), [(2,)])
        page = self.client.get('/login/mfa')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'authenticator app', page.data)
        self.assertNotIn(FACULTY_SECRETS[2].encode(), page.data)

    def test_protected_faculty_functions_blocked_before_mfa(self):
        self.password_step()
        self.client.get('/login/mfa')
        for path in ['/faculty_dashboard', '/api/student_records/3', '/admin_dashboard',
                     '/student_dashboard', '/export_data?format=csv', '/api/student_risk/3']:
            with self.subTest(path=path):
                self.reject_unchanged(lambda: self.client.get(path), 401)
        self.reject_unchanged(lambda: self.post('/faculty_dashboard', **self.record()), 401)
        response = self.client.get('/api/student_records/3')
        self.assertEqual(response.json['error'], 'Unauthorized')
        self.assertNotIn(b'Math', response.data)

    def test_valid_code_completes_login_with_fresh_mfa_session(self):
        self.password_step()
        response = self.mfa_step(totp_code(2))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/faculty_dashboard')
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 200)
        self.assertEqual(self.client.get('/api/student_records/3').status_code, 200)
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT user_id, mfa_verified FROM auth_sessions').fetchall(), [(2, 1)])
        self.assertEqual(self.count('mfa_challenges'), 0)
        with self.client.session_transaction() as sess:
            self.assertNotIn('mfa_challenge', sess)
            self.assertEqual(sess['user_id'], 2)

    def test_incorrect_code_rejected_then_correct_code_accepted(self):
        self.password_step()
        response = self.mfa_step(self.wrong_code())
        self.assertEqual(response.status_code, 401)
        self.assertIn(b'Invalid or expired authentication code', response.data)
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 401)
        self.assertEqual(self.count('auth_sessions'), 0)
        self.assertEqual(self.mfa_step(totp_code(2)).status_code, 302)

    def test_expired_and_not_yet_valid_codes_rejected(self):
        self.password_step()
        for offset in (-10, -2, 2, 10):
            with self.subTest(offset=offset):
                self.assertEqual(self.mfa_step(totp_code(2, offset)).status_code, 401)
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_adjacent_step_accepted_for_clock_drift(self):
        self.password_step()
        self.assertEqual(self.mfa_step(totp_code(2, -1)).status_code, 302)

    def test_replayed_code_rejected_on_next_login(self):
        code = totp_code(2)
        self.password_step()
        self.assertEqual(self.mfa_step(code).status_code, 302)
        self.client.get('/faculty_dashboard')
        self.assertEqual(self.post('/logout').status_code, 302)
        self.password_step()
        self.assertEqual(self.mfa_step(code).status_code, 401)

    def test_malformed_codes_rejected(self):
        self.password_step()
        for code in ['', 'abcdef', '1234567', 'x' * 5000]:
            with self.subTest(code=code[:10]):
                self.assertEqual(self.mfa_step(code).status_code, 401)
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_repeated_invalid_codes_lock_mfa(self):
        self.password_step()
        statuses = [self.mfa_step(self.wrong_code()).status_code for _ in range(5)]
        self.assertEqual(statuses, [401, 401, 401, 401, 429])
        self.assertEqual(self.count('mfa_challenges'), 0)
        self.assertEqual(self.client.get('/login/mfa').status_code, 302)
        self.assertEqual(self.password_step().status_code, 429)
        self.assertEqual(self.count('auth_sessions'), 0)
        with self.db() as conn:
            conn.execute("UPDATE login_limits SET until = 0 WHERE key = 'mfa:2'")
        self.password_step()
        self.assertEqual(self.mfa_step(totp_code(2)).status_code, 302)

    def test_expired_challenge_requires_password_again(self):
        self.password_step()
        self.client.get('/login/mfa')
        with self.db() as conn:
            conn.execute('UPDATE mfa_challenges SET expires = 0')
        response = self.post('/login/mfa', code=totp_code(2))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/login')
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 401)

    def test_mfa_endpoint_without_password_step_or_with_forged_challenge(self):
        self.assertEqual(self.client.get('/login/mfa').status_code, 302)
        self.client.get('/login')
        self.assertEqual(self.post('/login/mfa', code=totp_code(2)).location, '/login')
        with self.client.session_transaction() as sess:
            sess['mfa_challenge'] = 'forged-token'
        self.assertEqual(self.post('/login/mfa', code=totp_code(2)).location, '/login')
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 401)
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_used_challenge_cookie_cannot_be_replayed(self):
        self.password_step()
        self.client.get('/login/mfa')
        copied = self.client.get_cookie('session').value
        self.assertEqual(self.post('/login/mfa', code=totp_code(2)).status_code, 302)
        attacker = app.test_client()
        attacker.set_cookie('session', copied)
        with attacker.session_transaction() as sess:
            token = sess['_csrf_token']
        response = attacker.post('/login/mfa', data={'csrf_token': token, 'code': totp_code(2, 1)})
        self.assertEqual(response.location, '/login')
        self.assertEqual(attacker.get('/faculty_dashboard').status_code, 401)

    def test_faculty_session_without_mfa_flag_is_rejected(self):
        self.login(2)
        with self.db() as conn:
            conn.execute('UPDATE auth_sessions SET mfa_verified = 0')
        self.reject_unchanged(lambda: self.client.get('/faculty_dashboard'), 401)
        self.reject_unchanged(lambda: self.client.get('/api/student_records/3'), 401)

    def test_forged_faculty_cookie_rejected(self):
        self.client.get('/login')
        with self.client.session_transaction() as sess:
            sess.update(user_id=2, role='faculty', name='User 2', auth_token='forged')
        self.reject_unchanged(lambda: self.client.get('/faculty_dashboard'), 401)

    def test_student_session_promoted_to_faculty_must_reauthenticate(self):
        self.login(3)
        with self.db() as conn:
            conn.execute("UPDATE users SET role = 'faculty' WHERE id = 3")
        self.reject_unchanged(lambda: self.client.get('/faculty_dashboard'), 401)

    def test_unenrolled_faculty_cannot_sign_in(self):
        with self.db() as conn:
            conn.execute('DELETE FROM mfa_credentials WHERE user_id = 5')
        response = self.password_step(5)
        self.assertEqual(response.status_code, 403)
        self.assertIn(b'not enrolled', response.data)
        with self.client.session_transaction() as sess:
            self.assertNotIn('user_id', sess)
            self.assertNotIn('mfa_challenge', sess)
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 401)
        self.assertEqual(self.count('mfa_challenges'), 0)
        with self.db() as conn:
            row = conn.execute("SELECT success FROM audit_logs WHERE action = 'MFA_NOT_ENROLLED' AND user_id = '5'").fetchone()
        self.assertEqual(row, (0,))

    def test_password_change_invalidates_pending_challenge(self):
        self.password_step()
        self.client.get('/login/mfa')
        with self.db() as conn:
            conn.execute('UPDATE users SET password = ? WHERE id = 2', (hash_password('Changed-Password-1'),))
        self.assertEqual(self.post('/login/mfa', code=totp_code(2)).location, '/login')
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_other_faculty_code_does_not_satisfy_challenge(self):
        self.password_step(2)
        self.assertEqual(self.mfa_step(totp_code(5)).status_code, 401)
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_role_change_between_steps_voids_challenge(self):
        self.password_step()
        self.client.get('/login/mfa')
        with self.db() as conn:
            conn.execute("UPDATE users SET role = 'student' WHERE id = 2")
        self.assertEqual(self.post('/login/mfa', code=totp_code(2)).location, '/login')
        self.assertEqual(self.count('auth_sessions'), 0)

    def test_rejected_challenge_is_audited(self):
        self.client.get('/login')
        with self.client.session_transaction() as sess:
            sess['mfa_challenge'] = 'forged-token'
        self.post('/login/mfa', code=totp_code(2))
        with self.db() as conn:
            row = conn.execute("SELECT success, details FROM audit_logs WHERE action = 'MFA_VERIFY'").fetchone()
        self.assertEqual(row[0], 0)
        self.assertIn('No valid MFA challenge', row[1])
        self.assertNotIn('forged-token', row[1])

    def test_stale_failure_window_starts_over(self):
        with self.db() as conn:
            conn.execute("INSERT INTO login_limits VALUES ('mfa:2', 4, ?)", (self.frozen + 100,))
        self.password_step()
        with self.db() as conn:
            conn.execute("UPDATE login_limits SET until = ? WHERE key = 'mfa:2'", (self.frozen - 1,))
        self.assertEqual(self.mfa_step(self.wrong_code()).status_code, 401)
        with self.db() as conn:
            row = conn.execute("SELECT failures, until FROM login_limits WHERE key = 'mfa:2'").fetchone()
        self.assertEqual(row, (1, self.frozen + app.config['AUTH_LOCK_SECONDS']))

    def test_lock_lasts_full_window_from_the_locking_failure(self):
        # Four earlier failures in a window that is still open (well past the real clock,
        # which the password step uses to purge expired limits) but shorter than a full lock.
        with self.db() as conn:
            conn.execute("INSERT INTO login_limits VALUES ('mfa:2', 4, ?)", (self.frozen + 600,))
        self.password_step()
        self.assertEqual(self.mfa_step(self.wrong_code()).status_code, 429)
        with self.db() as conn:
            until = conn.execute("SELECT until FROM login_limits WHERE key = 'mfa:2'").fetchone()[0]
        self.assertEqual(until, self.frozen + app.config['AUTH_LOCK_SECONDS'])

    def test_cancel_discards_pending_challenge(self):
        self.password_step()
        self.client.get('/login/mfa')
        self.assertEqual(self.post('/logout').status_code, 302)
        self.assertEqual(self.count('mfa_challenges'), 0)
        self.assertEqual(self.client.get('/login/mfa').status_code, 302)

    def test_students_and_admins_sign_in_without_mfa(self):
        for uid, target in [(1, '/admin_dashboard'), (3, '/student_dashboard')]:
            with self.subTest(uid=uid):
                self.client = app.test_client()
                self.assertEqual(self.password_step(uid).location, target)
                self.assertEqual(self.client.get(target).status_code, 200)

    def test_mfa_events_audited_without_codes_or_secrets(self):
        wrong, good = self.wrong_code(), totp_code(2)
        self.password_step()
        self.mfa_step(wrong)
        self.mfa_step(good)
        with self.db() as conn:
            rows = conn.execute('SELECT user_id, action, success, details FROM audit_logs').fetchall()
        events = [row[:3] for row in rows]
        for event in [('2', 'MFA_CHALLENGE', 1), ('2', 'MFA_VERIFY', 0), ('2', 'LOGIN', 1)]:
            self.assertIn(event, events)
        for sensitive in (FACULTY_SECRETS[2], wrong, good):
            self.assertNotIn(sensitive, str(rows))


class MfaEnrollmentCliTests(MfaFixture):
    NEW_SECRET = 'MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U'

    def run_cli(self, *args):
        from manage_access import main
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            main(['--database', app.config['DATABASE'], *args])
        return output.getvalue()

    def new_code(self):
        return pyotp.TOTP(self.NEW_SECRET).generate_otp(self.frozen // 30)

    def unenroll(self, uid=5):
        with self.db() as conn:
            conn.execute('DELETE FROM mfa_credentials WHERE user_id = ?', (uid,))

    def credential(self, uid=5):
        with self.db() as conn:
            return conn.execute('SELECT secret, last_used_step FROM mfa_credentials WHERE user_id = ?',
                                (uid,)).fetchone()

    def test_enrollment_requires_confirmation_and_burns_the_code(self):
        self.unenroll()
        with patch('mfa_enrollment.generate_secret', return_value=self.NEW_SECRET), \
                patch('builtins.input', return_value=self.new_code()):
            output = self.run_cli('mfa-enroll', '--user-id', '5')
        grouped = ' '.join(self.NEW_SECRET[i:i + 4] for i in range(0, 32, 4))
        self.assertIn(grouped, output)
        self.assertEqual(self.credential(), (self.NEW_SECRET, self.frozen // 30))
        with self.db() as conn:
            row = conn.execute("SELECT success, details FROM audit_logs WHERE action = 'MFA_ENROLLED' AND user_id = '5'").fetchone()
        self.assertEqual(row[0], 1)
        self.assertNotIn(self.NEW_SECRET, row[1])
        # The confirmation code was consumed during enrollment and cannot sign in.
        self.password_step(5)
        self.assertEqual(self.mfa_step(self.new_code()).status_code, 401)

    def test_failed_confirmation_stores_nothing(self):
        self.unenroll()
        wrong = '000000' if self.new_code() != '000000' else '111111'
        with patch('mfa_enrollment.generate_secret', return_value=self.NEW_SECRET), \
                patch('builtins.input', return_value=wrong) as prompt, self.assertRaises(SystemExit):
            self.run_cli('mfa-enroll', '--user-id', '5')
        self.assertEqual(prompt.call_count, 3)
        self.assertIsNone(self.credential())

    def test_enrollment_rejects_wrong_role_unknown_user_and_reenrollment(self):
        before = self.credential(2)
        for uid in ('3', '1', '999', '2'):
            with self.subTest(uid=uid), patch('builtins.input', side_effect=AssertionError), \
                    self.assertRaises(SystemExit):
                self.run_cli('mfa-enroll', '--user-id', uid)
        self.assertIsNone(self.credential(3))
        self.assertIsNone(self.credential(1))
        self.assertEqual(self.credential(2), before)

    def test_reset_revokes_sessions_and_requires_reenrollment(self):
        self.login(2)
        self.run_cli('mfa-reset', '--user-id', '2')
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 401)
        self.assertIsNone(self.credential(2))
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT success FROM audit_logs WHERE action = 'MFA_RESET'").fetchone(), (1,))
        self.client = app.test_client()
        self.assertEqual(self.password_step(2).status_code, 403)

    def test_status_lists_enrollment_without_secrets(self):
        self.unenroll()
        output = self.run_cli('mfa-status')
        self.assertRegex(output, r'user2@example\.test.*enrolled')
        self.assertRegex(output, r'user5@example\.test.*NOT enrolled')
        for secret in FACULTY_SECRETS.values():
            self.assertNotIn(secret, output)

    def test_qr_file_exists_only_during_enrollment(self):
        self.unenroll()
        path = Path(self.temp.name) / 'enroll.png'

        def confirm(prompt):
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG'))
            return self.new_code()

        with patch('mfa_enrollment.generate_secret', return_value=self.NEW_SECRET), \
                patch('builtins.input', side_effect=confirm):
            self.run_cli('mfa-enroll', '--user-id', '5', '--qr-file', str(path))
        self.assertFalse(path.exists())
        self.assertIsNotNone(self.credential())

    def test_qr_file_deleted_when_enrollment_is_interrupted(self):
        self.unenroll()
        path = Path(self.temp.name) / 'interrupted.png'

        def interrupt(prompt):
            self.assertTrue(path.exists())
            raise KeyboardInterrupt

        with patch('mfa_enrollment.generate_secret', return_value=self.NEW_SECRET), \
                patch('builtins.input', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_cli('mfa-enroll', '--user-id', '5', '--qr-file', str(path))
        self.assertFalse(path.exists())
        self.assertIsNone(self.credential())

    def test_qr_file_deleted_when_display_fails_after_creation(self):
        self.unenroll()
        path = Path(self.temp.name) / 'display-error.png'
        with patch('mfa_enrollment.generate_secret', return_value=self.NEW_SECRET), \
                patch('mfa_enrollment.write_qr_image', side_effect=UnicodeEncodeError('ascii', '', 0, 1, 'test')), \
                patch('builtins.input', side_effect=AssertionError), self.assertRaises(UnicodeEncodeError):
            self.run_cli('mfa-enroll', '--user-id', '5', '--qr-file', str(path))
        self.assertFalse(path.exists())
        self.assertIsNone(self.credential())

    def test_qr_file_never_overwrites_existing_file(self):
        self.unenroll()
        path = Path(self.temp.name) / 'existing.png'
        path.write_bytes(b'keep me')
        with patch('builtins.input', side_effect=AssertionError), self.assertRaises(SystemExit):
            self.run_cli('mfa-enroll', '--user-id', '5', '--qr-file', str(path))
        self.assertEqual(path.read_bytes(), b'keep me')
        self.assertIsNone(self.credential())


if __name__ == '__main__':
    unittest.main(verbosity=2)
