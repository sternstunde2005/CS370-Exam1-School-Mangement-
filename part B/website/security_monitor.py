"""Part 2 E: audit-event-driven suspicious activity detection.

This module has no HTTP endpoint and does not modify authentication decisions.
Alerts are derived from the existing audit_logs table and stored in a separate
security_alerts table. It should be called in the same SQLite transaction that
writes an audit event, so a log and any corresponding alert commit together.
"""
from datetime import datetime, timedelta, timezone

# Explicitly chosen demo policy: three failures/denials within 10 minutes.
WINDOW_MINUTES = 10
THRESHOLD = 3
RULES = {
    'LOGIN': 'REPEATED_FAILED_LOGIN',
    'UNAUTHORIZED_ACCESS': 'REPEATED_UNAUTHORIZED_ACCESS',
}


def initialize_alerts(conn):
    """Idempotently create the alert table and query index."""
    conn.execute('''CREATE TABLE IF NOT EXISTS security_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        alert_type TEXT NOT NULL,
        user_id TEXT NOT NULL,
        event_count INTEGER NOT NULL,
        window_minutes INTEGER NOT NULL,
        first_event_id INTEGER NOT NULL,
        latest_event_id INTEGER NOT NULL,
        summary TEXT NOT NULL
    )''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_audit_monitor
        ON audit_logs(action, success, user_id, timestamp)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_security_alerts
        ON security_alerts(alert_type, user_id, timestamp)''')


def detect_after_event(conn, event_id, timestamp, user_id, action, success):
    """Check one newly written event. Never include free-text details in alerts.

    A given user and rule triggers one alert per rolling ten-minute window,
    rather than spamming an alert on every subsequent failure.
    Anonymous/empty identifiers are ignored to avoid merging unrelated users.
    """
    if bool(success) or action not in RULES or user_id is None or not str(user_id).strip():
        return None
    user_id = str(user_id)
    moment = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        raise ValueError('Audit timestamps must carry a timezone')
    moment = moment.astimezone(timezone.utc)
    start = (moment - timedelta(minutes=WINDOW_MINUTES)).isoformat()
    kind = RULES[action]
    initialize_alerts(conn)
    # SQLite ordering is reliable because log_event writes UTC ISO 8601 timestamps.
    matching = conn.execute('''SELECT id FROM audit_logs
        WHERE user_id = ? AND action = ? AND success = 0
          AND timestamp >= ? AND timestamp <= ? AND id <= ?
        ORDER BY id''', (user_id, action, start, timestamp, event_id)).fetchall()
    if len(matching) < THRESHOLD:
        return None
    recent = conn.execute('''SELECT id FROM security_alerts
        WHERE alert_type = ? AND user_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY id DESC LIMIT 1''', (kind, user_id, start, timestamp)).fetchone()
    if recent:
        return None
    summary = ('Repeated unsuccessful login attempts' if action == 'LOGIN'
               else 'Repeated denied access attempts')
    cur = conn.execute('''INSERT INTO security_alerts
        (timestamp, alert_type, user_id, event_count, window_minutes,
         first_event_id, latest_event_id, summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (timestamp, kind, user_id, len(matching), WINDOW_MINUTES,
         matching[0][0], event_id, summary))
    return cur.lastrowid


def get_incident_timeline(db_path, alert_id):
    """Read an alert and contributing audit events, without credentials."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        alert = conn.execute('SELECT * FROM security_alerts WHERE id = ?', (alert_id,)).fetchone()
        if not alert:
            return None
        event_action = ('LOGIN' if alert['alert_type'] == 'REPEATED_FAILED_LOGIN'
                        else 'UNAUTHORIZED_ACCESS')
        start = (datetime.fromisoformat(alert['timestamp']) -
                 timedelta(minutes=alert['window_minutes'])).isoformat()
        events = conn.execute('''SELECT id,timestamp,user_id,action,success
            FROM audit_logs WHERE user_id = ? AND action = ? AND success = 0
            AND timestamp >= ? AND timestamp <= ? AND id <= ? ORDER BY id''',
            (alert['user_id'], event_action, start,
             alert['timestamp'], alert['latest_event_id'])).fetchall()
        return dict(alert), [dict(e) for e in events]
