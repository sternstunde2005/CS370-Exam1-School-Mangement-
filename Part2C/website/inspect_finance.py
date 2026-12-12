"""Display the stored tuition envelopes without loading the encryption key."""
import argparse
import os
from pathlib import Path
import sqlite3
from contextlib import closing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true", help="Show the latest 12 events in the local demo audit table.")
    args = parser.parse_args()
    path = Path(os.environ.get("SIS_DATABASE") or Path(__file__).with_name("school.db")).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        if args.audit:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_logs'").fetchone():
                print("No audit events yet.")
                return
            print("timestamp | actor | event | success | details")
            for row in conn.execute("""SELECT timestamp, user_id, action, success, details FROM audit_logs
                                      ORDER BY id DESC LIMIT 12"""):
                print(" | ".join(str(value) if value is not None else "-" for value in row))
            return
        rows = conn.execute("""SELECT student_id, typeof(balance_sealed), length(balance_sealed),
                              hex(balance_sealed) FROM student_finance ORDER BY student_id""")
        print("student_id | storage | bytes | nonce + ciphertext + tag (hex)")
        for row in rows:
            print(" | ".join(map(str, row)))


if __name__ == "__main__":
    main()
