# Project Part 2 — A: Multi-Factor Authentication (TOTP)

Faculty accounts now sign in with two factors: the existing Argon2id password (something you know) plus a
6-digit time-based one-time password (TOTP, RFC 6238) from an authenticator app on a phone (something you
have). Students and administrators keep password-only sign-in, as the assignment requires MFA for at least
faculty accounts.

## Requirement mapping

| # | Requirement | Implementation | Evidence |
|---|---|---|---|
| 1 | Second factor for at least faculty | `MFA_REQUIRED_ROLES = {'faculty'}` (`security_mfa.install_mfa`). The password step for these roles creates only an MFA challenge. | `test_mfa.MfaLoginTests.test_password_alone_creates_challenge_but_no_session`, `test_students_and_admins_sign_in_without_mfa` |
| 2 | TOTP | RFC 6238 via `pyotp`: 160-bit Base32 secret, HMAC-SHA1, 6 digits, 30-second steps. Works with Microsoft Authenticator, Google Authenticator, Authy and similar apps. | `TotpPrimitiveTests.test_rfc6238_sha1_test_vectors` (official RFC test vectors) |
| 3 | Valid second factor before protected faculty functions | No session exists until `complete_challenge` accepts a code. The new session is stored with `mfa_verified = 1`. | `test_valid_code_completes_login_with_fresh_mfa_session` |
| 4 | Reject invalid or expired codes | Malformed input, wrong codes, codes outside ±1 step (expired or not yet valid), already-used codes and expired challenges are all rejected. Five bad codes lock MFA for 15 minutes. | `test_incorrect_code_...`, `test_expired_and_not_yet_valid_codes_rejected`, `test_replayed_code_rejected_on_next_login`, `test_malformed_codes_rejected`, `test_repeated_invalid_codes_lock_mfa`, `test_lock_lasts_full_window_from_the_locking_failure`, `test_expired_challenge_requires_password_again` |
| 5 | No bypass through URLs or API endpoints | All faculty pages and `/api/*` endpoints use the existing server-side role checks, which need an authenticated session. Faculty sessions without `mfa_verified` are discarded on every request. | `test_protected_faculty_functions_blocked_before_mfa`, `test_faculty_session_without_mfa_flag_is_rejected`, `test_forged_faculty_cookie_rejected`, `test_mfa_endpoint_without_password_step_or_with_forged_challenge`, `test_used_challenge_cookie_cannot_be_replayed`, `test_student_session_promoted_to_faculty_must_reauthenticate`, `test_other_faculty_code_does_not_satisfy_challenge`, `test_role_change_between_steps_voids_challenge`, `SessionMigrationTests` |
| 6 | Secure enrollment mechanism | Local administrator CLI only (`manage_access.py mfa-enroll`). It runs at the server console with the faculty member present. The secret is shown once and is stored only after the phone produces a valid confirmation code. | `MfaEnrollmentCliTests` (9 tests) |

## Sign-in flow

```
Browser                         Flask app                                SQLite
  | POST /login (email, pw) ---> authenticate(): Argon2id + throttling
  |                              role = faculty -> begin_challenge() ---> mfa_challenges (hash of token,
  |                              (no auth_sessions row, no user_id)       user, password hash, +5 min)
  | <--- 302 /login/mfa          cookie: {mfa_challenge: <random token>}
  |
  | GET /faculty_dashboard  ---> no user_id in session -> 401 (blocked before MFA)
  |
  | POST /login/mfa (code)  ---> complete_challenge(): lock check, TOTP check,
  |                              replay check, consume challenge -------> auth_sessions (mfa_verified=1)
  | <--- 302 /faculty_dashboard  new session cookie {user_id, auth_token}
```

Key properties:

* **No partial session.** After the password step the browser holds only a random challenge token. It
  contains no `user_id`, so `security_c.load_identity` leaves `g.user = None`. Every role-protected route
  (`/faculty_dashboard` GET and POST, `/api/student_records/<id>`, admin routes and exports) answers
  **401**.
* **Server-side state.** The challenge, its expiry and the failure counter live in the database, not in the
  cookie. Replaying an old cookie cannot reset the attempt counter or revive a used challenge.
* **Defense in depth.** `security_b.validate_session` rejects any faculty session row whose
  `mfa_verified` flag is 0. This covers sessions created before the upgrade, a student promoted to
  faculty while signed in, and any future code path that starts a session incorrectly.
* **Session rotation.** A successful code consumes the challenge and issues a brand-new session token and
  CSRF token (`security_b.start_session`).
* **Binding.** The challenge stores the password hash that was verified. If the password changes, or the
  account stops being faculty, before the code is entered, the challenge is void.

## Code verification rules (`security_mfa.match_code`, `complete_challenge`)

