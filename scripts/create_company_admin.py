"""Create the first administrator for a configured company's reader role."""
from __future__ import annotations

import argparse
import asyncio
from getpass import getpass

import asyncpg
from argon2 import PasswordHasher

from app.core.config import get_settings


async def create_admin(reader_role: str, email: str, password_hash: str) -> None:
    conn = await asyncpg.connect(get_settings().pg_admin_dsn)
    try:
        member_id = await conn.fetchval(
            """
            INSERT INTO iam.members(tenant_id, email, password_hash, role)
            SELECT id, $2, $3, 'admin' FROM iam.tenants WHERE reader_role=$1
            RETURNING id
            """,
            reader_role, email, password_hash,
        )
    finally:
        await conn.close()
    if member_id is None:
        raise SystemExit("No company is registered for this PostgreSQL reader role.")
    print(f"Created company administrator {member_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reader-role", default="datacrew_ro")
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    email = args.email.strip().lower()
    if len(email) > 254 or email.count("@") != 1 or not all(email.split("@")):
        parser.error("Enter a valid email address.")
    password = getpass("Password: ")
    if not 12 <= len(password) <= 1024:
        parser.error("Use a password between 12 and 1024 characters.")
    if password != getpass("Confirm password: "):
        parser.error("Passwords differ.")
    asyncio.run(create_admin(args.reader_role, email, PasswordHasher().hash(password)))


if __name__ == "__main__":
    main()
