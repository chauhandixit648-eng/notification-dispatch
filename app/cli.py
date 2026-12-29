"""python -m app.cli migrate
python -m app.cli create-key <name> <admin|sender>
"""
import argparse
import hashlib
import secrets
import sqlite3
import sys

from .db import connect, migrate, now_ms


def hash_key(key):
    # Keys are 256-bit random values, so a fast hash is sufficient (unlike passwords).
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(name, role):
    key = "nds_" + secrets.token_urlsafe(32)
    conn = connect()
    try:
        conn.execute("INSERT INTO api_clients (name, key_hash, role, created_at) VALUES (?, ?, ?, ?)",
                     (name, hash_key(key), role, now_ms()))
    finally:
        conn.close()
    return key


def main():
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    make = sub.add_parser("create-key")
    make.add_argument("name")
    make.add_argument("role", choices=["admin", "sender"])
    args = parser.parse_args()

    applied = migrate()
    if args.command == "migrate":
        print("applied:", ", ".join(applied) or "nothing (already up to date)")
        return
    try:
        print(create_key(args.name, args.role))
    except sqlite3.IntegrityError:
        sys.exit(f"a client named '{args.name}' already exists")
    print("Store this key now; it is not saved in readable form.", file=sys.stderr)


if __name__ == "__main__":
    main()