| Rule | Value |
|---|---|
| Format | exactly 6 ASCII digits (spaces ignored; full-width digits, letters and input longer than 32 characters are rejected) |
| Time step | 30 seconds |
| Accepted window | current step ±1 (allows about 30 s of clock drift). Older codes are rejected as **expired**. |
| Replay | each step is accepted at most once per account (`mfa_credentials.last_used_step`). The enrollment confirmation code is also consumed. |
| Challenge lifetime | 5 minutes, then the password must be entered again |
| Brute force | 5 invalid codes per account within 15 minutes → MFA locked for that account (`login_limits` key `mfa:<user id>`) for 15 minutes from the failure that triggered the lock. The challenge is destroyed, and even a correct code is refused until the lock expires. Combined with the existing password throttling (5 per account, 30 per IP). |
| Comparison | `hmac.compare_digest` over every step in the window (constant-time) |
| Concurrency | verification runs in a `BEGIN IMMEDIATE` transaction, so two simultaneous submissions of one code cannot both succeed |

## Enrollment (secure provisioning)

Enrollment is deliberately **not** a web feature. A stolen password therefore cannot be used to register
an attacker's phone. The trusted local CLI follows these steps:

1. The administrator runs `manage_access.py mfa-enroll --user-id <id>` on the server, with the faculty
   member present to confirm identity in person.
2. The CLI refuses unknown accounts, non-faculty accounts and accounts already enrolled. Replacing a device
   requires an explicit `mfa-reset` first.
3. A fresh 160-bit secret is generated on the server. It is shown once as a QR code in the terminal and as
   a grouped manual-entry key. It is never sent over the network or printed to logs.
4. Optionally, `--qr-file new.png` also writes the QR as an image, for terminals that cannot draw it. The
   CLI refuses to overwrite an existing file and deletes the image as soon as enrollment ends, whether it
   succeeds, fails, hits an error or is interrupted with Ctrl+C.
5. The faculty member scans the code and types the 6-digit code the app now shows. The secret is stored
   only if this code is valid (3 attempts). Otherwise nothing is stored.
6. Enrollment and reset sign the account out everywhere and are recorded in the audit log
   (`MFA_ENROLLED`, `MFA_RESET`).

`mfa-reset --user-id <id>` (lost or replaced phone) removes the secret, revokes all sessions and pending
challenges, and clears the MFA lock. `mfa-status` lists faculty enrollment without showing secrets.

A faculty account that is not enrolled **cannot sign in**. After a correct password it receives HTTP 403
with "not enrolled — contact the administrator", and the event `MFA_NOT_ENROLLED` is logged.

## Audit events

| Action | When | success |
|---|---|---|
| `MFA_CHALLENGE` | correct password, code now required | 1 |
| `MFA_VERIFY` | invalid or expired code, or a submission without a valid challenge (expired, cancelled, already used or forged) | 0 |
| `MFA_LOCKED` | lock triggered or still active | 0 |
| `MFA_NOT_ENROLLED` | faculty password correct but no authenticator enrolled | 0 |
| `LOGIN` | sign-in completed (`faculty login successful (first factor + TOTP)`) | 1 |
| `MFA_ENROLLED` / `MFA_RESET` | local administrator CLI | 1 |

Codes, secrets, session tokens and passwords are never logged. `test_mfa_events_audited_without_codes_or_secrets`
verifies this.

## Setup and demonstration

All commands run in a terminal opened in the `part B` folder, with the virtual environment from `REMADE.md`
activated. On Windows use `.venv\Scripts\python.exe` instead of `python` if the environment is not activated.

```bash
python -m pip install -r website/requirements.txt     # adds pyotp and qrcode[pil]
python website/setup_demo.py                           # only if website/school.db does not exist yet
python website/manage_access.py mfa-status
python website/manage_access.py mfa-enroll --user-id 2 --qr-file faculty2-qr.png
python website/run.py
```

`mfa-enroll` shows a QR code and a manual key once and then waits. Open `faculty2-qr.png` (or scan the
terminal QR) with an authenticator app such as Microsoft Authenticator or Google Authenticator. Type the
6-digit code the app shows. The secret is stored only if that code is valid, and the PNG is deleted
automatically. On Windows consoles with CJK fonts the terminal QR may look distorted, so use the PNG or the
manual key instead. The server and the phone must both have automatically synchronized clocks. Never commit
or share the QR image or the key.

Existing databases are upgraded automatically on start: the MFA tables are created, and any faculty session
created before MFA is no longer accepted. Faculty accounts that are not enrolled cannot sign in.

