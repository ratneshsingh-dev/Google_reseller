"""Subscription report: what Google says each customer has, who it belongs to, and what it costs.

Walking Google's subscription list takes minutes on a large account, so a scheduled job does it
once a day and stores the result (see ReportSnapshotRepository); the Reports page only reads that.
Prices are applied when a report is built, so changing the price table needs no new scan.
"""

from __future__ import annotations

import csv
import io
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional

import structlog

from app.services.report_pricing import PriceBook, normalise_plan

logger = structlog.get_logger()

NOT_ON_PLATFORM = "Not provisioned via this platform"

COLUMNS = [
    ("domain", "Domain"), ("company_name", "Company Name"), ("partner", "Partner"), ("plan", "Plan"),
    ("sku_name", "Product"), ("sku_id", "SKU"), ("status", "Status"), ("suspension_reason", "Suspension Reason"),
    ("licences", "Licences"), ("licences_assigned", "Licences Assigned"),
    ("suspended", "Suspended"), ("suspended_on", "Suspended On (IST)"), ("suspended_by", "Suspended By"),
    ("activated_on", "Activated On (IST)"), ("active_days", "Active Days"),
    ("restriction", "Restriction"),
    ("price_per_seat", "Price Per Seat"), ("monthly_cost", "Monthly Cost"), ("annualised_cost", "Annualised Cost (12 months)"),
    ("term_cost", "Full Term Cost"), ("cost_note", "Cost Note"),
    ("term_start", "Term Start"), ("term_end", "Term End"), ("renewal_type", "Renewal"), ("created", "Created"),
    ("customer_id", "Google Customer ID"), ("subscription_id", "Google Subscription ID"),
]


@dataclass
class Snapshot:
    generated_at: datetime
    subscriptions: List[Dict[str, Any]]   # each already carries company_name and reseller_id
    partner_names: Dict[str, str]
    reconciliation: Optional[Dict[str, Dict[str, Any]]] = None   # per partner, see reconcile()


# Statuses whose licences a partner's counter should hold (cancelled / transferred ones are released).
HELD_STATUSES = {"ACTIVE", "SUSPENDED", "PENDING"}


def reconcile(subs: List[Dict[str, Any]], before, after=None) -> Dict[str, Dict[str, Any]]:
    """Each partner's licence counter next to the licences Google actually shows for their domains.
    The counter is what the cap is checked against; if it drifts from Google (a missed or double
    release, an order that failed here but went through at Google) the cap stops meaning anything,
    which is how AtoZ passed its cap in Dec 2026.

    Google's list takes minutes to read and orders keep coming in meanwhile; some land on pages
    already read and some do not. So the counter is read before and after the list: if the counter
    is right, Google's total lies between the two. Only a total outside that range is a difference
    (how far outside it); within it, it is orders placed during the fetch."""
    google: Dict[str, int] = defaultdict(int)
    for s in subs:
        if s.get("reseller_id") and str(s.get("status", "")).upper() in HELD_STATUSES:
            google[s["reseller_id"]] += int(s.get("seats") or 0)
    end = {r.reseller_id: r for r in (after if after is not None else before)}
    out = {}
    for r in before:
        g = google.get(r.reseller_id, 0)
        c0 = int(r.licences_used or 0)
        c1 = int((end.get(r.reseller_id) or r).licences_used or 0)
        low, high = min(c0, c1), max(c0, c1)
        diff = low - g if g < low else high - g if g > high else 0
        out[r.reseller_id] = {"google_licences": g, "counter": c1, "counter_at_start": c0,
                              "cap": int(r.max_licence_cap or 0), "difference": diff}
    return out


TOS_PENDING = "PENDING_TOS_ACCEPTANCE"


