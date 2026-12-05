"""PostgreSQL 连接管理：管理员池和公司只读池。

安全设计（面试可讲）：
- 默认只读池使用 PG_RO_DSN，公司请求使用各自只读角色
- Agent 执行 SQL 只能走 pg_ro；灌数据/建评测集走 pg_admin
- 连接即权限：把"Agent 不能干什么"下沉到数据库层，而不是只靠应用层校验
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

import asyncpg
from asyncpg import Pool

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

_admin_pool: Pool | None = None
_ro_pool: Pool | None = None
_tenant_pools: dict[str, Pool] = {}
_reader: ContextVar[Pool | None] = ContextVar("tenant_reader", default=None)


async def init_pools() -> None:
    """应用启动时创建双连接池（FastAPI lifespan 调用）。"""
    global _admin_pool, _ro_pool
    s = get_settings()
    if _admin_pool is None:
        _admin_pool = await asyncpg.create_pool(
            s.pg_admin_dsn, min_size=2, max_size=s.pg_pool_max, command_timeout=30
        )
        log.info("pg.admin_pool.ready")
    if _ro_pool is None:
        # 只读池：Agent 的 SQL 执行唯一通道
        _ro_pool = await asyncpg.create_pool(
            s.pg_ro_dsn, min_size=s.pg_pool_min, max_size=s.pg_pool_max, command_timeout=30
        )
        default_role = await _ro_pool.fetchval("SELECT session_user")
        _tenant_pools[default_role] = _ro_pool
        log.info("pg.ro_pool.ready")
    for role, dsn in s.tenant_reader_dsns.items():
        if role in _tenant_pools:
            continue
        pool = await asyncpg.create_pool(
            dsn.get_secret_value(), min_size=1, max_size=s.pg_pool_max, command_timeout=30
        )
        if await pool.fetchval("SELECT session_user") != role:
            await pool.close()
            raise RuntimeError(f"Tenant reader DSN does not authenticate as {role}")
        _tenant_pools[role] = pool


async def close_pools() -> None:
    global _admin_pool, _ro_pool
    for pool in {_admin_pool, _ro_pool, *_tenant_pools.values()} - {None}:
        await pool.close()
    _tenant_pools.clear()
    _admin_pool = _ro_pool = None


def admin_pool() -> Pool:
    """管理员连接池：仅用于数据初始化/评测集管理，禁止 Agent 使用。"""
    if _admin_pool is None:
        raise RuntimeError("admin_pool 未初始化，请先调用 init_pools()")
    return _admin_pool


def ro_pool() -> Pool:
    """返回当前公司的只读池，未设置请求范围时返回默认池。"""
    pool = _reader.get() or _ro_pool
    if pool is None:
        raise RuntimeError("ro_pool 未初始化，请先调用 init_pools()")
    return pool


def tenant_reader(role: str) -> Pool | None:
    return _tenant_pools.get(role)


@asynccontextmanager
async def session_turn_lock(thread_id: str) -> AsyncIterator[bool]:
    """跨 API worker 串行执行同一会话，连接关闭即释放锁。"""
    # 问数仍需借用连接池；执行锁单独连接，避免持锁等待同一个池。
    conn = await asyncpg.connect(get_settings().pg_admin_dsn, timeout=5, command_timeout=5)
    try:
        acquired = await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended($1, 0))",
            f"ask-turn:{thread_id}",
        )
        yield acquired
    finally:
        await conn.close()


@contextmanager
def reader_scope(pool: Pool | None) -> Iterator[None]:
    token = _reader.set(pool)
    try:
        yield
    finally:
        _reader.reset(token)


async def healthcheck() -> dict[str, bool]:
    """探活：供 /health 端点与部署健康检查使用。"""
    result = {}
    for name, pool in (("admin", _admin_pool), ("ro", _ro_pool)):
        try:
            async with pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            result[name] = True
        except Exception:
            result[name] = False
    return result
