"""HTML 报告后台任务。队列消息仅携带报告 ID，快照和任务状态保存在 PostgreSQL。"""
from __future__ import annotations

from html import escape
from typing import Any
from uuid import UUID

import psycopg
from celery import Celery
from celery.exceptions import Reject
from kombu.exceptions import OperationalError as BrokerUnavailable
from psycopg.rows import dict_row

from app.core.config import get_settings

REPORT_QUEUE = "datacrew.reports"
celery_app = Celery("datacrew-reports", broker=get_settings().redis_url)
celery_app.conf.update(
    task_default_queue=REPORT_QUEUE,
    task_ignore_result=True,
    accept_content=["json"],
    broker_transport_options={"socket_connect_timeout": 2, "socket_timeout": 3},
    worker_prefetch_multiplier=1,
)

_TRANSIENT_ERRORS = (psycopg.OperationalError, psycopg.errors.SerializationFailure)
_PENDING = "r.status IN ('queued', 'running', 'retrying')"


def _render_report(snapshot: dict[str, Any]) -> str:
    def cell(value: Any) -> str:
        return escape("" if value is None else str(value))

    headings = "".join(f"<th>{cell(column)}</th>" for column in snapshot["columns"])
    rows = "".join(
        "<tr>" + "".join(f"<td>{cell(value)}</td>" for value in row) + "</tr>"
        for row in snapshot["rows"]
    )
    count = f"本次返回 {len(snapshot['rows'])} 行"
    if snapshot["row_limit_reached"]:
        count += "，已达到返回上限"
    metric = snapshot.get("metric_definition")
    descriptions = (
        [metric["name"], metric["population"], metric["formula"], *metric["filters"],
         metric["time_basis"], metric["unit"]] if metric and "name" in metric
        else [snapshot["metric_choice"]] if snapshot.get("metric_choice") else []
    )
    metric_html = (
        "<h2>指标口径</h2><ul>"
        + "".join(f"<li>{cell(description)}</li>" for description in descriptions)
        + "</ul>" if descriptions else ""
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>DataCrew 分析报告</title>"
        "<style>body{font:16px system-ui,sans-serif;margin:2rem auto;max-width:65rem;padding:1rem}"
        "pre{white-space:pre-wrap;background:#f2f3f5;padding:1rem}"
        "table{border-collapse:collapse}th,td{border:1px solid #aaa;padding:.5rem}</style>"
        f"</head><body><h1>{cell(snapshot['question'])}</h1>"
        f"<h2>分析结论</h2><pre>{cell(snapshot['summary'])}</pre>{metric_html}"
        f"<h2>查询条件与 SQL</h2><pre>{cell(snapshot['sql'])}</pre>"
        f"<h2>返回数据</h2><p>{count}</p><table><thead><tr>{headings}</tr></thead>"
        f"<tbody>{rows}</tbody></table></body></html>"
    )


def _connect():
    return psycopg.connect(
        get_settings().pg_admin_dsn, row_factory=dict_row, autocommit=True, connect_timeout=5,
    )


def _process_report(report_id: UUID, generation: int) -> None:
    with _connect() as db:
        locked = db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked",
            (f"report:{report_id}",),
        ).fetchone()
        if not locked["locked"]:
            return
        job = db.execute(
            f"""
            SELECT r.snapshot, r.member_id, r.tenant_id, m.active
            FROM mem.report_exports r
            JOIN iam.members m ON m.id=r.member_id AND m.tenant_id=r.tenant_id
            WHERE r.id=%s AND r.generation=%s AND {_PENDING}
            """,
            (report_id, generation),
        ).fetchone()
        if job is None:
            return
        if not job["active"]:
            db.execute("UPDATE mem.report_exports SET status='revoked' WHERE id=%s", (report_id,))
            return
        db.execute("UPDATE mem.report_exports SET status='running' WHERE id=%s", (report_id,))
        html = _render_report(job["snapshot"])
        with db.transaction():
            member = db.execute(
                "SELECT active FROM iam.members WHERE id=%s AND tenant_id=%s FOR SHARE",
                (job["member_id"], job["tenant_id"]),
            ).fetchone()
            if member is not None and member["active"]:
                db.execute(
                    "UPDATE mem.report_exports SET status='ready', html=%s WHERE id=%s",
                    (html, report_id),
                )
            else:
                db.execute(
                    "UPDATE mem.report_exports SET status='revoked' WHERE id=%s", (report_id,),
                )


def _record_status(report_id: UUID, generation: int, status: str) -> None:
    with _connect() as db, db.transaction():
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"report:{report_id}",),
        )
        db.execute(
            f"""
            UPDATE mem.report_exports r
            SET status=CASE WHEN m.active THEN %s ELSE 'revoked' END
            FROM iam.members m
            WHERE r.id=%s AND r.generation=%s AND {_PENDING}
              AND r.member_id=m.id AND r.tenant_id=m.tenant_id
            """,
            (status, report_id, generation),
        )


@celery_app.task(bind=True, max_retries=None, acks_late=True, reject_on_worker_lost=True)
def settle_report_failure(self, report_id: str, generation: int) -> None:
    try:
        _record_status(UUID(report_id), generation, "failed")
    except _TRANSIENT_ERRORS as exc:
        try:
            raise self.retry(exc=exc, countdown=2) from exc
        except Reject as publish_error:
            raise Reject(publish_error.reason, requeue=True) from publish_error


def _finish_failure(report_id: UUID, generation: int) -> None:
    try:
        _record_status(report_id, generation, "failed")
    except _TRANSIENT_ERRORS:
        try:
            settle_report_failure.apply_async((str(report_id), generation), countdown=2)
        except BrokerUnavailable as exc:
            raise Reject(exc, requeue=True) from exc


@celery_app.task(bind=True, max_retries=3, acks_late=True, reject_on_worker_lost=True)
def generate_report(self, report_id: str, generation: int = 0) -> None:
    if generation == 0:
        return  # 迁移已重新投递旧版消息对应的报告。
    job_id = UUID(report_id)
    try:
        _process_report(job_id, generation)
    except _TRANSIENT_ERRORS as exc:
        if self.request.retries < self.max_retries:
            try:
                _record_status(job_id, generation, "retrying")
            except _TRANSIENT_ERRORS:
                pass
            raise self.retry(exc=exc, countdown=2 ** self.request.retries) from exc
        _finish_failure(job_id, generation)
        raise
    except Exception:
        _finish_failure(job_id, generation)
        raise
