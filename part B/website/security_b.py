"""Part B: Argon2id, persistent login throttling, revocable sessions.

Part 2-A: roles in MFA_REQUIRED_ROLES get no session from the password alone;
security_mfa finishes their login and marks the session mfa_verified.
"""
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError, InvalidHashError
from flask import current_app, request, session

PH = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4, type=Type.ID)
DUMMY_HASH = PH.hash(secrets.token_urlsafe(32))


def hash_password(password):
    return PH.hash(password)


def verify_password(stored, password):
    try:
        return PH.verify(stored, password)
    except (VerificationError, InvalidHashError):
        return False


@contextmanager
def database():
    conn = sqlite3.connect(current_app.config['DATABASE'], timeout=15)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_auth_tables(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS login_limits (
        key TEXT PRIMARY KEY, failures INTEGER NOT NULL, until REAL NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
        password_hash TEXT NOT NULL, expires REAL NOT NULL,
        mfa_verified INTEGER NOT NULL DEFAULT 0)''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(auth_sessions)')}
    if 'idle_until' not in columns:
        # Older sessions have no reliable last activity time. Require a new login.
        conn.execute('ALTER TABLE auth_sessions ADD COLUMN idle_until REAL NOT NULL DEFAULT 0')
    if 'mfa_verified' not in columns:
        # Sessions created before MFA existed stay unverified, so faculty must sign in again.
        conn.execute('ALTER TABLE auth_sessions ADD COLUMN mfa_verified INTEGER NOT NULL DEFAULT 0')


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def start_session(conn, user, mfa_verified=False):
    """Issue a new server-side session. user = (id, name, password_hash, role)."""
    now = time.time()
    conn.execute('DELETE FROM auth_sessions WHERE expires <= ? OR idle_until <= ?', (now, now))
    token = secrets.token_urlsafe(32)
    conn.execute('''INSERT INTO auth_sessions (token_hash, user_id, password_hash, expires, mfa_verified, idle_until)
        VALUES (?, ?, ?, ?, ?, ?)''', (digest(token), user[0], user[2],
                                    now + current_app.config['AUTH_SESSION_SECONDS'],
                                    int(bool(mfa_verified)), now + current_app.config['IDLE_SECONDS']))
    session.clear()
    session.permanent = True
    session.update(user_id=user[0], role=user[3], name=user[1], auth_token=token)


def revoke_session():
    token = session.get('auth_token')
    if isinstance(token, str):
        with database() as conn:
            conn.execute('DELETE FROM auth_sessions WHERE token_hash = ?', (digest(token),))
    session.clear()


def authenticate(username, password):
    """Reserve failures under an SQLite write lock, shared across workers/restarts.

    Five failures per account or 30 per source address within 15 minutes.
    Address comes from the socket, never a client-supplied forwarded header.
    Returns (user, locked); user = (id, name, current password hash, role).
    Roles that require MFA receive no session here (see security_mfa).
    """
    now = time.time()
    window = current_app.config['AUTH_LOCK_SECONDS']
    account_key = 'account:' + digest(username)
    ip_key = 'ip:' + digest(request.remote_addr or 'unknown')
    keys = [(account_key, current_app.config['AUTH_ACCOUNT_LIMIT']),
            (ip_key, current_app.config['AUTH_IP_LIMIT'])]
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM login_limits WHERE until <= ?', (now,))
        conn.execute('DELETE FROM auth_sessions WHERE expires <= ?', (now,))
        for key, limit in keys:
            state = conn.execute('SELECT failures FROM login_limits WHERE key = ?', (key,)).fetchone()
            if state and state[0] >= limit:
                return None, True
        user = conn.execute('SELECT id, name, password, role FROM users WHERE email = ?',
                            (username,)).fetchone()
        stored = user[2] if user else DUMMY_HASH
        legacy = bool(re.fullmatch(r'[0-9a-f]{64}', stored))
        valid = verify_password(DUMMY_HASH if legacy else stored, password)
        if legacy:
            valid = hmac.compare_digest(stored, digest(password))
        if user and valid and user[3] in {'student', 'faculty', 'admin'}:
            # Upgrade legacy SHA-256 only after proving knowledge of the password.
            if legacy or PH.check_needs_rehash(stored):
                stored = hash_password(password)
                conn.execute('UPDATE users SET password = ? WHERE id = ?', (stored, user[0]))
            conn.execute('DELETE FROM login_limits WHERE key = ?', (account_key,))
            # Do not reset IP failures by logging into an attacker's own account.
            old = session.get('auth_token')
            if isinstance(old, str):
                conn.execute('DELETE FROM auth_sessions WHERE token_hash = ?', (digest(old),))
            session.clear()
            verified = (user[0], user[1], stored, user[3])
            if user[3] not in current_app.config['MFA_REQUIRED_ROLES']:
                start_session(conn, verified)
            return verified, False
        locked = False
        for key, limit in keys:
            conn.execute('''INSERT INTO login_limits VALUES (?, 1, ?)
                ON CONFLICT(key) DO UPDATE SET failures = failures + 1''', (key, now + window))
            failures = conn.execute('SELECT failures FROM login_limits WHERE key = ?', (key,)).fetchone()[0]
            locked |= failures >= limit
        return None, locked


def install_auth(app):
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE') == '1',
                      PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
                      SESSION_REFRESH_EACH_REQUEST=False,
                      AUTH_SESSION_SECONDS=1800, AUTH_ACCOUNT_LIMIT=5,
                      AUTH_IP_LIMIT=30, AUTH_LOCK_SECONDS=900,
                      MAX_CONTENT_LENGTH=1024 * 1024)

    app.config['IDLE_SECONDS'] = int(os.environ.get('SIS_IDLE_SECONDS', '600'))
    if not 1 <= app.config['IDLE_SECONDS'] <= app.config['AUTH_SESSION_SECONDS']:
        raise ValueError('SIS_IDLE_SECONDS must be between 1 and 1800.')

    # Must precede Part C's load_identity and role enforcement.
    @app.before_request
    def validate_session():
        if 'user_id' not in session:
            return
        token = session.get('auth_token')
        if not isinstance(token, str):
            session.clear()
            return
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = time.time()
            key = digest(token)
            row = conn.execute("""SELECT s.user_id, u.role, s.mfa_verified FROM auth_sessions s
                JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires > ?
                AND s.idle_until > ? AND s.password_hash = u.password""", (key, now, now)).fetchone()
            if (not row or row[0] != session.get('user_id') or
                    (row[1] in app.config['MFA_REQUIRED_ROLES'] and not row[2])):
                conn.execute('DELETE FROM auth_sessions WHERE token_hash = ?', (key,))
                session.clear()
                return
            if request.endpoint and request.endpoint != 'static':
                conn.execute("""UPDATE auth_sessions SET idle_until = min(expires, ?)
                                WHERE token_hash = ?""", (now + app.config['IDLE_SECONDS'], key))

    @app.after_request
    def prevent_cached_private_pages(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Pragma'] = 'no-cache'
        return response