def _suspension_dates(subs: List[Dict[str, Any]], previous) -> None:
    """Google does not say when a subscription was suspended, so each daily run records it:
    - carried over from the previous run while it stays suspended;
    - only waiting for the Terms of Service: suspended since it was created (never accepted);
    - suspended at the previous run that predates this field: "on or before" that run's date;
    - otherwise first seen suspended today.
    suspended_since_exact is False when the true date can only be earlier than the one shown."""
    known: Dict[str, Dict[str, Any]] = {}
    if previous:
        prev_meta, prev_subs = previous
        prev_day = str(prev_meta.get("generated_at", ""))[:10]
        for p in prev_subs:
            if p.get("status") == "SUSPENDED":
                known[p["subscription_id"]] = (
                    {"since": p["suspended_since"], "exact": p.get("suspended_since_exact", True)}
                    if p.get("suspended_since") else {"since": prev_day, "exact": False})
    today = datetime.now(timezone.utc).date().isoformat()
    for s in subs:
        if s.get("status") != "SUSPENDED":
            continue
        if s["subscription_id"] in known:
            k = known[s["subscription_id"]]
        elif _terms_only(s) and s.get("created"):
            k = {"since": str(s["created"])[:10], "exact": True}
        else:
            k = {"since": today, "exact": True}
        s["suspended_since"], s["suspended_since_exact"] = k["since"], k["exact"]


HISTORY_WORKERS = 2          # Cloud Channel rate-limits hard; 8 parallel lookups got mostly 429s
HISTORY_BUDGET_SECONDS = 900  # walk ~6 min + history + save ~4 min must fit the 30-minute request (Cloud Run and the scheduler); the rest wait for the next run


def _attach_history(subs: List[Dict[str, Any]], previous, history, workers: int = HISTORY_WORKERS,
                    budget_seconds: float = HISTORY_BUDGET_SECONDS) -> None:
    """Exact activation/suspension dates from Cloud Channel for our partners' suspended
    subscriptions. A history already fetched while the subscription stayed suspended is reused, so
    after the first run only newly suspended ones are looked up. A failed lookup leaves the
    tracked date (suspended_since) in place, and lookups not reached within the time budget are
    done on the next run."""
    from concurrent.futures import ThreadPoolExecutor

    old = {}
    if previous:
        for p in previous[1]:
            if p.get("status") == "SUSPENDED" and (p.get("history") or {}).get("suspended_at"):
                old[p["subscription_id"]] = p["history"]
    todo = []
    for s in subs:
        if s.get("status") != "SUSPENDED" or not s.get("reseller_id"):
            continue
        if s["subscription_id"] in old:
            s["history"] = old[s["subscription_id"]]
        else:
            todo.append(s)
    if not history or not todo:
        return

    deadline = time.monotonic() + budget_seconds

    def one(s):
        if time.monotonic() > deadline:
            return
        try:
            s["history"] = history.for_subscription(s["domain"], s["subscription_id"])
        except Exception as exc:
            logger.warning("suspension_history_failed", domain=s["domain"], error=str(exc)[:200])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, todo))
    logger.info("suspension_history_fetched", looked_up=len(todo),
                found=sum(1 for s in todo if s.get("history")), reused=len(old))


def refresh_snapshot(reseller_service, company_repo, reseller_repo, snapshot_repo, history=None) -> Dict[str, Any]:
    """The daily job: walk Google's whole subscription list, attach our company/partner to each
    subscription, and store it. Takes minutes on a large account, so it runs from a scheduler, never
    from a page load."""
    companies: Dict[str, Dict[str, str]] = {}
    for c in company_repo.list_all():
        if c.google_customer_id:
            companies[c.google_customer_id] = {"name": c.company_name, "reseller_id": c.reseller_id or ""}
    counters_before = reseller_repo.list_all()
    subs = []
    for s in reseller_service.iter_all_subscriptions():
        company = companies.get(s["customer_id"])
        s["company_name"] = company["name"] if company else ""
        s["reseller_id"] = company["reseller_id"] if company else ""
        subs.append(s)
    # Counters again as soon as Google's list is in (see reconcile); not after the history lookups,
    # which take up to 15 minutes more.
    resellers = reseller_repo.list_all()
    partners = {r.reseller_id: r.company_name for r in resellers}
    recon = reconcile(subs, counters_before, resellers)
    for rid, x in recon.items():
        if x["difference"]:
            logger.error("licence_counter_mismatch", reseller_id=rid, partner=partners.get(rid, ""), **x)
    try:
        previous = snapshot_repo.load()
    except Exception as exc:   # a broken old snapshot must not stop today's
        logger.warning("previous_snapshot_unreadable", error=str(exc)[:200])
        previous = None
    _suspension_dates(subs, previous)
    _attach_history(subs, previous, history)
    meta = snapshot_repo.save(subs, partners, reconciliation=recon)
    _drop_cache()
    return meta


