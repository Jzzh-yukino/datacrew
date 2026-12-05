"""从 PostgreSQL 投递已受理的报告。"""
from __future__ import annotations

import asyncio

import asyncpg
from kombu.exceptions import OperationalError
from starlette.concurrency import run_in_threadpool

from app.core.logging import get_logger
from app.infra.db import admin_pool
from app.infra.report_worker import generate_report

log = get_logger(__name__)
_POLL_INTERVAL_S = 2


async def _dispatch_next() -> bool:
    async with admin_pool().acquire() as conn, conn.transaction():
        report = await conn.fetchrow(
            """
            SELECT id, generation FROM mem.report_exports
            WHERE status = 'queued' AND dispatched_at IS NULL
            ORDER BY created_at, id
            LIMIT 1 FOR UPDATE SKIP LOCKED
            """
        )
        if report is None:
            return False
        job = str(report["id"])
        await run_in_threadpool(
            generate_report.apply_async, (job, report["generation"]), task_id=job, retry=False,
        )
        # 发布与数据库提交之间退出时会重复投递，Worker 按报告 ID 幂等处理。
        await conn.execute(
            "UPDATE mem.report_exports SET dispatched_at=now() WHERE id=$1", report["id"],
        )
        return True


async def dispatch_reports() -> None:
    while True:
        try:
            if await _dispatch_next():
                continue
        except (OperationalError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
            log.warning(
                "report.dispatch_delayed", extra={"context": {"reason": type(exc).__name__}},
            )
        await asyncio.sleep(_POLL_INTERVAL_S)
