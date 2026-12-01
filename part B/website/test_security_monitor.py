"""Part E tests. Uses temporary SQLite databases, never the demo school.db."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import audit_logger
from security_monitor import get_incident_timeline, THRESHOLD, WINDOW_MINUTES


class SecurityMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = str(Path(self.temp.name) / 'test.db')
        p = patch.object(audit_logger, 'DB_PATH', self.db_path)
        p.start()
        self.addCleanup(p.stop)

    def event(self, actor='test@example.test', action='LOGIN', success=False, details=''):
        audit_logger.log_event(actor, action, success, details)

    def rows(self, query, args=()):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(query, args).fetchall()

    def count_alerts(self):
        return self.rows('SELECT count(*) FROM security_alerts')[0][0]

    def test_three_failed_logins_generate_one_alert(self):
        for _ in range(3):
            self.event()
        rows = self.rows('SELECT alert_type, user_id, event_count, window_minutes FROM security_alerts')
        self.assertEqual(rows, [('REPEATED_FAILED_LOGIN', 'test@example.test', 3, 10)])

    def test_three_denials_generate_one_alert(self):
        for _ in range(3):
            self.event('9', 'UNAUTHORIZED_ACCESS', False, 'GET /admin_dashboard: forbidden')
        self.assertEqual(self.rows('SELECT alert_type,user_id FROM security_alerts'),
                         [('REPEATED_UNAUTHORIZED_ACCESS','9')])

    def test_two_events_are_below_threshold(self):
        for _ in range(2):self.event()
        self.assertEqual(self.count_alerts(),0)

    def test_success_does_not_trigger_or_count(self):
        self.event(success=True)
        self.event()
        self.event()
        self.assertEqual(self.count_alerts(),0)

    def test_different_users_do_not_combine(self):
        self.event('one')
        self.event('two')
        self.event('one')
        self.event('two')
        self.assertEqual(self.count_alerts(),0)

    def test_different_actions_do_not_combine(self):
        self.event(action='LOGIN')
        self.event(action='UNAUTHORIZED_ACCESS')
        self.event(action='LOGIN')
        self.assertEqual(self.count_alerts(),0)

    def test_no_duplicate_alert_in_same_window(self):
        for _ in range(8):self.event()
        self.assertEqual(self.count_alerts(),1)

    def test_old_events_are_excluded(self):
        self.event()
        self.event()
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            old=(datetime.now(timezone.utc)-timedelta(minutes=12)).isoformat()
            conn.execute('UPDATE audit_logs SET timestamp = ?',(old,))
        self.event()
        self.assertEqual(self.count_alerts(),0)

    def test_old_alert_allows_new_window_alert(self):
        for _ in range(3):self.event()
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            old=(datetime.now(timezone.utc)-timedelta(minutes=12)).isoformat()
            conn.execute('UPDATE security_alerts SET timestamp = ?', (old,))
        for _ in range(3):self.event()
        self.assertEqual(self.count_alerts(),2)

    def test_anonymous_or_unrelated_events_do_not_alert(self):
        for _ in range(3):
            self.event(None)
            self.event('   ')
            self.event('9','STUDENT_REGISTERED',True)
        self.assertEqual(self.count_alerts(),0)

    def test_no_passwords_or_tokens_in_alert(self):
        sensitive='password=Secret123! session_token=not-for-logs'
        for _ in range(3):self.event(details=sensitive)
        fields=self.rows('SELECT timestamp,alert_type,user_id,event_count,window_minutes,first_event_id,latest_event_id,summary FROM security_alerts')
        self.assertNotIn('Secret123!',str(fields))
        self.assertNotIn('not-for-logs',str(fields))
        self.assertIn('REPEATED_FAILED_LOGIN',str(fields))

    def test_incident_timeline_returns_only_related_events(self):
        self.event('other')
        for _ in range(3):self.event('test@example.test')
        incident=get_incident_timeline(self.db_path,1)
        self.assertEqual(incident[0]['alert_type'],'REPEATED_FAILED_LOGIN')
        self.assertEqual(len(incident[1]),3)
        self.assertEqual({x['user_id'] for x in incident[1]}, {'test@example.test'})
        self.assertEqual([x['action'] for x in incident[1]], ['LOGIN']*3)

    def test_missing_incident_returns_none(self):
        self.event()
        self.event()
        self.event()
        self.assertIsNone(get_incident_timeline(self.db_path,999))

    def test_audit_log_schema_unchanged(self):
        self.event('u','LOGIN',True,'ok')
        cols=[x[1] for x in self.rows('PRAGMA table_info(audit_logs)')]
        self.assertEqual(cols,['id','timestamp','user_id','action','success','details'])
        self.assertEqual(self.rows('SELECT user_id,action,success,details FROM audit_logs'),[('u','LOGIN',1,'ok')])

if __name__ == '__main__':
    unittest.main(verbosity=2)
