"""Seed fictional local accounts and balances in a new database."""
import argparse
from contextlib import closing
from getpass import getpass
import os
from pathlib import Path
import sqlite3
import tempfile

from app import app, hash_password, init_db
from tuition import StatementUnavailable, cipher, store_balance


def seed_demo(path, password):
    path = Path(path).resolve()
    if path.exists():
        raise FileExistsError
    cipher()  # Check key access before creating the demo database.
    accounts = [(1, "Demo Admin", "admin"), (2, "Faculty One", "faculty"),
                (3, "Student One", "student"), (4, "Student Two", "student"),
                (5, "Faculty Two", "faculty")]
    original = app.config["DATABASE"]
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temp_db = Path(staging) / "demo.db"
        try:
            app.config["DATABASE"] = str(temp_db)
            init_db()
            with closing(sqlite3.connect(temp_db)) as conn, conn:
                for uid, name, role in accounts:
                    conn.execute("INSERT INTO users (id, name, email, password, role) VALUES (?, ?, ?, ?, ?)",
                                 (uid, name, f"{role}{uid}@example.test", hash_password(password), role))
                conn.executemany("INSERT INTO faculty_assignments VALUES (?, ?, ?, ?, ?)",
                                 [(2, 3, "Mathematics", "2024-2025", "1"), (5, 4, "Physics", "2024-2025", "1")])
                conn.executemany("""INSERT INTO grades (student_id, module_name, grade, teacher_name,
                    academic_year, semester) VALUES (?, ?, ?, ?, ?, ?)""",
                    [(3, "Mathematics", 15, "Faculty One", "2024-2025", "1"),
                     (3, "Private History", 11, "Other Teacher", "2024-2025", "1"),
                     (4, "Physics", 17, "Faculty Two", "2024-2025", "1")])
                store_balance(conn, 3, 127845)
                store_balance(conn, 4, 64920)
            # Both operations publish the complete database and fail if the name is taken.
            if os.name == "nt":
                os.rename(temp_db, path)
            else:
                os.link(temp_db, path)
        finally:
            app.config["DATABASE"] = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=app.config["DATABASE"])
    args = parser.parse_args()
    if Path(args.database).exists():
        parser.exit(1, "Database already exists. Its accounts and records were preserved.\n")
    password = getpass("Choose a local demo password (12 or more characters): ")
    if not 12 <= len(password) <= 1024 or password != getpass("Confirm demo password: "):
        parser.error("Choose matching passwords between 12 and 1024 characters.")
    try:
        seed_demo(args.database, password)
    except StatementUnavailable:
        parser.exit(1, "A valid external tuition key is required. Run finance_key.py or restore the original key.\n")
    except FileExistsError:
        parser.exit(1, "A database already exists at this location.\n")
    print("Created five fictional accounts. Use the password you chose for this demo.")
    print("admin1@example.test / faculty2@example.test / student3@example.test")
    print("student4@example.test / faculty5@example.test")


if __name__ == "__main__":
    main()
