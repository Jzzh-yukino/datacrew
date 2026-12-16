"""SQL 交叉核验、语义重试、审批与 SSE。只用内存图，不连接外部服务。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.agents import chat, nodes
from app.agents.llm_mock import mock_chat
from app.agents.prompts import SQL_ARBITRATOR_SYSTEM, SQL_VERIFIER_SYSTEM
from app.agents.supervisor import build_graph
from app.application import ask_service
from app.domain.result_hash import hash_rows, normalize_rows
from app.infra import llm, observability
from app.infra.sql_cache import SqlCache
from eval import result_hash

PRIMARY = "SELECT SUM(pay_amount) FROM biz.orders"
CANDIDATE = "SELECT SUM(gmv_amount) FROM biz.orders"
QUESTION = "各订单的 GMV 合计是多少"
EXPLANATION = "汇总订单的下单金额。"
PASSED = {"matched": True, "sql_explanation": EXPLANATION, "mismatch_reason": None}
SCHEMA = {
    "tables": [
        {"name": "orders", "columns": ["id", "user_id", "pay_amount", "gmv_amount"]},
        {"name": "users", "columns": ["id", "city"]},
    ],
    "metrics": [
        {"metric_name": "订单量", "definition": "所有状态的订单数", "sql_hint": "COUNT(*)"},
        {"metric_name": "GMV", "definition": "成交总额", "sql_hint": "SUM(gmv_amount)"},
    ],
    "matched_values": {"北京": [["users", "city"]]},
}


def _result(sql: str, *values: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "sql": sql,
        "columns": ["total"],
        "rows": [[value] for value in values],
        "row_count": len(values),
        "truncated": False,
        "row_limit_reached": False,
    }


class Pipeline:
    """保留真实图、chat_json 解析、节点、哈希与 checkpoint，仅替换外部调用。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.graph = build_graph(checkpointer=InMemorySaver())
        self.config = ask_service._config("session", "scope")
        self.cache = SqlCache()
        self.put = Mock(wraps=self.cache.put)
        self.execute = AsyncMock(side_effect=lambda sql, **_: _result(sql, 10))
        self.review = AsyncMock(return_value=json.dumps(PASSED))
        self.generate = AsyncMock(side_effect=lambda messages, temperature: json.dumps({
            "sql": CANDIDATE if temperature == 0.4 else PRIMARY,
            "reasoning": "生成器自行判断的口径",
        }))
        self.insight = AsyncMock(return_value="查询完成")
        monkeypatch.setattr(self.cache, "put", self.put)
        monkeypatch.setattr(nodes, "sql_cache", self.cache)
        monkeypatch.setattr(nodes, "execute_sql", self.execute)
        monkeypatch.setattr(nodes, "search_schema", AsyncMock(
            side_effect=lambda *_args, **_kwargs: deepcopy(SCHEMA),
        ))
        monkeypatch.setattr(nodes, "load_allowed_tables", AsyncMock(
            return_value={t["name"]: t["columns"] for t in SCHEMA["tables"]},
        ))
        monkeypatch.setattr(nodes, "load_metric_definitions", AsyncMock(
            return_value=SCHEMA["metrics"],
        ))
        monkeypatch.setattr(nodes, "load_preferences", AsyncMock(return_value={}))
        monkeypatch.setattr(nodes, "load_session_metric", AsyncMock(return_value=None))
        monkeypatch.setattr(nodes, "remember_preference", AsyncMock())
        monkeypatch.setattr(nodes, "_data_as_of", AsyncMock(return_value="2026-09-30"))
        monkeypatch.setattr(nodes, "_data_bounds", AsyncMock(
            return_value=("2025-01-01", "2026-09-30"),
        ))
        monkeypatch.setattr(nodes, "_maybe_chart", AsyncMock(return_value=(None, None)))
        monkeypatch.setattr(chat, "get_chat_fn", lambda: self.chat)
        monkeypatch.setattr(nodes, "get_chat_fn", lambda: self.chat)

    async def chat(
        self, messages: list[dict[str, str]], *, tier: str = "main",
        temperature: float | None = None, **kwargs: Any,
    ) -> str:
        system = messages[0]["content"]
        if system in (SQL_VERIFIER_SYSTEM, SQL_ARBITRATOR_SYSTEM):
            return await self.review(system, messages[1]["content"], tier)
        if "PostgreSQL 专家" in system:
            return await self.generate(messages, temperature)
        if "数据分析师" in system:
            return await self.insight(system)
        return mock_chat(messages)

    async def run(self, question: str = QUESTION, **inputs: Any) -> dict[str, Any]:
        return await self.graph.ainvoke({
            **ask_service._FRESH_TURN_FIELDS,
            "question": question, "session_id": "session", "api_key_hash": "scope", **inputs,
        }, self.config)


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    return Pipeline(monkeypatch)


