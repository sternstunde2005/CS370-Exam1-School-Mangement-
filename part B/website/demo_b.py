"""Run the live checks without exposing cookie values or changing school.db."""
import unittest
from test_authentication import AuthenticationTests
from test_sessions import SessionChecks

cases = [
    (AuthenticationTests, 'login_rotates_session_and_csrf', 'New session ID after login'),
    (SessionChecks, 'activity_extends_idle_only', 'Activity resets idle time only'),
    (SessionChecks, 'idle_boundary', 'Idle timeout          HTTP 401'),
    (AuthenticationTests, 'logout_revokes_copied_cookie', 'Reuse after logout    HTTP 401'),
    (SessionChecks, 'student_role', 'Student on faculty    HTTP 403'),
    (SessionChecks, 'cookie_flags', 'HttpOnly, Lax, Secure mode'),
]
if __name__ == '__main__':
    print('Part B   Flask + SQLite   |   Test clock')
    for case, name, label in cases:
        suite = unittest.TestSuite([case('test_' + name)])
        result = unittest.TestResult()
        suite.run(result)
        if not result.wasSuccessful() or result.testsRun != 1 or result.skipped:
            raise SystemExit('FAIL  ' + label + '  (run unittest -v for details)')
        print('PASS  ' + label, flush=True)
