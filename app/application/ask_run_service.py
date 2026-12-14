"""Run 元数据以 PostgreSQL 为准，Redis 只负责调度和事件回放。"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import asyncpg
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.logging import get_logger
from app.infra.ask_queue import (
    enqueue_job,
    is_terminal_cursor,
    publish_cancel,
    publish_event,
    read_events,
)
from app.infra.db import admin_pool

log = get_logger(__name__)
ACTIVE = ("queued", "running")
TERMINAL_STATUSES = {
    "result": "completed",
    "clarification": "interrupted",
    "approval": "interrupted",
    "metric_confirmation": "interrupted",
    "error": "failed",
    "cancelled": "cancelled",
}
BUSY = "当前会话上一条请求还在处理，请稍后重试"


@dataclass(frozen=True)
class RunOwner:
    scope: str
    tenant_id: UUID
    reader_role: str
    principal_type: Literal["member", "service"]
    member_id: UUID | None = None

    def session_key(self, session_id: str) -> str:
        return f"{self.scope}:{session_id}"


class RunConflictError(Exception):
    def __init__(self, active_run_id: str, detail: str = BUSY) -> None:
        super().__init__(detail)
        self.active_run_id = active_run_id
        self.detail = detail


class QueueUnavailableError(Exception):
    def __init__(self, detail: str = "问数队列暂不可用，请稍后重试") -> None:
        super().__init__(detail)
        self.detail = detail


class RunNotFoundError(Exception):
    pass


async def ensure_ask_runs_schema() -> None:
    ddl = Path(__file__).resolve().parents[2] / "deploy/postgres/init/11_ask_runs.sql"
    # API 和独立 Worker 可能同时在老卷上首次建表。
    async with admin_pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('mem.ask_runs'))")
        await conn.execute(ddl.read_text(encoding="utf-8"))


async def create_ask_run(question: str, session_id: str, owner: RunOwner) -> dict:
    return await _create_run("ask", session_id, {"question": question}, owner)


async def create_resume_run(
    session_id: str, card_id: str, value: Any, owner: RunOwner,
    *, original_question: str | None = None,
) -> dict:
    return await _create_run(
        "resume", session_id, {"card_id": card_id, "value": value}, owner,
        original_question=original_question,
    )


async def _create_run(
    kind: str, session_id: str, payload: dict, owner: RunOwner,
    *, original_question: str | None = None,
) -> dict:
    while True:
        try:
            key = await admin_pool().fetchval(
                """
                INSERT INTO mem.ask_runs(kind, thread_id, scope, session_id, principal_type,
                                         member_id, tenant_id, reader_role, payload)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id
                """,
                kind, owner.session_key(session_id), owner.scope, session_id,
                owner.principal_type, owner.member_id,
                owner.tenant_id, owner.reader_role, json.dumps(payload, ensure_ascii=False),
            )
            break
        except asyncpg.UniqueViolationError as exc:
            if exc.constraint_name != "idx_ask_runs_active_thread":
                raise
            if active := await get_active_run(session_id, owner.scope):
                raise RunConflictError(active["run_id"]) from exc
            # 冲突方已结束，可以重新竞争索引。
    run_id = str(key)
    result = {"run_id": run_id, "status": "queued"}
    accepted = {"event": "accepted", **result}
    if question := payload.get("question") or original_question:
        accepted["question"] = question
    try:
        await publish_event(run_id, accepted)
        await enqueue_job(run_id)
    except (Exception, asyncio.CancelledError) as exc:
        # XADD 响应丢失时任务可能已被抢占，不能覆盖正在执行或已完成的记录。
        error = QueueUnavailableError()
        await admin_pool().execute(
            """UPDATE mem.ask_runs SET status='failed', finished_at=now(), terminal_event=$2
               WHERE id=$1 AND status='queued'""",
            key, json.dumps({"event": "error", "status": "failed", "message": error.detail}),
        )
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise error from exc
    return result


async def get_active_run(session_id: str, scope: str) -> dict | None:
    row = await admin_pool().fetchrow(
        """SELECT id, status, kind, payload->>'question' AS question, created_at
           FROM mem.ask_runs WHERE thread_id=$1 AND scope=$2 AND status IN ('queued','running')""",
        f"{scope}:{session_id}", scope,
    )
    if not row:
        return None
    return {
        "run_id": str(row["id"]), "status": row["status"], "kind": row["kind"],
        "question": row["question"], "created_at": row["created_at"].isoformat(),
    }


def _decode_run_row(row: asyncpg.Record) -> dict:
    run = dict(row)
    for field in ("payload", "terminal_event"):
        if run[field] is not None:
            run[field] = json.loads(run[field])
    return run


async def get_run_for_scope(run_id: UUID, scope: str) -> dict:
    row = await admin_pool().fetchrow(
        "SELECT * FROM mem.ask_runs WHERE id=$1 AND scope=$2", run_id, scope,
    )
    if not row:
        raise RunNotFoundError
    return _decode_run_row(row)


async def get_run_record(run_id: str) -> dict | None:
    row = await admin_pool().fetchrow("SELECT * FROM mem.ask_runs WHERE id=$1", run_id)
    return _decode_run_row(row) if row else None


async def get_run_state(run_id: str) -> tuple[str, bool] | None:
    row = await admin_pool().fetchrow(
        "SELECT status, cancel_requested FROM mem.ask_runs WHERE id=$1", run_id,
    )
    if not row:
        return None
    return str(row["status"]), bool(row["cancel_requested"])


async def is_run_finished(run_id: str) -> bool:
    status = await admin_pool().fetchval("SELECT status FROM mem.ask_runs WHERE id=$1", run_id)
    return status not in ACTIVE


async def claim_queued_run(run_id: str, worker_id: str) -> dict | None:
    row = await admin_pool().fetchrow(
        """UPDATE mem.ask_runs SET status='running', worker_id=$2, heartbeat_at=now()
           WHERE id=$1 AND status='queued' AND NOT cancel_requested RETURNING *""",
        run_id, worker_id,
    )
    return _decode_run_row(row) if row else None


async def touch_run_heartbeat(run_id: str, worker_id: str) -> bool | None:
    return await admin_pool().fetchval(
        """UPDATE mem.ask_runs SET heartbeat_at=now()
           WHERE id=$1 AND status='running' AND worker_id=$2
           RETURNING cancel_requested""",
        run_id, worker_id,
    )


async def list_stale_running_runs(stale_s: float) -> list[str]:
    rows = await admin_pool().fetch(
        """SELECT id FROM mem.ask_runs WHERE status='running'
           AND COALESCE(heartbeat_at, created_at) < now() - $1 * interval '1 second'""",
        stale_s,
    )
    return [str(row["id"]) for row in rows]


async def fail_stale_run(run_id: str, event: dict, stale_s: float) -> bool:
    # XAUTOCLAIM 只表示消息很久未确认，必须在 UPDATE 内再次判断 PG 心跳。
    changed = await admin_pool().fetchval(
        """UPDATE mem.ask_runs SET status='failed', terminal_event=$2, finished_at=now()
           WHERE id=$1 AND status='running'
           AND COALESCE(heartbeat_at, created_at) < now() - $3 * interval '1 second'
           RETURNING id""",
        run_id, json.dumps(event, ensure_ascii=False), stale_s,
    )
    if changed:
        await publish_terminal(run_id, event)
        return True
    return False


async def cancel_queued_run(run_id: str) -> bool:
    event = cancelled_event(run_id)
    changed = await admin_pool().fetchval(
        """UPDATE mem.ask_runs SET status='cancelled', terminal_event=$2, finished_at=now()
           WHERE id=$1 AND status='queued' AND cancel_requested
           RETURNING id""",
        run_id, json.dumps(event, ensure_ascii=False),
    )
    if changed:
        await publish_terminal(run_id, event)
        return True
    return False


async def finish_run(run_id: str, worker_id: str, event: dict) -> bool:
    # 用户取消与图完成可能并发。以同一行锁下看到的 cancel_requested 为准。
    row = await admin_pool().fetchrow(
        """
        UPDATE mem.ask_runs
        SET status=CASE WHEN cancel_requested THEN 'cancelled' ELSE $3 END,
            terminal_event=CASE WHEN cancel_requested THEN $4::jsonb ELSE $5::jsonb END,
            finished_at=now()
        WHERE id=$1 AND (status='queued' OR (status='running' AND worker_id=$2))
        RETURNING terminal_event
        """,
        run_id, worker_id, TERMINAL_STATUSES[event["event"]],
        json.dumps(cancelled_event(run_id), ensure_ascii=False),
        json.dumps(event, ensure_ascii=False),
    )
    if row:
        await publish_terminal(run_id, json.loads(row["terminal_event"]))
        return True
    return False


def cancelled_event(run_id: str) -> dict:
    return {"event": "cancelled", "run_id": run_id, "message": "已停止生成"}


async def publish_terminal(run_id: str, event: dict) -> None:
    try:
        await publish_event(run_id, event, terminal=True)
    except RedisError:
        # PG 已提交，订阅者可从 terminal_event 恢复。
        log.warning("ask_run.terminal_stream_unavailable")


async def cancel_run(run_id: UUID, scope: str) -> dict:
    key = str(run_id)
    event = cancelled_event(key)
    status = await admin_pool().fetchval(
        """
        UPDATE mem.ask_runs SET cancel_requested=true,
            status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
            finished_at=CASE WHEN status='queued' THEN now() END,
            terminal_event=CASE WHEN status='queued' THEN $3::jsonb END
        WHERE id=$1 AND scope=$2 AND status IN ('queued','running')
        RETURNING status
        """,
        run_id, scope, json.dumps(event, ensure_ascii=False),
    )
    if not status:
        run = await get_run_for_scope(run_id, scope)
        return {"run_id": key, "status": run["status"]}
    if status == "cancelled":
        await publish_terminal(key, event)
    else:
        try:
            await publish_cancel(key)
        except RedisError:
            log.warning("ask_run.cancel_via_heartbeat")
    return {"run_id": key, "status": status, "cancel_requested": True}


def event_cursor(value: str | None) -> str:
    cursor = (value or "").strip() or "0-0"
    if not re.fullmatch(r"[0-9]{1,20}-[0-9]{1,20}", cursor) or any(
        int(part) >= 2**64 for part in cursor.split("-")
    ):
        raise ValueError("invalid Last-Event-ID")
    return cursor


async def stream_run_events(
    run_id: UUID, scope: str, last_event_id: str | None = None,
) -> AsyncGenerator[tuple[str | None, dict | None], None]:
    run = await get_run_for_scope(run_id, scope)
    cursor = event_cursor(last_event_id)
    ping_ms = max(200, int(get_settings().ask_sse_ping_s * 1000))
    while True:
        # 终态后非阻塞排空尾帧。Redis 的 BLOCK 0 表示无限等待，队列层会省略 BLOCK。
        finished = run["status"] not in ACTIVE
        try:
            batch = await read_events(str(run_id), cursor, block_ms=0 if finished else ping_ms)
            if finished and not batch and cursor != "0-0" and await is_terminal_cursor(
                str(run_id), cursor,
            ):
                return
        except RedisError:
            if not finished:
                run = await get_run_for_scope(run_id, scope)
                if run["status"] in ACTIVE:
                    yield None, None
                    await asyncio.sleep(ping_ms / 1000)
                continue
            batch = []
        if batch:
            for cursor, event, terminal in batch:
                yield cursor, event
                if terminal:
                    return
        elif finished:
            if run["terminal_event"]:
                yield None, run["terminal_event"]
            return
        else:
            run = await get_run_for_scope(run_id, scope)
            if run["status"] in ACTIVE:
                yield None, None
