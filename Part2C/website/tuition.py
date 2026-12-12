"""Encrypt tuition balances on write and decrypt only after record authorization."""
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from flask import Blueprint, abort, g, jsonify, redirect, render_template, request, url_for

from audit_logger import log_event
from finance_key import key_path
from security_c import connect_db, deny, roles_required

bp = Blueprint("tuition", __name__)
UNAVAILABLE = "The tuition statement is temporarily unavailable."


class StatementUnavailable(Exception):
    """The configured key or the authenticated record could not be used."""


def init_tuition_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS student_finance (
            student_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            balance_sealed BLOB NOT NULL
                CHECK (typeof(balance_sealed) = 'blob' AND length(balance_sealed) = 36)
        )
    """)


def cipher():
    try:
        key = key_path().read_bytes()
        if len(key) != 32:
            raise ValueError
        return AESGCM(key)
    except (OSError, ValueError):
        raise StatementUnavailable from None


def context(student_id):
    # Changing either the record owner or the field context invalidates the GCM tag.
    return f"sis:student_finance:balance_usd:v1:{student_id}".encode("ascii")


def parse_cents(value):
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", value):
        abort(400, description="Enter a nonnegative USD amount with up to two decimal places.")
    dollars, _, fraction = value.partition(".")
    return int(dollars) * 100 + int(fraction.ljust(2, "0"))


def open_balance(aes, student_id, sealed):
    try:
        if not isinstance(sealed, bytes) or len(sealed) != 36:
            raise ValueError
        clear = aes.decrypt(sealed[:12], sealed[12:], context(student_id))
        return int.from_bytes(clear, "big")
    except (InvalidTag, ValueError):
        raise StatementUnavailable from None


def store_balance(conn, student_id, cents):
    aes = cipher()
    previous = conn.execute("SELECT balance_sealed FROM student_finance WHERE student_id = ?",
                            (student_id,)).fetchone()
    if previous:
        # Do not overwrite an unreadable record after a key/configuration mistake.
        open_balance(aes, student_id, previous[0])
    nonce = os.urandom(12)
    sealed = nonce + aes.encrypt(nonce, cents.to_bytes(8, "big"), context(student_id))
    conn.execute("""
        INSERT INTO student_finance (student_id, balance_sealed) VALUES (?, ?)
        ON CONFLICT(student_id) DO UPDATE SET balance_sealed = excluded.balance_sealed
    """, (student_id, sealed))


def check_student(conn, student_id):
    if student_id > 2**63 - 1 or not conn.execute(
        "SELECT 1 FROM users WHERE id = ? AND role = 'student'", (student_id,)
    ).fetchone():
        abort(404)


def read_statement(student_id):
    if g.user["role"] == "student" and g.user["id"] != student_id:
        deny(403, "This statement is restricted to its owner and administrators.")
    with connect_db() as conn:
        check_student(conn, student_id)
        row = conn.execute("SELECT balance_sealed FROM student_finance WHERE student_id = ?",
                           (student_id,)).fetchone()
    if row is None:
        return None
    cents = open_balance(cipher(), student_id, row[0])
    return f"{cents // 100}.{cents % 100:02d}"


@bp.get("/tuition/<int:student_id>")
@roles_required("student", "admin")
def statement(student_id):
    return render_template("tuition.html", balance=read_statement(student_id), student_id=student_id)


@bp.get("/api/tuition/<int:student_id>")
@roles_required("student", "admin")
def api_statement(student_id):
    balance = read_statement(student_id)
    if balance is None:
        return jsonify(error="No statement on file."), 404
    return jsonify(balance_usd=balance)


@bp.post("/tuition/<int:student_id>")
@roles_required("admin")
def update_statement(student_id):
    cents = parse_cents(request.form.get("balance_usd", ""))
    with connect_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        check_student(conn, student_id)
        store_balance(conn, student_id, cents)
    log_event(g.user["id"], "TUITION_UPDATED", True)
    return redirect(url_for(".statement", student_id=student_id), code=303)


@bp.errorhandler(StatementUnavailable)
def unavailable(error):
    log_event(g.user["id"], "TUITION_UNAVAILABLE", False)
    if request.endpoint == "tuition.api_statement":
        return jsonify(error=UNAVAILABLE), 503
    return UNAVAILABLE, 503
