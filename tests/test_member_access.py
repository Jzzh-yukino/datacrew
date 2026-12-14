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
from kombu import Producer
from kombu.exceptions import OperationalError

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
async def test_login_isolates_pending_analysis_between_members(api_lifespan, monkeypatch) -> None:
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
            lookup = {"session_id": session}
            foreign_card = await client.get("/ask/pending", params=lookup, headers=headers[1])
            assert foreign_card.status_code == 200 and foreign_card.json() is None
            own_card = await client.get("/ask/pending", params=lookup, headers=headers[0])
            assert own_card.status_code == 200 and own_card.json()["event"] == "clarification"
            card_id = own_card.json()["card_id"]
            foreign_discard = await client.post(
                "/ask/discard", json={**lookup, "card_id": card_id}, headers=headers[1],
            )
            assert foreign_discard.status_code == 409
            decision = {"session_id": session, "card_id": card_id, "value": "实付销售额"}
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


@pytest.fixture
async def api_lifespan(jwt_config):
    async with app.router.lifespan_context(app):
        yield


@pytest.mark.usefixtures("jwt_config", "db_pools")
async def test_reports_page_through_older_items_with_an_owner_bound_cursor() -> None:
    db = admin_pool()
    tenant = await db.fetchval("SELECT id FROM iam.tenants WHERE reader_role='datacrew_ro'")
    password = uuid4().hex
    password_hash = PasswordHasher().hash(password)
    emails = [f"{uuid4().hex}@example.test" for _ in range(2)]
    members = await db.fetch(
        """
        INSERT INTO iam.members(tenant_id, email, password_hash, role)
        SELECT $1, email, $2, 'analyst' FROM unnest($3::text[]) AS email
        RETURNING id, email
        """,
        tenant, password_hash, emails,
    )
    member_ids = {member["email"]: member["id"] for member in members}
    expected = sorted((uuid4() for _ in range(105)), reverse=True)
    shared_time = datetime(2088, 1, 1, tzinfo=UTC)
    insert_report = """
        INSERT INTO mem.report_exports(id, tenant_id, member_id, analysis_id, question,
                                       snapshot, status, created_at)
        VALUES ($1, $2, $3, gen_random_uuid(), 'test report', '{}', 'ready', $4)
    """
    try:
        await db.executemany(
            insert_report, [(key, tenant, member_ids[emails[0]], shared_time) for key in expected],
        )
        foreign_id = uuid4()
        await db.execute(insert_report, foreign_id, tenant, member_ids[emails[1]], shared_time)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = []
            for email in emails:
                login = await client.post(
                    "/auth/login", json={"email": email, "password": password},
                )
                assert login.status_code == 200
                headers.append({"Authorization": f"Bearer {login.json()['access_token']}"})
            first = await client.get("/reports", headers=headers[0])
            assert first.status_code == 200
            assert first.headers.get("X-Next-Cursor") == str(expected[49])
            assert [report["id"] for report in first.json()] == [str(key) for key in expected[:50]]
            latest_id = uuid4()
            await db.execute(
                insert_report, latest_id, tenant, member_ids[emails[0]],
                datetime(2088, 2, 1, tzinfo=UTC),
            )
            second = await client.get(
                "/reports", params={"before": first.headers["X-Next-Cursor"]}, headers=headers[0],
            )
            assert second.status_code == 200
            assert [report["id"] for report in second.json()] == [
                str(key) for key in expected[50:100]
            ]
            third = await client.get(
                "/reports", params={"before": second.headers["X-Next-Cursor"]}, headers=headers[0],
            )
            assert third.status_code == 200
            assert [report["id"] for report in third.json()] == [str(key) for key in expected[100:]]
            assert "X-Next-Cursor" not in third.headers
            for owner_headers, cursor in ((headers[0], foreign_id), (headers[1], expected[49])):
                forbidden = await client.get(
                    "/reports", params={"before": str(cursor)}, headers=owner_headers,
                )
                assert forbidden.status_code == 404
    finally:
        await db.execute("DELETE FROM iam.members WHERE email = ANY($1::text[])", emails)


