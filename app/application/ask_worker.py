"""异步问数消费者。独立部署入口为 python -m app.application.ask_worker。"""
from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from uuid import uuid4

from redis.exceptions import RedisError

from app.application import ask_run_service as runs
from app.application.ask_service import ask, close_ask_graph, resume
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.infra import ask_queue as queue
from app.infra.cache import close_redis
from app.infra.db import admin_pool, close_pools, init_pools, reader_scope, tenant_reader
from app.infra.dialogue_memory import ensure_dialogue_memory_schema, flush_dialogue_memory
from app.infra.memory import ensure_memory_schema
from app.infra.observability import shutdown as shutdown_observability

log = get_logger(__name__)
WORKER_LOST = {
    "event": "error", "status": "failed", "code": "worker_lost",
    "message": "后台执行中断，请重新发起提问",
}
MEMBER_REVOKED = {
    "event": "error", "status": "failed", "code": "member_revoked",
    "message": "账号已停用，无法继续执行",
}


async def _retry(loop: Callable[[], Awaitable[None]]) -> None:
    while True:
        try:
            await loop()
        except Exception:
            log.exception("ask_worker.loop_failed", extra={"context": {"loop": loop.__name__}})
        await asyncio.sleep(1)


class AskWorker:
    def __init__(self) -> None:
        self.worker_id = f"worker-{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
        self.running_tasks: dict[str, asyncio.Task] = {}
        self.wrappers: set[asyncio.Task] = set()
        self.sem = asyncio.Semaphore(get_settings().ask_worker_concurrency)

    async def run(self, stop: asyncio.Event) -> None:
        loops = [
            asyncio.create_task(_retry(fn))
            for fn in (self._consume, self._subscribe, self._inspect)
        ]
        try:
            await stop.wait()
        finally:
            for task in loops:
                task.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            jobs = list(self.running_tasks.values())
            for job in jobs:
                if not job.cancelling():
                    job.cancel()
            await asyncio.gather(*self.wrappers, return_exceptions=True)

    async def _consume(self) -> None:
        await queue.ensure_job_group()
        while True:
            for message_id, run_id in await queue.read_jobs(self.worker_id):
                await self._start(message_id, run_id)

    async def _start(self, message_id: str, run_id: str) -> None:
        await self.sem.acquire()
        if run_id in self.running_tasks:
            self.sem.release()
            return  # 同一消息被接管时，原任务仍负责确认。
        # 只取消执行协程。独立的外层任务负责提交终态并 ACK，停机时等待其收尾。
        job = asyncio.create_task(self._execute_run(run_id))
        self.running_tasks[run_id] = job
        wrapper = asyncio.create_task(self._run_job_wrapper(message_id, run_id, job))
        self.wrappers.add(wrapper)

        def release(task: asyncio.Task) -> None:
            self.wrappers.discard(task)
            self.running_tasks.pop(run_id, None)
            self.sem.release()

        wrapper.add_done_callback(release)

    async def _subscribe(self) -> None:
        async with aclosing(queue.cancel_messages()) as messages:
            async for run_id in messages:
                job = self.running_tasks.get(run_id)
                if job and not job.cancelling():
                    job.cancel()

    async def _inspect(self) -> None:
        stale = get_settings().ask_worker_stale_s
        while True:
            await asyncio.sleep(min(5.0, max(1.0, stale / 3)))
            await self.recover()

    async def recover(self) -> None:
        stale = get_settings().ask_worker_stale_s
        # 即使 Redis 暂时离线、PEL 丢失，也能释放 PG 会话占位。
        for key in await runs.list_stale_running_runs(stale):
            if key not in self.running_tasks:
                await runs.fail_stale_run(key, WORKER_LOST, stale)
        claimed = await queue.autoclaim_stale_jobs(self.worker_id, min_idle_ms=int(stale * 1000))
        for message_id, run_id in claimed:
            await self._recover_claimed_job(message_id, run_id)

    async def _recover_claimed_job(self, message_id: str, run_id: str) -> None:
        if run_id in self.running_tasks:
            return
        state = await runs.get_run_state(run_id)
        if state and state[0] == "queued":
            if state[1]:
                # 不占用并发槽位，满载时也能立刻收敛已取消的排队任务并释放会话锁。
                await runs.cancel_queued_run(run_id)
                await self._ack_if_finished(message_id, run_id)
                return
            await self._start(message_id, run_id)
            return
        if state and state[0] == "running":
            await runs.fail_stale_run(run_id, WORKER_LOST, get_settings().ask_worker_stale_s)
        await self._ack_if_finished(message_id, run_id)

    async def _ack_if_finished(self, message_id: str, run_id: str) -> None:
        if await runs.is_run_finished(run_id):
            await queue.ack_job(message_id)

    async def _heartbeat(self, run_id: str, job: asyncio.Task) -> None:
        while True:
            await asyncio.sleep(get_settings().ask_worker_heartbeat_s)
            try:
                cancel = await runs.touch_run_heartbeat(run_id, self.worker_id)
            except Exception:
                log.exception("ask_worker.heartbeat_failed")
                continue
            if cancel is not False:  # 取消或已失去所有权
                if not job.cancelling():
                    job.cancel()
                return

    async def _run_job_wrapper(self, message_id: str, run_id: str, job: asyncio.Task) -> None:
        try:
            try:
                event = await job
            except asyncio.CancelledError:
                event = WORKER_LOST  # finish_run 会将主动取消映射为 cancelled。
            except Exception as exc:
                log.exception("ask_worker.run_failed")
                event = {"event": "error", "status": "failed", "message": str(exc)}
            if event:
                await runs.finish_run(run_id, self.worker_id, event)
            await self._ack_if_finished(message_id, run_id)
        except Exception:
            # PG 写入或 ACK 失败时保留 pending，交给巡检处理。
            log.exception("ask_worker.settle_failed")

    async def _execute_run(self, run_id: str) -> dict | None:
        row = await runs.get_run_record(run_id)
        if not row or row["status"] != "queued":
            return None
        if row["cancel_requested"]:
            return runs.cancelled_event(run_id)
        if row["principal_type"] == "member" and not await admin_pool().fetchval(
            "SELECT active FROM iam.members WHERE id=$1 AND tenant_id=$2",
            row["member_id"], row["tenant_id"],
        ):
            return MEMBER_REVOKED
        row = await runs.claim_queued_run(run_id, self.worker_id)
        if not row:
            return None

        heartbeat = asyncio.create_task(self._heartbeat(run_id, self.running_tasks[run_id]))
        try:
            # init_pools 已按 session_user 注册默认只读池，未知角色不能回退到其他租户。
            pool = tenant_reader(row["reader_role"])
            tenant_id = await pool.fetchval("SELECT id FROM iam.tenants") if pool else None
            if tenant_id != row["tenant_id"]:
                raise RuntimeError("company data connection unavailable")
            payload = row["payload"]
            # 旧 checkpoint 的 session_id 已由 Principal.session_key 加过 scope。
            session_key, scope = row["thread_id"], row["scope"]
            events = (
                ask(payload["question"], session_key, scope)
                if row["kind"] == "ask"
                else resume(session_key, payload["value"], scope, card_id=payload["card_id"])
            )
            terminal = None
            with reader_scope(pool):
                async with aclosing(events):
                    async for event in events:
                        if event["event"] in runs.TERMINAL_STATUSES:
                            terminal = event
                        else:
                            try:
                                await queue.publish_event(run_id, event)
                            except RedisError:
                                # 进度丢失不应中止已经开始的查询，终态仍能从 PG 获取。
                                log.warning("ask_worker.progress_unavailable")
            # 耗尽生成器，确保保存追问记忆并释放原会话锁后，才对外暴露终态。
            if not terminal:
                raise RuntimeError("后台执行未产生终态事件")
            return terminal
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)


async def run_ask_worker(stop_event: asyncio.Event | None = None) -> None:
    await AskWorker().run(stop_event or asyncio.Event())


async def main() -> None:
    setup_logging(get_settings().log_level)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if sys.platform == "win32":
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGBREAK):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    try:
        await init_pools()
        await ensure_memory_schema()
        await ensure_dialogue_memory_schema()
        await runs.ensure_ask_runs_schema()
        await run_ask_worker(stop)
    finally:
        await flush_dialogue_memory()
        await close_pools()
        await close_ask_graph()
        await close_redis()
        shutdown_observability()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
