"""问数用例：把状态机封装成"问一次/恢复一次"两个用例，API 层只调这里。

分层理由（整洁架构）：API 层不懂 LangGraph，Agent 层不懂 HTTP ——
用例层是两者间唯一的翻译官。将来加 WebSocket / 加定时批量问数，只加用例不加端点。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from typing import Any

import asyncpg
from langgraph.graph import END
from langgraph.types import Command, StateSnapshot

from app.agents.query_planner import city_followup_target, city_order_count_question
from app.agents.supervisor import build_production_graph, close_checkpointer
from app.core.logging import get_logger
from app.infra.db import session_turn_lock
from app.infra.dialogue_memory import (
    augment_question,
    build_memory_context,
    extract_memory_from_turn,
    load_dialogue_memory,
    save_dialogue_memory,
)
from app.tools.schema_search import city_exists

log = get_logger(__name__)
STALE_CARD = "待确认事项已结束或已变更，请刷新并核对待确认事项。"

_graph = None
_graph_lock = asyncio.Lock()


async def close_ask_graph() -> None:
    """池关闭后不可复用旧图和可能已绑定上一事件循环的锁。"""
    global _graph, _graph_lock
    _graph = None
    _graph_lock = asyncio.Lock()
    await close_checkpointer()


async def _get_graph():
    """生产状态机单例（PostgresSaver 构建有 IO，加锁防并发重复构建）。"""
    global _graph
    if _graph is None:
        async with _graph_lock:
            if _graph is None:
                _graph = await build_production_graph()
    return _graph


def _config(session_id: str, api_key_hash: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": f"{api_key_hash}:{session_id}"}}


def _request_details(message: str) -> dict[str, Any]:
    """提示用户补全问题，供下一轮 /ask 使用。"""
    return {
        "event": "result", "status": "done", "summary": message, "refusal": message,
        "sql": None, "columns": None, "rows": None,
    }


def _report_snapshot(values: dict[str, Any]) -> dict[str, Any] | None:
    result = values.get("sql_result") or {}
    if values.get("status") != "done" or not result.get("ok"):
        return None
    return {
        "question": values["question"],
        "summary": (values.get("insight") or {}).get("summary", ""),
        "sql": result["sql"],
        "metric_choice": values.get("clarified_answer"),
        "metric_definition": (values.get("schema_context") or {}).get("session_metric"),
        "columns": result["columns"],
        "rows": result["rows"],
        "row_limit_reached": result.get("row_limit_reached", result.get("truncated", False)),
    }


async def load_analysis_snapshot(
    session_id: str, scope: str, analysis_id: str,
) -> dict[str, Any] | None:
    graph = await _get_graph()
    config = _config(session_id, scope)
    config["configurable"]["checkpoint_id"] = analysis_id
    state = await graph.aget_state(config)
    return None if state.next else _report_snapshot(state.values)


async def _save_turn(
    values: dict[str, Any],
    session_id: str,
    api_key_hash: str,
    question: str,
    previous_memory: dict[str, Any] | None,
) -> None:
    """图结束后把本轮 focus/摘要写回短期记忆；失败不影响已发出的结果。"""
    try:
        memory = extract_memory_from_turn(
            question or str(values.get("question") or ""), values, previous_memory
        )
        await save_dialogue_memory(session_id, api_key_hash, memory)
    except Exception as e:
        log.warning("dialogue.save_turn_failed", extra={"context": {"reason": str(e)[:100]}})


def _node_events(updates: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """将节点进度转换为 SSE，中断由 checkpoint 提供。"""
    for node, update in updates.items():
        if node == "__interrupt__":
            continue
        step = (update.get("trace") or [{}])[-1]
        event = {
            "event": "node_done",
            "node": node,
            "latency_ms": step.get("latency_ms"),
            "detail": step.get("detail", {}),
        }
        # 评测和前端时间线需要看到每次生成的 SQL，包括后续执行失败的 SQL。
        if node == "sql_generator" and update.get("sql"):
            event["sql"] = update["sql"]
        yield event


def _pending_card(state: StateSnapshot) -> dict[str, Any] | None:
    if not state.interrupts:
        return None
    payload = state.interrupts[0].value
    return {
        "event": payload["type"],
        **payload,
        "card_id": state.config["configurable"]["checkpoint_id"],
        "original_question": state.values.get("original_question") or state.values["question"],
    }


def _terminal_event(state: StateSnapshot) -> dict[str, Any]:
    """以本轮 checkpoint 生成中断或结果事件。"""
    if pending := _pending_card(state):
        return pending
    values = state.values
    if values.get("status") == "failed":
        # 失败也要带出生成过的 SQL 与自愈次数：评测报告里"只记结果集不一致、
        # 不记 SQL"等于不可诊断（DC-1 的直接动因）。字段对 SSE 客户端向后兼容。
        return {
            "event": "error",
            "message": values.get("error", "查询失败"),
            "status": "failed",
            "sql": values.get("sql"),
            "retry_count": values.get("retry_count", 0),
            "last_error": values.get("last_error"),
        }
    result = values.get("sql_result") or {}
    rows = result.get("rows")
    analysis_id = state.config["configurable"]["checkpoint_id"] if result.get("ok") else None
    return {
        "event": "result",
        "status": "done",
        "summary": (values.get("insight") or {}).get("summary", ""),
        "sql": values.get("sql"),
        "columns": result.get("columns"),
        "rows": rows,
        "row_count": len(rows) if rows is not None else None,
        "row_limit_reached": result.get("row_limit_reached", False),
        "analysis_id": analysis_id,
        "chart_url": (values.get("insight") or {}).get("chart_url"),
        "retry_count": values.get("retry_count", 0),
        "refusal": values.get("refusal"),
        "verification": values.get("verification"),
    }


async def _run_turn(
    graph,
    value: dict[str, Any] | Command,
    config: dict[str, Any],
    session_id: str,
    api_key_hash: str,
    question: str,
    memory: dict[str, Any] | None,
) -> AsyncGenerator[dict[str, Any], None]:
    checkpoint_config = None
    async with aclosing(
        graph.astream(value, config, stream_mode=["updates", "checkpoints"])
    ) as stream:
        async for mode, chunk in stream:
            if mode == "checkpoints":
                checkpoint_config = chunk["config"]
            else:
                for event in _node_events(chunk):
                    yield event
    if checkpoint_config is None:
        raise RuntimeError("本轮问数没有生成 checkpoint")
    state = await graph.aget_state(checkpoint_config)
    yield _terminal_event(state)
    if not state.interrupts:
        await _save_turn(state.values, session_id, api_key_hash, question, memory)


# 【维护约定】往 AgentState 加"每轮产物"字段时，必须同步加进本字典，否则旧
# checkpoint 的值会漏进新一轮（典型症状：上一轮的 error 挂在新一轮成功结果上）。
# 反过来，**要跨轮保留的字段绝不能进这里**——长期记忆（偏好）刻意不走 AgentState，
# 而是落在 mem.preferences（见 app/infra/memory.py），所以它天然不受本重置影响。
#
# 每轮问数开始前重置的字段（最终审查修复：同 session 二次提问状态污染）。
# 同一身份和会话的 checkpoint 字段会延续到新一轮：不清洗的话，
# 上一轮的 clarified_answer 会让新一轮的歧义问题永不再追问、上一轮的 error
# 文案会挂在新一轮的成功结果上——README"按 session 恢复会话"变成串味。
# trace 是 operator.add 累积通道（刻意保留全量排查询链），不重置。
_FRESH_TURN_FIELDS: dict[str, Any] = {
    "clarified_answer": None,
    "dialogue_context": None,
    "inherited_city": None,
    "schema_context": None,
    "ambiguity": None,
    "data_as_of": None,
    "metric_draft": None,
    "sql": None,
    "sql_origin": None,
    "sql_cache_key": None,
    "sql_reasoning": None,
    "candidate_sql": None,
    "sql_result": None,
    "candidate_result": None,
    "cross_check": None,
    "verifier_retries": 0,
    "verification": None,
    "last_error": None,
    "retry_count": 0,
    "approval": None,
    "insight": None,
    "status": "running",
    "error": None,
    "refusal": None,
}


async def _reset_turn_state(graph, session_id: str, api_key_hash: str = "default") -> None:
    """把上一轮的产物字段清成初值（尽力而为：checkpointer 故障不阻塞提问）。

    必须用 aupdate_state：AsyncPostgresSaver 只允许 async 接口，同步
    update_state 会 InvalidStateError（实测 120 题每题 reset_failed 的根因）。"""
    try:
        await graph.aupdate_state(_config(session_id, api_key_hash), _FRESH_TURN_FIELDS)
    except Exception as e:  # 重置失败不该让用户问不了数，最坏是串味
        log.warning("ask.reset_failed", extra={"context": {"reason": str(e)[:100]}})


async def ask(
    question: str,
    session_id: str,
    api_key_hash: str = "default",
) -> AsyncGenerator[dict[str, Any], None]:
    """问一次：驱动状态机跑到底或跑到中断点，全程产出 SSE 事件。"""
    log.info("ask.start", extra={"context": {"session_id": session_id}})
    config = _config(session_id, api_key_hash)
    async with session_turn_lock(config["configurable"]["thread_id"]) as acquired:
        if not acquired:
            yield {
                "event": "error",
                "status": "failed",
                "message": "当前会话上一条请求还在处理，请稍后重试",
            }
            return
        graph = await _get_graph()
        snapshot = await graph.aget_state(config)
        if pending := _pending_card(snapshot):
            yield pending
            return
        if question.strip().rstrip("。？?") in {"换个指标", "换个指标看看"}:
            yield _request_details("请指定想查看的指标，例如实付销售额、GMV 或订单量。")
            return
        inherited_city = None
        inherited_question = None
        if target := city_followup_target(question):
            city, refresh_month = target
            focus = snapshot.values.get("last_city_order_count")
            try:
                found = await city_exists(city)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
                log.warning(
                    "ask.city_lookup_failed", extra={"context": {"error_type": type(exc).__name__}},
                )
                yield {
                    "event": "error",
                    "status": "failed",
                    "message": "暂时无法核实城市，请稍后重试。",
                }
                return
            if found:
                if focus is None:
                    yield _request_details(
                        f"请补充要查询的指标和时间范围，例如「上个月{city}各渠道的订单量」。"
                    )
                    return
                inherited_city = city
                inherited_question = city_order_count_question(
                    city, focus, refresh_month=refresh_month,
                )
            elif focus is not None or refresh_month:
                yield _request_details(f"当前公司数据中未找到「{city}」，请确认城市名称。")
                return
        memory = await load_dialogue_memory(session_id, api_key_hash)
        graph_question = inherited_question or augment_question(question, memory)
        await _reset_turn_state(graph, session_id, api_key_hash)
        turn_input = {
            "question": graph_question,
            "original_question": question,
            "session_id": session_id,
            "api_key_hash": api_key_hash,
            "dialogue_context": (
                None if inherited_question else build_memory_context(memory, question)
            ),
            "inherited_city": inherited_city,
            "status": "running",
        }
        async with aclosing(
            _run_turn(graph, turn_input, config, session_id, api_key_hash, question, memory)
        ) as events:
            async for event in events:
                yield event


async def pending_card(session_id: str, scope: str) -> dict[str, Any] | None:
    graph = await _get_graph()
    return _pending_card(await graph.aget_state(_config(session_id, scope)))


async def discard_pending(session_id: str, scope: str, card_id: str) -> bool:
    config = _config(session_id, scope)
    async with session_turn_lock(config["configurable"]["thread_id"]) as acquired:
        if not acquired:
            return False
        graph = await _get_graph()
        state = await graph.aget_state(config)
        pending = _pending_card(state)
        if pending is None or pending["card_id"] != card_id:
            return False
        # 清除待运行任务，保留已提交的上下文和历史 checkpoint。
        await graph.aupdate_state(state.config, None, as_node=END)
        return True


async def resume(
    session_id: str,
    value: Any,
    api_key_hash: str = "default",
    *,
    card_id: str,
) -> AsyncGenerator[dict[str, Any], None]:
    """恢复执行：把用户的澄清回答 / 审批决定注入中断点，继续跑。"""
    log.info("ask.resume", extra={"context": {"session_id": session_id}})
    config = _config(session_id, api_key_hash)
    async with session_turn_lock(config["configurable"]["thread_id"]) as acquired:
        if not acquired:
            yield {
                "event": "error",
                "status": "failed",
                "message": "当前会话上一条请求还在处理，请稍后重试",
            }
            return
        graph = await _get_graph()
        state = await graph.aget_state(config)
        pending = _pending_card(state)
        if pending is None or pending["card_id"] != card_id:
            yield {"event": "error", "code": "stale_card", "message": STALE_CARD}
            return
        memory = await load_dialogue_memory(session_id, api_key_hash)
        command = Command(resume={state.interrupts[0].id: value})
        async with aclosing(
            _run_turn(
                graph, command, config, session_id, api_key_hash,
                pending["original_question"], memory,
            )
        ) as events:
            async for event in events:
                yield event