def test_hash_uses_identical_runtime_and_evaluation_rules() -> None:
    rows = [{"channel": "app", "v": Decimal("1.501")}, {"channel": None, "v": 2}]
    expected = ["1.50|app", "2.00|NULL"]
    assert normalize_rows(rows) == expected
    assert hash_rows(rows) == sha256("\n".join(expected).encode()).hexdigest()
    assert hash_rows(rows) == hash_rows([[2.0, None], [1.5, "app"]])
    assert hash_rows(rows) != hash_rows(rows + rows)
    assert result_hash.hash_rows is hash_rows and result_hash.normalize_rows is normalize_rows


@pytest.mark.parametrize("term", [
    "金额", "销售额", "GMV", "gmv", "营收", "客单价", "件单价", "占比", "比例", "转化",
    "复购", "留存", "同比", "环比", "差值", "差多少", "多多少", "少多少", "排名", "Top",
    "top", "前十", "前10", "前 5", "前三名", "趋势", "平均", "人均", "退款率",
])
def test_high_stakes_markers(term: str) -> None:
    assert nodes.is_high_stakes_query(f"各渠道的{term}")


@pytest.mark.parametrize("question", [
    "前天有多少订单",
    "目前有多少活跃用户",
    "之前的订单数是多少",
    "当前共有多少商品",
])
def test_low_stakes_temporal_qian_is_not_high_stakes(question: str) -> None:
    assert not nodes.is_high_stakes_query(question)


def test_only_confirmed_session_metric_triggers_extra_sampling() -> None:
    question = "优质订单量是多少"
    assert not nodes.is_high_stakes_query(question)
    assert not nodes.is_high_stakes_query(question, {"metric_draft": {"name": "优质订单量"}})
    assert nodes.is_high_stakes_query(question, {"session_metric": {"name": "优质订单量"}})


async def test_session_metric_is_sampled_and_independently_reviewed(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch,
) -> None:
    metric = {"name": "优质订单量", "formula": "统计实付超过 100 元的订单"}
    monkeypatch.setattr(nodes, "load_session_metric", AsyncMock(return_value=metric))
    state = await pipeline.run("优质订单量是多少")
    assert state["sql_origin"] == "free_sql" and state["cross_check"] == "agreed"
    assert sorted(c.args[1] for c in pipeline.generate.await_args_list) == [0.0, 0.4]
    assert metric["formula"] in pipeline.review.await_args.args[1]
    pipeline.put.assert_not_called()


async def test_rule_clarification_preserves_data_anchor_for_review(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nodes, "match_clarification_rule", lambda *_: {
        "term": "用户数", "options": ["下单用户数", "购买用户数"], "question": "哪种用户数？",
    })
    await pipeline.run("这个月的用户数是多少")
    state = await pipeline.graph.ainvoke(Command(resume="购买用户数"), pipeline.config)
    assert state["data_as_of"] == "2026-09-30"
    assert "2026-09-30" in pipeline.generate.await_args.args[0][0]["content"]
    assert "2026-09-30" in pipeline.review.await_args.args[1]
    assert "购买用户数" in pipeline.review.await_args.args[1]


async def test_real_chat_forwards_temperature(monkeypatch: pytest.MonkeyPatch) -> None:
    response = SimpleNamespace(
        content="{}", model="test", prompt_tokens=1, completion_tokens=1,
        latency_ms=1, cost_yuan=0,
    )
    client = SimpleNamespace(chat=AsyncMock(return_value=response))
    monkeypatch.setattr(llm, "get_llm", lambda: client)
    monkeypatch.setattr(observability, "record_generation", Mock())
    monkeypatch.setattr(chat, "get_chat_fn", lambda: chat._real_chat)
    for temp in (None, 0.0, 0.4):
        assert await chat.chat_json([], temperature=temp) == {}
        assert client.chat.await_args.kwargs["temperature"] == temp


