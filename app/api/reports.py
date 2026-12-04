"""提交和下载仅对报告所有者开放。"""
from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from kombu.exceptions import OperationalError
from pydantic import BaseModel, StringConstraints
from starlette.concurrency import run_in_threadpool

from app.api.auth import MemberAuth
from app.application.ask_service import load_analysis_snapshot
from app.infra.db import admin_pool
from app.infra.report_worker import generate_report

router = APIRouter(prefix="/reports")
_PUBLIC_COLUMNS = "id, analysis_id, question, status, created_at"
_OWNER = "tenant_id=$1 AND member_id=$2"


class ReportRequest(BaseModel):
    session_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    analysis_id: UUID


@router.post("", status_code=202)
async def create_report(body: ReportRequest, member: MemberAuth) -> dict:
    snapshot = await load_analysis_snapshot(
        member.session_key(body.session_id), member.scope, str(body.analysis_id),
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="analysis not found")
    report = await admin_pool().fetchrow(
        f"""
        INSERT INTO mem.report_exports(tenant_id, member_id, analysis_id, question, snapshot)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        ON CONFLICT (tenant_id, member_id, analysis_id) DO UPDATE SET id=report_exports.id
        RETURNING {_PUBLIC_COLUMNS}
        """,
        member.tenant_id, member.id, body.analysis_id, snapshot["question"],
        json.dumps(snapshot, ensure_ascii=False),
    )
    if report["status"] == "queued":
        job = str(report["id"])
        try:
            await run_in_threadpool(generate_report.apply_async, (job,), task_id=job, retry=False)
        except OperationalError as exc:
            raise HTTPException(status_code=503, detail="report queue unavailable") from exc
    return dict(report)


@router.get("")
async def list_reports(member: MemberAuth) -> list[dict]:
    reports = await admin_pool().fetch(
        f"""
        SELECT {_PUBLIC_COLUMNS} FROM mem.report_exports
        WHERE {_OWNER} ORDER BY created_at DESC LIMIT 50
        """,
        member.tenant_id, member.id,
    )
    return [dict(report) for report in reports]


@router.get("/{report_id}")
async def report_status(report_id: UUID, member: MemberAuth) -> dict:
    report = await admin_pool().fetchrow(
        f"SELECT {_PUBLIC_COLUMNS} FROM mem.report_exports WHERE {_OWNER} AND id=$3",
        member.tenant_id, member.id, report_id,
    )
    if report is None:
        raise HTTPException(status_code=404, detail="report not found")
    return dict(report)


@router.get("/{report_id}/download")
async def download_report(report_id: UUID, member: MemberAuth) -> Response:
    report = await admin_pool().fetchrow(
        f"SELECT status, html FROM mem.report_exports WHERE {_OWNER} AND id=$3",
        member.tenant_id, member.id, report_id,
    )
    if report is None:
        raise HTTPException(status_code=404, detail="report not found")
    if report["status"] != "ready":
        raise HTTPException(status_code=409, detail="report not ready")
    return Response(
        report["html"],
        media_type="text/html",
        headers={
            "Content-Disposition": f'attachment; filename="datacrew-{report_id}.html"',
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        },
    )
