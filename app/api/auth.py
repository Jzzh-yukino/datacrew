from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from typing import Annotated
from uuid import UUID

import asyncpg
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.infra.cache import token_bucket
from app.infra.db import admin_pool

router = APIRouter(prefix="/auth")
password_hasher = PasswordHasher()
_ISSUER = "datacrew"
_AUDIENCE = "datacrew-api"
_TOKEN_TTL = timedelta(minutes=15)
_MEMBER_FIELDS = """
    SELECT m.id, m.tenant_id, m.role, t.reader_role
    FROM iam.members m
    JOIN iam.tenants t ON t.id = m.tenant_id
"""


@dataclass(frozen=True)
class Member:
    id: UUID
    tenant_id: UUID
    role: str
    reader_role: str

    @property
    def scope(self) -> str:
        return f"member-{self.tenant_id.hex}-{self.id.hex}"

    def session_key(self, session_id: str) -> str:
        return f"{self.scope}:{session_id}"


@dataclass(frozen=True)
class ServiceAccount:
    id: UUID
    tenant_id: UUID
    reader_role: str
    development_only: bool

    @property
    def scope(self) -> str:
        return f"service-{self.tenant_id.hex}-{self.id.hex}"

    def session_key(self, session_id: str) -> str:
        return f"{self.scope}:{session_id}"


Principal = Member | ServiceAccount


class LoginRequest(BaseModel):
    email: str
    password: SecretStr


class InviteRequest(BaseModel):
    email: str


class AcceptInvitation(BaseModel):
    token: SecretStr
    password: SecretStr


def _jwt_secret() -> str:
    secret = get_settings().auth_jwt_secret.get_secret_value()
    if len(secret.encode()) < 32:
        raise HTTPException(status_code=503, detail="member login unavailable")
    return secret


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401, detail="invalid credentials", headers={"WWW-Authenticate": "Bearer"}
    )


@router.post("/login", response_model=None)
async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, str | int]:
    secret = _jwt_secret()
    email = body.email.strip().lower()
    password = body.password.get_secret_value()
    if not 0 < len(email) <= 254 or not 0 < len(password) <= 1024:
        raise _unauthorized()
    address = request.client.host if request.client else "unknown"
    if not await token_bucket(f"login:{address}", 20, 20):
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    row = await admin_pool().fetchrow(
        "SELECT id, password_hash FROM iam.members WHERE email=$1 AND active", email,
    )
    if row is None:
        raise _unauthorized()
    try:
        await run_in_threadpool(password_hasher.verify, row["password_hash"], password)
    except VerifyMismatchError as exc:
        raise _unauthorized() from exc
    now = datetime.now(UTC)
    token = jwt.encode(
        {"sub": str(row["id"]), "iss": _ISSUER, "aud": _AUDIENCE,
         "iat": now, "exp": now + _TOKEN_TTL},
        secret,
        algorithm="HS256",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"access_token": token, "token_type": "bearer", "expires_in": int(_TOKEN_TTL.seconds)}


