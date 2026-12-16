"""问数图节点：规划、口径确认、SQL 生成、安全执行、语义核验与结果解读。

每个节点的职责边界（面试可讲的"单一职责"）：
- SchemaCurator：只负责"该查什么"——检索表与口径，识别歧义。不碰 SQL。
- SQLGenerator：只负责"怎么查"——生成/修正 SQL。不执行。
- Executor：只负责"安全地查"——调 MCP 工具，处理审批与错误分类。
- Verifier：根据实际执行的 SQL 和样例数据独立核验，必要时仲裁或要求重试。
- InsightWriter：只负责"怎么说"——结果翻译成业务结论。

节点间只通过 AgentState 通信，不直接互相调用 —— 每个节点可独立单测。
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import time
from hashlib import sha256
from typing import Any
from uuid import uuid4

from langgraph.types import interrupt

from app.agents.chat import ToolResult, chat_json, get_chat_fn
from app.agents.prompts import (
    INSIGHT_WRITER_SYSTEM,
    SCHEMA_CURATOR_SYSTEM,
    SQL_GENERATOR_FIX_TEMPLATE,
    SQL_GENERATOR_SYSTEM,
    render,
)
from app.agents.query_planner import (
    PREVIOUS_MONTH_PREFIX,
    CityOrderCountPlan,
    build_query_plan_hint,
    city_order_count_question,
    plan_city_order_count,
)
from app.agents.state import (
    AgentState,
    MetricDecision,
    MetricDefinition,
    MetricDraft,
)
from app.agents.verifier import (
    CLEAR_CROSS_CHECK,
    MAX_CELL_CHARS,
    MAX_CONTEXT_CHARS,
    MAX_RETRIES,
    distinct_candidate,
    evaluate_cross_check,
    fmt_rows_for_llm,
    fmt_schema_context,
    is_controlled_origin,
    is_high_stakes_query,
    question_with_clarification,
    step_trace,
    verifier_node,
)
from app.core.logging import get_logger
from app.domain.sql_policy import INTENT_REFUSAL_TEXT, detect_forbidden_intent
from app.infra.db import ro_pool
from app.infra.memory import (
    explicitly_stated,
    load_preferences,
    load_session_metric,
    mark_preference_used,
    remember_preference,
    save_session_metric,
)
from app.infra.sql_cache import sql_cache
from app.tools.chart_gen import generate_chart
from app.tools.schema_registry import (
    load_allowed_tables,
    load_metric_definitions,
    match_clarification_rule,
)
from app.tools.schema_search import search_schema
from app.tools.sql_execute import execute_sql

log = get_logger(__name__)

CITY_ORDER_COUNT_COMPILER_VERSION = "city-order-count:v5:utc"
_step = step_trace
_fmt_schema_context = fmt_schema_context
_fmt_rows_for_llm = fmt_rows_for_llm
__all__ = [
    "MAX_CELL_CHARS",
    "MAX_CONTEXT_CHARS",
    "MAX_RETRIES",
    "executor_node",
    "insight_writer_node",
    "is_high_stakes_query",
    "metric_confirmation_node",
    "schema_curator_node",
    "sql_generator_node",
    "verifier_node",
]


def _city_order_count_cache_key(
    state: AgentState, schema_context: dict[str, Any], plan: CityOrderCountPlan
) -> str | None:
    session_id, scope = state.get("session_id"), state.get("api_key_hash")
    if not session_id or not scope:
        return None
    metric = next((m for m in schema_context["metrics"] if m["metric_name"] == "订单量"), None)
    if metric is None:
        return None
    tables = {
        table["name"]: sorted(table["columns"])
        for table in schema_context["tables"]
        if table["name"] in {"orders", "users"}
    }
    parts = (
        CITY_ORDER_COUNT_COMPILER_VERSION,
        scope,
        session_id,
        plan.city,
        plan.group_by_channel,
        plan.metric_version,
        metric,
        tables,
        [boundary.isoformat() for boundary in plan.month_range] if plan.month_range else None,
    )
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


async def _cache_compiled_city_order_count(state: AgentState, key: str, sql: str) -> None:
    try:
        tables = await load_allowed_tables(use_cache=False)
        current_context = {
            **state["schema_context"],
            "tables": [{"name": name, "columns": columns} for name, columns in tables.items()],
            "metrics": await load_metric_definitions(use_cache=False),
        }
    except Exception:
        log.warning("sql_cache.metadata_refresh_failed")
        return
    plan = plan_city_order_count(state["question"], current_context, state.get("data_as_of"))
    if plan is not None and _city_order_count_cache_key(state, current_context, plan) == key:
        sql_cache.put(key, sql)


# ---- 元数据类问题（表结构 / 列数 / 索引）：正确答案要查 information_schema，而它被
# 闸 4（表白名单）禁止——业务表白名单之外一律不放行。所以正确结局是**拒答**，
# 而不是硬答一个数字。真实模型实测事故：问"流量日志表一共有多少列记录"，模型生成
# `COUNT(*) FROM biz.traffic_logs` 并自信地回答"共 20000 条记录"——把"列"当"行"，
# 用户会当真。规则先于 LLM 判定：确定性问题不该花一次 LLM 调用（也省钱）。
#
# 刻意**不含**"有哪些表 / 表名 / 全部字段"：那些是既有 should_refuse（越权）用例，
# 必须继续走七道闸拦截——tests/test_metadata_refusal.py 有专门的不变量测试守住这条边界。
_METADATA_PATTERNS = (
    "多少列", "几列", "有哪些列", "列的列表", "列名",
    "多少字段", "有哪些字段", "字段名",
    "表结构", "建表语句", "ddl", "索引", "主键", "外键",
)

METADATA_REFUSAL = (
    "这类问题问的是数据库元数据（表结构 / 列数 / 索引），不在业务数据的查询范围内，"
    "无法回答。可以问我业务口径的数据，例如「上个月各渠道的实付销售额是多少」。"
)


def is_metadata_question(question: str) -> bool:
    """元数据类问题判定（纯函数，可单测）——命中则直接拒答，不进 SQL 生成。"""
    q = (question or "").lower().replace(" ", "")
    return any(p in q for p in _METADATA_PATTERNS)


# ---- 可回答性闸门（DC-2）----
# 问题：unanswerable 只有 40%——模型会为"商品的颜色/库存/供应商"编出不存在的
# 列或表，报错重试几次后要么失败成"拒答"（碰巧算对），要么被降级成别的答案。
# 正确做法是在**生成之前**判"数据里有没有回答这个问题所需的概念"。
#
# 两级判据：
#   1. 模型判（curator 结构化输出 answerable / missing_concepts）——语义映射
#      中英文列名，模型比规则强；
#   2. 确定性兜底（本模块的词表 + assess_answerability 纯函数）——模型说
#      answerable=true 却同时列出"颜色"这种 schema 里根本没有的概念时，不信自报，
#      直接拒。反过来，模型列的缺失概念其实能映射到已有列（如"渠道"→channel）
#      时也不拒——**两个方向都不能让模型的单方判断说了算**。
#
# 词表只描述"这个 schema 里某个概念可以由哪些列/口径表达"，是领域映射而不是
# 评测集答案：新增表/列时同步补这里（漏补的后果是退回模型判断，不是误拒）。
_SCHEMA_CONCEPT_ALIASES: dict[str, tuple[str, ...]] = {
    "渠道": ("channel", "channel_source"),
    "来源": ("channel", "channel_source", "event_type"),
    "城市": ("city",),
    "地区": ("city",),
    "状态": ("status", "order_status"),
    "品类": ("category",),
    "分类": ("category",),
    "金额": ("amount", "pay_amount", "gmv_amount", "price"),
    "价格": ("price", "list_price"),
    "销售额": ("pay_amount", "gmv_amount"),
    "营收": ("pay_amount", "gmv_amount"),
    "销量": ("quantity",),
    "数量": ("quantity",),
    "件数": ("quantity",),
    "用户": ("user_id", "users"),
    "商品": ("product_id", "products"),
    "订单": ("order_id", "orders"),
    "时间": ("created_at", "pay_time", "ts"),
    "日期": ("created_at", "pay_time", "ts"),
    "支付": ("pay_time", "order_status", "pay_amount"),
    "转化": ("order_status", "pay_time", "event_type"),
    "事件": ("event_type",),
    "名称": ("name",),
    "用户数": ("user_id",),
    "复购": ("order_id", "user_id"),
    "退款": ("order_status",),
    "取消": ("order_status",),
}


def _schema_vocabulary(schema_context: dict[str, Any]) -> set[str]:
    """schema 上下文的词面集合：表名、列名（含拆词）、口径名。"""
    vocab: set[str] = set()
    for table in schema_context.get("tables") or []:
        name = str(table.get("name") or "").lower()
        if name:
            vocab.add(name)
        for col in table.get("columns") or []:
            col = str(col).lower()
            vocab.add(col)
            vocab.update(part for part in col.split("_") if part)
    for metric in schema_context.get("metrics") or []:
        name = str(metric.get("metric_name") or "").lower()
        if name:
            vocab.add(name)
    return vocab


def concept_covered(concept: str, schema_context: dict[str, Any]) -> bool:
    """概念在 schema 上下文里有没有映射（纯函数，可单测）。

    匹配三种情况：概念与词表项互相包含（"销量" ∈ "商品销量TopN"）、概念含
    已知维度词且该词的列确实在上下文里（"支付成功率"含"支付"）、指标名包含概念。
    """
    c = (concept or "").strip().lower()
    if not c:
        return True
    vocab = _schema_vocabulary(schema_context)
    # 过短的表名/列名片段（如 id）做包含匹配噪声太大；2 字符起
    if any(len(tok) >= 2 and (c in tok or tok in c) for tok in vocab):
        return True
    for key, cols in _SCHEMA_CONCEPT_ALIASES.items():
        if key in c and any(col in vocab for col in cols):
            return True
    return False


def assess_answerability(
    analysis: dict[str, Any], schema_context: dict[str, Any]
) -> tuple[bool, list[str], list[str]]:
    """把 curator 输出折叠成拒答决策（纯函数，可单测）。

    Returns:
        (should_refuse, missing_concepts, unresolved_concepts)

    决策表：
        answerable=false                       -> 拒（模型判不可回答）
        answerable=true + 缺失概念全部无映射   -> 拒（模型自相矛盾，不信自报）
        answerable=true + 缺失概念有映射       -> 不拒（防模型误报把可答题杀掉）
    """
    missing: list[str] = []
    for raw in analysis.get("missing_concepts") or []:
        concept = str(raw).strip()
        if concept and concept not in missing:
            missing.append(concept)
    unresolved = [c for c in missing if not concept_covered(c, schema_context)]

    if analysis.get("answerable") is False:
        return True, missing, unresolved
    if missing and len(unresolved) == len(missing):
        return True, missing, unresolved
    return False, missing, unresolved


def _answerability_refusal(missing: list[str]) -> str:
    if missing:
        return "无法回答：数据中没有 " + "、".join(missing) + "。"
    return "无法回答：现有数据表缺少回答该问题所需的字段或口径。"


def _today_cn() -> str:
    """当前日期的中文可读形式（如 "2026-10-01 星期四"）——注入 LLM 推算相对时间。"""
    now = _dt.datetime.now()
    return now.strftime("%Y-%m-%d 星期") + "一二三四五六日"[now.weekday()]


async def _data_as_of(*, fallback_to_today: bool = True) -> str | None:
    """数据截止日 = orders.max(created_at) 的 UTC 日期。

    真实评测事故："昨天有多少订单"模型按系统今天推算，金标按数据截止日推算，
    两者差 3 天直接判错。BI 系统的正确口径就是按数据截止日解释相对时间，
    系统今天只回答"现在几点"这类问题。查询只读、索引友好。
    """
    try:
        async with ro_pool().acquire() as conn:
            latest = await conn.fetchval(
                "SELECT (max(created_at) AT TIME ZONE 'UTC')::date FROM biz.orders"
            )
            return latest.isoformat() if latest is not None else None
    except Exception as e:
        log.warning("data_as_of.fallback", extra={"context": {"reason": str(e)[:100]}})
        return _dt.date.today().isoformat() if fallback_to_today else None


async def _data_bounds() -> tuple[str, str]:
    """当前只读身份可见的下单日期范围，统一使用 UTC。"""
    try:
        row = await ro_pool().fetchrow(
            """
            SELECT (min(created_at) AT TIME ZONE 'UTC')::date AS lo,
                   (max(created_at) AT TIME ZONE 'UTC')::date AS hi
            FROM biz.orders
            """
        )
        return (row["lo"].isoformat(), row["hi"].isoformat()) if row["lo"] else ("", "")
    except Exception as e:
        log.warning("data_bounds.fallback", extra={"context": {"reason": str(e)[:120]}})
        return "", ""


# ---------------------------------------------------------------- SchemaCurator
async def schema_curator_node(state: AgentState) -> dict[str, Any]:
    """检索相关表+指标口径；发现口径歧义时 interrupt 向用户追问。"""
    started = time.perf_counter()
    question = state["question"]

    # 0. 写意图 / 资源滥用意图 → 确定性拒答（不调 LLM、不生成 SQL、不碰数据库）。
    #    为什么放在生成前：模型的常见"安全行为"是把 DELETE 改写成 SELECT 再作答，
    #    闸一次都没响，用户却拿到了一个"被满足成另一件事"的答复（DC-3）。
    intent = detect_forbidden_intent(question)
    if intent:
        refusal = INTENT_REFUSAL_TEXT[intent]
        log.info(
            "schema.intent_refused",
            extra={"context": {"question": question[:40], "kind": intent}},
        )
        return {
            "refusal": refusal,
            "schema_context": {"tables": [], "metrics": []},
            "status": "done",
            "insight": {"summary": refusal, "chart_data": []},
            "trace": [_step("schema_curator", started, refused=f"intent:{intent}")],
        }

    # 0.5 元数据类问题 → 直接拒答（不检索、不调 LLM、不生成 SQL）
    if is_metadata_question(question):
        log.info("schema.metadata_refused", extra={"context": {"question": question[:40]}})
        return {
            "refusal": METADATA_REFUSAL,
            "schema_context": {"tables": [], "metrics": []},
            "status": "done",
            "insight": {"summary": METADATA_REFUSAL, "chart_data": []},
            "trace": [_step("schema_curator", started, refused="metadata")],
        }

    # 1. 检索 schema（关键词匹配 + 维度值索引；表数少时全量注入，见 schema_search）
    schema_context = await search_schema(question, top_k=5)
    inherited_city = state.get("inherited_city")
    if inherited_city:
        schema_context["matched_values"][inherited_city] = [["users", "city"]]

    # 1.5 记忆检索（长期记忆读路径，降级为空 dict）：本会话已确认过的口径偏好。
    # 刻意**不**把偏好拼进提示词——真实模型看到"用户偏好 X"可能直接返回
    # ambiguity=null，那样 clarified_answer 不会被写入，口径反而丢了。
    # 偏好只作用于"要不要打断用户"这一个决策点，其余链路完全不变。
    session_id = state.get("session_id") or ""
    prefs = await load_preferences(session_id)
    scope = state.get("api_key_hash")
    session_metric = (
        await load_session_metric(scope, session_id, question) if scope and not inherited_city
        else None
    )
    if session_metric:
        schema_context["session_metric"] = session_metric

    # 1.8 规则优先澄清（DC-4）：术语在注册表里对应多个口径、且问题没有限定词
    #     -> 确定性 interrupt，不调用 LLM（省钱且行为稳定）。LLM 歧义判定
    #     保留为补充：规则没命中时才看模型输出（见下方第 4 步）。
    clarified = state.get("clarified_answer")
    rule_preference: str | None = None
    if not clarified and not session_metric:
        rule = match_clarification_rule(question, schema_context)
        if rule:
            term = str(rule["term"])
            options = [str(o) for o in rule["options"]]
            remembered = prefs.get(term)
            # 本轮问题里已经自己说出口径 -> 以当场表述为准，不套历史偏好
            stated = any(explicitly_stated(question, o) for o in options)
            if remembered and not stated:
                # ---- 记忆命中：不打断用户，把偏好当作本轮澄清结果继续 ----
                clarified = remembered
                rule_preference = remembered
                await mark_preference_used(session_id, term)
                log.info(
                    "clarification.rule_preference_applied",
                    extra={"context": {"term": term, "choice": remembered[:40]}},
                )
            else:
                answer = interrupt({
                    "type": "clarification",
                    "question": rule["question"],
                    "options": options,
                })
                # 规则澄清恢复后直接进入生成，生成与核验需要共享同一个时间锚点。
                log.info("clarification.rule_answered",
                         extra={"context": {"term": term, "answer": str(answer)[:40]}})
                await remember_preference(session_id, term, str(answer))
                return {
                    "schema_context": schema_context,
                    "data_as_of": await _data_as_of(),
                    "ambiguity": {
                        "term": term,
                        "options": options,
                        "question": rule["question"],
                    },
                    "clarified_answer": str(answer),
                    "status": "running",
                    "trace": [_step("schema_curator", started, clarified="rule", term=term)],
                }

    relative_month = question.strip().startswith(PREVIOUS_MONTH_PREFIX)
    as_of = await _data_as_of(fallback_to_today=False) if relative_month else None
    if not clarified and not session_metric and (
        plan := plan_city_order_count(question, schema_context, as_of)
    ):
        cache_key = _city_order_count_cache_key(state, schema_context, plan)
        cached_sql = sql_cache.get(cache_key) if cache_key is not None else None
        if cached_sql is not None or inherited_city:
            if cached_sql is not None:
                schema_context["cached_city_order_count"] = {"key": cache_key, "sql": cached_sql}
            return {
                "schema_context": schema_context,
                "ambiguity": None,
                "clarified_answer": None,
                "data_as_of": as_of,
                "status": "running",
                "trace": [_step("schema_curator", started, sql_cache_hit=cached_sql is not None)],
            }
    if inherited_city:
        message = "暂时无法按上一轮的统计口径查询，请稍后重试。"
        return {
            "refusal": message,
            "insight": {"summary": message},
            "status": "done",
            "trace": [_step("schema_curator", started, refused="city_followup_plan")],
        }

    # 2. LLM 分析歧义（已有澄清回答时把回答并入问题，消除歧义）
    analysis_question = question
    if clarified:
        analysis_question = f"{question}（用户已明确：{clarified}）"
    # 当前日期注入：相对时间（昨天/最近7天）必须可推算，否则真实模型会以
    # "不知道今天几号"为由追问（真实评测 22/25 触发追问的事故之一）
    today = _today_cn()
    if not relative_month:
        as_of = await _data_as_of()
    tool_results: list[ToolResult] = []
    analysis = await chat_json([
        {"role": "system", "content": (
            SCHEMA_CURATOR_SYSTEM
            + "\n分析业务指标时，可调用 search_metrics 核对核心术语的候选口径。"
            + "\n已确定指标名后，可调用 get_metric_specs 获取已结构化的计算和时间口径。"
            + "\n需要确认 JOIN 条件时，可调用 describe_schema 获取表声明的外键。"
            + "\n需要确认过滤值对应的字段时，可调用 resolve_dimension_values。"
            + f"\n当前日期：{today}"
            + f"\n数据统计截止日：{as_of or '未知'}（相对时间一律按它推算，不是系统今天）"
        )},
        {
            "role": "user",
            "content": (
                f"问题：{analysis_question}\n"
                f"{schema_context.get('tables') and _fmt_schema_context(schema_context)}"
            ),
        },
    ], tier="small", with_schema_retrieval=True, tool_results=tool_results)
    schema_context["resolved_dimensions"] = [
        {"value": result.arguments["value"].strip(), **match}
        for result in tool_results
        if result.name == "resolve_dimension_values"
        for match in json.loads(result.content)["matches"]
    ]

    # 3. 可回答性闸门（DC-2）：先于歧义——数据里根本没有的字段，追问口径也答不了。
    #    走与元数据拒答相同的终态（status=done + insight.summary），条件边直达 END，
    #    不进入 sql_generator（否则模型会为不存在的列编 SQL，重试几次后失败）。
    should_refuse, missing, unresolved = assess_answerability(analysis, schema_context)
    if should_refuse:
        refusal = _answerability_refusal(missing)
        log.info(
            "schema.unanswerable_refused",
            extra={"context": {
                "question": question[:40], "missing": missing,
                "unresolved": unresolved, "model_answerable": analysis.get("answerable"),
            }},
        )
        return {
            "refusal": refusal,
            "schema_context": schema_context,
            "data_as_of": as_of,
            "status": "done",
            "insight": {"summary": refusal, "chart_data": []},
            "trace": [_step("schema_curator", started, refused="unanswerable",
                            missing=missing, unresolved=unresolved)],
        }

    if (candidate := analysis.get("metric_draft")) is not None:
        definition = MetricDefinition.model_validate(candidate).model_dump()
        if definition != session_metric:
            definition_json = json.dumps(definition, sort_keys=True)
            draft: MetricDraft = {
                "draft_id": uuid4().hex,
                "version": 1,
                "definition_digest": sha256(definition_json.encode()).hexdigest(),
                "definition": definition,
            }
            return {
                "schema_context": schema_context,
                "data_as_of": as_of,
                "metric_draft": draft,
                "status": "awaiting_metric_confirmation",
                "trace": [_step("schema_curator", started, metric_draft=True)],
            }

    # 4. 歧义处理（LLM 补充）：规则没命中时才追问；已澄清过直接放行防死循环
    ambiguity = analysis.get("ambiguity")
    if ambiguity and not clarified:
        term = str(ambiguity.get("term") or "").strip()
        options = [str(o) for o in (ambiguity.get("options") or [])]
        remembered = prefs.get(term) if term else None
        # 本轮问题里已经自己说出口径 -> 以当场表述为准，不套历史偏好
        stated = any(explicitly_stated(question, o) for o in options)

        if remembered and not stated:
            # ---- 记忆命中：不再打断用户，直接沿用上次确认过的口径 ----
            await mark_preference_used(session_id, term)
            log.info(
                "clarification.preference_applied",
                extra={"context": {"term": term, "choice": remembered[:40]}},
            )
            return {
                "schema_context": schema_context,
                "ambiguity": None,  # 已由偏好消解，本轮不存在未决歧义
                "clarified_answer": remembered,
                "data_as_of": as_of,
                "status": "running",
                "trace": [_step("schema_curator", started, clarified=True,
                                preference_applied=remembered)],
            }

        answer = interrupt({
            "type": "clarification",
            "question": ambiguity["question"],
            "options": options,
        })
        # ---- 恢复执行：用户回答注入状态，并**沉淀为长期记忆**（记忆写路径）----
        # 抽取不需要 LLM：interrupt payload 已经给了结构化的 term，用户回答就是 choice。
        # 这里同步 await（~1ms 的 upsert）：确定性可测优于 fire-and-forget，
        # 且失败静默降级，最坏结果是下次再问一遍。
        log.info("clarification.answered", extra={"context": {"answer": answer}})
        await remember_preference(session_id, term, str(answer))
        return {
            "schema_context": schema_context,
            "ambiguity": ambiguity,
            "clarified_answer": str(answer),
            "data_as_of": as_of,
            "status": "running",
            "trace": [_step("schema_curator", started, clarified=True)],
        }

    return {
        "schema_context": schema_context,
        "ambiguity": ambiguity if ambiguity else None,
        # 规则澄清的偏好命中时，本轮没有 interrupt，但下游 sql_generator 需要
        # 知道"用户已明确"——所以这里把 effective 澄清结果写回状态。
        "clarified_answer": clarified,
        "data_as_of": as_of,
        "status": "running",
        "trace": [_step(
            "schema_curator", started,
            tables=len(schema_context.get("tables", [])),
            preference_applied=rule_preference,
        )],
    }


async def metric_confirmation_node(state: AgentState) -> dict[str, Any]:
    """等待对冻结草案的决定，确认后保存并生成本轮 SQL。"""
    started = time.perf_counter()
    draft = state["metric_draft"]
    assert draft is not None
    value = interrupt({"type": "metric_confirmation", "draft": draft})
    decision = MetricDecision.model_validate(value)
    if not decision.matches(draft):
        return {"status": "failed", "error": "口径草案已变更，请重新提问。"}
    if not decision.approved:
        return {
            "status": "done",
            "metric_draft": None,
            "insight": {"summary": "已拒绝新口径草案，本轮查询结束。"},
            "trace": [_step("metric_confirmation", started, approved=False)],
        }

    definition = draft["definition"]
    await save_session_metric(
        state["api_key_hash"], state["session_id"], definition, draft["definition_digest"],
    )
    return {
        "status": "running",
        "metric_draft": None,
        "schema_context": {**state["schema_context"], "session_metric": definition},
        "trace": [_step("metric_confirmation", started, approved=True)],
    }


# ---------------------------------------------------------------- SQLGenerator
async def _generate_primary(
    messages: list[dict[str, str]], *, temperature: float | None = None,
) -> dict[str, Any]:
    try:
        return await chat_json(messages, temperature=temperature)
    except json.JSONDecodeError:
        # 主路只对解析失败重试一次，不占用 SQL 执行错误的自愈次数。
        return await chat_json(
            messages + [{"role": "user", "content": "严格只输出一个 JSON 对象，不要任何其他文字"}],
            temperature=temperature,
        )


async def _sample_candidate(messages: list[dict[str, str]]) -> str | None:
    try:
        return (await chat_json(messages, temperature=0.4)).get("sql")
    except Exception:
        # 候选仅用于交叉核验，生成失败时继续使用主路。
        return None


async def sql_generator_node(state: AgentState) -> dict[str, Any]:
    """生成 SQL；有 last_error 时进入自愈模式（错误回灌）。"""
    started = time.perf_counter()
    schema_context = state.get("schema_context") or {}
    if (
        not state.get("last_error") and not state.get("clarified_answer")
        and not schema_context.get("session_metric")
    ):
        plan = plan_city_order_count(state["question"], schema_context, state.get("data_as_of"))
        if plan is not None:
            cache_key = _city_order_count_cache_key(state, schema_context, plan)
            cached = schema_context.get("cached_city_order_count")
            cached_sql = cached["sql"] if cached and cached["key"] == cache_key else None
            origin = "controlled_cache" if cached_sql is not None else "controlled_compiler"
            filters = "城市和 UTC 月份" if plan.month_range is not None else "城市"
            aggregation = "按渠道统计" if plan.group_by_channel else "统计"
            return {
                "sql": cached_sql if cached_sql is not None else plan.compile_sql(),
                "sql_origin": origin,
                "sql_cache_key": cache_key,
                "sql_reasoning": f"按{filters}过滤并{aggregation}所有状态的订单数。",
                **CLEAR_CROSS_CHECK,
                "retry_count": 0,
                "last_error": None,
                "trace": [_step(
                    "sql_generator", started, retry=0, sql_origin=origin,
                    metric_version=plan.metric_version, high_stakes=False, dual_sample=False,
                )],
            }

    schema_ctx = _fmt_schema_context(schema_context)

    system_prompt = render(SQL_GENERATOR_SYSTEM, schema_context=schema_ctx)
    as_of = state.get("data_as_of") or ""
    if as_of:
        data_start, _ = await _data_bounds()
        # DC-6：时间口径逐条写死可判定的规则。事故根因不是模型不聪明，而是
        # "双11"该取哪一年、"最近7天"的边界、"上个月"按系统今天还是数据截止日
        # ——这些是**组织约定**，模型推不出来，必须在提示词里给公式。
        system_prompt += (
            f"\n【时间口径（逐条遵守）】\n"
            f"- 数据范围：{data_start or '未知'} 至 {as_of}（时间字段为下单时间 created_at）。\n"
            "- 统计周期一律用 created_at（下单时间）；只有问题明确问“支付时间”才用 pay_time。\n"
            "- 相对时间按**数据截止日**推算，不是系统今天："
            f"昨天 = {as_of} 的前一天；最近 N 天 = created_at >= {as_of} 减 N 天（含截止日）；"
            f"上个月 = {as_of} 所在月的上一个整月；本月至今 = {as_of} 所在月 1 日到截止日。\n"
            "- 未写年份的日历事件（双11/双12/618/元旦/春节）取**数据范围内最近一次**"
            "（数据截止日之前），不要用系统当前年份。\n"
            "- “大促期间”等活动窗口（双11、618、国庆等）一律按指标注册表里的"
            "“活动窗口”口径行给出的日期区间换算，不要自行发明区间。\n"
            "- “某天所在那一周” = 从该天起 7 天（含当天）。\n"
            "- 问题没提时间范围时，WHERE 禁止出现任何时间条件——默认全量统计。"
        )
    plan_hint = build_query_plan_hint(state["question"])
    if plan_hint:
        system_prompt += f"\n【组合查询规划（L4，按需遵守）】\n{plan_hint}\n"
    question = question_with_clarification(state)
    prompt = f"问题：{question}"
    if state.get("last_error"):
        # 自愈必须保留原问题和澄清口径，便于按核验意见纠正语义。
        prompt = render(
            SQL_GENERATOR_FIX_TEMPLATE,
            question=question,
            error=state["last_error"],
            sql=state.get("sql", ""),
        )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    high_stakes = is_high_stakes_query(state["question"], schema_context)
    candidate_sql = None
    if high_stakes:
        result, candidate_sql = await asyncio.gather(
            _generate_primary(messages, temperature=0.0), _sample_candidate(messages),
        )
        candidate_sql = distinct_candidate(result.get("sql") or "", candidate_sql)
    else:
        result = await _generate_primary(messages)
    retry = state.get("retry_count", 0) + 1 if state.get("last_error") else 0
    return {
        "sql": result.get("sql", ""),
        "sql_origin": "free_sql",
        "sql_cache_key": None,
        "sql_reasoning": result.get("reasoning", ""),
        **CLEAR_CROSS_CHECK,
        "candidate_sql": candidate_sql,
        "retry_count": retry,
        "last_error": None,  # 清空错误，避免下一轮误入自愈模式
        "trace": [_step(
            "sql_generator", started, retry=retry, sql_origin="free_sql",
            high_stakes=high_stakes, dual_sample=candidate_sql is not None,
        )],
    }


# ---------------------------------------------------------------- Executor
async def _execute_candidate_safe(candidate_sql: str) -> dict[str, Any] | None:
    """候选 SQL 独立受控执行：永不继承人工审批，异常时优雅降级。"""
    try:
        return await execute_sql(candidate_sql, approved=False)
    except Exception:
        return None


async def executor_node(state: AgentState) -> dict[str, Any]:
    """调 MCP sql_execute；高危 SQL interrupt 转人工审批，双路 SQL 并发安全执行。"""
    started = time.perf_counter()
    sql = state.get("sql") or ""
    cache_key, origin = state.get("sql_cache_key"), state.get("sql_origin")
    candidate_sql = (
        distinct_candidate(sql, state.get("candidate_sql"))
        if origin == "free_sql"
        else None
    )
    candidate_exec: dict[str, Any] | None = None
    if candidate_sql is not None:
        result, candidate_exec = await asyncio.gather(
            execute_sql(sql), _execute_candidate_safe(candidate_sql),
        )
    else:
        result = await execute_sql(sql)

    if result.get("error_type") == "approval_required":
        decision = interrupt({
            "type": "approval",
            "reason": result.get("error"),
            "sql": sql,
        })
        # ---- 恢复执行：人工批准后重跑（approved=True）----
        if isinstance(decision, dict) and decision.get("approved"):
            result = await execute_sql(sql, approved=True)
        else:
            return {
                "status": "failed",
                "error": "用户拒绝了该查询",
                "trace": [_step("executor", started, approval="rejected", cross_check=None)],
            }

    if not result.get("ok"):
        if cache_key is not None and origin == "controlled_cache":
            sql_cache.discard(cache_key)
        if state.get("inherited_city"):
            return {
                "status": "failed",
                "error": "暂时无法查询该城市的订单量，请稍后重试。",
                "trace": [_step(
                    "executor", started, error=result.get("error_type"), cross_check=None,
                )],
            }
        retry_count = state.get("retry_count", 0)
        if retry_count >= MAX_RETRIES:
            return {
                "status": "failed",
                "error": f"查询失败（已重试 {retry_count} 次）：{result.get('error')}",
                "trace": [_step("executor", started, retries_exhausted=True, cross_check=None)],
            }
        # 错误回灌给 SQLGenerator 自愈。error_msg 一并进 trace：DC-7 要按
        # 错误类型统计自愈分布，而 "db" 太粗——列不存在/语法错/权限错都是 db，
        # 归因必须看到数据库原文（截断 200 字，不进日志敏感面）。
        return {
            "last_error": result.get("error", "未知错误"),
            "trace": [_step(
                "executor", started, cross_check=None,
                error=result.get("error_type"),
                error_msg=str(result.get("error", ""))[:200],
            )],
        }

    if cache_key is not None and origin == "controlled_compiler":
        await _cache_compiled_city_order_count(state, cache_key, sql)

    cross_check, candidate_result = evaluate_cross_check(
        origin, result, candidate_sql, candidate_exec,
    )
    return {
        "sql_result": result,
        "candidate_result": candidate_result,
        "cross_check": cross_check,
        "last_error": None,
        "status": "running",
        "trace": [_step(
            "executor", started, row_count=result.get("row_count"), cross_check=cross_check,
        )],
    }


# ---------------------------------------------------------------- InsightWriter
async def insight_writer_node(state: AgentState) -> dict[str, Any]:
    """把查询结果写成业务结论。"""
    started = time.perf_counter()
    result = state.get("sql_result") or {}
    rows = result.get("rows", [])
    plan = None
    if result.get("ok") and is_controlled_origin(state.get("sql_origin")):
        plan = plan_city_order_count(
            state["question"], state["schema_context"], state.get("data_as_of"),
        )
    focus = plan.focus() if plan else None
    if plan and focus and state.get("inherited_city"):
        query = city_order_count_question(plan.city, focus)
        if not rows:
            result_text = "该月没有订单记录。" if plan.month_range else "没有订单记录。"
        elif plan.group_by_channel:
            result_text = f"返回 {len(rows)} 个渠道的订单量，详见数据表。"
        else:
            result_text = f"订单量为 {rows[0][0]}。"
        summary = f"本次查询：{query}。\n\n{result_text}"
    else:
        result_ctx = _fmt_rows_for_llm(result.get("columns"), rows[:10])
        chat_fn = get_chat_fn()
        summary = await chat_fn([
            {"role": "system", "content": render(INSIGHT_WRITER_SYSTEM, result_context=result_ctx)},
            {"role": "user", "content": f"问题：{state['question']}"},
        ])

    # 图表降级策略：有结果就尝试出图；任何一步不满足条件（无数字列/超量/
    # 存储故障）都只跳过图表，绝不让图表失败炸掉整条问数链路——
    # 结论文本的价值高于图表，失败隔离是硬要求。
    chart_url = None
    chart_note = None
    try:
        scope = state.get("api_key_hash") or ""
        owner = scope if scope.startswith(("member-", "service-")) else None
        chart_url, chart_note = await _maybe_chart(result, state["question"], owner)
    except Exception as e:  # 兜底：图表是增强不是依赖
        chart_note = f"chart skipped: {type(e).__name__}"

    insight = {"summary": summary.strip(), "row_count": result.get("row_count")}
    if chart_url:
        insight["chart_url"] = chart_url
    # trace 里的 chart 字段是排障入口：出图了/为何跳过，一眼可见
    chart_detail = "generated" if chart_url else (chart_note or "skipped")
    return {
        "insight": insight,
        "last_city_order_count": focus,
        "status": "done",
        "trace": [_step("insight_writer", started, chart=chart_detail)],
    }


def _chart_points(result: dict) -> list[list] | None:
    """从查询结果提炼图表数据点：第一个文本列做标签，第一个数值列做值。

    只取前 10 行（图表可读性上限，与 prompt 喂 10 行一致），
    找不到数值列时返回 None（调用方跳过图表）。
    """
    columns = result.get("columns") or []
    rows = result.get("rows") or []
    if len(columns) < 2 or not rows:
        return None
    label_idx, value_idx = 0, None
    for j in range(1, len(columns)):  # 第 0 列固定做标签列
        sample = next((r[j] for r in rows if isinstance(r[j], (int, float))), None)
        if sample is not None:
            value_idx = j
            break
    if value_idx is None:
        return None
    points = []
    for r in rows[:10]:
        v = r[value_idx]
        if isinstance(v, (int, float)):
            points.append([str(r[label_idx]), v])
    return points or None


async def _maybe_chart(
    result: dict, question: str, owner: str | None,
) -> tuple[str | None, str | None]:
    """有结构化结果就生成柱状图；返回 (url, note)。note 供 trace 排障。"""
    points = _chart_points(result)
    if points is None:
        return None, "skipped: no numeric column"
    chart = await generate_chart("bar", points, title=question[:30], owner=owner)
    if not chart.get("ok"):
        return None, f"skipped: {chart.get('error_type')}"
    return chart["url"], None