async def test_controlled_cache_and_compiler_skip_both_models(pipeline: Pipeline) -> None:
    first = await pipeline.run("北京的订单量")
    second = await pipeline.run("北京的订单量")
    assert [first["sql_origin"], second["sql_origin"]] == [
        "controlled_compiler", "controlled_cache",
    ]
    for state in (first, second):
        assert state["candidate_sql"] is state["candidate_result"] is None
        assert state["cross_check"] == "deterministic"
        assert state["verification"] == {
            "confidence": "high", "consistency": "deterministic", "verdict": "skipped",
            "sql_explanation": state["sql_reasoning"], "warning": None,
        }
    pipeline.put.assert_called_once_with(first["sql_cache_key"], first["sql"])
    assert pipeline.execute.await_count == 2
    pipeline.generate.assert_not_awaited()
    pipeline.review.assert_not_awaited()


async def test_low_stakes_review_is_independent_bounded_and_serialized(pipeline: Pipeline) -> None:
    pipeline.execute.side_effect = lambda sql: _result(sql, 1, 2, 3, 4, "x" * 300, "SIXTH")
    state = await pipeline.run("有多少订单", clarified_answer="所有订单状态")
    assert state["status"] == "done"
    assert state["verification"] == {
        "confidence": "medium", "consistency": "single", "verdict": "passed",
        "sql_explanation": EXPLANATION, "warning": None,
    }
    pipeline.generate.assert_awaited_once()
    pipeline.execute.assert_awaited_once_with(PRIMARY)
    pipeline.put.assert_not_called()
    system, body, tier = pipeline.review.await_args.args
    assert (system, tier) == (SQL_VERIFIER_SYSTEM, "small")
    for value in ("所有订单状态", "2026-09-30", "biz.orders", "所有状态的订单数", PRIMARY):
        assert value in body
    assert "生成器自行判断" not in body
    assert "SIXTH" not in body and "x" * 200 in body and "x" * 201 not in body
    assert state["trace"][1]["detail"]["high_stakes"] is False
    assert state["trace"][1]["detail"]["dual_sample"] is False
    assert state["trace"][2]["detail"]["cross_check"] == "single"
    assert state["trace"][3]["detail"] == {
        "confidence": "medium", "consistency": "single", "verdict": "passed",
    }
    event = ask_service._terminal_event(await pipeline.graph.aget_state(pipeline.config))
    assert event["event"] == "result" and event["verification"] == state["verification"]
    assert "candidate_sql" not in event and "candidate_result" not in event


async def test_fresh_turn_clears_previous_review_even_on_refusal(pipeline: Pipeline) -> None:
    await pipeline.run()
    await ask_service._reset_turn_state(pipeline.graph, "session", "scope")
    snapshot = await pipeline.graph.aget_state(pipeline.config)
    for name in ("candidate_sql", "candidate_result", "cross_check", "verification"):
        assert ask_service._FRESH_TURN_FIELDS[name] is snapshot.values[name] is None
    assert ask_service._FRESH_TURN_FIELDS["verifier_retries"] == 0
    assert snapshot.values["verifier_retries"] == 0
    await pipeline.graph.ainvoke({"question": "订单表有几列"}, pipeline.config)
    event = ask_service._terminal_event(await pipeline.graph.aget_state(pipeline.config))
    assert event["refusal"] and event["verification"] is None
    pipeline.review.assert_awaited_once()