async def require_member(authorization: str = Header(default="")) -> Member:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    try:
        claims = jwt.decode(
            token, _jwt_secret(), algorithms=["HS256"], issuer=_ISSUER, audience=_AUDIENCE,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
        member_id = UUID(claims["sub"])
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise _unauthorized() from exc
    row = await admin_pool().fetchrow(_MEMBER_FIELDS + "WHERE m.id=$1 AND m.active", member_id)
    if row is None:
        raise _unauthorized()
    return Member(**row)


MemberAuth = Annotated[Member, Depends(require_member)]


async def require_api_key(x_api_key: str = Header(default="")) -> ServiceAccount:
    if not x_api_key or len(x_api_key) > 512:
        raise HTTPException(status_code=401, detail="invalid api key")
    settings = get_settings()
    allow_demo = settings.app_env == "dev" and settings.dev_demo_api_key_enabled
    row = await admin_pool().fetchrow(
        """
        SELECT a.id, a.tenant_id, t.reader_role, k.development_only
        FROM iam.service_api_keys k
        JOIN iam.service_accounts a ON a.id=k.account_id
        JOIN iam.tenants t ON t.id=a.tenant_id
        WHERE k.key_digest=$1 AND k.revoked_at IS NULL AND a.active
          AND (NOT k.development_only OR $2)
        """,
        sha256(x_api_key.encode()).digest(), allow_demo,
    )
    if row is None:
        raise HTTPException(status_code=401, detail="invalid api key")
    return ServiceAccount(**row)


ServiceAuth = Annotated[ServiceAccount, Depends(require_api_key)]


async def require_principal(
    authorization: str = Header(default=""), x_api_key: str = Header(default=""),
) -> Principal:
    if authorization:
        return await require_member(authorization)
    return await require_api_key(x_api_key)


PrincipalAuth = Annotated[Principal, Depends(require_principal)]


def require_admin(member: MemberAuth) -> Member:
    if member.role != "admin":
        raise HTTPException(status_code=403, detail="company administrator required")
    return member


AdminAuth = Annotated[Member, Depends(require_admin)]


@router.get("/me")
async def me(member: MemberAuth) -> dict[str, str]:
    return {"member_id": str(member.id), "tenant_id": str(member.tenant_id), "role": member.role}


@router.get("/members")
async def list_members(admin: AdminAuth) -> list[dict]:
    rows = await admin_pool().fetch(
        "SELECT id, email, role, active FROM iam.members WHERE tenant_id=$1 ORDER BY email",
        admin.tenant_id,
    )
    return [dict(row) for row in rows]


@router.post("/invitations", status_code=201)
async def invite(body: InviteRequest, admin: AdminAuth, response: Response) -> dict[str, str]:
    email = body.email.strip().lower()
    if len(email) > 254 or email.count("@") != 1 or not all(email.split("@")):
        raise HTTPException(status_code=400, detail="invalid email")
    token = token_urlsafe(32)
    await admin_pool().execute(
        "INSERT INTO iam.invitations(token_digest, tenant_id, email) VALUES ($1, $2, $3)",
        sha256(token.encode()).digest(), admin.tenant_id, email,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"token": token}


@router.post("/invitations/accept", status_code=201)
async def accept_invitation(
    body: AcceptInvitation, request: Request,
) -> dict[str, str]:
    _jwt_secret()
    token = body.token.get_secret_value()
    password = body.password.get_secret_value()
    if len(token) != 43 or not 12 <= len(password) <= 1024:
        raise HTTPException(status_code=400, detail="invalid invitation or password")
    address = request.client.host if request.client else "unknown"
    if not await token_bucket(f"accept-invite:{address}", 10, 10):
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    key = sha256(token.encode()).digest()
    password_hash = await run_in_threadpool(password_hasher.hash, password)
    try:
        member_id = await admin_pool().fetchval(
            """
            WITH accepted AS (
                DELETE FROM iam.invitations WHERE token_digest=$1 AND expires_at > now()
                RETURNING tenant_id, email
            )
            INSERT INTO iam.members(tenant_id, email, password_hash, role)
            SELECT tenant_id, email, $2, 'analyst' FROM accepted
            RETURNING id
            """,
            key, password_hash,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="invitation unavailable") from exc
    if member_id is None:
        raise HTTPException(status_code=409, detail="invitation unavailable")
    return {"member_id": str(member_id)}


@router.delete("/members/{member_id}", status_code=204)
async def disable_analyst(member_id: UUID, admin: AdminAuth) -> Response:
    updated = await admin_pool().fetchval(
        """
        UPDATE iam.members SET active=false
        WHERE id=$1 AND tenant_id=$2 AND role='analyst'
        RETURNING id
        """,
        member_id, admin.tenant_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="member not found")
    return Response(status_code=204)
