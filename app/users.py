"""Manage dashboard logins for this container.

Lives in app/ rather than scripts/ because scripts/ isn't in the Docker image.
Run it inside the client's container, so it writes that client's database:

    docker compose exec app-onebodyldn python -m app.users add sarah --role client --name "Sarah"
    docker compose exec app-onebodyldn python -m app.users list
    docker compose exec app-onebodyldn python -m app.users reset sarah
    docker compose exec app-onebodyldn python -m app.users disable sarah
    docker compose exec app-onebodyldn python -m app.users enable sarah

The password is asked for interactively (never on the command line, where it
would land in shell history), or generated with --generate and printed once.
Add an admin for the agency first: once any user exists, the shared
APP_PASSWORD stops working.
"""
from __future__ import annotations

import argparse
import getpass
import secrets
import sys

from app import db
from app.auth import ROLES, hash_password


def _password(generate: bool) -> str:
    if generate:
        pw = secrets.token_urlsafe(12)
        print(f"Generated password (shown once): {pw}")
        return pw
    while True:
        pw = getpass.getpass("New password: ")
        if len(pw) < 10:
            print("Use at least 10 characters.")
            continue
        if pw != getpass.getpass("Again: "):
            print("They don't match.")
            continue
        return pw


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.users")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add")
    add.add_argument("username")
    add.add_argument("--role", choices=ROLES, required=True)
    add.add_argument("--name", default="")
    add.add_argument("--generate", action="store_true")
    reset = sub.add_parser("reset")
    reset.add_argument("username")
    reset.add_argument("--generate", action="store_true")
    for name in ("disable", "enable", "remove"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("list")
    args = ap.parse_args(argv)

    db.init_db()
    username = getattr(args, "username", "").strip().lower()
    with db.db_session() as conn:
        if args.cmd == "list":
            rows = conn.execute(
                "SELECT username, display_name, role, disabled, last_login_at FROM users ORDER BY role, username"
            ).fetchall()
            if not rows:
                print("No users yet: the shared APP_PASSWORD logs in as admin.")
            for r in rows:
                state = "disabled" if r["disabled"] else "active"
                print(f"{r['username']:<20} {r['role']:<7} {state:<9} {r['display_name'] or '':<20} last login: {r['last_login_at'] or 'never'}")
            return 0
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if args.cmd == "add":
            if row:
                print(f"{username} already exists.")
                return 1
            conn.execute(
                "INSERT INTO users (username, display_name, role, pw_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (username, args.name or None, args.role, hash_password(_password(args.generate)), db.now_iso()),
            )
            print(f"Added {username} ({args.role}).")
            return 0
        if not row:
            print(f"No user called {username}.")
            return 1
        if args.cmd == "reset":
            conn.execute(
                "UPDATE users SET pw_hash = ?, session_version = session_version + 1 WHERE id = ?",
                (hash_password(_password(args.generate)), row["id"]),
            )
            print(f"Password reset for {username}; their open sessions are signed out.")
        elif args.cmd == "disable":
            conn.execute("UPDATE users SET disabled = 1, session_version = session_version + 1 WHERE id = ?", (row["id"],))
            print(f"{username} disabled and signed out.")
        elif args.cmd == "enable":
            conn.execute("UPDATE users SET disabled = 0 WHERE id = ?", (row["id"],))
            print(f"{username} enabled.")
        elif args.cmd == "remove":
            conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
            print(f"{username} removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
