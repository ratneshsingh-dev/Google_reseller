"""
Admin report routes (admin session cookie required).

GET /api/v1/admin/reports/subscriptions
    Every subscription on the reseller account as Google reports it, joined with our partner and
    company records, with a cost estimate per subscription.
    format=json (summary + preview rows, default) | csv | xlsx
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response, StreamingResponse

from app.core.auth_middleware import require_admin
from app.core.config import get_settings
from app.core.logging import get_logger
from app.dependencies import get_company_repo, get_reseller_repo, get_reseller_service
from app.services import subscription_report as report
from app.services.report_pricing import PriceBook

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/admin/reports", tags=["Admin — Reports"])


@router.get("/subscriptions", summary="Subscription report with cost estimate (read-only, live from Google)")
def subscription_report(
    reseller_id: Optional[str] = Query(None, description="Only this partner's domains"),
    plan: Optional[str] = Query(None, pattern="^(FLEXIBLE|ANNUAL|ANNUAL_MONTHLY_PAY|ANNUAL_YEARLY_PAY|TRIAL)$"),
    status: Optional[str] = Query(None, pattern="^(ACTIVE|SUSPENDED|CANCELLED|PENDING)$"),
    format: str = Query("json", pattern="^(json|csv|xlsx)$"),
    refresh: bool = Query(False, description="Scan Google again instead of reusing a recent scan"),
    preview_rows: int = Query(200, ge=0, le=1000),
    admin=Depends(require_admin),
):
    """The first call after the cache expires walks Google's whole subscription list, which takes
    a few minutes on a large account; after that the same data is reused for a few minutes."""
    settings = get_settings()
    prices = PriceBook.from_settings(settings)
    snap = report.get_snapshot(
        get_reseller_service(), get_company_repo(), get_reseller_repo(),
        refresh=refresh, max_age_seconds=settings.report_cache_seconds,
    )
    rows = report.build_rows(snap, prices, reseller_id=reseller_id, plan=plan, status=status)
    logger.info("subscription_report", admin=admin.get("email"), format=format, rows=len(rows))

    if format == "csv":
        return StreamingResponse(
            report.csv_lines(rows), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="subscription_report.csv"'},
        )
    summary = report.summarize(rows, snap, prices)
    if format == "xlsx":
        return Response(
            report.xlsx_bytes(rows, summary),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="subscription_report.xlsx"'},
        )
    return {
        "summary": summary,
        "columns": [{"key": k, "label": label} for k, label in report.COLUMNS],
        "rows": rows[:preview_rows],
        "total_rows": len(rows),
    }