_lock = threading.Lock()
_cached: Optional[Dict[str, Any]] = None   # {"generation": ..., "snapshot": Snapshot, "checked": monotonic}
META_RECHECK_SECONDS = 60


def _drop_cache() -> None:
    global _cached
    with _lock:
        _cached = None


reset_cache = _drop_cache


def load_snapshot(snapshot_repo) -> Optional[Snapshot]:
    """The stored snapshot, or None before the first daily run. Parsing 40 chunks takes a few
    seconds, so a loaded copy is kept in memory and only replaced when the stored generation changes
    (checked at most once a minute)."""
    global _cached
    with _lock:
        c = _cached
        if c and time.monotonic() - c["checked"] < META_RECHECK_SECONDS:
            return c["snapshot"]
        meta = snapshot_repo.meta()
        if not meta:
            return None
        if c and c["generation"] == meta["generation"]:
            c["checked"] = time.monotonic()
            return c["snapshot"]
        loaded = snapshot_repo.load()
        if not loaded:
            return None
        meta, subs = loaded
        snap = Snapshot(datetime.fromisoformat(meta["generated_at"]), subs, meta.get("partner_names", {}),
                        meta.get("reconciliation"))
        _cached = {"generation": meta["generation"], "snapshot": snap, "checked": time.monotonic()}
        return snap


def _money(value: Optional[float]):
    return "" if value is None else value