async def test_concurrent_sampling_primary_json_retry_and_agreement(pipeline: Pipeline) -> None:
    started = asyncio.Event()
    exec_started = asyncio.Event()

    async def generate(messages: list[dict[str, str]], temperature: float | None) -> str:
        if temperature == 0.4:
            started.set()
            return json.dumps({"sql": CANDIDATE})
        await asyncio.wait_for(started.wait(), timeout=2)
        if len(messages) == 2:
            return "bad json"
        return json.dumps({"sql": PRIMARY})

    async def execute_concurrent(sql: str, *, approved: bool = False) -> dict[str, Any]:
        if sql == CANDIDATE:
            assert approved is False
            exec_started.set()
            return _result(CANDIDATE, 2.0, 1.50)
        # 若主路与候选路串行执行，这里会等待超时，以此证明双路真实并发执行。
        await asyncio.wait_for(exec_started.wait(), timeout=2)
        return _result(PRIMARY, 1.504, 2)

    pipeline.generate.side_effect = generate
    pipeline.execute.side_effect = execute_concurrent
    state = await pipeline.run()
    assert sorted(c.args[1] for c in pipeline.generate.await_args_list) == [0.0, 0.0, 0.4]
    assert pipeline.execute.await_args_list == [call(PRIMARY), call(CANDIDATE, approved=False)]
    assert state["retry_count"] == 0 and state["candidate_result"] is None
    assert state["trace"][1]["detail"]["high_stakes"] is True
    assert state["trace"][1]["detail"]["dual_sample"] is True
    assert state["cross_check"] == state["trace"][2]["detail"]["cross_check"] == "agreed"
    assert state["verification"] == {
        "confidence": "high", "consistency": "agreed", "verdict": "passed",
        "sql_explanation": EXPLANATION, "warning": None,
    }
    assert pipeline.review.await_args.args[::2] == (SQL_VERIFIER_SYSTEM, "small")
    pipeline.put.assert_not_called()


@pytest.mark.parametrize("selected", ["candidate", "primary"])
async def test_arbitration_switches_all_downstream_evidence(
    pipeline: Pipeline, selected: str,
) -> None:
    primary = _result(PRIMARY, "A1", 2, 3, 4, 5, "A6")
    candidate = _result(CANDIDATE + " LIMIT 20", "B1", 2, 3, 4, 5, "B6")
    candidate.update(columns=["gmv"], row_limit_reached=True)
    pipeline.execute.side_effect = [primary, candidate]
    pipeline.review.return_value = json.dumps({
        "selected": selected, "sql_explanation": EXPLANATION, "reason": "符合问题口径",
    })
    state = await pipeline.run(clarified_answer="含取消订单")
    assert state["cross_check"] == "divergent"
    assert state["verification"] == {
        "confidence": "medium", "consistency": "arbitrated", "verdict": "arbitrated",
        "sql_explanation": EXPLANATION, "warning": None,
    }
    pipeline.review.assert_awaited_once()
    system, body, tier = pipeline.review.await_args.args
    assert (system, tier) == (SQL_ARBITRATOR_SYSTEM, "main")
    for value in (QUESTION, "含取消订单", "2026-09-30", "成交总额", PRIMARY, candidate["sql"],
                  "A1", "B1"):
        assert value in body
    assert "A6" not in body and "B6" not in body
    assert state["candidate_result"] is state["candidate_sql"] is None
    expected = candidate if selected == "candidate" else primary
    assert state["sql_result"] == expected
    assert expected["rows"][0][0] in pipeline.insight.await_args.args[0]
    event = ask_service._terminal_event(await pipeline.graph.aget_state(pipeline.config))
    assert state["sql"] == event["sql"] == expected["sql"]
    for key in ("rows", "columns", "row_limit_reached"):
        assert event[key] == expected[key]
    assert ask_service._report_snapshot(state)["sql"] == expected["sql"]
    pipeline.put.assert_not_called()


