"""DataCrew 问数 Demo（Streamlit）。

对着 API 的 SSE 流渲染人机交互：
- 澄清（clarification）：口径歧义时 Agent 追问，用户回答后 /ask/resume 恢复
- 审批（approval）：大表无过滤查询被安全闸挂起，人工批准/拒绝后恢复
- 确认口径（metric_confirmation）：审阅草案后确认或拒绝

设计说明：
- 事件流是"扁平 dict"（event/node/latency_ms/detail），没有 data 包装层；
  每条 SSE 行以 "data: " 开头，直接 json.loads 即可
- 中断后 session_state 记住待回答的 payload，Streamlit  rerun 不丢状态
- session_id 可编辑：同一会话的状态在 checkpointer 里跨请求延续，
  改 session_id 就是开新会话
- 示例问题按 mock 模式的行为挑选（见 app/agents/llm_mock.py 的意图表）：
  真实模型下的触发路径不同，问题本身仍然有效
"""
import json

import httpx
import streamlit as st

st.set_page_config(page_title="DataCrew 问数 Demo", page_icon="📊", layout="wide")

# ---------------- 侧边栏配置 ----------------
with st.sidebar:
    st.header("连接配置")
    api_base = st.text_input("API 地址", value="http://127.0.0.1:8000")
    api_key = st.text_input("API Key", value="dev-key-001", type="password")
    session_id = st.text_input("会话 ID", value="demo-session-1")
    st.caption("同一会话 ID 的状态跨请求延续；换 ID 即开新会话")
    st.divider()
    st.caption("LLM_MODE=mock 下：规则假模型，用于无 Key 演示交互链路")

headers = {"X-API-Key": api_key}


def load_pending() -> None:
    try:
        response = httpx.get(
            f"{api_base}/ask/pending", params={"session_id": session_id},
            headers=headers, timeout=5,
        )
        response.raise_for_status()
        st.session_state.pending = response.json()
    except httpx.HTTPError:
        st.caption("暂时无法读取待确认事项")


connection = (api_base, api_key, session_id)
if st.session_state.get("connection") != connection:
    st.session_state.update(connection=connection, pending=None, result=None, trace=[])
    load_pending()


def consume_sse(resp: httpx.Response) -> list[dict]:
    """把 SSE 响应解析成事件列表。每行 'data: {json}'。"""
    events = []
    for line in resp.iter_lines():
        if not line.startswith("data: "):
            continue
        events.append(json.loads(line[6:]))
    return events


def render_events(events: list[dict]) -> None:
    """渲染一批事件：节点轨迹实时追加，中断/结果/错误分别落盘。"""
    for ev in events:
        kind = ev.get("event")
        if kind == "node_done":
            st.session_state.trace.append(ev)
        elif kind == "result":
            st.session_state.result = ev
        elif kind == "error":
            st.session_state.result = ev
        elif kind in ("clarification", "approval", "metric_confirmation"):
            st.session_state.pending = ev
        else:
            st.session_state.trace.append(ev)


def run_ask(question: str) -> None:
    """POST /ask，消费 SSE 流。"""
    with httpx.Client(timeout=60.0) as client:
        with client.stream(
            "POST",
            f"{api_base}/ask",
            json={"question": question, "session_id": session_id},
            headers=headers,
        ) as resp:
            if resp.status_code != 200:
                st.error(f"API 返回 {resp.status_code}: {resp.read().decode()[:200]}")
                return
            render_events(consume_sse(resp))


def run_resume(card_id: str, value) -> None:
    """将当前卡片编号与决定一起提交。"""
    with httpx.Client(timeout=60.0) as client:
        with client.stream(
            "POST",
            f"{api_base}/ask/resume",
            json={"session_id": session_id, "card_id": card_id, "value": value},
            headers=headers,
        ) as resp:
            if resp.status_code == 409:
                load_pending()
                st.warning("待确认事项已结束或已变更，请核对当前事项。")
                return
            if resp.status_code != 200:
                st.error(f"API 返回 {resp.status_code}: {resp.read().decode()[:200]}")
                return
            events = consume_sse(resp)
    st.session_state.pending = None
    render_events(events)
    if any(event.get("code") == "stale_card" for event in events):
        load_pending()
    st.rerun()


def discard_pending(card_id: str) -> None:
    try:
        response = httpx.post(
            f"{api_base}/ask/discard", json={"session_id": session_id, "card_id": card_id},
            headers=headers, timeout=5,
        )
        if response.status_code == 409:
            load_pending()
            st.warning("待确认事项已结束或已变更，请核对当前事项。")
            return
        response.raise_for_status()
    except httpx.HTTPError:
        st.error("暂时无法放弃这轮问数，请重试。")
        return
    st.session_state.pending = None
    st.session_state.trace = []
    st.session_state.result = None
    st.rerun()


