from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import asyncpg
from httpx import ASGITransport, AsyncClient

from app.api.main import app
from app.application import ask_service
from app.core.config import get_settings
from scripts.manage_service_keys import bind_key


def test_city_followup_keeps_resolved_month_and_grouping_after_restart(monkeypatch) -> None:
    settings = get_settings()
    key, other_key = uuid4().hex, uuid4().hex
    accounts = [f"test-{uuid4().hex}" for _ in range(2)]
    monkeypatch.setattr(settings, "dialogue_memory_enabled", False)
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(ask_service, "_graph", None)
    session = uuid4().hex
    channel = uuid4().hex[:12]

    async def scenario() -> None:
        db = await asyncpg.connect(settings.pg_admin_dsn)
        other_tenant = None

        async def add_order(city: str, month: int) -> None:
            await db.execute(
                """
                INSERT INTO biz.orders(user_id, channel, gmv_amount, pay_amount,
                                       order_status, created_at)
                SELECT min(id), $1, 1, 1, 'paid', $2 FROM biz.users WHERE city=$3
                """,
                channel, datetime(2088, month, 10, tzinfo=UTC), city,
            )

        async def ask(client, question: str, session_id: str, caller: str = key) -> dict:
            response = await client.post(
                "/ask",
                json={"question": question, "session_id": session_id},
                headers={"X-API-Key": caller},
            )
            assert response.status_code == 200
            events = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            assert events
            return events[-1]

        try:
            for name, credential in zip(accounts, (key, other_key), strict=True):
                await bind_key("datacrew_ro", name, credential)
            await add_order("北京", 3)
            await add_order("上海", 3)
            await add_order("上海", 4)
            async with (
                app.router.lifespan_context(app),
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
            ):
                first = await ask(client, "上个月北京各渠道的订单量", session)
                assert first["rows"] == [[channel, 1]]

            monkeypatch.setattr(ask_service, "_graph", None)
            # 城市索引已在首轮建立，之后新增的城市尚未入索引。
            await db.executemany(
                "INSERT INTO biz.users(name, city, channel_source) VALUES ($1, $2, 'app')",
                [(channel, "云栖"), (channel, "青屿")],
            )
            other_tenant = await db.fetchval(
                "INSERT INTO iam.tenants(name, reader_role) VALUES ($1, $2) RETURNING id",
                "测试公司", f"test-city-{channel}",
            )
            await db.execute(
                "INSERT INTO biz.users(tenant_id, name, city, channel_source)"
                " VALUES ($1, $2, '蓝湾', 'app')",
                other_tenant, channel,
            )
            await add_order("云栖", 3)
            await add_order("上海", 3)
            await add_order("北京", 5)
            async with (
                app.router.lifespan_context(app),
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
            ):
                followup = await ask(client, "上海呢？", session)
                assert followup.get("rows") == [[channel, 2]], followup
                assert "2088年3月上海各渠道的订单量" in followup["summary"]
                uncached = await ask(client, "云栖呢？", session)
                assert uncached["rows"] == [[channel, 1]], uncached
                assert "2088年3月云栖各渠道的订单量" in uncached["summary"]
                missing = await ask(client, "蓝湾呢？", session)
                assert missing["sql"] is None
                assert "未找到" in missing["summary"] and "蓝湾" in missing["summary"]
                empty = await ask(client, "青屿呢？", session)
                assert empty["rows"] == []
                assert "该月没有订单记录" in empty["summary"]
                total_session = uuid4().hex
                await ask(client, "2088年3月北京的订单量", total_session)
                zero = await ask(client, "青屿呢？", total_session)
                assert zero["rows"] == [[0]]
                assert "订单量为 0" in zero["summary"]
                unspecified = await ask(client, "换个指标看看", session)
                assert not unspecified.get("sql") and not unspecified.get("rows")
                assert "请指定" in unspecified["summary"]
                for session_id, caller in ((uuid4().hex, key), (session, other_key)):
                    isolated = await ask(client, "上海呢？", session_id, caller)
                    assert not isolated.get("rows")
                    assert "请补充" in isolated["summary"]
                explicit = await ask(client, "现在看上个月的上海", session)
                assert explicit["rows"] == [[channel, 1]]
                assert "2088年4月上海各渠道的订单量" in explicit["summary"]
        finally:
            await db.execute("DELETE FROM biz.orders WHERE channel=$1", channel)
            await db.execute("DELETE FROM biz.users WHERE name=$1", channel)
            if other_tenant is not None:
                await db.execute("DELETE FROM iam.tenants WHERE id=$1", other_tenant)
            await db.execute(
                "DELETE FROM iam.service_accounts WHERE name = ANY($1::text[])", accounts,
            )
            await db.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(scenario())
