"""FastAPI 接入层：鉴权、限流、SSE 流式问数端点。

端点：
    GET  /health          探活（DB/Redis/存储）
    POST /ask/runs        创建后台问数任务，按 run_id 订阅、续看或取消
    POST /ask             问数（SSE 流式返回节点进度/澄清/审批/结果）
    GET  /ask/pending     查询当前会话的待确认事项
    POST /ask/discard     放弃当前会话的待确认事项
    POST /ask/resume      恢复执行（回答澄清 / 审批决定）

安全（与简历叙事对应）：
    - 成员 JWT 和服务账号 API Key 鉴权
    - token bucket 限流：按调用方计数（Redis 实现，多 worker 一致）
    - 输入长度限制：防超长 prompt 攻击
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from typing import Annotated
from uuid import UUID

from asyncpg import Pool
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from app.agents.state import MetricDecision
from app.api.auth import Member, Principal, PrincipalAuth, ServiceAuth
from app.api.auth import router as auth_router
from app.api.reports import router as reports_router
from app.application.ask_run_service import (
    QueueUnavailableError,
    RunConflictError,
    RunNotFoundError,
    RunOwner,
    cancel_run,
    create_ask_run,
    create_resume_run,
    ensure_ask_runs_schema,
    event_cursor,
    get_active_run,
    get_run_for_scope,
    stream_run_events,
)
from app.application.ask_service import STALE_CARD, close_ask_graph, discard_pending, pending_card
from app.application.ask_worker import run_ask_worker
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.infra.cache import close_redis, token_bucket
from app.infra.cache import healthcheck as redis_health
from app.infra.db import close_pools, init_pools, tenant_reader
from app.infra.db import healthcheck as pg_health
from app.infra.dialogue_memory import (
    ensure_dialogue_memory_schema,
    flush_dialogue_memory,
)
from app.infra.memory import ensure_memory_schema
from app.infra.observability import shutdown as shutdown_observability
from app.infra.report_dispatcher import dispatch_reports
from app.infra.sql_cache import sql_cache
from app.infra.storage import get_storage

log = get_logger(__name__)

MAX_QUESTION_LEN = 500


async def _prune_sql_cache_periodically() -> None:
    while True:
        await asyncio.sleep(60)
        sql_cache.prune_expired()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    setup_logging(get_settings().log_level)
    await init_pools()
    # 记忆表幂等创建（已存在则 no-op）：老库/CI 库不必手工跑 DDL 就能获得记忆能力
    await ensure_memory_schema()
    await ensure_dialogue_memory_schema()
    await ensure_ask_runs_schema()
    stop = asyncio.Event()
    worker = None
    if get_settings().ask_worker_embedded:
        worker = asyncio.create_task(run_ask_worker(stop))
    log.info("api.started")
    cache_cleanup = asyncio.create_task(_prune_sql_cache_periodically())
    report_dispatch = asyncio.create_task(dispatch_reports())
    try:
        yield
    finally:
        if worker:
            stop.set()
            try:
                await asyncio.wait_for(worker, timeout=10.0)
            except TimeoutError:
                log.warning("api.ask_worker_shutdown_timeout")
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
        cache_cleanup.cancel()
        report_dispatch.cancel()
        with suppress(asyncio.CancelledError):
            await cache_cleanup
        with suppress(asyncio.CancelledError):
            await report_dispatch
        await flush_dialogue_memory()
        await close_pools()
        await close_ask_graph()
        await close_redis()
        shutdown_observability()
        log.info("api.stopped")


app = FastAPI(title="DataCrew API", version="0.2.0", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(reports_router)

async def rate_limit(identity: PrincipalAuth) -> Principal:
    """按成员或服务账号限流，同一服务账号的多个 Key 共用配额。"""
    settings = get_settings()
    allowed = await token_bucket(
        f"ratelimit:{identity.scope}", settings.rate_limit_per_min, settings.rate_limit_per_min
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    return identity


# 兼容本地演示工具的无主文件。在线问数生成的图表走独立的归属校验。
try:
    get_storage()  # 实例化即确保本地根目录存在

    @app.get("/files/{path:path}")
    async def files(path: str, service: ServiceAuth) -> FileResponse:
        """本地演示图表下载，拒绝普通服务账号访问无主文件。"""
        from pathlib import Path as _Path

        if not service.development_only:
            raise HTTPException(status_code=404, detail="文件不存在")
        root_dir = _Path(get_settings().storage_local_root).resolve()
        target = (root_dir / path).resolve()
        # 路径穿越防护：解析后的绝对路径必须仍在存储根内
        if not target.is_relative_to(root_dir):
            raise HTTPException(status_code=400, detail="非法路径")
        if target.relative_to(root_dir).parts[:1] == ("private-charts",):
            raise HTTPException(status_code=404, detail="文件不存在")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(target)

except Exception:
    pass


@app.get("/charts/{chart_id}")
async def principal_chart(chart_id: UUID, identity: PrincipalAuth) -> Response:
    storage = get_storage()
    key = f"private-charts/{identity.scope}/{chart_id}.svg"
    if not storage.exists(key):
        raise HTTPException(status_code=404, detail="文件不存在")
    return Response(
        storage.get(key), media_type="image/svg+xml", headers={"Cache-Control": "no-store"},
    )

@app.get("/health")
async def health() -> dict:
    """探活：DB 双池 / Redis / 对象存储。"""
    pg = await pg_health()
    redis_ok = await redis_health()
    storage_ok = True
    try:
        get_storage()
    except Exception:
        storage_ok = False
    ok = all(pg.values()) and redis_ok and storage_ok
    return {"ok": ok, "postgres": pg, "redis": redis_ok, "storage": storage_ok}


SubmissionAuth = Annotated[Principal, Depends(rate_limit)]


@app.exception_handler(RunNotFoundError)
async def run_not_found(_request: Request, _exc: RunNotFoundError) -> JSONResponse:
    return JSONResponse({"detail": "问数任务不存在"}, status_code=404)


@app.exception_handler(QueueUnavailableError)
async def queue_unavailable(_request: Request, exc: QueueUnavailableError) -> JSONResponse:
    return JSONResponse({"detail": exc.detail}, status_code=503)


@app.exception_handler(RunConflictError)
async def run_conflict(_request: Request, exc: RunConflictError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.detail, "active_run_id": exc.active_run_id}, status_code=409,
    )


def _sse(event: dict, sid: str | None = None, *, legacy: bool = False) -> str:
    name = f"event: {event['event']}\n"
    identifier = f"id: {sid}\n" if sid else ""
    # 旧客户端按 event: 前缀识别进度帧。
    fields = name + identifier if legacy else identifier + name
    return f"{fields}data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _stream(
    run_id: UUID, scope: str, cursor: str | None = None, *, legacy: bool = False,
) -> StreamingResponse:
    async def frames() -> AsyncGenerator[str, None]:
        async with aclosing(stream_run_events(run_id, scope, cursor)) as events:
            async for sid, event in events:
                if event is None:
                    yield ": ping\n\n"
                elif not legacy or event["event"] != "accepted":
                    yield _sse(event, sid, legacy=legacy)

    return StreamingResponse(
        frames(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/ask/runs", status_code=202)
async def submit_ask(request: Request, identity: SubmissionAuth) -> dict:
    body = await request.json()
    question = body.get("question")
    session_id = body.get("session_id") or "default"
    if not isinstance(question, str) or not question.strip():
        raise HTTPException(status_code=400, detail="question is required")
    question = question.strip()
    if len(question) > MAX_QUESTION_LEN:
        raise HTTPException(status_code=400, detail=f"question too long (max {MAX_QUESTION_LEN})")
    await _ask_identity(identity, session_id)
    return await create_ask_run(question, session_id, _run_owner(identity))


@app.get("/ask/runs/active")
async def active_run(
    identity: PrincipalAuth, response: Response, session_id: str = "default",
) -> dict | None:
    await _ask_identity(identity, session_id)
    response.headers["Cache-Control"] = "no-store"
    return await get_active_run(session_id, identity.scope)


@app.get("/ask/runs/{run_id}/events")
async def run_events(run_id: UUID, request: Request, identity: PrincipalAuth) -> StreamingResponse:
    # 必须在 StreamingResponse 发送 HTTP 200 之前校验归属和游标。
    await get_run_for_scope(run_id, identity.scope)
    try:
        cursor = event_cursor(request.headers.get("Last-Event-ID"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _stream(run_id, identity.scope, cursor)


@app.post("/ask/runs/{run_id}/cancel")
async def cancel_endpoint(run_id: UUID, identity: PrincipalAuth) -> dict:
    return await cancel_run(run_id, identity.scope)


@app.post("/ask")
async def ask_endpoint(request: Request, identity: SubmissionAuth) -> StreamingResponse:
    try:
        run = await submit_ask(request, identity)
    except RunConflictError as exc:
        event = {"event": "error", "status": "failed", "message": exc.detail}
        return StreamingResponse(iter([_sse(event)]), media_type="text/event-stream")
    return _stream(UUID(run["run_id"]), identity.scope, legacy=True)


@app.get("/ask/pending")
async def get_pending(
    identity: Annotated[Principal, Depends(rate_limit)], response: Response,
    session_id: str = "default",
) -> dict | None:
    _, scope, session_key = await _ask_identity(identity, session_id)
    response.headers["Cache-Control"] = "no-store"
    return await pending_card(session_key, scope)


@app.post("/ask/discard", status_code=204)
async def discard_endpoint(
    request: Request, identity: Annotated[Principal, Depends(rate_limit)],
) -> Response:
    body = await request.json()
    card_id = body.get("card_id")
    if not isinstance(card_id, str) or not card_id:
        raise HTTPException(status_code=400, detail="card_id is required")
    _, scope, session_id = await _ask_identity(identity, body.get("session_id") or "default")
    if not await discard_pending(session_id, scope, card_id):
        raise HTTPException(status_code=409, detail=STALE_CARD)
    return Response(status_code=204)


@app.post("/ask/runs/resume", status_code=202)
async def submit_resume(request: Request, identity: SubmissionAuth) -> dict:
    """新旧恢复端点共用卡片校验，执行时再在会话锁内复核。"""
    body = await request.json()
    session_id = body.get("session_id") or "default"
    if "value" not in body:
        raise HTTPException(status_code=400, detail="value is required")
    card_id = body.get("card_id")
    if not isinstance(card_id, str) or not card_id:
        raise HTTPException(status_code=400, detail="card_id is required")
    _, scope, session_key = await _ask_identity(identity, session_id)
    pending = await pending_card(session_key, scope)
    if pending is None or pending["card_id"] != card_id:
        raise HTTPException(status_code=409, detail=STALE_CARD)
    value = body["value"]
    if pending["type"] == "metric_confirmation":
        try:
            decision = MetricDecision.model_validate(value)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail="请提交草案 ID、版本、摘要及确认决定",
            ) from exc
        if not decision.matches(pending["draft"]):
            raise HTTPException(status_code=409, detail="口径草案已变更，请重新提问")
    elif pending["type"] == "clarification" and not isinstance(value, str):
        raise HTTPException(status_code=400, detail="澄清中断需要字符串形式的回答")
    elif pending["type"] == "approval" and (
        not isinstance(value, dict) or set(value) != {"approved"}
        or not isinstance(value["approved"], bool)
    ):
        raise HTTPException(status_code=400, detail='审批中断需要 {"approved": true/false} 对象')

    return await create_resume_run(
        session_id, card_id, value, _run_owner(identity),
        original_question=pending.get("original_question"),
    )


@app.post("/ask/resume")
async def resume_endpoint(request: Request, identity: SubmissionAuth) -> StreamingResponse:
    try:
        run = await submit_resume(request, identity)
    except RunConflictError as exc:
        event = {"event": "error", "status": "failed", "message": exc.detail}
        return StreamingResponse(iter([_sse(event, legacy=True)]), media_type="text/event-stream")
    return _stream(UUID(run["run_id"]), identity.scope, legacy=True)


def _run_owner(identity: Principal) -> RunOwner:
    member = isinstance(identity, Member)
    return RunOwner(
        scope=identity.scope,
        tenant_id=identity.tenant_id,
        reader_role=identity.reader_role,
        principal_type="member" if member else "service",
        member_id=identity.id if member else None,
    )


async def _ask_identity(
    identity: Principal, session_id: str,
) -> tuple[Pool, str, str]:
    if not isinstance(session_id, str) or len(session_id) > 128:
        raise HTTPException(status_code=400, detail="invalid session ID")
    pool = tenant_reader(identity.reader_role)
    if pool is None or await pool.fetchval("SELECT id FROM iam.tenants") != identity.tenant_id:
        raise HTTPException(status_code=503, detail="company data connection unavailable")
    return pool, identity.scope, identity.session_key(session_id)
