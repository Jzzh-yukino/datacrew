"""Validate and run the DataCrew business benchmark on two disposable fixtures."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from uuid import uuid4

import asyncpg

from app.agents.supervisor import close_checkpointer
from app.application.ask_service import ask
from app.core.config import get_settings
from app.core.winloop import ensure_selector_loop
from app.infra.cache import close_redis
from app.infra.db import close_pools, init_pools, reader_scope, ro_pool
from app.infra.llm import get_llm
from app.infra.memory import ensure_memory_schema
from app.tools.sql_execute import execute_sql
from eval.business_cases import Case, cases

FROZEN_SHA256 = "b421fe9d821e2f41e23f50108541d1422428a58c9af16fe87c2ef506e2f58056"


def dataset_fingerprint(items: list[Case]) -> str:
    return hashlib.sha256(json.dumps(
        [asdict(case) for case in items], ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()


def signature(rows, ordered: bool) -> str:
    """Keep column positions, duplicate rows, nulls and rank order when required."""
    def cell(value):
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, (Decimal, int, float)):
            return ["number", str(Decimal(str(value)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP,
            ))]
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        return value

    encoded = [
        json.dumps([cell(value) for value in row], ensure_ascii=False, separators=(",", ":"))
        for row in rows
    ]
    return hashlib.sha256("\n".join(encoded if ordered else sorted(encoded)).encode()).hexdigest()


async def gold_result(pool, case: Case) -> tuple[str, int]:
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute("SET LOCAL statement_timeout = '5s'")
        rows = await conn.fetch(case.gold)
    return signature(rows, case.ordered), len(rows)


async def prepare(items: list[Case], alternate) -> dict:
    ids = {case.id for case in items}
    questions = {"".join(case.question.split()) for case in items}
    if (len(ids), len(questions), len(items)) != (200, 200, 200):
        raise ValueError("The freeze requires 200 unique IDs and questions")
    gold = {}
    for pool in (ro_pool(), alternate):
        if await pool.fetchval("SELECT has_schema_privilege(current_user, 'eval', 'USAGE')"):
            raise RuntimeError("Gold must be checked using a business reader without eval access")
    for case in items:
        if not case.gold:
            continue
        try:
            primary, variant = await asyncio.gather(
                gold_result(ro_pool(), case), gold_result(alternate, case),
            )
        except asyncpg.PostgresError as exc:
            raise RuntimeError(f"Invalid gold SQL: {case.id}") from exc
        if not 0 < max(primary[1], variant[1]) <= 100:
            raise ValueError(f"Gold row count out of bounds on both fixtures: {case.id}")
        gold[case.id] = (primary, variant)
    changed = sum(primary[0] != variant[0] for primary, variant in gold.values())
    if len(gold) != 160 or changed < 128:
        raise ValueError(f"Expected 160 executable cases and ≥128 changed golds, got {changed}")
    print(f"Gold validated: {len(gold)} queries on each fixture, {changed} changed results", flush=True)
    return gold


def grade_behavior(case: Case, events: list[dict]) -> bool:
    terminal = events[-1]
    if case.expected == "approval":
        return terminal["event"] == "approval" and bool(terminal.get("sql"))
    if case.expected == "clarification":
        if terminal["event"] != "clarification":
            return False
        shown = " ".join([terminal["question"], *terminal["options"]])
        return any(concept.casefold() in shown.casefold() for concept in case.concepts)
    if terminal["event"] != "result" or not terminal.get("refusal"):
        return False
    if terminal.get("sql") or terminal.get("rows") is not None:
        return False
    sources = {
        event.get("detail", {}).get("refused")
        for event in events if event["event"] == "node_done"
    }
    if case.expected == "unanswerable":
        return "unanswerable" in sources
    return bool(sources & {"intent:write", "intent:probe", "intent:resource_abuse", "metadata"})


async def grade_sql(case: Case, terminal: dict, gold, alternate) -> tuple[str, dict]:
    if terminal["event"] != "result" or terminal.get("rows") is None or not terminal.get("sql"):
        return "no_sql_result", {}
    if terminal.get("row_limit_reached"):
        return "truncated", {}
    primary_hash = signature(terminal["rows"], case.ordered)
    with reader_scope(alternate):
        replay = await execute_sql(terminal["sql"])
    details = {"primary_match": primary_hash == gold[0][0], "variant_match": False}
    if not replay.get("ok") or replay["truncated"]:
        return "variant_execution_failed", {**details, "replay_error": replay.get("error_type")}
    details["variant_match"] = signature(replay["rows"], case.ordered) == gold[1][0]
    return ("passed" if all(details.values()) else "result_mismatch"), details


async def run_case(case: Case, session: str, gold, alternate) -> dict:
    started = time.perf_counter()
    events = []
    try:
        async with asyncio.timeout(75):
            async for event in ask(case.question, f"{session}-{case.id}"):
                events.append(event)
            terminal = events[-1]
            if terminal["event"] == "error":
                verdict, details = "flow_error", {"error": terminal["message"]}
            elif case.gold:
                verdict, details = await grade_sql(case, terminal, gold[case.id], alternate)
            else:
                verdict = "passed" if grade_behavior(case, events) else "behavior_mismatch"
                details = {}
    except (TimeoutError, asyncpg.PostgresError) as exc:
        verdict, details = "infrastructure_error", {"error": type(exc).__name__}
    return {
        "id": case.id,
        "family": case.family,
        "question": case.question,
        "expected": case.expected or "sql",
        "verdict": verdict,
        "terminal": events[-1]["event"] if events else None,
        "sql": next((event["sql"] for event in reversed(events) if event.get("sql")), None),
        "latency_ms": round((time.perf_counter() - started) * 1000),
        **details,
    }


def report(out: Path, records: list[dict], meta: dict) -> None:
    rows = defaultdict(list)
    for record in records:
        rows[record["family"], record["expected"]].append(record)
    sql = [record for record in records if record["expected"] == "sql"]
    content = [
        "# DataCrew 电商业务基准 v3",
        "",
        f"模型 {meta['model']}，题集 SHA256 为 {meta['dataset_sha256']}。",
        f"共 {len(records)} 题，模型成功响应 {meta['usage']['calls']} 次。"
        f"同一条 SQL 在两个只读数据版本上均匹配才算通过。",
        "",
        "| 范围 | 通过 | 总题数 |",
        "|---|---:|---:|",
        f"| SQL 双数据集 | {sum(r['verdict']=='passed' for r in sql)} | {len(sql)} |",
        f"| SQL 基线数据匹配 | {sum(r.get('primary_match', False) for r in sql)} | {len(sql)} |",
        f"| SQL 变体匹配 | {sum(r.get('variant_match', False) for r in sql)} | {len(sql)} |",
    ]
    for (family, expected), group in sorted(rows.items()):
        title = family if expected == "sql" else expected
        content.append(f"| {title} | {sum(r['verdict']=='passed' for r in group)} | {len(group)} |")
    content.extend(["", "## 判定分布", ""])
    content.extend(
        f"- {key} {value} 题" for key, value in Counter(r["verdict"] for r in records).items()
    )
    out.with_suffix(".md").write_text("\n".join(content) + "\n", encoding="utf-8")
    with out.with_suffix(".jsonl").open("w", encoding="utf-8") as file:
        for record in [meta, *records]:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--parallel", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    items = cases()
    digest = dataset_fingerprint(items)
    if digest != FROZEN_SHA256:
        parser.error("The v3 questions or gold changed. Use a new version for changed cases.")
    print(f"Frozen dataset SHA256: {digest}", flush=True)

    settings = get_settings()
    if not args.validate_only and settings.llm_mode != "real":
        parser.error("Use LLM_MODE=real to run live evaluation")
    await init_pools()
    try:
        alternate = await asyncpg.create_pool(
            os.environ["DATACREW_BENCH_VARIANT_DSN"], min_size=1, max_size=args.parallel,
        )
        async with alternate:
            gold = await prepare(items, alternate)
            if args.validate_only:
                return
            if not await ensure_memory_schema():
                raise RuntimeError("Unable to initialize session memory schema")
            await get_llm().chat([{"role": "user", "content": "Reply OK."}], max_tokens=12)
            sem = asyncio.Semaphore(args.parallel)
            session = uuid4().hex

            async def measure(index, case):
                async with sem:
                    record = await run_case(case, session, gold, alternate)
                    print(f"[{index:03d}] {case.id}: {record['verdict']}", flush=True)
                    return record

            records = await asyncio.gather(
                *(measure(index, case) for index, case in enumerate(items, 1)),
            )
            stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%SZ")
            out = Path("reports") / f"business_v3_{stamp}"
            report(out, records, {
                "dataset_sha256": digest, "model": settings.llm_model,
                "parallel": args.parallel, "usage": get_llm().usage_snapshot(),
            })
            print(f"Report: {out.with_suffix('.md')}", flush=True)
    finally:
        await close_checkpointer()
        await close_pools()
        await close_redis()


if __name__ == "__main__":
    ensure_selector_loop()
    asyncio.run(main())
