"""FastAPI 接入层：鉴权、限流、SSE 流式问数端点。

端点：
    GET  /health          探活（DB/Redis/存储）
    POST /ask             问数（SSE 流式返回节点进度/澄清/审批/结果）
    POST /ask/resume      恢复执行（回答澄清 / 审批决定）

安全（与简历叙事对应）：
    - 成员 JWT 和服务账号 API Key 鉴权
    - token bucket 限流：按调用方计数（Redis 实现，多 worker 一致）
    - 输入长度限制：防超长 prompt 攻击
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated
from uuid import UUID

from asyncpg import Pool
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import ValidationError

from app.agents.state import MetricDecision
from app.agents.supervisor import close_checkpointer
from app.api.auth import Principal, PrincipalAuth, ServiceAuth
from app.api.auth import router as auth_router
from app.api.reports import router as reports_router
from app.application.ask_service import ask, resume
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.infra.cache import close_redis, token_bucket
from app.infra.cache import healthcheck as redis_health
from app.infra.db import close_pools, init_pools, reader_scope, tenant_reader
from app.infra.db import healthcheck as pg_health
from app.infra.dialogue_memory import (
    ensure_dialogue_memory_schema,
    flush_dialogue_memory,
)
from app.infra.memory import ensure_memory_schema
from app.infra.observability import shutdown as shutdown_observability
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
    log.info("api.started")
    cache_cleanup = asyncio.create_task(_prune_sql_cache_periodically())
    try:
        yield
    finally:
        cache_cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cache_cleanup
        await flush_dialogue_memory()
        await close_pools()
        await close_checkpointer()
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


def _sse(event: dict) -> str:
    """SSE 帧：event: <type> + data: <json>。"""
    return f"event: {event['event']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.post("/ask")
async def ask_endpoint(
    request: Request, identity: Annotated[Principal, Depends(rate_limit)],
) -> StreamingResponse:
    """问数入口（SSE）。body: {"question": "...", "session_id": "..."}"""
    body = await request.json()
    question = (body.get("question") or "").strip()
    session_id = body.get("session_id") or "default"
    if not question:
        raise HTTPException(status_code=400, detail="question is required")
    if len(question) > MAX_QUESTION_LEN:
        raise HTTPException(status_code=400, detail=f"question too long (max {MAX_QUESTION_LEN})")

    pool, scope, session_id = await _ask_identity(identity, session_id)

    async def gen() -> AsyncIterator[str]:
        try:
            with reader_scope(pool):
                async for event in ask(question, session_id, scope):
                    yield _sse(event)
        except Exception as e:  # 兜底：任何未预期错误都以 SSE 错误事件返回，不挂断连接
            log.exception("ask.failed")
            yield _sse({"event": "error", "message": str(e)})

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/ask/resume")
async def resume_endpoint(
    request: Request, identity: Annotated[Principal, Depends(rate_limit)],
) -> StreamingResponse:
    """恢复执行（SSE）。body: {"session_id": "...", "value": "澄清回答" 或 {"approved": true}}"""
    body = await request.json()
    session_id = body.get("session_id") or "default"
    if "value" not in body:
        raise HTTPException(status_code=400, detail="value is required")
    # 最终审查修复：早期不校验 value 与挂起中断的匹配关系——澄清中断收到
    # {"approved": true} 被当成澄清回答吞掉；对没有挂起中断的 session resume
    # 也返回 200 + 旧终态。现在先查状态机当前有没有挂起中断、类型对不对。
    from app.application.ask_service import pending_interrupt

    pool, scope, session_id = await _ask_identity(identity, session_id)
    interrupt = await pending_interrupt(session_id, scope)
    if interrupt is None:
        raise HTTPException(status_code=409, detail="没有等待恢复的中断（会话未暂停）")
    pending = interrupt.value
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

    async def gen() -> AsyncIterator[str]:
        try:
            with reader_scope(pool):
                async for event in resume(session_id, value, scope, interrupt_id=interrupt.id):
                    yield _sse(event)
        except Exception as e:
            log.exception("resume.failed")
            yield _sse({"event": "error", "message": str(e)})

    return StreamingResponse(gen(), media_type="text/event-stream")


async def _ask_identity(
    identity: Principal, session_id: str,
) -> tuple[Pool, str, str]:
    if not isinstance(session_id, str) or len(session_id) > 128:
        raise HTTPException(status_code=400, detail="invalid session ID")
    pool = tenant_reader(identity.reader_role)
    if pool is None or await pool.fetchval("SELECT id FROM iam.tenants") != identity.tenant_id:
        raise HTTPException(status_code=503, detail="company data connection unavailable")
    return pool, identity.scope, identity.session_key(session_id)