Demonstration script (matches the assignment's four bullets):

1. **MFA verification.** Open the URL printed by `run.py` (normally http://127.0.0.1:5000). Sign in as
   `faculty2@example.test` / `DemoPass123!`. The password leads to the *Two-Step Verification* page.
   Enter the code from the phone to reach the Faculty Dashboard. `python website/inspect_auth.py` then
   lists `MFA_CHALLENGE` followed by `LOGIN` among the recent security events.
2. **Incorrect code.** Sign out and sign in again with the password. Enter `000000` (or an old code). The
   page shows "Invalid or expired authentication code" (HTTP 401) and logs `MFA_VERIFY` with success 0.
   Do not do this five times in a row, or MFA locks for 15 minutes. If it locks, run
   `python website/manage_access.py mfa-reset --user-id 2` and enroll again.
3. **Protected function before MFA.** At the verification page, before entering a code, open
   `/faculty_dashboard` and `/api/student_records/3` on the same host and port in the address bar. Both
   return **401 Unauthorized**. Optionally show an unenrolled faculty account (`faculty5@example.test`):
   the correct password returns 403 "not enrolled".
4. **Why MFA helps** (see the next section).

Automated evidence: `python verify.py` (in `part B`) runs the existing Part B/C/E tests plus the 41 MFA
tests in `website/test_mfa.py` (93 tests in total, all passing). Run only the MFA tests with
`python -m unittest test_mfa -v` from the `website` folder.

## How MFA reduces the risk of a compromised password

A password can leak through phishing, reuse on a breached site, shoulder-surfing or a keylogger. With
password-only sign-in, any of these gives an attacker full faculty access: reading student records and
changing grades and absences. With TOTP:

* The password alone produces only a 5-minute challenge with **no access** to any faculty page or API.
* The attacker would also need the faculty member's phone, or the secret that is on it. That secret never
  travels with the password, never appears on the web, and cannot be registered by the attacker because
  enrollment is offline and in person.
* Guessing is impractical. Only 3 of the 1,000,000 possible codes are valid at a time, and 5 wrong guesses
  lock MFA for 15 minutes. The chance of success per lockout window is about 5 × 3 / 10⁶ ≈ 0.0015%.
  A sustained attempt produces a steady stream of `MFA_LOCKED` events in the audit log.
* A code observed by the attacker (for example over the shoulder) expires within about a minute and
  cannot be replayed, even inside its window, because each step works only once.
* Failed attempts after a correct password (`MFA_VERIFY`, `MFA_LOCKED`) are a strong signal that the
  password is compromised. Administrators can see them in the audit log and reset the password.

## Limitations and trade-offs

* **Secret storage.** The TOTP secret is stored in plaintext in `mfa_credentials`, as decided for this
  part. Anyone who can read the database file could generate codes. Part C (AES-GCM field encryption
  with a key outside the database) is the planned mitigation.
* **Scope.** Administrators are not covered, as decided for this part. Their accounts are more powerful,
  so extending `MFA_REQUIRED_ROLES` to `{'faculty', 'admin'}` is a one-line change.
* **Availability.**
  * A lost phone requires an administrator reset. There are no self-service backup codes.
  * An attacker who already knows the password can deliberately lock MFA for 15 minutes. This is a
    denial of service, not a compromise.
  * TOTP relies on correct clocks on the server and the phone.
* **Real-time phishing.** TOTP does not stop a real-time phishing proxy that relays the code within its
  30–90 s lifetime. Phishing-resistant factors such as WebAuthn/passkeys would address this.

## Files

| File | Change |
|---|---|
| `website/security_mfa.py` | **new**: TOTP primitives, challenge lifecycle, lockout, replay protection, enrollment store |
| `website/mfa_enrollment.py` | **new**: `mfa-enroll`, `mfa-reset`, `mfa-status` CLI commands |
| `website/templates/mfa_verify.html` | **new**: second-step form (CSRF-protected, cancel button) |
| `website/test_mfa.py` | **new**: 41 tests (TOTP primitives, session migration, HTTP flow, bypass attempts, lockout, CLI) |
| `website/security_b.py` | `start_session`; no session from password alone for MFA roles; `mfa_verified` column (with migration) checked on every request |
| `website/app.py` | MFA branch in `/login`, new `/login/mfa`, logout cancels pending challenge, MFA tables in `init_db` |
| `website/manage_access.py` | registers MFA CLI commands |
| `website/templates/base.html` | error messages shown in red |
| `website/setup_demo.py`, `website/requirements.txt` | enrollment hint; `pyotp`, `qrcode[pil]` |
| `website/test_permissions.py`, `website/test_authentication.py` | test fixtures enroll synthetic (test-only) faculty secrets and complete the MFA step |
| `verify.py` | also runs `test_mfa.py` |
| `PART_A_MFA.md` | **new**: this document |
