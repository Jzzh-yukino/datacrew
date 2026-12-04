"""Bind or revoke a company's service-account API key without exposing it in arguments."""
from __future__ import annotations

import argparse
import asyncio
from getpass import getpass
from hashlib import sha256
from uuid import UUID

import asyncpg

from app.core.config import get_settings


async def bind_key(reader_role: str, account: str, key: str) -> UUID:
    digest = sha256(key.encode()).digest()
    conn = await asyncpg.connect(get_settings().pg_admin_dsn)
    try:
        async with conn.transaction():
            account_id = await conn.fetchval(
                """
                INSERT INTO iam.service_accounts(tenant_id, name)
                SELECT id, $2 FROM iam.tenants WHERE reader_role=$1
                ON CONFLICT (tenant_id, name) DO UPDATE SET name=EXCLUDED.name
                RETURNING id
                """,
                reader_role, account,
            )
            if account_id is None:
                raise ValueError("No company is registered for this reader role.")
            await conn.execute(
                """
                INSERT INTO iam.service_api_keys(key_digest, account_id)
                VALUES ($1, $2) ON CONFLICT (key_digest) DO NOTHING
                """,
                digest, account_id,
            )
            existing = await conn.fetchrow(
                "SELECT account_id, revoked_at FROM iam.service_api_keys WHERE key_digest=$1",
                digest,
            )
            if existing["account_id"] != account_id or existing["revoked_at"] is not None:
                raise ValueError("The API key is already assigned elsewhere or has been revoked.")
            return account_id
    finally:
        await conn.close()


async def revoke_key(reader_role: str, account: str, key: str) -> UUID:
    conn = await asyncpg.connect(get_settings().pg_admin_dsn)
    try:
        account_id = await conn.fetchval(
            """
            UPDATE iam.service_api_keys k SET revoked_at=COALESCE(k.revoked_at, now())
            FROM iam.service_accounts a
            JOIN iam.tenants t ON t.id=a.tenant_id
            WHERE k.account_id=a.id AND t.reader_role=$1 AND a.name=$2 AND k.key_digest=$3
            RETURNING a.id
            """,
            reader_role, account, sha256(key.encode()).digest(),
        )
    finally:
        await conn.close()
    if account_id is None:
        raise ValueError("The API key is not bound to that company and service account.")
    return account_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("bind", "revoke"))
    parser.add_argument("--reader-role", required=True)
    parser.add_argument("--account", required=True)
    args = parser.parse_args()
    account = args.account.strip()
    if not 0 < len(account) <= 128:
        parser.error("Enter a service account name between 1 and 128 characters.")
    key = getpass("API key: ")
    if not 0 < len(key) <= 512 or not key.isascii() or any(c.isspace() for c in key):
        parser.error("Enter an ASCII API key without whitespace.")
    if args.action == "bind" and key != getpass("Confirm API key: "):
        parser.error("API keys differ.")
    operation = bind_key if args.action == "bind" else revoke_key
    try:
        account_id = asyncio.run(operation(args.reader_role, account, key))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Operation complete for service account {account_id}.")


if __name__ == "__main__":
    main()
