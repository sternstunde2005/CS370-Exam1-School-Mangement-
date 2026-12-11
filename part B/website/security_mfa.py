"""Part 2-A: TOTP (RFC 6238) multi-factor authentication for faculty accounts.

Login becomes two steps for roles in MFA_REQUIRED_ROLES:
1. The password step (security_b.authenticate) creates only a short-lived,
   server-side MFA challenge. No authenticated session exists yet, so every
   protected page and API endpoint still answers 401.
2. A valid TOTP code consumes the challenge and starts a session that is marked
   mfa_verified; security_b.validate_session rejects faculty sessions without it.

Codes are accepted for the current 30-second step +/- one step (clock drift).
Each step is accepted at most once per account (replay protection), and five
invalid codes lock the second factor for the account's lock window.
"""
import hmac
import re
import secrets
import time

import pyotp
from flask import current_app, session

from security_b import database, digest, start_session

TOTP_INTERVAL = 30
CODE_PATTERN = re.compile(r'[0-9]{6}', re.ASCII)
MAX_CODE_INPUT = 32


def current_time():
    """The MFA clock; tests patch this to stay inside one TOTP step."""
    return time.time()


def install_mfa(app):
    app.config.update(MFA_REQUIRED_ROLES=frozenset({'faculty'}),
                      MFA_CHALLENGE_SECONDS=300,
                      MFA_ACCOUNT_LIMIT=5,
                      MFA_VALID_WINDOW=1,
                      MFA_ISSUER='CS370 School Management System')


