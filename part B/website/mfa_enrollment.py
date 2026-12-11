"""Part 2-A: trusted local CLI commands for faculty MFA enrollment (never a web route).

Enrollment happens at the server console with the faculty member present, so the
administrator verifies identity in person. The secret is generated on the server,
shown once on this terminal (optionally also as a temporary QR image that is
deleted afterwards) and never travels over the network. It is stored only after
the faculty member proves the authenticator app produces a valid code.
"""
from datetime import datetime, timezone
from pathlib import Path
import sys

import qrcode

from audit_logger import log_event
from security_c import connect_db
import security_mfa
from security_mfa import (generate_secret, is_enrolled, match_code, provisioning_uri,
                          remove_enrollment, store_enrollment)

MFA_COMMANDS = frozenset({'mfa-enroll', 'mfa-reset', 'mfa-status'})
CONFIRM_ATTEMPTS = 3


def add_mfa_commands(commands):
    enroll_cmd = commands.add_parser('mfa-enroll', help='Enroll a faculty account in TOTP MFA (interactive).')
    enroll_cmd.add_argument('--user-id', type=int, required=True)
    enroll_cmd.add_argument('--qr-file', help='Also write the QR code to this NEW .png file. '
                                              'It is deleted automatically when enrollment ends.')
    reset_cmd = commands.add_parser('mfa-reset', help='Remove MFA (lost device) and sign the account out everywhere.')
    reset_cmd.add_argument('--user-id', type=int, required=True)
    commands.add_parser('mfa-status', help='List MFA enrollment for faculty accounts (no secrets).')


def run_mfa_command(app, parser, args):
    handlers = {'mfa-enroll': enroll, 'mfa-reset': reset, 'mfa-status': status}
    with app.app_context():
        handlers[args.command](app, parser, args)


def grouped(secret):
    return ' '.join(secret[i:i + 4] for i in range(0, len(secret), 4))


def enroll(app, parser, args):
    account = load_enrollable_account(app, parser, args.user_id)
    qr_path = Path(args.qr_file).resolve() if args.qr_file else None
    if qr_path is not None and qr_path.exists():
        parser.error('Refusing to overwrite an existing file; choose a new --qr-file path.')

    secret = generate_secret()
    uri = provisioning_uri(secret, account[1], app.config['MFA_ISSUER'])
    step = present_and_confirm(parser, account[1], uri, secret, qr_path)
    if step is None:
        parser.error('Confirmation failed; nothing was stored. Run mfa-enroll again.')

    with connect_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if is_enrolled(conn, account[0]):
            parser.error('Account was enrolled concurrently; nothing changed.')
        store_enrollment(conn, account[0], secret, step, datetime.now(timezone.utc).isoformat())
    log_event(account[0], 'MFA_ENROLLED', True, 'TOTP authenticator enrolled via local administrator CLI')
    print(f'MFA enrollment completed for {account[1]}. Sign-in now requires password + authenticator code.')


def load_enrollable_account(app, parser, user_id):
    with connect_db() as conn:
        account = conn.execute('SELECT id, email, role FROM users WHERE id = ?', (user_id,)).fetchone()
        if account is None:
            parser.error('User does not exist.')
        if account[2] not in app.config['MFA_REQUIRED_ROLES']:
            parser.error(f'Account {account[0]} has role {account[2]}; MFA enrollment is for faculty accounts.')
        if is_enrolled(conn, account[0]):
            parser.error('Account is already enrolled. Run mfa-reset first to replace the device.')
    return account


def present_and_confirm(parser, email, uri, secret, qr_path):
    """Show the provisioning data and return the confirmed TOTP step (or None).

    A QR image file, if requested, is deleted on every exit path once it exists,
    including errors and Ctrl+C, because it contains the secret.
    """
    created = False
    try:
        show_terminal_qr(email, uri, secret)
        if qr_path is not None:
            try:
                stream = qr_path.open('xb')
            except FileExistsError:
                parser.error('Refusing to overwrite an existing file; choose a new --qr-file path.')
            except OSError as error:
                print(f'Could not create the QR image ({error.strerror}); use the terminal QR or manual key.')
            else:
                created = True
                with stream:  # closed before any cleanup, so Windows can delete it
                    written = write_qr_image(stream, uri)
                if written:
                    print(f'  QR image: {qr_path} (deleted automatically when this step ends)')
        print('\nThis key is shown only now. Do not photograph, e-mail or store it anywhere else.')
        return confirm(secret)
    finally:
        if created:
            qr_path.unlink(missing_ok=True)
            print('Deleted the temporary QR image.')


def show_terminal_qr(email, uri, secret):
    print(f'\nEnrolling {email} in multi-factor authentication.')
    print('Scan this QR code with an authenticator app (Microsoft/Google Authenticator, Authy, ...):\n')
    qr = qrcode.QRCode(border=2)
    qr.add_data(uri)
    qr.make(fit=True)
    try:
        qr.print_ascii(out=sys.stdout, invert=True)
    except UnicodeEncodeError:
        print('(This terminal cannot draw the QR code; use --qr-file or the manual key below.)')
    print('\nCannot scan? Add the account manually (time-based, 6 digits, 30 seconds):')
    print(f'  Account: {email}')
    print(f'  Key:     {grouped(secret)}')


def write_qr_image(stream, uri):
    """Write the QR as PNG into an already-open file. Returns True on success."""
    try:
        qrcode.make(uri).save(stream)
    except OSError as error:
        print(f'Could not write the QR image ({error.strerror}); use the terminal QR or manual key.')
        return False
    return True


def confirm(secret):
    """Ask for a code from the new authenticator; return its TOTP step, or None."""
    for _ in range(CONFIRM_ATTEMPTS):
        code = input('Enter the 6-digit code now shown in the authenticator app: ')
        step = match_code(secret, code, 0, security_mfa.current_time())
        if step is not None:
            return step
        print('That code is not valid. Check that the phone clock is set automatically and try again.')
    return None


def reset(app, parser, args):
    with connect_db() as conn:
        if conn.execute('SELECT 1 FROM users WHERE id = ?', (args.user_id,)).fetchone() is None:
            parser.error('User does not exist.')
        removed = remove_enrollment(conn, args.user_id)
    detail = 'MFA enrollment removed' if removed else 'Account was not enrolled'
    log_event(args.user_id, 'MFA_RESET', True, f'{detail} by local administrator; sessions revoked')
    print(f'{detail}. All sessions of account {args.user_id} were signed out; run mfa-enroll to add a new device.')


def status(app, parser, args):
    roles = sorted(app.config['MFA_REQUIRED_ROLES'])
    placeholders = ', '.join('?' for _ in roles)
    with connect_db() as conn:
        rows = conn.execute(f'''SELECT u.id, u.email, u.role, m.enrolled_at FROM users u
            LEFT JOIN mfa_credentials m ON m.user_id = u.id
            WHERE u.role IN ({placeholders}) ORDER BY u.id''', roles).fetchall()
    print(f'Accounts that require MFA (roles: {", ".join(roles)}):')
    for uid, email, role, enrolled_at in rows:
        state = f'enrolled since {enrolled_at}' if enrolled_at else 'NOT enrolled (cannot sign in)'
        print(f'  {uid:>4}  {email:<32} {role:<8} {state}')
