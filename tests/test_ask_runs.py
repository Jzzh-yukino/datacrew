"""真实 PG、Redis 7 与 API 生命周期，将测试队列和正常问数隔离。"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import aclosing
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from redis.exceptions import ConnectionError as RedisConnectionError

from app.agents import llm_mock
from app.api.auth import require_api_key
from app.api.main import app
from app.application import ask_run_service as runs
from app.application import ask_service, ask_worker
from app.core.config import get_settings
from app.infra import ask_queue as queue
from app.infra.cache import get_redis
from app.infra.db import admin_pool
from scripts.manage_service_keys import bind_key


@pytest.fixture(scope="module")
def event_loop_policy():
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture
async def api(monkeypatch, request):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "ask_worker_embedded", getattr(request, "param", True))
    monkeypatch.setattr(settings, "ask_sse_ping_s", 0.2)
    monkeypatch.setattr(ask_service, "_graph", None)
    tag = uuid4().hex
    for key in ("ASK_JOBS_STREAM", "ASK_CANCEL_CHANNEL", "ASK_EVENTS_PREFIX"):
        monkeypatch.setattr(queue, key, tag + getattr(queue, key))
    keys = [uuid4().hex, uuid4().hex]
    accounts = [await bind_key("datacrew_ro", f"run-{key}", key) for key in keys]
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-API-Key": keys[0]},
        ) as client,
    ):
        try:
            yield client, {"X-API-Key": keys[1]}
        finally:
            owners = [await require_api_key(key) for key in keys]
            await admin_pool().execute(
                "DELETE FROM mem.ask_runs WHERE scope=ANY($1::text[])",
                [owner.scope for owner in owners],
            )
            await admin_pool().execute(
                "DELETE FROM iam.service_accounts WHERE id=ANY($1::uuid[])", accounts,
            )
            await get_redis().delete(queue.ASK_JOBS_STREAM)


async def submit(client: AsyncClient, session: str, **kwargs: Any) -> str:
    response = await client.post(
        "/ask/runs", json={"question": "北京的订单量", "session_id": session}, **kwargs,
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return str(response.json()["run_id"])


def frames(response: Response) -> list[tuple[str | None, dict[str, Any]]]:
    assert response.status_code == 200
    result: list[tuple[str | None, dict[str, Any]]] = []
    for raw in response.text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in raw.splitlines())
        if "data" in fields:
            data = json.loads(fields["data"])
            assert fields["event"] == data["event"]
            result.append((fields.get("id"), data))
    return result


async def test_disconnect_replay_and_expired_stream(api):
    client, _ = api
    session = uuid4().hex
    key = await submit(client, session)
    path = f"/ask/runs/{key}/events"

    # httpx 默认把 ASGI 响应缓冲到结束。首帧后显式送入 http.disconnect。
    disconnected = asyncio.Event()

    async def one_frame(scope, receive, send):
        async def disconnect():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def forward(message):
            if message["type"] == "http.response.body":
                if disconnected.is_set():
                    return
                await send({**message, "more_body": False})
                disconnected.set()
            else:
                await send(message)

        await app(scope, disconnect, forward)

    async with AsyncClient(
        transport=ASGITransport(app=one_frame), base_url="http://test", headers=client.headers,
    ) as tab:
        [(sid, accepted)] = frames(await tab.get(path))
    assert sid and accepted["event"] == "accepted"
    tail = frames(await client.get(path, headers={"Last-Event-ID": sid}))
    assert tail[-1][1]["event"] == "result"
    assert any(ev["event"] == "node_done" for _, ev in tail)
    assert all(stream_id and stream_id != sid for stream_id, _ in tail)
    assert [(sid, accepted), *tail] == frames(await client.get(path))
    assert (await client.get(path, headers={"Last-Event-ID": tail[-1][0]})).text == ""
    active = await client.get("/ask/runs/active", params={"session_id": session})
    assert active.json() is None and active.headers["cache-control"] == "no-store"
    for invalid in ("$", "0-18446744073709551616"):
        assert (await client.get(path, headers={"Last-Event-ID": invalid})).status_code == 400
    stream = queue.events_stream_key(key)
    assert await get_redis().ttl(stream) > 0
    await get_redis().delete(stream)
    assert frames(await client.get(path)) == [(None, tail[-1][1])]


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_isolation_conflict_and_cancel_queued(api):
    client, other = api
    session = uuid4().hex
    key = await submit(client, session)
    path = f"/ask/runs/{key}"
    assert (await client.get(path + "/events", headers=other)).status_code == 404
    assert (await client.post(path + "/cancel", headers=other)).status_code == 404
    body = {"question": "上海呢", "session_id": session}
    conflict = await client.post("/ask/runs", json=body)
    assert conflict.status_code == 409 and conflict.json()["active_run_id"] == key
    assert frames(await client.post("/ask", json=body))[0][1]["message"] == runs.BUSY
    active = await client.get("/ask/runs/active", params={"session_id": session})
    assert active.json()["question"] == "北京的订单量"
    owner = await require_api_key(client.headers["X-API-Key"])
    async with aclosing(runs.stream_run_events(UUID(key), owner.scope)) as stream:
        assert (await anext(stream))[1]["event"] == "accepted"
        assert await anext(stream) == (None, None)
    assert await submit(client, session, headers=other) != key
    assert await submit(client, uuid4().hex) != key
    assert (await client.post(path + "/cancel")).json()["status"] == "cancelled"
    assert frames(await client.get(path + "/events"))[-1][1]["event"] == "cancelled"
    assert await submit(client, session) != key


@pytest.mark.parametrize("heartbeat_only", [False, True])
async def test_cancel_running(api, monkeypatch, heartbeat_only):
    client, _ = api
    session = uuid4().hex
    started = asyncio.Event()

    async def pause(*_args):
        started.set()
        await asyncio.Event().wait()
        yield {"event": "result"}

    async def drop_cancel(_key):
        pass

    monkeypatch.setattr(ask_worker, "ask", pause)
    if heartbeat_only:
        monkeypatch.setattr(runs, "publish_cancel", drop_cancel)
    monkeypatch.setattr(get_settings(), "ask_worker_heartbeat_s", 0.1 if heartbeat_only else 60)
    async with asyncio.timeout(8):
        key = await submit(client, session)
        await started.wait()
        identity = await require_api_key(client.headers["X-API-Key"])
        assert (await runs.get_active_run(session, identity.scope))["status"] == "running"
        path = f"/ask/runs/{key}"
        assert (await client.post(path + "/cancel")).json()["cancel_requested"]
        assert frames(await client.get(path + "/events"))[-1][1]["event"] == "cancelled"
        replacement = await submit(client, session)
        assert replacement != key
        await client.post(f"/ask/runs/{replacement}/cancel")
        await client.get(f"/ask/runs/{replacement}/events")


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_recover_pending_and_orphan_without_repeating_running(api, monkeypatch):
    client, _ = api
    session = uuid4().hex
    await queue.ensure_job_group()
    lost = await submit(client, session)
    queued = await submit(client, uuid4().hex)
    orphan = await submit(client, uuid4().hex)
    pending = await queue.read_jobs("dead")
    assert [key for _, key in pending] == [lost, queued, orphan]
    await queue.ack_job(pending[-1][0])
    await admin_pool().execute(
        """UPDATE mem.ask_runs SET status='running', heartbeat_at=now() - interval '1 minute'
           WHERE id=ANY($1::uuid[])""", [lost, orphan],
    )
    monkeypatch.setattr(get_settings(), "ask_worker_stale_s", 0.05)
    await asyncio.sleep(0.1)
    worker = ask_worker.AskWorker()
    await worker.recover()
    await asyncio.gather(*worker.wrappers)
    for key in (lost, orphan):
        assert await admin_pool().fetchval(
            "SELECT status FROM mem.ask_runs WHERE id=$1", key,
        ) == "failed"
        assert (await queue.read_events(key, block_ms=0))[-1][1:] == (ask_worker.WORKER_LOST, True)
    assert frames(await client.get(f"/ask/runs/{queued}/events"))[-1][1]["event"] == "result"
    assert (await get_redis().xpending(queue.ASK_JOBS_STREAM, queue.ASK_JOBS_GROUP))["pending"] == 0
    assert await submit(client, session) != lost


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_enqueue_failure_releases_session(api, monkeypatch):
    client, _ = api
    session = uuid4().hex

    async def offline(_key):
        raise RedisConnectionError()

    with monkeypatch.context() as patch:
        patch.setattr(runs, "enqueue_job", offline)
        response = await client.post("/ask/runs", json={"session_id": session, "question": "q"})
        assert response.status_code == 503
    assert await admin_pool().fetchval(
        "SELECT status FROM mem.ask_runs WHERE session_id=$1", session,
    ) == "failed"
    await submit(client, session)


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_recover_cancelled_queued_without_semaphore_slot(api, monkeypatch):
    client, _ = api
    session = uuid4().hex
    await queue.ensure_job_group()
    key = await submit(client, session)
    pending = await queue.read_jobs("dead")
    assert [run_id for _, run_id in pending] == [key]
    await admin_pool().execute(
        "UPDATE mem.ask_runs SET cancel_requested=true WHERE id=$1", key,
    )
    monkeypatch.setattr(get_settings(), "ask_worker_stale_s", 0.05)
    monkeypatch.setattr(get_settings(), "ask_worker_concurrency", 1)
    await asyncio.sleep(0.1)
    worker = ask_worker.AskWorker()
    await worker.sem.acquire()  # 模拟并发槽位满载
    try:
        async with asyncio.timeout(2):
            await worker.recover()
    finally:
        worker.sem.release()
    assert await admin_pool().fetchval(
        "SELECT status FROM mem.ask_runs WHERE id=$1", key,
    ) == "cancelled"
    assert (await queue.read_events(key, block_ms=0))[-1][1:] == (runs.cancelled_event(key), True)
    assert (await get_redis().xpending(queue.ASK_JOBS_STREAM, queue.ASK_JOBS_GROUP))["pending"] == 0
    assert await submit(client, session) != key


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_revoked_member_cannot_execute(api):
    client, _ = api
    identity = await require_api_key(client.headers["X-API-Key"])
    member_id = uuid4()
    owner = runs.RunOwner(
        scope=f"member-{identity.tenant_id.hex}-{member_id.hex}",
        tenant_id=identity.tenant_id,
        reader_role=identity.reader_role,
        principal_type="member",
        member_id=member_id,
    )
    run = await runs.create_ask_run("北京的订单量", uuid4().hex, owner)
    await queue.ensure_job_group()
    worker = ask_worker.AskWorker()
    [(message_id, key)] = await queue.read_jobs(worker.worker_id)
    assert key == run["run_id"]
    await worker._start(message_id, key)
    await asyncio.gather(*worker.wrappers)
    events = await queue.read_events(key, block_ms=0)
    assert len(events) == 2 and events[-1][1:] == (ask_worker.MEMBER_REVOKED, True)
    await admin_pool().execute("DELETE FROM mem.ask_runs WHERE id=$1", key)


@pytest.mark.parametrize(
    ("question", "kind", "value"),
    [
        ("上个月各渠道的销售额是多少", "clarification", "实付销售额"),
        ("给我所有订单列表", "approval", {"approved": True}),
        ("新增指标优质订单量，统计实付金额大于100元的订单", "metric_confirmation", None),
    ],
)
async def test_resume_interrupts(api, monkeypatch, question, kind, value):
    client, _ = api
    if kind == "metric_confirmation":
        def draft(_question):
            return json.dumps({
                "answerable": True,
                "metric_draft": {
                    "name": "优质订单量", "population": "订单", "formula": "统计订单数",
                    "filters": ["实付金额大于100元"], "time_basis": "下单时间", "unit": "单",
                },
            })

        monkeypatch.setattr(llm_mock, "_curator", draft)

    session = uuid4().hex
    created = await client.post("/ask/runs", json={"question": question, "session_id": session})
    key = created.json()["run_id"]
    card = frames(await client.get(f"/ask/runs/{key}/events"))[-1][1]
    assert card["event"] == kind
    assert await admin_pool().fetchval(
        "SELECT status FROM mem.ask_runs WHERE id=$1", key,
    ) == "interrupted"
    decision = {"session_id": session, "card_id": card["card_id"]}
    if kind == "metric_confirmation":
        value = {k: card["draft"][k] for k in ("draft_id", "version", "definition_digest")}
        value["approved"] = False
        stale = {**decision, "value": {**value, "version": value["version"] + 1}}
        assert (await client.post("/ask/runs/resume", json=stale)).status_code == 409
    invalid = await client.post("/ask/runs/resume", json={**decision, "value": 1})
    assert invalid.status_code == 400
    resumed = await client.post("/ask/runs/resume", json={**decision, "value": value})
    assert resumed.status_code == 202
    resumed_key = resumed.json()["run_id"]
    events = frames(await client.get(f"/ask/runs/{resumed_key}/events"))
    assert events[0][1]["event"] == "accepted" and events[-1][1]["event"] == "result"
    assert events[0][1]["question"] == question
    if kind == "metric_confirmation":
        assert "已拒绝" in events[-1][1]["summary"]


@pytest.mark.parametrize("api", [False], indirect=True)
async def test_worker_shutdown_settles_before_return(api, monkeypatch):
    client, _ = api
    started = asyncio.Event()
    stop = asyncio.Event()

    async def blocked(*_args):
        started.set()
        await asyncio.Event().wait()
        yield {"event": "result"}

    monkeypatch.setattr(ask_worker, "ask", blocked)
    key = await submit(client, uuid4().hex)
    worker = asyncio.create_task(ask_worker.run_ask_worker(stop))
    try:
        async with asyncio.timeout(8):
            await started.wait()
    finally:
        stop.set()
        await worker
    assert await admin_pool().fetchval(
        "SELECT status FROM mem.ask_runs WHERE id=$1", key,
    ) == "failed"
    assert (await queue.read_events(key, block_ms=0))[-1][1:] == (ask_worker.WORKER_LOST, True)
    assert (await get_redis().xpending(queue.ASK_JOBS_STREAM, queue.ASK_JOBS_GROUP))["pending"] == 0


async def test_legacy_resume_conflict_returns_sse_error(api):
    client, _ = api
    session = uuid4().hex
    first = await client.post(
        "/ask/runs", json={"question": "给我所有订单列表", "session_id": session},
    )
    assert first.status_code == 202
    card = frames(await client.get(f"/ask/runs/{first.json()['run_id']}/events"))[-1][1]
    assert card["event"] == "approval"

    owner = await require_api_key(client.headers["X-API-Key"])
    active_id = await admin_pool().fetchval(
        """
        INSERT INTO mem.ask_runs(kind, thread_id, scope, session_id, principal_type,
                                 member_id, tenant_id, reader_role, payload, status)
        VALUES ('ask', $1, $2, $3, 'service', NULL, $4, $5, '{"question":"busy"}'::jsonb, 'running')
        RETURNING id
        """,
        owner.session_key(session), owner.scope, session, owner.tenant_id, owner.reader_role,
    )
    payload = {"session_id": session, "card_id": card["card_id"], "value": {"approved": True}}
    try:
        new_conflict = await client.post("/ask/runs/resume", json=payload)
        assert new_conflict.status_code == 409
        assert new_conflict.json()["active_run_id"] == str(active_id)

        legacy = await client.post("/ask/resume", json=payload)
        expected = {"event": "error", "status": "failed", "message": runs.BUSY}
        assert frames(legacy) == [(None, expected)]
    finally:
        await admin_pool().execute("DELETE FROM mem.ask_runs WHERE id=$1", active_id)