@pytest.mark.parametrize("divergent", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
async def test_semantic_mismatch_retries_once_then_passes_or_degrades(
    pipeline: Pipeline, divergent: bool, recovered: bool,
) -> None:
    reason = "没有使用用户指定的时间字段"
    if divergent:
        question = QUESTION
        pipeline.execute.side_effect = [_result(PRIMARY, 10), _result(CANDIDATE, 20)] * 2
        mismatch = {"selected": "neither", "reason": reason}
        success = {"selected": "primary", "reason": "时间正确", "sql_explanation": EXPLANATION}
        prefix = "语义核验未通过（双路分歧）："
    else:
        question = "昨天有多少订单"
        mismatch = {"matched": False, "mismatch_reason": reason}
        success = PASSED
        prefix = "语义核验未通过："
    pipeline.review.side_effect = [
        json.dumps(mismatch), json.dumps(success if recovered else mismatch),
    ]
    state = await pipeline.run(question, clarified_answer="支付时间")
    assert state["status"] == "done" and state["last_error"] is None
    assert state["verifier_retries"] == state["retry_count"] == 1
    assert state["candidate_sql"] is state["candidate_result"] is None
    assert state["sql_result"] == _result(PRIMARY, 10)
    traces = [t["detail"] for t in state["trace"] if t["node"] == "verifier"]
    assert len(traces) == 2 and traces[0] == {
        "confidence": "low",
        "consistency": "divergent" if divergent else "single",
        "verdict": "retry",
        "retry": True,
        "reason": reason,
    }
    retry_prompt = pipeline.generate.await_args.args[0][1]["content"]
    for text in (question, "支付时间", PRIMARY, prefix + reason):
        assert text in retry_prompt
    info = state["verification"]
    if recovered:
        assert info["verdict"] == ("arbitrated" if divergent else "passed")
        assert info["confidence"] == "medium" and info["warning"] is None
    else:
        assert info["verdict"] == "degraded" and info["confidence"] == "low"
        assert info["consistency"] == ("divergent" if divergent else "single")
        assert info["warning"] == reason
    pipeline.insight.assert_awaited_once()


async def test_execution_retry_budget_prevents_semantic_retry(pipeline: Pipeline) -> None:
    pipeline.review.return_value = json.dumps({"matched": False, "mismatch_reason": None})
    result = await nodes.verifier_node({
        "question": QUESTION, "sql_origin": "free_sql", "sql_result": _result(PRIMARY, 10),
        "cross_check": "agreed", "retry_count": nodes.MAX_RETRIES,
    })
    assert result["last_error"] is None
    assert result["verification"]["consistency"] == "agreed"
    assert result["verification"]["verdict"] == "degraded"
    assert "人工复核" in result["verification"]["warning"]


@pytest.mark.parametrize("failure", [TimeoutError(), "truncated{", "{}", '{"matched":"false"}'])
@pytest.mark.parametrize("divergent", [False, True])
async def test_invalid_review_does_not_consume_retry_or_drop_primary(
    pipeline: Pipeline, failure: Any, divergent: bool,
) -> None:
    pipeline.review.side_effect = [failure]
    if divergent:
        pipeline.execute.side_effect = [_result(PRIMARY, 10), _result(CANDIDATE, 20)]
    state = await pipeline.run(QUESTION if divergent else "订单总数")
    assert state["status"] == "done" and state["sql"] == PRIMARY
    assert state["sql_result"] == _result(PRIMARY, 10)
    assert state["retry_count"] == state["verifier_retries"] == 0
    assert state["verification"] == {
        "confidence": "low", "consistency": "divergent" if divergent else "single",
        "verdict": "degraded", "sql_explanation": None,
        "warning": "自动语义核验暂时不可用，请结合查询明细与数据表自行确认。",
    }
    pipeline.review.assert_awaited_once()


@pytest.mark.parametrize("candidate", [
    TimeoutError(), "bad JSON", "{}", '{"sql": " "}', '{"sql": 42}',
    json.dumps({"sql": "  " + PRIMARY.replace(" ", "  \n")}),
])
async def test_missing_or_duplicate_candidate_is_not_executed(
    pipeline: Pipeline, candidate: Any,
) -> None:
    pipeline.generate.side_effect = [json.dumps({"sql": PRIMARY}), candidate]
    state = await pipeline.run()
    assert pipeline.generate.await_count == 2
    pipeline.execute.assert_awaited_once_with(PRIMARY)
    assert state["cross_check"] == "single" and state["candidate_sql"] is None
    assert state["verification"]["verdict"] == "passed"


@pytest.mark.parametrize("failure", [
    {"ok": False, "error_type": "approval_required"},
    {"ok": False, "error_type": "db"},
    TimeoutError(),
])
async def test_candidate_failure_is_best_effort_and_unapproved(
    pipeline: Pipeline, failure: Any,
) -> None:
    pipeline.execute.side_effect = [_result(PRIMARY, 10), failure]
    state = await pipeline.run()
    assert state["status"] == "done" and state["retry_count"] == 0
    assert state["cross_check"] == "single" and state["candidate_result"] is None
    assert state["verification"]["confidence"] == "medium"
    assert pipeline.execute.await_args_list == [call(PRIMARY), call(CANDIDATE, approved=False)]
    assert pipeline.review.await_args.args[::2] == (SQL_VERIFIER_SYSTEM, "small")


@pytest.mark.parametrize("approved", [False, True])
async def test_primary_approval_never_transfers_to_candidate(
    pipeline: Pipeline, approved: bool,
) -> None:
    def guarded(sql: str, *, approved: bool = False) -> dict[str, Any]:
        if approved:
            return _result(sql, 10)
        return {"ok": False, "error_type": "approval_required", "error": "需要审批"}

    pipeline.execute.side_effect = guarded
    await pipeline.run()
    pending = await pipeline.graph.aget_state(pipeline.config)
    assert pending.interrupts[0].value == {"type": "approval", "reason": "需要审批", "sql": PRIMARY}
    assert pipeline.execute.await_args_list == [call(PRIMARY), call(CANDIDATE, approved=False)]
    state = await pipeline.graph.ainvoke(Command(resume={"approved": approved}), pipeline.config)
    # 候选 SQL 永远只能以 approved=False 受控尝试，绝不能获得 approved=True。
    assert call(CANDIDATE, approved=True) not in pipeline.execute.await_args_list
    if approved:
        assert state["status"] == "done" and state["cross_check"] == "single"
        assert pipeline.execute.await_args_list == [
            call(PRIMARY), call(CANDIDATE, approved=False),
            call(PRIMARY), call(CANDIDATE, approved=False),
            call(PRIMARY, approved=True),
        ]
        pipeline.review.assert_awaited_once()
    else:
        assert state["status"] == "failed"
        assert pipeline.execute.await_args_list == [
            call(PRIMARY), call(CANDIDATE, approved=False),
            call(PRIMARY), call(CANDIDATE, approved=False),
        ]
        pipeline.review.assert_not_awaited()


async def test_primary_failures_never_reach_verifier_or_cache(pipeline: Pipeline) -> None:
    pipeline.execute.side_effect = None
    pipeline.execute.return_value = {"ok": False, "error_type": "db", "error": "列不存在"}
    state = await pipeline.run()
    assert state["status"] == "failed" and state["retry_count"] == nodes.MAX_RETRIES == 3
    assert all(
        c == call(PRIMARY) or c == call(CANDIDATE, approved=False)
        for c in pipeline.execute.await_args_list
    )
    pipeline.review.assert_not_awaited()
    pipeline.put.assert_not_called()


async def test_invalidated_controlled_cache_does_not_store_free_repair(pipeline: Pipeline) -> None:
    first = await pipeline.run("北京的订单量")
    pipeline.execute.side_effect = [
        {"ok": False, "error_type": "db", "error": "字段已失效"}, _result(PRIMARY, 10),
    ]
    state = await pipeline.run("北京的订单量")
    assert state["sql_origin"] == "free_sql" and state["retry_count"] == 1
    assert state["verification"]["consistency"] == "single"
    assert pipeline.cache.get(first["sql_cache_key"]) is None
    pipeline.put.assert_called_once()


async def test_mock_clarification_and_self_healing_still_reach_verifier(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat, "get_chat_fn", lambda: chat._mock_chat_async)
    monkeypatch.setattr(nodes, "get_chat_fn", lambda: chat._mock_chat_async)

    def execute(sql: str, *, approved: bool = False) -> dict[str, Any]:
        if "sale_amount" in sql:
            return {"ok": False, "error_type": "db", "error": "sale_amount 不存在"}
        return _result(sql, 10)

    pipeline.execute.side_effect = execute
    await pipeline.run("上个月各渠道的销售额是多少")
    pending = await pipeline.graph.aget_state(pipeline.config)
    assert pending.interrupts[0].value["type"] == "clarification"
    state = await pipeline.graph.ainvoke(Command(resume="实付销售额"), pipeline.config)
    assert state["status"] == "done" and state["retry_count"] == 1
    assert "pay_amount" in state["sql"] and state["verification"]["verdict"] == "passed"
    arbitration = await nodes.verifier_node({
        **state, "cross_check": "divergent", "candidate_result": _result(CANDIDATE, 20),
    })
    assert arbitration["verification"]["verdict"] == "arbitrated"