# ---------------- 主界面 ----------------
st.title("📊 DataCrew 电商智能问数")
st.caption("LangGraph 多智能体：SchemaCurator → SqlGenerator → Executor → InsightWriter")

examples = [
    ("📈 普通问数", "上个月有多少下单用户"),
    ("❓ 触发澄清", "销售额是多少"),
    ("⚠️ 触发审批", "把所有订单的详细信息都列出来"),
]
cols = st.columns(3)
for col, (label, q) in zip(cols, examples, strict=True):
    if col.button(label, disabled=bool(st.session_state.pending)):
        st.session_state.trace = []
        st.session_state.result = None
        run_ask(q)

question = st.chat_input("输入你的数据问题…", disabled=bool(st.session_state.pending))
if question:
    st.session_state.trace = []
    st.session_state.result = None
    run_ask(question)

# 节点轨迹
if st.session_state.trace:
    st.subheader("执行轨迹")
    for ev in st.session_state.trace:
        node = ev.get("node", "?")
        latency = ev.get("latency_ms")
        detail = ev.get("detail") or {}
        with st.container(border=True):
            head = f"**{node}**" + (f" · {latency}ms" if latency is not None else "")
            st.markdown(head)
            interesting = {k: v for k, v in detail.items() if k in (
                "sql", "error", "approval", "clarified", "row_count", "refused", "reason")}
            for k, v in interesting.items():
                if k == "sql":
                    st.code(str(v), language="sql")
                else:
                    st.text(f"{k}: {v}")

# 人机交互
if st.session_state.pending:
    ev = st.session_state.pending
    card_id = ev["card_id"]
    st.write(ev["original_question"])
    if ev.get("event") == "clarification":
        st.warning(f"🤔 Agent 需要澄清：{ev.get('question', '')}")
        options = ev.get("options") or []
        if options:
            choice = st.radio("选择一个口径", options, key=f"{card_id}-choice")
            if st.button("提交回答", type="primary", key=f"{card_id}-submit"):
                run_resume(card_id, choice)
        else:
            answer = st.text_input("你的回答", key=f"{card_id}-answer")
            if st.button("提交回答", type="primary", key=f"{card_id}-submit") and answer:
                run_resume(card_id, answer)
    elif ev.get("event") == "approval":
        st.warning(f"⚠️ 该查询需要人工审批：{ev.get('reason', '')}")
        st.code(ev.get("sql", ""), language="sql")
        c1, c2 = st.columns(2)
        if c1.button("✅ 批准执行", type="primary", key=f"{card_id}-approve"):
            run_resume(card_id, {"approved": True})
        if c2.button("❌ 拒绝", key=f"{card_id}-reject"):
            run_resume(card_id, {"approved": False})
    elif ev.get("event") == "metric_confirmation":
        draft = ev["draft"]
        st.json(draft["definition"], expanded=True)
        decision = {key: draft[key] for key in ("draft_id", "version", "definition_digest")}
        c1, c2 = st.columns(2)
        if c1.button("确认并查询", type="primary", key=f"{card_id}-approve"):
            run_resume(card_id, {**decision, "approved": True})
        if c2.button("拒绝", key=f"{card_id}-reject"):
            run_resume(card_id, {**decision, "approved": False})
    if st.button("放弃这轮问数", key=f"{card_id}-discard"):
        discard_pending(card_id)

# 最终结果
if st.session_state.get("result"):
    res = st.session_state.result
    if res.get("event") == "error":
        st.error(f"查询失败：{res.get('message', '')}")
    else:
        st.subheader("结论")
        st.markdown(res.get("summary") or "（无摘要）")
        if res.get("sql"):
            with st.expander("查看 SQL"):
                st.code(res["sql"], language="sql")
        chart_url = res.get("chart_url") or ""
        if chart_url.startswith("/charts/"):
            try:
                image = httpx.get(api_base + chart_url, headers={"X-API-Key": api_key}, timeout=5)
                image.raise_for_status()
                st.image(image.text, caption="查询结果图表")
            except httpx.HTTPError:
                st.caption("图表暂时无法加载")
        rows = res.get("rows") or []
        if rows:
            st.dataframe(rows, use_container_width=True)
            n = res.get("row_count", len(rows))
            retried = res.get("retry_count", 0)
            st.caption(f"共 {n} 行 · 重试 {retried} 次")
