"""问数用例：把状态机封装成"问一次/恢复一次"两个用例，API 层只调这里。

分层理由（整洁架构）：API 层不懂 LangGraph，Agent 层不懂 HTTP ——
用例层是两者间唯一的翻译官。将来加 WebSocket / 加定时批量问数，只加用例不加端点。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from langgraph.types import Command, Interrupt

from app.agents.query_planner import city_followup_target, city_order_count_question
from app.agents.supervisor import build_production_graph
from app.core.logging import get_logger
from app.infra.dialogue_memory import (
    augment_question,
    build_memory_context,
    dialogue_lock,
    extract_memory_from_turn,
    load_dialogue_memory,
    save_dialogue_memory,
)
from app.tools.schema_search import load_dimension_index

log = get_logger(__name__)

_graph = None
_graph_lock = asyncio.Lock()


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
    graph,
    session_id: str,
    api_key_hash: str,
    question: str,
    previous_memory: dict[str, Any] | None,
) -> None:
    """图结束后把本轮 focus/摘要写回短期记忆；失败不影响已发出的结果。"""
    try:
        state = await graph.aget_state(_config(session_id, api_key_hash))
        values = dict(state.values or {})
    except Exception as e:
        log.warning("dialogue.state_read_failed", extra={"context": {"reason": str(e)[:100]}})
        return
    try:
        memory = extract_memory_from_turn(
            question or str(values.get("question") or ""), values, previous_memory
        )
        await save_dialogue_memory(session_id, api_key_hash, memory)
    except Exception as e:
        log.warning("dialogue.save_turn_failed", extra={"context": {"reason": str(e)[:100]}})


async def _node_events(
    chunks: AsyncIterator[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    """把 astream(updates) 的 chunk 流转成 node_done 事件。

    langgraph 1.x 的 updates 模式：普通节点产出 {节点名: 状态增量dict}；
    中断时产出 {'__interrupt__': (Interrupt(...),)} —— 值是 tuple，
    且中断点没有完整节点更新。中断事件统一由 _events_after_stream 从
    aget_state 读取，这里跳过即可。
    """
    async for chunk in chunks:
        for node, update in chunk.items():
            if node == "__interrupt__":
                continue
            step = (update.get("trace") or [{}])[-1]
            event = {
                "event": "node_done",
                "node": node,
                "latency_ms": step.get("latency_ms"),
                "detail": step.get("detail", {}),
            }
            # 生成节点的 SQL 一并带出：评测报告要能逐题回溯"到底生成了什么"
            # （DC-1），前端时间线也据此展示自愈前后的 SQL 变化。失败路径
            # 的 SQL 不在 result 事件里，只能靠这里留下每次尝试的痕迹。
            if node == "sql_generator" and update.get("sql"):
                event["sql"] = update["sql"]
            yield event


async def _events_after_stream(graph, config) -> AsyncIterator[dict[str, Any]]:
    """流结束后判定终态：中断（澄清/审批）还是出结果。"""
    state = await graph.aget_state(config)
    for task in state.tasks:
        if task.interrupts:
            payload = task.interrupts[0].value
            yield {"event": payload["type"], **payload}
            return
    values = state.values
    if values.get("status") == "failed":
        # 失败也要带出生成过的 SQL 与自愈次数：评测报告里"只记结果集不一致、
        # 不记 SQL"等于不可诊断（DC-1 的直接动因）。字段对 SSE 客户端向后兼容。
        yield {
            "event": "error",
            "message": values.get("error", "查询失败"),
            "status": "failed",
            "sql": values.get("sql"),
            "retry_count": values.get("retry_count", 0),
            "last_error": values.get("last_error"),
        }
        return
    result = values.get("sql_result") or {}
    rows = result.get("rows")
    analysis_id = state.config["configurable"]["checkpoint_id"] if result.get("ok") else None
    yield {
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
    }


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
    "inherited_city_context": None,
    "schema_context": None,
    "ambiguity": None,
    "data_as_of": None,
    "metric_draft": None,
    "sql": None,
    "sql_origin": None,
    "sql_cache_key": None,
    "sql_reasoning": None,
    "sql_result": None,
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
) -> AsyncIterator[dict[str, Any]]:
    """问一次：驱动状态机跑到底或跑到中断点，全程产出 SSE 事件。"""
    if question.strip().rstrip("。？?") in {"换个指标", "换个指标看看"}:
        yield _request_details("请指定想查看的指标，例如实付销售额、GMV 或订单量。")
        return
    graph = await _get_graph()
    log.info("ask.start", extra={"context": {"session_id": session_id}})
    async with dialogue_lock(session_id, api_key_hash) as acquired:
        if not acquired:
            yield {
                "event": "error",
                "status": "failed",
                "message": "当前会话上一条请求还在处理，请稍后重试",
            }
            return
        config = _config(session_id, api_key_hash)
        inherited_question = None
        if target := city_followup_target(question):
            city, refresh_month = target
            dimensions = await load_dimension_index()
            if ["users", "city"] in dimensions.get(city, []):
                snapshot = await graph.aget_state(config)
                focus = snapshot.values.get("last_city_order_count")
                if focus is None:
                    yield _request_details(
                        f"请补充要查询的指标和时间范围，例如「上个月{city}各渠道的订单量」。"
                    )
                    return
                inherited_question = city_order_count_question(
                    city, focus, refresh_month=refresh_month,
                )
        memory = await load_dialogue_memory(session_id, api_key_hash)
        graph_question = inherited_question or augment_question(question, memory)
        await _reset_turn_state(graph, session_id, api_key_hash)
        async for ev in _node_events(
            graph.astream(
                {
                    "question": graph_question,
                    "session_id": session_id,
                    "api_key_hash": api_key_hash,
                    "dialogue_context": (
                        None if inherited_question else build_memory_context(memory, question)
                    ),
                    "inherited_city_context": inherited_question is not None,
                    "status": "running",
                },
                config,
                stream_mode="updates",
            )
        ):
            yield ev
        async for ev in _events_after_stream(graph, config):
            yield ev
        await _save_turn(graph, session_id, api_key_hash, question, memory)


async def pending_interrupt(session_id: str, api_key_hash: str) -> Interrupt | None:
    """读取指定身份和会话当前的中断。"""
    graph = await _get_graph()
    try:
        state = await graph.aget_state(_config(session_id, api_key_hash))
        for task in state.tasks:
            if task.interrupts:
                return task.interrupts[0]
    except Exception as e:
        log.warning("resume.pending_check_failed",
                   extra={"context": {"reason": str(e)[:80]}})
    return None

async def resume(
    session_id: str,
    value: Any,
    api_key_hash: str = "default",
    *,
    interrupt_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """恢复执行：把用户的澄清回答 / 审批决定注入中断点，继续跑。"""
    graph = await _get_graph()
    log.info("ask.resume", extra={"context": {"session_id": session_id}})
    async with dialogue_lock(session_id, api_key_hash) as acquired:
        if not acquired:
            yield {
                "event": "error",
                "status": "failed",
                "message": "当前会话上一条请求还在处理，请稍后重试",
            }
            return
        if interrupt_id is not None:
            pending = await pending_interrupt(session_id, api_key_hash)
            if pending is None or pending.id != interrupt_id:
                yield {"event": "error", "message": "等待恢复的请求已变更，请重新提问。"}
                return
            value = {interrupt_id: value}
        memory = await load_dialogue_memory(session_id, api_key_hash)
        config = _config(session_id, api_key_hash)
        async for ev in _node_events(
            graph.astream(
                Command(resume=value), config, stream_mode="updates"
            )
        ):
            yield ev
        async for ev in _events_after_stream(graph, config):
            yield ev
        question = (memory or {}).get("last_user_text") or ""
        await _save_turn(graph, session_id, api_key_hash, question, memory)
