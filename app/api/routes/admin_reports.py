"""
Admin report routes.

GET  /api/v1/admin/reports/subscriptions
    The subscription report (admin session cookie): every subscription Google reports for the
    reseller account, joined with our partner/company records, with a cost estimate each. It reads
    the snapshot stored by the daily job, so it answers in seconds and never calls Google itself.
    format=json (summary + one page of rows, default) | csv | xlsx
    With the report_reseller_id setting, everything is limited to that partner.
POST /api/v1/admin/reports/internal/refresh-subscription-report
    The daily job (Cloud Scheduler, header X-Refresh-Key): walks Google and stores a new snapshot.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.core.auth_middleware import require_admin
from app.core.config import get_settings
from app.core.logging import get_logger
from app.dependencies import (
    get_company_repo,
    get_report_snapshot_repo,
    get_reseller_repo,
    get_restricted_domain_repo,
    get_reseller_service,
)
from app.services import subscription_report as report
from app.services.report_pricing import PriceBook

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/admin/reports", tags=["Admin — Reports"])

NO_SNAPSHOT = "The first daily Google fetch has not run yet, so there is no data to report on."


@router.get("/subscriptions", summary="Subscription report with cost estimate (from the daily Google fetch)")
def subscription_report(
    reseller_id: Optional[str] = Query(None, description="Only this partner's domains"),
    plan: Optional[str] = Query(None, pattern="^(FLEXIBLE|ANNUAL|ANNUAL_MONTHLY_PAY|ANNUAL_YEARLY_PAY|TRIAL)$"),
    status: Optional[str] = Query(None, pattern="^(ACTIVE|SUSPENDED|SUSPENDED_TOS|SUSPENDED_OTHER|CANCELLED|PENDING)$",
                                  description="SUSPENDED_TOS: only waiting for the Terms of Service; SUSPENDED_OTHER: any other suspension"),
    format: str = Query("json", pattern="^(json|csv|xlsx)$"),
    q: Optional[str] = Query(None, max_length=100, description="Part of a domain or company name"),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    admin=Depends(require_admin),
):
    snap = report.load_snapshot(get_report_snapshot_repo())
    if snap is None:
        if format == "json":
            return JSONResponse({"snapshot_ready": False, "message": NO_SNAPSHOT})
        raise HTTPException(404, NO_SNAPSHOT)

    settings = get_settings()
    scope = settings.report_reseller_id
    prices = PriceBook.from_settings(settings)
    restricted = get_restricted_domain_repo().list(reseller_id=scope or reseller_id)
    rows = report.build_rows(
        snap, prices, reseller_id=scope or reseller_id, plan=plan, status=status, search=q,
        restricted={r["domain"]: r for r in restricted},
    )
    # The real dependency returns a user object; tests override it with a dict.
    email = getattr(admin, "email", "") or (admin.get("email", "") if isinstance(admin, dict) else "")
    logger.info("subscription_report", admin=email, format=format, rows=len(rows))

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
        "snapshot_ready": True,
        "summary": summary,
        "columns": [{"key": k, "label": label} for k, label in report.COLUMNS],
        "rows": rows[(page - 1) * page_size:page * page_size],
        "total_rows": len(rows),
        "page": page,
        "page_size": page_size,
        "scoped_partner": snap.partner_names.get(scope, scope) if scope else "",
        "licence_check": (snap.reconciliation or {}).get(scope or reseller_id or "") or None,
        "restrictions": {
            "domains": len(restricted),
            "licences_removed": sum(int(r.get("licences_removed") or 0) for r in restricted),
            "items": [{k: r.get(k, "") for k, _ in report.RESTRICTED_COLUMNS} for r in restricted],
        },
    }


@router.get("/restricted-domains", summary="Domains whose Flexible licence limit was lowered (CSV), with the limit to restore")
def restricted_domains(admin=Depends(require_admin)):
    scope = get_settings().report_reseller_id
    records = get_restricted_domain_repo().list(reseller_id=scope or None)
    return StreamingResponse(
        report.restricted_csv_lines(records), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="restricted_domains.csv"'},
    )


@router.post(
    "/internal/refresh-subscription-report",
    summary="Fetch every subscription from Google and store it (called by the daily scheduled job)",
    include_in_schema=False,
)
def refresh_subscription_report(request: Request) -> dict:
    """Same shared secret as the dashboard cache refresh; there is no browser session here."""
    settings = get_settings()
    if not settings.dashboard_cache_refresh_key:
        raise HTTPException(503, "dashboard_cache_refresh_key is not configured.")
    if request.headers.get("X-Refresh-Key") != settings.dashboard_cache_refresh_key:
        raise HTTPException(403, "Invalid or missing X-Refresh-Key.")

    history = None
    if settings.channel_account_id and settings.service_adapter == "google":
        from app.adapters.google.channel_history import ChannelHistory
        history = ChannelHistory(settings.channel_account_id)
    meta = report.refresh_snapshot(
        get_reseller_service(), get_company_repo(), get_reseller_repo(), get_report_snapshot_repo(), history=history
    )
    logger.info("subscription_report_refreshed", subscriptions=meta["count"], chunks=meta["chunks"])
    return {"status": "ok", "subscriptions": meta["count"], "generated_at": meta["generated_at"]}
