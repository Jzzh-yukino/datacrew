"""提交和下载仅对报告所有者开放。"""
from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, StringConstraints

from app.api.auth import MemberAuth
from app.application.ask_service import load_analysis_snapshot
from app.infra.db import admin_pool

router = APIRouter(prefix="/reports")
_PUBLIC_COLUMNS = """
    id, analysis_id, question, created_at,
    CASE WHEN status = 'queued' AND dispatched_at IS NULL THEN 'pending_dispatch'
         ELSE status END AS status
"""
_OWNER = "tenant_id=$1 AND member_id=$2"
_PAGE_SIZE = 50
_NEXT_CURSOR_HEADER = "X-Next-Cursor"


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
    db = admin_pool()
    report = await db.fetchrow(
        f"""
        INSERT INTO mem.report_exports(tenant_id, member_id, analysis_id, question, snapshot)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        ON CONFLICT (tenant_id, member_id, analysis_id) DO NOTHING
        RETURNING {_PUBLIC_COLUMNS}
        """,
        member.tenant_id, member.id, body.analysis_id, snapshot["question"],
        json.dumps(snapshot, ensure_ascii=False),
    )
    if report is None:
        report = await db.fetchrow(
            f"SELECT {_PUBLIC_COLUMNS} FROM mem.report_exports WHERE {_OWNER} AND analysis_id=$3",
            member.tenant_id, member.id, body.analysis_id,
        )
    return dict(report)


@router.get("")
async def list_reports(
    member: MemberAuth, response: Response, before: UUID | None = None,
) -> list[dict]:
    db = admin_pool()
    owner = (member.tenant_id, member.id)
    cursor_time = None
    if before is not None:
        cursor_time = await db.fetchval(
            f"SELECT created_at FROM mem.report_exports WHERE {_OWNER} AND id=$3", *owner, before,
        )
        if cursor_time is None:
            raise HTTPException(status_code=404, detail="report cursor not found")
    reports = await db.fetch(
        f"""
        SELECT {_PUBLIC_COLUMNS} FROM mem.report_exports
        WHERE {_OWNER} AND ($3::timestamptz IS NULL OR (created_at, id) < ($3, $4::uuid))
        ORDER BY created_at DESC, id DESC LIMIT $5
        """,
        *owner, cursor_time, before, _PAGE_SIZE + 1,
    )
    if len(reports) > _PAGE_SIZE:
        response.headers[_NEXT_CURSOR_HEADER] = str(reports[_PAGE_SIZE - 1]["id"])
        response.headers["Access-Control-Expose-Headers"] = _NEXT_CURSOR_HEADER
    return [dict(report) for report in reports[:_PAGE_SIZE]]


@router.get("/{report_id}")
async def report_status(report_id: UUID, member: MemberAuth) -> dict:
    report = await admin_pool().fetchrow(
        f"SELECT {_PUBLIC_COLUMNS} FROM mem.report_exports WHERE {_OWNER} AND id=$3",
        member.tenant_id, member.id, report_id,
    )
    if report is None:
        raise HTTPException(status_code=404, detail="report not found")
    return dict(report)


@router.post("/{report_id}/retry", status_code=202)
async def retry_report(report_id: UUID, member: MemberAuth) -> dict:
    report = await admin_pool().fetchrow(
        f"""
        UPDATE mem.report_exports
        SET status='queued', dispatched_at=NULL, generation=generation+1
        WHERE {_OWNER} AND id=$3 AND status='failed'
        RETURNING {_PUBLIC_COLUMNS}
        """,
        member.tenant_id, member.id, report_id,
    )
    if report is None:
        await report_status(report_id, member)
        raise HTTPException(status_code=409, detail="report is not failed")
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
