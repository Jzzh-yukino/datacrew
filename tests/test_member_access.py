from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient

from app.agents.supervisor import close_checkpointer
from app.api.main import app
from app.application import ask_service
from app.core.config import get_settings
from app.infra.db import admin_pool


@pytest.fixture(scope="module")
def event_loop_policy():
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture
def jwt_config(monkeypatch):
    with monkeypatch.context() as config:
        config.setenv("AUTH_JWT_SECRET", "tests-" + uuid4().hex)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("jwt_config")
async def test_login_isolates_pending_analysis_between_members(db_pools, monkeypatch) -> None:
    monkeypatch.setattr(ask_service, "_graph", None)
    tenant = await admin_pool().fetchval(
        "SELECT id FROM iam.tenants WHERE reader_role = 'datacrew_ro'"
    )
    password = uuid4().hex
    password_hash = PasswordHasher().hash(password)
    emails = [f"{uuid4().hex}@example.test" for _ in range(2)]
    session = uuid4().hex
    await admin_pool().executemany(
        """
        INSERT INTO iam.members(tenant_id, email, password_hash, role)
        VALUES ($1, $2, $3, 'analyst')
        """,
        [(tenant, email, password_hash) for email in emails],
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = []
            for email in emails:
                login = await client.post(
                    "/auth/login", json={"email": email, "password": password},
                )
                assert login.status_code == 200
                headers.append({"Authorization": f"Bearer {login.json()['access_token']}"})
            question = {"session_id": session, "question": "上个月各渠道的销售额是多少"}
            ask = await client.post("/ask", json=question, headers=headers[0])
            assert ask.status_code == 200
            assert "event: clarification" in ask.text
            decision = {"session_id": session, "value": "实付销售额"}
            foreign = await client.post("/ask/resume", json=decision, headers=headers[1])
            assert foreign.status_code == 409
            own = await client.post("/ask/resume", json=decision, headers=headers[0])
            result = [
                json.loads(line[6:]) for line in own.text.splitlines() if line.startswith("data: ")
            ]
            assert any(event["event"] == "result" and event["rows"] for event in result)
            chart = next(event["chart_url"] for event in result if event["event"] == "result")
            assert (await client.get(chart, headers=headers[0])).status_code == 200
            assert (await client.get(chart, headers=headers[1])).status_code == 404
    finally:
        await close_checkpointer()
        await admin_pool().execute("DELETE FROM iam.members WHERE email = ANY($1::text[])", emails)


@pytest.mark.usefixtures("jwt_config")
async def test_company_admin_invites_and_disables_analyst(db_pools) -> None:
    tenant = await admin_pool().fetchval(
        "SELECT id FROM iam.tenants WHERE reader_role = 'datacrew_ro'"
    )
    emails = [f"{uuid4().hex}@example.test" for _ in range(2)]
    password = uuid4().hex
    await admin_pool().execute(
        """
        INSERT INTO iam.members(tenant_id, email, password_hash, role)
        VALUES ($1, $2, $3, 'admin')
        """,
        tenant, emails[0], PasswordHasher().hash(password),
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login = await client.post(
                "/auth/login", json={"email": emails[0], "password": password},
            )
            assert login.status_code == 200
            admin = {"Authorization": f"Bearer {login.json()['access_token']}"}
            invite = await client.post(
                "/auth/invitations", json={"email": emails[1]}, headers=admin,
            )
            assert invite.status_code == 201
            acceptance = {"token": invite.json()["token"], "password": password}
            joined = await client.post("/auth/invitations/accept", json=acceptance)
            assert joined.status_code == 201
            replay = await client.post("/auth/invitations/accept", json=acceptance)
            assert replay.status_code == 409
            login = await client.post(
                "/auth/login", json={"email": emails[1], "password": password},
            )
            assert login.status_code == 200
            analyst = {"Authorization": f"Bearer {login.json()['access_token']}"}
            assert (await client.post(
                "/auth/invitations", json={"email": emails[1]}, headers=analyst,
            )).status_code == 403
            member_url = f"/auth/members/{joined.json()['member_id']}"
            assert (await client.delete(member_url, headers=admin)).status_code == 204
            assert (await client.get("/auth/me", headers=analyst)).status_code == 401
    finally:
        await admin_pool().execute("DELETE FROM iam.invitations WHERE email=$1", emails[1])
        await admin_pool().execute("DELETE FROM iam.members WHERE email = ANY($1::text[])", emails)


@pytest.mark.usefixtures("jwt_config")
async def test_member_exports_the_selected_analysis_once(db_pools, monkeypatch) -> None:
    monkeypatch.setattr(ask_service, "_graph", None)
    monkeypatch.setattr(get_settings(), "llm_mode", "mock")
    monkeypatch.setattr(get_settings(), "sql_row_limit", 1)
    tenant = await admin_pool().fetchval(
        "SELECT id FROM iam.tenants WHERE reader_role = 'datacrew_ro'"
    )
    password = uuid4().hex
    password_hash = PasswordHasher().hash(password)
    emails = [f"{uuid4().hex}@example.test" for _ in range(2)]
    channel = f"<{uuid4().hex[:10]}>"
    session = uuid4().hex
    await admin_pool().executemany(
        """
        INSERT INTO iam.members(tenant_id, email, password_hash, role)
        VALUES ($1, $2, $3, 'analyst')
        """,
        [(tenant, email, password_hash) for email in emails],
    )
    await admin_pool().execute(
        """
        INSERT INTO biz.orders(user_id, channel, gmv_amount, pay_amount, order_status, created_at)
        SELECT min(id), $1, 1, 1, 'paid', $2 FROM biz.users WHERE city='北京'
        """,
        channel, datetime(2088, 3, 10, tzinfo=UTC),
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = []
            for email in emails:
                login = await client.post(
                    "/auth/login", json={"email": email, "password": password},
                )
                assert login.status_code == 200
                headers.append({"Authorization": f"Bearer {login.json()['access_token']}"})
            first = await client.post(
                "/ask",
                json={"question": "2088年3月北京各渠道的订单量", "session_id": session},
                headers=headers[0],
            )
            result = [
                json.loads(line[6:])
                for line in first.text.splitlines()
                if line.startswith("data: ")
            ][-1]
            assert result["rows"] == [[channel, 1]]
            request = {"session_id": session, "analysis_id": result["analysis_id"]}
            newer = await client.post(
                "/ask",
                json={"question": "2088年4月北京各渠道的订单量", "session_id": session},
                headers=headers[0],
            )
            assert newer.status_code == 200 and "2088-04-01" in newer.text
            foreign = await client.post("/reports", json=request, headers=headers[1])
            assert foreign.status_code == 404
            created = await client.post("/reports", json=request, headers=headers[0])
            assert created.status_code == 202, created.text
            report_id = created.json()["id"]
            path = f"/reports/{report_id}"
            assert (await client.get(path, headers=headers[1])).status_code == 404

            from celery.contrib.testing.worker import start_worker
            from celery.signals import task_postrun

            from app.infra.report_worker import celery_app

            connect = psycopg.connect
            first_attempt = True

            def connect_with_transient_failure(*args, **kwargs):
                nonlocal first_attempt
                if first_attempt:
                    first_attempt = False
                    raise psycopg.OperationalError("simulated temporary database disconnection")
                return connect(*args, **kwargs)

            monkeypatch.setattr(psycopg, "connect", connect_with_transient_failure)
            observed = set()
            with start_worker(celery_app, perform_ping_check=False, pool="solo"):
                async with asyncio.timeout(15):
                    while True:
                        status = await client.get(path, headers=headers[0])
                        phase = status.json()["status"]
                        if phase == "ready":
                            break
                        assert phase in {"queued", "running", "retrying"}, status.text
                        observed.add(phase)
                        await asyncio.sleep(0.1)
            assert "retrying" in observed
            repeat = await client.post("/reports", json=request, headers=headers[0])
            assert repeat.status_code == 202 and repeat.json()["id"] == report_id
            listing = await client.get("/reports", headers=headers[0])
            assert [entry["id"] for entry in listing.json()] == [report_id]
            assert (await client.get(f"{path}/download", headers=headers[1])).status_code == 404
            download = await client.get(f"{path}/download", headers=headers[0])
            assert download.status_code == 200
            assert "attachment;" in download.headers["content-disposition"]
            assert "2088年3月北京各渠道的订单量" in download.text
            assert "2088-04-01" in download.text  # 3 月区间的右边界
            assert "2088年4月北京各渠道的订单量" not in download.text
            assert f"&lt;{channel[1:-1]}&gt;" in download.text
            assert "已达到返回上限" in download.text
            newer_result = [
                json.loads(line[6:])
                for line in newer.text.splitlines()
                if line.startswith("data: ")
            ][-1]
            queued = await client.post(
                "/reports",
                json={"session_id": session, "analysis_id": newer_result["analysis_id"]},
                headers=headers[0],
            )
            assert queued.status_code == 202 and queued.json()["status"] == "queued"
            queued_id = queued.json()["id"]
            await admin_pool().execute(
                "UPDATE iam.members SET active=false WHERE email=$1", emails[0],
            )
            assert (await client.get(f"{path}/download", headers=headers[0])).status_code == 401

            finished = Event()

            def notify(task_id, **_kwargs):
                if task_id == queued_id:
                    finished.set()

            task_postrun.connect(notify)
            try:
                with start_worker(celery_app, perform_ping_check=False, pool="solo"):
                    assert await asyncio.to_thread(finished.wait, 10)
            finally:
                task_postrun.disconnect(notify)
            await admin_pool().execute(
                "UPDATE iam.members SET active=true WHERE email=$1", emails[0],
            )
            cancelled = await client.get(f"/reports/{queued_id}", headers=headers[0])
            assert cancelled.json()["status"] == "revoked"
    finally:
        await close_checkpointer()
        await admin_pool().execute("DELETE FROM biz.orders WHERE channel=$1", channel)
        await admin_pool().execute("DELETE FROM iam.members WHERE email = ANY($1::text[])", emails)