@pytest.mark.usefixtures("api_lifespan")
async def test_member_exports_the_selected_analysis_once(monkeypatch) -> None:
    monkeypatch.setattr(ask_service, "_graph", None)
    monkeypatch.setattr(get_settings(), "llm_mode", "mock")
    monkeypatch.setattr(get_settings(), "dialogue_memory_enabled", False)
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
            first_progress = asyncio.Event()
            allow_first_to_finish = asyncio.Event()

            async def pause_first_stream(scope, receive, send):
                async def send_with_pause(message):
                    await send(message)
                    if message.get("body", b"").startswith(b"event: node_done"):
                        first_progress.set()
                        await allow_first_to_finish.wait()

                await app(scope, receive, send_with_pause)

            async with AsyncClient(
                transport=ASGITransport(app=pause_first_stream), base_url="http://test",
            ) as first_tab, asyncio.timeout(15):
                first_request = asyncio.create_task(first_tab.post(
                    "/ask",
                    json={"question": "2088年3月北京各渠道的订单量", "session_id": session},
                    headers=headers[0],
                ))
                try:
                    await first_progress.wait()
                    overlapping = await client.post(
                        "/ask",
                        json={"question": "2088年4月北京各渠道的订单量", "session_id": session},
                        headers=headers[0],
                    )
                    assert "当前会话上一条请求还在处理" in overlapping.text
                    assert "event: node_done" not in overlapping.text
                    parallel = await client.post(
                        "/ask",
                        json={"question": "2088年4月北京各渠道的订单量", "session_id": uuid4().hex},
                        headers=headers[0],
                    )
                    assert "event: result" in parallel.text and "2088-04-01" in parallel.text
                finally:
                    allow_first_to_finish.set()
                    first = await first_request
            result = [
                json.loads(line[6:])
                for line in first.text.splitlines()
                if line.startswith("data: ")
            ][-1]
            assert result["rows"] == [[channel, 1]]
            assert "2088-03-01" in result["sql"]
            request = {"session_id": session, "analysis_id": result["analysis_id"]}
            newer = await client.post(
                "/ask",
                json={"question": "2088年4月北京各渠道的订单量", "session_id": session},
                headers=headers[0],
            )
            assert newer.status_code == 200 and "2088-04-01" in newer.text
            foreign = await client.post("/reports", json=request, headers=headers[1])
            assert foreign.status_code == 404
            publish_attempted = Event()

            def unavailable_broker(*_args, **_kwargs):
                publish_attempted.set()
                raise OperationalError("temporary broker outage")

            with monkeypatch.context() as broker:
                broker.setattr(Producer, "publish", unavailable_broker)
                created = await client.post("/reports", json=request, headers=headers[0])
                assert created.status_code == 202, created.text
                assert created.json()["status"] == "pending_dispatch"
                report_id = created.json()["id"]
                assert await asyncio.to_thread(publish_attempted.wait, 8)
                repeated = await client.post("/reports", json=request, headers=headers[0])
                assert repeated.status_code == 202
                assert repeated.json()["id"] == report_id
                assert repeated.json()["status"] == "pending_dispatch"
            path = f"/reports/{report_id}"
            assert (await client.get(path, headers=headers[1])).status_code == 404

            from celery.contrib.testing.worker import start_worker
            from celery.signals import task_postrun

            from app.infra.report_worker import celery_app

            connect = psycopg.connect
            calls = 0
            database_recovered = Event()
            generation_exhausted = Event()
            failure_write_attempted = Event()
            generation_states = []

            def connect_with_transient_failure(*args, **kwargs):
                nonlocal calls
                calls += 1
                # 首次生成失败后的状态写入成功，后续尝试和最后一次状态写入均断开。
                if calls != 2 and not database_recovered.is_set():
                    if generation_exhausted.is_set():
                        failure_write_attempted.set()
                    raise psycopg.OperationalError("simulated temporary database disconnection")
                return connect(*args, **kwargs)

            def observe_exhaustion(task_id, state, **_kwargs):
                if task_id == report_id:
                    generation_states.append(state)
                    if state == "FAILURE":
                        generation_exhausted.set()

            async def wait_for_status(expected: str, timeout: int) -> None:
                async with asyncio.timeout(timeout):
                    while True:
                        response = await client.get(path, headers=headers[0])
                        if response.json()["status"] == expected:
                            return
                        await asyncio.sleep(0.1)

            monkeypatch.setattr(psycopg, "connect", connect_with_transient_failure)
            task_postrun.connect(observe_exhaustion)
            try:
                with start_worker(celery_app, perform_ping_check=False, pool="solo"):
                    assert await asyncio.to_thread(generation_exhausted.wait, 20)
                    assert generation_states == ["RETRY", "RETRY", "RETRY", "FAILURE"]
                    assert await asyncio.to_thread(failure_write_attempted.wait, 8)
                    status = await client.get(path, headers=headers[0])
                    assert status.json()["status"] == "retrying"
                    database_recovered.set()
                    await wait_for_status("failed", 8)
                    forbidden = await client.post(f"{path}/retry", headers=headers[1])
                    assert forbidden.status_code == 404
                    await admin_pool().execute("DELETE FROM biz.orders WHERE channel=$1", channel)
                    retry = await client.post(f"{path}/retry", headers=headers[0])
                    assert retry.status_code == 202 and retry.json()["id"] == report_id, retry.text
                    await wait_for_status("ready", 12)
            finally:
                task_postrun.disconnect(observe_exhaustion)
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
            assert queued.status_code == 202 and queued.json()["status"] == "pending_dispatch"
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
        await admin_pool().execute("DELETE FROM biz.orders WHERE channel=$1", channel)
        await admin_pool().execute("DELETE FROM iam.members WHERE email = ANY($1::text[])", emails)
