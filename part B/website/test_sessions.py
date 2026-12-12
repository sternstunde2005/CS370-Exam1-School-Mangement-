"""Session checks on a fresh synthetic database per test."""
import unittest
from unittest.mock import patch

from app import app
import test_authentication as fixtures


class SessionChecks(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.AuthenticationTests()
        fixture.setUpClass()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.user = fixture
        self.client = fixture.client
        app.config.update(IDLE_SECONDS=600, SESSION_COOKIE_SECURE=False)
        self.assertEqual(fixture.login().status_code, 302)

    def test_idle_boundary(self):
        deadline = self.user.sql('SELECT idle_until FROM auth_sessions')[0][0]
        with patch('security_b.time.time', return_value=deadline):
            self.assertEqual(self.client.get('/student_dashboard').status_code, 401)
        self.assertEqual(self.user.sql('SELECT count(*) FROM auth_sessions'), [(0,)])

    def test_activity_extends_idle_only(self):
        idle, end = self.user.sql('SELECT idle_until, expires FROM auth_sessions')[0]
        for instant in [idle-1, idle+2, end-599, end-2]:
            with patch('security_b.time.time', return_value=instant):
                self.assertEqual(self.client.get('/student_dashboard').status_code, 200)
            self.assertEqual(self.user.sql('SELECT idle_until, expires FROM auth_sessions'),
                             [(min(end, instant+600), end)])
        with patch('security_b.time.time', return_value=end):
            self.assertEqual(self.client.get('/student_dashboard').status_code, 401)

    def test_cookie_flags(self):
        for secure in (False, True):
            app.config['SESSION_COOKIE_SECURE'] = secure
            cookie = self.client.get('/student_dashboard').headers['Set-Cookie']
            self.assertIn('HttpOnly', cookie)
            self.assertIn('SameSite=Lax', cookie)
            self.assertEqual('Secure' in cookie, secure)

    def test_student_role(self):
        self.assertEqual(self.client.get('/faculty_dashboard').status_code, 403)

if __name__ == '__main__':
    unittest.main(verbosity=2)