def init_mfa_tables(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS mfa_credentials (
        user_id INTEGER PRIMARY KEY REFERENCES users(id),
        secret TEXT NOT NULL,
        last_used_step INTEGER NOT NULL DEFAULT 0,
        enrolled_at TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS mfa_challenges (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        password_hash TEXT NOT NULL,
        expires REAL NOT NULL)''')


# ---------------------------------------------------------------- TOTP primitives

def generate_secret():
    """A fresh 160-bit secret, Base32-encoded as authenticator apps expect."""
    return pyotp.random_base32(length=32)


def provisioning_uri(secret, account_name, issuer):
    return pyotp.TOTP(secret).provisioning_uri(name=account_name, issuer_name=issuer)


def normalize_code(code):
    if not isinstance(code, str) or len(code) > MAX_CODE_INPUT:
        return None
    compact = re.sub(r'\s', '', code)
    return compact if CODE_PATTERN.fullmatch(compact) else None


def match_code(secret, code, last_used_step, now, window=1):
    """Return the TOTP step that `code` proves, or None.

    Rejects malformed input, codes outside the drift window (expired or not yet
    valid) and steps at or before `last_used_step` (already used).
    """
    candidate = normalize_code(code)
    if candidate is None:
        return None
    totp = pyotp.TOTP(secret)
    current = int(now // TOTP_INTERVAL)
    matched = None
    # Compare every window step so timing does not reveal which step matched.
    for step in range(current - window, current + window + 1):
        if hmac.compare_digest(totp.generate_otp(step), candidate) and step > last_used_step:
            matched = step
    return matched


# ---------------------------------------------------------------- enrollment store

def is_enrolled(conn, user_id):
    return conn.execute('SELECT 1 FROM mfa_credentials WHERE user_id = ?', (user_id,)).fetchone() is not None


def revoke_user_access(conn, user_id):
    """Sign the account out everywhere: sessions and pending MFA challenges."""
    conn.execute('DELETE FROM auth_sessions WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM mfa_challenges WHERE user_id = ?', (user_id,))


def store_enrollment(conn, user_id, secret, confirmed_step, enrolled_at):
    # The confirmation code's step counts as used, so it cannot also sign in.
    conn.execute('''INSERT INTO mfa_credentials (user_id, secret, last_used_step, enrolled_at)
        VALUES (?, ?, ?, ?)''', (user_id, secret, confirmed_step, enrolled_at))
    revoke_user_access(conn, user_id)


def remove_enrollment(conn, user_id):
    removed = conn.execute('DELETE FROM mfa_credentials WHERE user_id = ?', (user_id,)).rowcount
    revoke_user_access(conn, user_id)
    conn.execute('DELETE FROM login_limits WHERE key = ?', (lock_key(user_id),))
    return removed == 1


# ---------------------------------------------------------------- login challenge

def requires_mfa(role):
    return role in current_app.config['MFA_REQUIRED_ROLES']


def lock_key(user_id):
    return f'mfa:{int(user_id)}'


def _is_locked(conn, user_id, now):
    row = conn.execute('SELECT failures FROM login_limits WHERE key = ? AND until > ?',
                       (lock_key(user_id), now)).fetchone()
    return row is not None and row[0] >= current_app.config['MFA_ACCOUNT_LIMIT']


def _record_failure(conn, user_id, now):
    """Count an invalid code. Returns True when this failure locks the second factor."""
    key = lock_key(user_id)
    window_end = now + current_app.config['AUTH_LOCK_SECONDS']
    # A counter whose window has passed starts over instead of carrying stale failures.
    conn.execute('''INSERT INTO login_limits VALUES (?, 1, ?)
        ON CONFLICT(key) DO UPDATE SET
            failures = CASE WHEN until <= ? THEN 1 ELSE failures + 1 END,
            until = CASE WHEN until <= ? THEN excluded.until ELSE until END''',
                 (key, window_end, now, now))
    failures = conn.execute('SELECT failures FROM login_limits WHERE key = ?', (key,)).fetchone()[0]
    locked = failures >= current_app.config['MFA_ACCOUNT_LIMIT']
    if locked:
        # The lock lasts a full window from the moment it trips, as the user is told.
        conn.execute('UPDATE login_limits SET until = ? WHERE key = ?', (window_end, key))
    return locked


def begin_challenge(user):
    """Called after the password was verified. user = (id, name, password_hash, role).

    Returns 'started', 'locked' or 'not_enrolled'. Only 'started' leaves state behind.
    """
    now = current_time()
    session.clear()
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM mfa_challenges WHERE expires <= ? OR user_id = ?', (now, user[0]))
        if _is_locked(conn, user[0], now):
            return 'locked'
        if not is_enrolled(conn, user[0]):
            return 'not_enrolled'
        token = secrets.token_urlsafe(32)
        conn.execute('INSERT INTO mfa_challenges VALUES (?, ?, ?, ?)',
                     (digest(token), user[0], user[2],
                      now + current_app.config['MFA_CHALLENGE_SECONDS']))
    session['mfa_challenge'] = token
    return 'started'


def _load_challenge(conn, now):
    token = session.get('mfa_challenge')
    if not isinstance(token, str):
        return None, None
    row = conn.execute('''SELECT u.id, u.name, u.password, u.role, c.password_hash
        FROM mfa_challenges c JOIN users u ON u.id = c.user_id
        WHERE c.token_hash = ? AND c.expires > ?''', (digest(token), now)).fetchone()
    # A password change or role change after step 1 voids the challenge.
    if row is None or not hmac.compare_digest(row[2], row[4]) or not requires_mfa(row[3]):
        return token, None
    return token, row[:4]


def pending_user():
    """User id of a still-valid challenge in this browser session, else None."""
    with database() as conn:
        _, user = _load_challenge(conn, current_time())
    return user[0] if user else None


def _discard(conn, token):
    if token:
        conn.execute('DELETE FROM mfa_challenges WHERE token_hash = ?', (digest(token),))
    session.pop('mfa_challenge', None)


def complete_challenge(code):
    """Verify the second factor. Returns (status, user) where status is one of
    'verified', 'invalid', 'locked' or 'missing' (no valid challenge: start over)."""
    now = current_time()
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM mfa_challenges WHERE expires <= ?', (now,))
        token, user = _load_challenge(conn, now)
        if user is None:
            _discard(conn, token)
            return 'missing', None
        if _is_locked(conn, user[0], now):
            _discard(conn, token)
            return 'locked', user
        credential = conn.execute('SELECT secret, last_used_step FROM mfa_credentials WHERE user_id = ?',
                                  (user[0],)).fetchone()
        if credential is None:
            _discard(conn, token)
            return 'missing', user
        step = match_code(credential[0], code, credential[1], now,
                          current_app.config['MFA_VALID_WINDOW'])
        if step is None:
            if _record_failure(conn, user[0], now):
                _discard(conn, token)
                return 'locked', user
            return 'invalid', user
        conn.execute('UPDATE mfa_credentials SET last_used_step = ? WHERE user_id = ?', (step, user[0]))
        conn.execute('DELETE FROM login_limits WHERE key = ?', (lock_key(user[0]),))
        _discard(conn, token)
        start_session(conn, user, mfa_verified=True)
        return 'verified', user


def discard_challenge():
    """Cancel a pending sign-in (used by logout)."""
    token = session.get('mfa_challenge')
    if isinstance(token, str):
        with database() as conn:
            _discard(conn, token)
    session.pop('mfa_challenge', None)
