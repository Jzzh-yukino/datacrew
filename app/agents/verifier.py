"""SQL 语义核验与高风险双路交叉核验模块。"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Literal

from pydantic import BaseModel, StrictBool

from app.agents.chat import chat_json
from app.agents.prompts import SQL_ARBITRATOR_SYSTEM, SQL_VERIFIER_SYSTEM
from app.agents.state import AgentState, CrossCheck, VerificationInfo
from app.core.logging import get_logger
from app.domain.result_hash import hash_rows

log = get_logger(__name__)

MAX_RETRIES = 3
MAX_CELL_CHARS = 200
MAX_CONTEXT_CHARS = 4000
CONTROLLED_ORIGINS = frozenset({"controlled_compiler", "controlled_cache"})
CLEAR_CROSS_CHECK: dict[str, Any] = {
    "candidate_sql": None,
    "candidate_result": None,
    "cross_check": None,
}

_HIGH_STAKES_MARKERS = (
    "金额", "销售额", "gmv", "营收", "成交额", "利润", "客单价", "件单价",
    "占比", "比例", "转化", "复购", "留存", "同比", "环比", "差值", "差多少",
    "多多少", "少多少", "排名", "排行", "top", "趋势", "平均", "人均", "退款率",
)
# 只把“前N / 前十 / 前三名”等排行表述视为高风险，避免误伤“前天/目前/之前/当前”。
_RANK_PREFIX_RE = re.compile(r"前\s*(?:\d+|[一二三四五六七八九十两]+)")


def step_trace(node: str, started: float, **detail: Any) -> dict[str, Any]:
    latency_ms = int((time.perf_counter() - started) * 1000)
    return {"node": node, "latency_ms": latency_ms, "detail": detail}


def is_controlled_origin(origin: str | None) -> bool:
    return origin in CONTROLLED_ORIGINS


def is_high_stakes_query(question: str, schema_context: dict[str, Any] | None = None) -> bool:
    """金额、核心指标、复杂分析和已确认的会话口径需要双路采样。"""
    normalized = question.lower()
    return (
        bool((schema_context or {}).get("session_metric"))
        or any(marker in normalized for marker in _HIGH_STAKES_MARKERS)
        or bool(_RANK_PREFIX_RE.search(question))
    )


def question_with_clarification(state: AgentState) -> str:
    question = state["question"]
    if answer := state.get("clarified_answer"):
        return f"{question}（用户已明确：{answer}）"
    return question


def distinct_candidate(sql: str, candidate: str | None) -> str | None:
    if not isinstance(candidate, str) or not candidate.strip() or candidate.split() == sql.split():
        return None
    return candidate


def fmt_schema_context(schema_context: dict[str, Any]) -> str:
    """把 schema_context 序列化进提示词（LLM 需要的全部事实）。"""
    lines = ["可用表："]
    for t in schema_context.get("tables", []):
        lines.append(f"  biz.{t['name']}({', '.join(t['columns'])})")
    metrics = schema_context.get("metrics", [])
    if metrics:
        lines.append("\n指标口径（必须遵守，【】里是该口径的形态，按形态写 SQL）：")
        for m in metrics:
            lines.append(
                f"  {m['metric_name']}【{m.get('usage_hint') or '整体类'}】: {m['definition']}"
                f"\n    SQL提示: {m['sql_hint']}"
            )
    if definition := schema_context.get("session_metric"):
        lines.append("\n已确认会话口径（计算定义以此为准）：")
        lines.append(json.dumps(definition, ensure_ascii=False))
    dimensions = schema_context.get("resolved_dimensions", [])
    if dimensions:
        lines.append("\n已检索的维度值与候选过滤字段：")
        lines.extend(
            f"  {match['value']} → biz.{match['table']}.{match['column']}" for match in dimensions
        )
    return "\n".join(lines)


def fmt_rows_for_llm(
    columns: list[str] | None, rows: list, *, log_prefix: str = "insight",
) -> str:
    """把查询结果格式化成给 LLM 的上下文（带 token 预算截断与告警）。"""
    clipped = [[str(c)[:MAX_CELL_CHARS] for c in row] for row in rows]
    text = f"列: {columns}\n数据（前{len(clipped)}行）: {clipped}"
    if len(text) > MAX_CONTEXT_CHARS:
        text = text[:MAX_CONTEXT_CHARS] + "…[超token预算已截断]"
        log.warning(
            f"{log_prefix}.token_budget_exceeded",
            extra={"context": {"rows": len(clipped)}},
        )
    elif any(len(str(c)) > MAX_CELL_CHARS for row in rows for c in row):
        log.warning(f"{log_prefix}.cell_truncated", extra={"context": {"limit": MAX_CELL_CHARS}})
    return text


def evaluate_cross_check(
    origin: str | None,
    primary: dict[str, Any],
    candidate_sql: str | None,
    candidate_exec: dict[str, Any] | None,
) -> tuple[CrossCheck, dict[str, Any] | None]:
    """根据主路与候选路的执行结果计算一致性结论。"""
    if is_controlled_origin(origin):
        return "deterministic", None
    if origin != "free_sql" or not candidate_sql or candidate_exec is None:
        return "single", None
    if not candidate_exec.get("ok") or candidate_exec.get("error_type") == "approval_required":
        return "single", None
    if hash_rows(primary["rows"]) == hash_rows(candidate_exec["rows"]):
        return "agreed", None
    return "divergent", {"sql": candidate_sql, **candidate_exec}


class _SQLReview(BaseModel):
    matched: StrictBool
    sql_explanation: str | None = None
    mismatch_reason: str | None = None


class _SQLArbitration(BaseModel):
    selected: Literal["primary", "candidate", "neither"]
    sql_explanation: str | None = None
    reason: str | None = None


def _review_input(state: AgentState, candidate: dict[str, Any] | None) -> str:
    primary = state.get("sql_result") or {}
    parts = [
        f"问题：{question_with_clarification(state)}",
        f"数据统计截止日（data_as_of）：{state.get('data_as_of') or '未知'}",
        fmt_schema_context(state.get("schema_context") or {}),
        f"A (primary) SQL：{primary.get('sql') or state.get('sql')}",
        fmt_rows_for_llm(primary.get("columns"), primary["rows"][:5], log_prefix="verifier"),
    ]
    if candidate is not None:
        parts.extend([
            f"B (candidate) SQL：{candidate['sql']}",
            fmt_rows_for_llm(
                candidate.get("columns"), candidate["rows"][:5], log_prefix="verifier",
            ),
        ])
    return "\n".join(parts)


def _verification_update(
    started: float, verification: VerificationInfo, **updates: Any,
) -> dict[str, Any]:
    return {
        **updates,
        "verification": verification,
        "last_error": None,
        "candidate_sql": None,
        "candidate_result": None,
        "trace": [step_trace(
            "verifier", started, confidence=verification["confidence"],
            consistency=verification["consistency"], verdict=verification["verdict"],
        )],
    }


async def verifier_node(state: AgentState) -> dict[str, Any]:
    """独立反译实际执行的 SQL。分歧时仲裁，语义纠错最多占用一次全局重试。"""
    started = time.perf_counter()
    if is_controlled_origin(state.get("sql_origin")):
        return _verification_update(started, {
            "confidence": "high",
            "consistency": "deterministic",
            "sql_explanation": state.get("sql_reasoning") or "按受控确定性口径模板执行查询。",
            "verdict": "skipped",
            "warning": None,
        })

    consistency = state.get("cross_check") or "single"
    candidate = state.get("candidate_result") if consistency == "divergent" else None
    try:
        messages = [
            {"role": "system", "content": (
                SQL_ARBITRATOR_SYSTEM if candidate is not None else SQL_VERIFIER_SYSTEM
            )},
            {"role": "user", "content": _review_input(state, candidate)},
        ]
        if candidate is not None:
            decision = _SQLArbitration.model_validate(await chat_json(messages, tier="main"))
            explanation = decision.sql_explanation
            if decision.selected != "neither":
                updates: dict[str, Any] = {}
                if decision.selected == "candidate":
                    # 同时切换 SQL 和完整执行结果，确保解读、SSE 和报告引用同一份数据。
                    updates = {"sql": candidate["sql"], "sql_result": candidate}
                return _verification_update(started, {
                    "confidence": "medium",
                    "consistency": "arbitrated",
                    "sql_explanation": explanation,
                    "verdict": "arbitrated",
                    "warning": None,
                }, **updates)
            reason = decision.reason or "双路核验结果存在分歧，请结合查询明细与数据表人工复核。"
            error = f"语义核验未通过（双路分歧）：{reason}"
        else:
            review = _SQLReview.model_validate(await chat_json(messages, tier="small"))
            explanation = review.sql_explanation
            if review.matched:
                return _verification_update(started, {
                    "confidence": "high" if consistency == "agreed" else "medium",
                    "consistency": "agreed" if consistency == "agreed" else "single",
                    "sql_explanation": explanation,
                    "verdict": "passed",
                    "warning": None,
                })
            reason = review.mismatch_reason or "语义核验提示结果可能与问题存在偏差，请人工复核。"
            error = f"语义核验未通过：{reason}"
    except Exception:
        # 无法核验不代表 SQL 有错，不浪费重试预算，也不丢弃已执行的主路结果。
        return _verification_update(started, {
            "confidence": "low",
            "consistency": consistency,
            "sql_explanation": None,
            "verdict": "degraded",
            "warning": "自动语义核验暂时不可用，请结合查询明细与数据表自行确认。",
        })

    retries = state.get("verifier_retries", 0)
    if retries < 1 and state.get("retry_count", 0) < MAX_RETRIES:
        return {
            "last_error": error,
            "verifier_retries": retries + 1,
            "candidate_sql": None,
            "candidate_result": None,
            "verification": None,
            "trace": [step_trace(
                "verifier", started,
                confidence="low", consistency=consistency, verdict="retry",
                retry=True, reason=reason,
            )],
        }
    return _verification_update(started, {
        "confidence": "low",
        "consistency": consistency,
        "sql_explanation": explanation,
        "verdict": "degraded",
        "warning": reason,
    })
