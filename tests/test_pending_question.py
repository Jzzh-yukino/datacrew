from __future__ import annotations

import asyncio
import json
import sys
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.agents.supervisor import close_checkpointer
from app.api.auth import require_api_key
from app.api.main import app
from app.application import ask_service
from app.core.config import get_settings
from app.infra.db import admin_pool
from app.infra.dialogue_memory import (
    ensure_dialogue_memory_schema,
    load_dialogue_memory,
)
from scripts.manage_service_keys import bind_key


@pytest.fixture(scope="module")
def event_loop_policy():
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture
async def client(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(ask_service, "_graph", None)
    key = uuid4().hex
    account = await bind_key("datacrew_ro", f"test-{uuid4().hex}", key)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-API-Key": key},
        ) as client:
            try:
                yield client
            finally:
                await admin_pool().execute(
                    "DELETE FROM iam.service_accounts WHERE id = $1", account,
                )


def sse_events(response: Response) -> list[dict]:
    assert response.status_code == 200
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


async def ask_events(client: AsyncClient, session: str, question: str) -> list[dict]:
    response = await client.post("/ask", json={"session_id": session, "question": question})
    return sse_events(response)


async def test_reopen_and_discard_preserves_last_successful_followup(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "dialogue_memory_enabled", True)
    await ensure_dialogue_memory_schema()
    session = uuid4().hex
    identity = await require_api_key(client.headers["X-API-Key"])
    memory_key = (identity.session_key(session), identity.scope)
    first = (await ask_events(client, session, "2025年3月北京各渠道的订单量"))[-1]
    assert first["event"] == "result" and first["analysis_id"]
    successful_memory = await load_dialogue_memory(*memory_key)
    assert successful_memory and successful_memory["focus"]["filters"]
    question = "上个月各渠道的销售额是多少"
    paused = (await ask_events(client, session, question))[-1]
    assert paused["event"] == "clarification"

    await close_checkpointer()
    monkeypatch.setattr(ask_service, "_graph", None)
    lookup = await client.get("/ask/pending", params={"session_id": session})
    assert lookup.status_code == 200
    card = lookup.json()
    assert card == paused
    assert card["original_question"] == question
    assert card["card_id"]
    blocked = await ask_events(client, session, "上海呢？")
    assert blocked == [card]

    discarded = await client.post(
        "/ask/discard", json={"session_id": session, "card_id": card["card_id"]},
    )
    assert discarded.status_code == 204
    assert (await client.get("/ask/pending", params={"session_id": session})).json() is None
    assert await load_dialogue_memory(*memory_key) == successful_memory
    continued = (await ask_events(client, session, "上海呢？"))[-1]
    assert continued["event"] == "result"
    assert "2025-03-01" in continued["sql"] and "上海" in continued["sql"]


async def test_stale_approval_cannot_resume_a_new_identical_card(client):
    session = uuid4().hex
    question = "给我所有订单列表"
    old = (await ask_events(client, session, question))[-1]
    assert old["event"] == "approval"
    discarded = await client.post(
        "/ask/discard", json={"session_id": session, "card_id": old["card_id"]},
    )
    assert discarded.status_code == 204
    new = (await ask_events(client, session, question))[-1]
    assert new["event"] == "approval" and new["sql"] == old["sql"]
    assert new["card_id"] != old["card_id"]

    decision = {"session_id": session, "value": {"approved": True}}
    stale = await client.post("/ask/resume", json={**decision, "card_id": old["card_id"]})
    assert stale.status_code == 409
    missing = await client.post("/ask/resume", json=decision)
    assert missing.status_code == 400
    stale_discard = await client.post(
        "/ask/discard", json={"session_id": session, "card_id": old["card_id"]},
    )
    assert stale_discard.status_code == 409
    restored = await client.get("/ask/pending", params={"session_id": session})
    assert restored.json() == new
    approved = await client.post(
        "/ask/resume", json={**decision, "card_id": restored.json()["card_id"]},
    )
    result = sse_events(approved)[-1]
    assert result["event"] == "result" and 0 < result["row_count"] <= 1000
    assert (await client.get("/ask/pending", params={"session_id": session})).json() is None