def build_rows(snap: Snapshot, prices: PriceBook, *, reseller_id: Optional[str] = None,
               plan: Optional[str] = None, status: Optional[str] = None,
               search: Optional[str] = None,
               restricted: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    restricted = restricted or {}
    needle = (search or "").strip().lower()
    want_plan = normalise_plan(plan) if plan else None
    rows: List[Dict[str, Any]] = []
    for s in snap.subscriptions:
        rid = s.get("reseller_id", "")
        if reseller_id and rid != reseller_id:
            continue
        if needle and needle not in s["domain"].lower() and needle not in s.get("company_name", "").lower():
            continue
        plan_name = normalise_plan(s["plan"])
        if want_plan and plan_name != want_plan:
            continue
        if status and not _status_matches(s, status):
            continue
        # A suspended Flexible subscription is not billed. A suspended Annual one still is,
        # because the licences are committed for the whole term.
        billable = 0 if plan_name == "FLEXIBLE" and s["status"] == "SUSPENDED" else s["seats"]
        cost = prices.estimate(s["sku_id"], s["plan"], billable)
        rows.append({
            "domain": s["domain"],
            "company_name": s.get("company_name", ""),
            "partner": snap.partner_names.get(rid, rid) if rid else NOT_ON_PLATFORM,
            "reseller_id": rid,
            "plan": plan_name,
            "sku_name": s["sku_name"] or s["sku_id"],
            "sku_id": s["sku_id"],
            "status": s["status"],
            "suspension_reason": ", ".join(s["suspension_reasons"]),
            "suspended": "Yes" if s["status"] == "SUSPENDED" else "No",
            **_suspension_fields(s),
            "licences": s["seats"],
            "licences_assigned": s["assigned_seats"],
            "restriction": _restriction_note(restricted.get(s["domain"].lower())),
            "price_per_seat": _money(cost.price_per_seat if cost else None),
            "monthly_cost": _money(cost.monthly if cost else None),
            "annualised_cost": _money(cost.annualised if cost else None),
            "term_cost": _money(cost.term if cost else None),
            "cost_note": "" if cost else "Price not set for this SKU and plan",
            "term_start": s["term_start"],
            "term_end": s["term_end"],
            "renewal_type": s["renewal_type"],
            "created": s["created"],
            "customer_id": s["customer_id"],
            "subscription_id": s["subscription_id"],
        })
    rows.sort(key=lambda r: r["domain"])
    return rows


def _terms_only(s: Dict[str, Any]) -> bool:
    """Suspended only because the customer has not accepted Google's Terms of Service yet."""
    reasons = s.get("suspension_reasons") or []
    return s.get("status") == "SUSPENDED" and bool(reasons) and all(r == TOS_PENDING for r in reasons)


def _status_matches(s: Dict[str, Any], status: str) -> bool:
    if status == "SUSPENDED_TOS":
        return _terms_only(s)
    if status == "SUSPENDED_OTHER":
        return s["status"] == "SUSPENDED" and not _terms_only(s)
    return s["status"] == status


def _since_text(s: Dict[str, Any]) -> str:
    if s.get("status") != "SUSPENDED" or not s.get("suspended_since"):
        return ""
    return s["suspended_since"] if s.get("suspended_since_exact", True) else f"on or before {s['suspended_since']}"


IST = timezone(timedelta(hours=5, minutes=30))
OPERATORS = {"SYSTEM": "Google", "RESELLER": "Reseller", "CUSTOMER": "Customer"}


def _ist(value: str) -> str:
    if not value:
        return ""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(IST).strftime("%Y-%m-%d %H:%M")


def _suspension_fields(s: Dict[str, Any]) -> Dict[str, Any]:
    h = s.get("history") or {}
    if s.get("status") != "SUSPENDED":
        return {"suspended_on": "", "suspended_by": "", "activated_on": "", "active_days": ""}
    if not h.get("suspended_at"):   # history not available: the date the daily run recorded
        return {"suspended_on": _since_text(s), "suspended_by": "", "activated_on": "", "active_days": ""}
    reason = h.get("suspended_reason", "")
    by = "Terms not accepted" if reason == TOS_PENDING else OPERATORS.get(h.get("suspended_by", ""), h.get("suspended_by", ""))
    if reason and reason != TOS_PENDING:
        by = f"{by} ({reason})"
    return {"suspended_on": _ist(h["suspended_at"]), "suspended_by": by,
            "activated_on": _ist(h.get("activated_at", "")), "active_days": h.get("active_days", 0)}


def _restriction_note(r: Optional[Dict[str, Any]]) -> str:
    if not r:
        return ""
    return (f"Restricted on {str(r.get('restricted_at', ''))[:10]}: limit {r.get('original_limit')} -> "
            f"{r.get('new_limit')} (restore to {r.get('original_limit')})")


RESTRICTED_COLUMNS = [
    ("domain", "Domain"), ("company_name", "Company Name"), ("status_at_change", "Google Status At Change"),
    ("original_limit", "Original Limit (restore to)"), ("new_limit", "New Limit"),
    ("assigned_at_change", "Users At Change"), ("licences_removed", "Licences Removed"),
    ("restricted_at", "Restricted At (UTC)"), ("reason", "Reason"),
    ("google_customer_id", "Google Customer ID"), ("subscription_id", "Google Subscription ID"),
]


def restricted_csv_lines(records: List[Dict[str, Any]]) -> Iterator[str]:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in RESTRICTED_COLUMNS])
    yield "\ufeff" + buf.getvalue()
    for r in records:
        buf.seek(0)
        buf.truncate()
        writer.writerow([r.get(key, "") for key, _ in RESTRICTED_COLUMNS])
        yield buf.getvalue()


def _num(v) -> float:
    return v if isinstance(v, (int, float)) else 0.0


def _group(rows: Iterable[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    acc: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"subscriptions": 0, "licences": 0, "monthly_cost": 0.0, "annualised_cost": 0.0})
    for r in rows:
        g = acc[r[key] or "-"]
        g["subscriptions"] += 1
        g["licences"] += r["licences"]
        g["monthly_cost"] += _num(r["monthly_cost"])
        g["annualised_cost"] += _num(r["annualised_cost"])
    out = [{"name": k, **{m: (round(v, 2) if isinstance(v, float) else v) for m, v in g.items()}} for k, g in acc.items()]
    return sorted(out, key=lambda g: -g["licences"])


def _suspended_calculation(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """How the suspended cost is made up: licences x rate per plan (Flexible is charged at 0)."""
    acc: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        if r["status"] != "SUSPENDED":
            continue
        rate = 0.0 if r["plan"] == "FLEXIBLE" else r["price_per_seat"]
        g = acc.setdefault((r["plan"], str(rate)), {"plan": r["plan"], "rate": rate, "subscriptions": 0, "licences": 0, "monthly_cost": 0.0})
        g["subscriptions"] += 1
        g["licences"] += r["licences"]
        g["monthly_cost"] += _num(r["monthly_cost"])
    out = [{**g, "monthly_cost": round(g["monthly_cost"], 2)} for g in acc.values()]
    return sorted(out, key=lambda g: g["plan"])


def summarize(rows: List[Dict[str, Any]], snap: Snapshot, prices: PriceBook) -> Dict[str, Any]:
    unpriced = [r for r in rows if r["cost_note"]]
    unpriced_skus: Dict[str, Dict[str, Any]] = {}
    for r in unpriced:
        u = unpriced_skus.setdefault(f"{r['sku_id']}|{r['plan']}", {"sku_id": r["sku_id"], "sku_name": r["sku_name"], "plan": r["plan"], "subscriptions": 0, "licences": 0})
        u["subscriptions"] += 1
        u["licences"] += r["licences"]
    return {
        "generated_at": snap.generated_at.isoformat(),
        "currency": prices.currency,
        "totals": {
            "subscriptions": len(rows),
            "licences": sum(r["licences"] for r in rows),
            "licences_assigned": sum(r["licences_assigned"] for r in rows),
            "monthly_cost": round(sum(_num(r["monthly_cost"]) for r in rows), 2),
            "annualised_cost": round(sum(_num(r["annualised_cost"]) for r in rows), 2),
            "term_cost": round(sum(_num(r["term_cost"]) for r in rows), 2),
            "priced_subscriptions": len(rows) - len(unpriced),
            "unpriced_subscriptions": len(unpriced),
        },
        "by_plan": _group(rows, "plan"),
        "by_status": _group(rows, "status"),
        "by_partner": _group(rows, "partner"),
        "by_sku": _group(rows, "sku_name"),
        "suspended": _suspended_calculation(rows),
        "unpriced": sorted(unpriced_skus.values(), key=lambda u: -u["licences"]),
    }


def csv_lines(rows: List[Dict[str, Any]]) -> Iterator[str]:
    """CSV text one row at a time (starts with a BOM so Excel opens it as UTF-8)."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in COLUMNS])
    yield "﻿" + buf.getvalue()
    for r in rows:
        buf.seek(0)
        buf.truncate()
        writer.writerow([r[key] for key, _ in COLUMNS])
        yield buf.getvalue()


def xlsx_bytes(rows: List[Dict[str, Any]], summary: Dict[str, Any]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Summary")
    t = summary["totals"]
    ws.append(["Subscription report"])
    ws.append(["Generated at (UTC)", summary["generated_at"]])
    ws.append(["Currency", summary["currency"]])
    ws.append([])
    for label, key in [("Subscriptions", "subscriptions"), ("Licences", "licences"), ("Licences assigned to users", "licences_assigned"),
                       ("Monthly cost", "monthly_cost"), ("Annualised cost (12 months)", "annualised_cost"),
                       ("Full term cost (annual plans)", "term_cost"),
                       ("Subscriptions with a price", "priced_subscriptions"), ("Subscriptions without a price", "unpriced_subscriptions")]:
        ws.append([label, t[key]])
    for title, key in [("By plan", "by_plan"), ("By status", "by_status"), ("By partner", "by_partner"), ("By product", "by_sku")]:
        ws.append([])
        ws.append([title.upper()])
        ws.append(["Name", "Subscriptions", "Licences", "Monthly cost", "Annualised cost"])
        for g in summary[key]:
            ws.append([g["name"], g["subscriptions"], g["licences"], g["monthly_cost"], g["annualised_cost"]])
    if summary["unpriced"]:
        ws.append([])
        ws.append(["NO PRICE SET FOR"])
        ws.append(["SKU", "Product", "Plan", "Subscriptions", "Licences"])
        for u in summary["unpriced"]:
            ws.append([u["sku_id"], u["sku_name"], u["plan"], u["subscriptions"], u["licences"]])

    wd = wb.create_sheet("All Subscriptions")
    wd.freeze_panes = "B2"
    wd.append([label for _, label in COLUMNS])
    for r in rows:
        wd.append([r[key] for key, _ in COLUMNS])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()

