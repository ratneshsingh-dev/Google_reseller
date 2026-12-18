"""Subscription report: cost estimate, joining with our partner records, filters, exports."""

from __future__ import annotations

import io
import json

import pytest

from app.core.auth_middleware import require_admin
from app.core.config import get_settings
from app.dependencies import get_company_repo, get_report_snapshot_repo, get_reseller_repo, get_reseller_service
from app.models.database import CompanyDocument
from app.models.google_api import GoogleSubscription, GoogleSubscriptionPlan, GoogleSubscriptionSeats
from app.models.reseller_models import ResellerDocument
from app.services import subscription_report
from app.services.report_pricing import PriceBook

PRICES = {"SKU-A": {"FLEXIBLE": 6.0, "ANNUAL_MONTHLY_PAY": 5.0, "ANNUAL_YEARLY_PAY": 60.0}}


class TestPriceBook:
    book = PriceBook(PRICES, "USD")

    def test_flexible_is_monthly_only(self):
        c = self.book.estimate("SKU-A", "FLEXIBLE", 3)
        assert (c.monthly, c.annualised, c.term) == (18.0, 216.0, None)

    def test_annual_monthly_pay_has_a_full_term_cost(self):
        c = self.book.estimate("SKU-A", "ANNUAL_MONTHLY_PAY", 2)
        assert (c.monthly, c.annualised, c.term) == (10.0, 120.0, 120.0)

    def test_annual_yearly_pay_price_is_per_year(self):
        c = self.book.estimate("SKU-A", "ANNUAL_YEARLY_PAY", 2)
        assert (c.monthly, c.annualised, c.term) == (10.0, 120.0, 120.0)

    def test_plain_annual_is_priced_as_monthly_pay(self):
        assert self.book.estimate("SKU-A", "ANNUAL", 1).monthly == 5.0

    def test_unknown_sku_has_no_estimate_unless_there_is_a_wildcard(self):
        assert self.book.estimate("SKU-B", "FLEXIBLE", 1) is None
        assert PriceBook({"*": {"FLEXIBLE": 4.0}}).estimate("SKU-B", "FLEXIBLE", 2).monthly == 8.0

    def test_trial_costs_nothing(self):
        assert self.book.estimate("SKU-B", "TRIAL", 5).monthly == 0.0

    def test_bad_price_table_is_ignored(self):
        class S:
            report_price_table = "not json"
            report_currency = "USD"
        assert PriceBook.from_settings(S()).table == {}


def _sub(customer, domain, plan, seats, sku="SKU-A", status="ACTIVE"):
    return GoogleSubscription(
        customerId=customer, subscriptionId=f"S-{customer}", skuId=sku, skuName="Workspace",
        plan=GoogleSubscriptionPlan(planName=plan, isCommitmentPlan=plan.startswith("ANNUAL")),
        seats=GoogleSubscriptionSeats(numberOfSeats=seats, licensedNumberOfSeats=seats - 1),
        status=status, customerDomain=domain, creationTime="2026-11-01T00:00:00+00:00",
    )


@pytest.fixture
def seeded():
    subscription_report.reset_cache()
    svc = get_reseller_service()
    for cust, dom, plan, seats, status in [
        ("C1", "one.test", "FLEXIBLE", 3, "ACTIVE"),
        ("C2", "two.test", "ANNUAL_MONTHLY_PAY", 2, "ACTIVE"),
        ("C3", "three.test", "FLEXIBLE", 1, "SUSPENDED"),
        ("C4", "other.test", "FLEXIBLE", 5, "ACTIVE"),
    ]:
        svc._subscriptions[cust] = {f"S-{cust}": _sub(cust, dom, plan, seats, status=status)}
    get_reseller_repo().create(ResellerDocument(
        reseller_id="RSL-A", company_name="Partner A", contact_email="a@x.test", contact_name="A",
        max_licence_cap=100, client_secret_hash="unused"))
    for cust, dom in [("C1", "one.test"), ("C2", "two.test"), ("C3", "three.test")]:
        get_company_repo().create(CompanyDocument(
            company_id=f"co-{cust}", company_name=f"Co {cust}", primary_domain=dom,
            google_customer_id=cust, reseller_id="RSL-A"))
    subscription_report.refresh_snapshot(svc, get_company_repo(), get_reseller_repo(), get_report_snapshot_repo())
    yield
    subscription_report.reset_cache()


@pytest.fixture
def admin_client(client):
    from app.main import app
    app.dependency_overrides[require_admin] = lambda: {"email": "boss@econz.test"}
    yield client
    app.dependency_overrides.pop(require_admin, None)


@pytest.fixture
def object_admin_client(client):
    """The real require_admin hands routes a user object, not a dict."""
    from types import SimpleNamespace

    from app.main import app
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="boss@econz.test")
    yield client
    app.dependency_overrides.pop(require_admin, None)


@pytest.fixture
def priced(monkeypatch):
    monkeypatch.setenv("REPORT_PRICE_TABLE", json.dumps(PRICES))
    get_settings.cache_clear()


URL = "/api/v1/admin/reports/subscriptions"


class TestSubscriptionReport:
    def test_requires_admin(self, client):
        assert client.get(URL).status_code == 401

    def test_summary_totals_and_costs(self, admin_client, seeded, priced):
        body = admin_client.get(URL).json()
        t = body["summary"]["totals"]
        assert t["subscriptions"] == 4 and t["licences"] == 11
        assert t["monthly_cost"] == 6 * 3 + 5 * 2 + 6 * 5   # three.test: suspended Flexible, not billed
        assert t["term_cost"] == 120.0
        assert t["unpriced_subscriptions"] == 0

    def test_rows_carry_partner_company_and_per_subscription_cost(self, admin_client, seeded, priced):
        rows = {r["domain"]: r for r in admin_client.get(URL).json()["rows"]}
        assert rows["one.test"]["partner"] == "Partner A" and rows["one.test"]["company_name"] == "Co C1"
        assert rows["one.test"]["monthly_cost"] == 18.0 and rows["one.test"]["licences"] == 3
        assert rows["other.test"]["partner"] == subscription_report.NOT_ON_PLATFORM

    def test_suspended_annual_is_still_billed_but_suspended_flexible_is_not(self):
        from datetime import datetime
        base = dict(customer_id="c", subscription_id="s", sku_id="SKU-A", sku_name="W", status="SUSPENDED",
                    suspension_reasons=[], seats=2, assigned_seats=0, created="", term_start="", term_end="",
                    renewal_type="", reseller_id="", company_name="")
        snap = subscription_report.Snapshot(datetime(2026, 12, 1), [
            {**base, "domain": "a.test", "plan": "ANNUAL"}, {**base, "domain": "f.test", "plan": "FLEXIBLE"}], {})
        rows = subscription_report.build_rows(snap, PriceBook(PRICES, "INR"))
        assert [(r["domain"], r["monthly_cost"], r["licences"]) for r in rows] == [("a.test", 10.0, 2), ("f.test", 0.0, 2)]
        calc = subscription_report.summarize(rows, snap, PriceBook(PRICES, "INR"))["suspended"]
        assert [(g["plan"], g["rate"], g["licences"], g["monthly_cost"]) for g in calc] == [
            ("ANNUAL_MONTHLY_PAY", 5.0, 2, 10.0), ("FLEXIBLE", 0.0, 2, 0.0)]

    def test_without_prices_cost_stays_blank_and_is_flagged(self, admin_client, seeded):
        body = admin_client.get(URL).json()
        assert body["summary"]["totals"]["unpriced_subscriptions"] == 4
        assert body["summary"]["totals"]["monthly_cost"] == 0
        assert body["rows"][0]["monthly_cost"] == "" and body["rows"][0]["cost_note"]
        assert body["summary"]["unpriced"][0]["sku_id"] == "SKU-A"

    def test_filters(self, admin_client, seeded, priced):
        assert admin_client.get(URL + "?reseller_id=RSL-A").json()["total_rows"] == 3
        assert admin_client.get(URL + "?plan=ANNUAL_MONTHLY_PAY").json()["total_rows"] == 1
        assert admin_client.get(URL + "?status=SUSPENDED").json()["total_rows"] == 1

    def test_pages_and_search(self, admin_client, seeded):
        body = admin_client.get(URL + "?page=2&page_size=3").json()
        assert body["total_rows"] == 4 and [r["domain"] for r in body["rows"]] == ["two.test"]
        assert admin_client.get(URL + "?q=THREE").json()["total_rows"] == 1

    def test_scoped_to_one_partner(self, admin_client, seeded, monkeypatch):
        monkeypatch.setenv("REPORT_RESELLER_ID", "RSL-A")
        get_settings.cache_clear()
        body = admin_client.get(URL + "?reseller_id=RSL-OTHER").json()
        assert body["total_rows"] == 3 and body["scoped_partner"] == "Partner A"
        assert "other.test" not in admin_client.get(URL + "?format=csv").text

    def test_counter_is_checked_against_google(self, admin_client, seeded):
        # Partner A's domains hold 3 + 2 + 1 (suspended still counts) at Google; its counter is 0.
        check = admin_client.get(URL + "?reseller_id=RSL-A").json()["licence_check"]
        assert check == {"google_licences": 6, "counter": 0, "counter_at_start": 0, "cap": 100, "difference": -6}

    def test_counter_check_matches_when_the_counter_is_right(self, admin_client, seeded):
        get_reseller_repo().increment_licences_used("RSL-A", 6)
        subscription_report.refresh_snapshot(get_reseller_service(), get_company_repo(), get_reseller_repo(),
                                             get_report_snapshot_repo())
        assert admin_client.get(URL + "?reseller_id=RSL-A").json()["licence_check"]["difference"] == 0

    def test_restricted_domains_are_listed_and_marked(self, admin_client, seeded):
        from app.dependencies import get_restricted_domain_repo
        get_restricted_domain_repo().put("one.test", {
            "reseller_id": "RSL-A", "status": "RESTRICTED", "original_limit": 5, "new_limit": 3,
            "licences_removed": 2, "restricted_at": "2026-12-11T10:00:00+00:00", "company_name": "Co C1"})
        body = admin_client.get(URL).json()
        assert body["restrictions"]["domains"] == 1 and body["restrictions"]["licences_removed"] == 2
        rows = {r["domain"]: r for r in body["rows"]}
        assert "restore to 5" in rows["one.test"]["restriction"] and rows["two.test"]["restriction"] == ""
        csv_text = admin_client.get("/api/v1/admin/reports/restricted-domains").text
        assert "one.test" in csv_text and "Original Limit (restore to)" in csv_text
        assert admin_client.get(URL + "?format=csv").text.count("restore to 5") == 1

    def test_csv_download(self, admin_client, seeded, priced):
        resp = admin_client.get(URL + "?format=csv")
        assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
        lines = resp.text.lstrip("﻿").strip().splitlines()
        assert lines[0].startswith("Domain,Company Name,Partner") and len(lines) == 5

    def test_xlsx_download(self, admin_client, seeded, priced):
        from openpyxl import load_workbook
        resp = admin_client.get(URL + "?format=xlsx")
        wb = load_workbook(io.BytesIO(resp.content), read_only=True)
        assert wb.sheetnames == ["Summary", "All Subscriptions"]
        assert len(list(wb["All Subscriptions"].iter_rows())) == 5

    def test_works_when_the_admin_is_a_user_object_not_a_dict(self, object_admin_client, seeded):
        assert object_admin_client.get(URL).status_code == 200
        assert object_admin_client.get(URL + "?format=csv").status_code == 200

    def test_report_never_calls_google(self, admin_client, seeded, monkeypatch):
        def boom():
            raise AssertionError("the page must read the stored snapshot, not Google")
        monkeypatch.setattr(get_reseller_service(), "iter_all_subscriptions", boom)
        assert admin_client.get(URL).json()["summary"]["totals"]["subscriptions"] == 4
        assert admin_client.get(URL + "?format=csv").status_code == 200

    def test_before_the_first_daily_run_there_is_a_clear_message(self, admin_client):
        subscription_report.reset_cache()
        body = admin_client.get(URL).json()
        assert body["snapshot_ready"] is False and "daily" in body["message"]
        assert admin_client.get(URL + "?format=csv").status_code == 404


class TestDailyJob:
    JOB = "/api/v1/admin/reports/internal/refresh-subscription-report"

    @pytest.fixture
    def key(self, monkeypatch):
        monkeypatch.setenv("DASHBOARD_CACHE_REFRESH_KEY", "daily-secret")
        get_settings.cache_clear()
        return {"X-Refresh-Key": "daily-secret"}

    def test_refuses_without_or_with_the_wrong_key(self, client, key):
        assert client.post(self.JOB).status_code == 403
        assert client.post(self.JOB, headers={"X-Refresh-Key": "nope"}).status_code == 403

    def test_refuses_when_no_key_is_configured(self, client, monkeypatch):
        monkeypatch.setenv("DASHBOARD_CACHE_REFRESH_KEY", "")
        get_settings.cache_clear()
        assert client.post(self.JOB, headers={"X-Refresh-Key": ""}).status_code == 503

    def test_stores_the_snapshot_with_the_company_attached(self, client, seeded, key):
        subscription_report.reset_cache()
        body = client.post(self.JOB, headers=key).json()
        assert body["status"] == "ok" and body["subscriptions"] == 4
        meta, subs = get_report_snapshot_repo().load()
        assert meta["count"] == 4
        assert {s["domain"]: s["company_name"] for s in subs}["one.test"] == "Co C1"


class TestSnapshotStorage:
    def test_large_snapshots_are_chunked_and_old_generations_are_cleaned_up(self):
        from app.repositories import report_snapshot_repository as r
        from app.repositories.firestore_client import InMemoryStore

        repo = r.ReportSnapshotRepository(InMemoryStore())
        subs = [{"subscription_id": str(i)} for i in range(r.CHUNK_SIZE * 2 + 5)]
        meta = repo.save(subs, {})
        assert meta["chunks"] == 3
        assert len(repo.load()[1]) == len(subs)
        for _ in range(3):
            repo.save(subs[:10], {})
        docs = repo._store.list_all(r.COLLECTION)
        assert len(docs) <= 1 + 1 + 1 + 1   # meta + current + previous generation (one chunk each)
        assert len(repo.load()[1]) == 10


class TestSuspendedSince:
    """Google gives no suspension date, so the daily run records one."""

    @staticmethod
    def _s(sid, status="SUSPENDED", reasons=("OTHER",), created="2026-11-03T10:00:00+00:00", **extra):
        return {"subscription_id": sid, "status": status, "suspension_reasons": list(reasons), "created": created, **extra}

    def test_terms_never_accepted_is_suspended_since_created(self):
        subs = [self._s("A", reasons=["PENDING_TOS_ACCEPTANCE"])]
        subscription_report._suspension_dates(subs, None)
        assert subs[0]["suspended_since"] == "2026-11-03" and subs[0]["suspended_since_exact"]

    def test_newly_suspended_gets_today_and_active_gets_nothing(self):
        from datetime import datetime, timezone
        subs = [self._s("A"), self._s("B", status="ACTIVE", reasons=[])]
        subscription_report._suspension_dates(subs, None)
        assert subs[0]["suspended_since"] == datetime.now(timezone.utc).date().isoformat()
        assert "suspended_since" not in subs[1]

    def test_date_is_carried_over_from_the_previous_run(self):
        prev = ({"generated_at": "2026-12-17T20:30:00+00:00"},
                [self._s("A", suspended_since="2026-12-01", suspended_since_exact=True)])
        subs = [self._s("A")]
        subscription_report._suspension_dates(subs, prev)
        assert subs[0]["suspended_since"] == "2026-12-01" and subs[0]["suspended_since_exact"]

    def test_already_suspended_before_tracking_is_on_or_before_the_previous_run(self):
        prev = ({"generated_at": "2026-12-17T20:30:00+00:00"}, [self._s("A")])
        subs = [self._s("A")]
        subscription_report._suspension_dates(subs, prev)
        assert subscription_report._since_text(subs[0]) == "on or before 2026-12-17"

    def test_reactivated_then_suspended_again_starts_a_new_date(self):
        prev = ({"generated_at": "2026-12-17T20:30:00+00:00"},
                [self._s("A", status="ACTIVE", reasons=[])])
        subs = [self._s("A")]
        subscription_report._suspension_dates(subs, prev)
        assert subs[0]["suspended_since_exact"] and subs[0]["suspended_since"] != "2026-12-17"

    def test_columns_in_the_download(self, admin_client, seeded):
        text = admin_client.get(URL + "?format=csv").text
        header, *lines = text.splitlines()
        assert "Suspended,Suspended On (IST),Suspended By,Activated On (IST),Active Days" in header
        three = next(l for l in lines if l.startswith("three.test"))
        assert ",Yes," in three
        one = next(l for l in lines if l.startswith("one.test"))
        assert ",No," in one


def test_filter_terms_pending_apart_from_other_suspensions():
    from datetime import datetime, timezone
    base = {"customer_id": "C", "domain": "", "sku_id": "S", "sku_name": "", "plan": "FLEXIBLE", "seats": 1,
            "assigned_seats": 1, "created": "", "term_start": "", "term_end": "", "renewal_type": ""}
    subs = [
        {**base, "subscription_id": "1", "domain": "tos.test", "status": "SUSPENDED", "suspension_reasons": ["PENDING_TOS_ACCEPTANCE"]},
        {**base, "subscription_id": "2", "domain": "other.test", "status": "SUSPENDED", "suspension_reasons": ["OTHER"]},
        {**base, "subscription_id": "3", "domain": "both.test", "status": "SUSPENDED", "suspension_reasons": ["PENDING_TOS_ACCEPTANCE", "OTHER"]},
        {**base, "subscription_id": "4", "domain": "live.test", "status": "ACTIVE", "suspension_reasons": []},
    ]
    snap = subscription_report.Snapshot(datetime.now(timezone.utc), subs, {})
    doms = lambda st: [r["domain"] for r in subscription_report.build_rows(snap, PriceBook({}), status=st)]
    assert doms("SUSPENDED_TOS") == ["tos.test"]
    assert doms("SUSPENDED_OTHER") == ["both.test", "other.test"]
    assert doms("SUSPENDED") == ["both.test", "other.test", "tos.test"]


class TestChannelHistory:
    CHANGES = [   # alliancespinecareers.com as Google returned it, newest first
        {"createTime": "2026-12-08T23:47:46.458Z", "changeType": "SUSPENDED", "suspensionReason": "OTHER", "operatorType": "SYSTEM"},
        {"createTime": "2026-12-06T08:23:57.047Z", "changeType": "ACTIVATED", "activationReason": "CUSTOMER_ACCEPTED_PENDING_TOS", "operatorType": "CUSTOMER"},
        {"createTime": "2026-12-06T07:22:54.966Z", "changeType": "PAID_SUBSCRIPTION_STARTED", "operatorType": "SYSTEM"},
        {"createTime": "2026-12-06T07:22:54.966Z", "changeType": "SUSPENDED", "suspensionReason": "PENDING_TOS_ACCEPTANCE", "operatorType": "RESELLER"},
        {"createTime": "2026-12-06T07:22:54.825Z", "changeType": "CREATED", "operatorType": "RESELLER"},
    ]

    def test_terms_accepted_then_suspended_by_google(self):
        from app.adapters.google.channel_history import summarise
        h = summarise(self.CHANGES)
        assert h["activated_at"] == "2026-12-06T08:23:57.047Z"
        assert h["suspended_at"] == "2026-12-08T23:47:46.458Z"
        assert h["suspended_by"] == "SYSTEM" and h["suspended_reason"] == "OTHER"
        assert h["active_days"] == 2.64   # 06 Dec 08:23 -> 08 Dec 23:47 UTC

    def test_terms_never_accepted_was_never_active(self):
        from app.adapters.google.channel_history import summarise
        h = summarise(self.CHANGES[2:])
        assert h["active_days"] == 0 and h["activated_at"] == "" and h["suspended_reason"] == "PENDING_TOS_ACCEPTANCE"

    def test_report_fields_in_ist(self):
        from app.adapters.google.channel_history import summarise
        s = {"status": "SUSPENDED", "history": summarise(self.CHANGES)}
        f = subscription_report._suspension_fields(s)
        assert f == {"suspended_on": "2026-12-09 05:17", "suspended_by": "Google (OTHER)",
                     "activated_on": "2026-12-06 13:53", "active_days": 2.64}

    def test_history_is_looked_up_once_and_reused(self):
        calls = []

        class Fake:
            def for_subscription(self, domain, sid):
                calls.append(sid)
                return {"suspended_at": "2026-12-08T23:47:46Z", "activated_at": "", "suspended_by": "SYSTEM",
                        "suspended_reason": "OTHER", "active_days": 1.0}

        def sub(sid, status="SUSPENDED", rid="RSL-A"):
            return {"subscription_id": sid, "domain": sid + ".test", "status": status, "reseller_id": rid}

        first = [sub("A"), sub("B", status="ACTIVE"), sub("C", rid="")]
        subscription_report._attach_history(first, None, Fake())
        assert calls == ["A"] and first[0]["history"]["active_days"] == 1.0
        second = [sub("A"), sub("D")]
        subscription_report._attach_history(second, ({}, first), Fake())
        assert calls == ["A", "D"] and second[0]["history"] == first[0]["history"]

    def test_a_failed_lookup_keeps_the_tracked_date(self):
        class Broken:
            def for_subscription(self, domain, sid):
                raise RuntimeError("google down")

        subs = [{"subscription_id": "A", "domain": "a.test", "status": "SUSPENDED", "reseller_id": "R",
                 "suspended_since": "2026-12-17", "suspended_since_exact": False}]
        subscription_report._attach_history(subs, None, Broken())
        assert subscription_report._suspension_fields(subs[0])["suspended_on"] == "on or before 2026-12-17"


def test_channel_lookup_waits_and_retries_on_rate_limit(monkeypatch):
    from app.adapters.google import channel_history as ch
    monkeypatch.setattr(ch.time, "sleep", lambda s: None)

    class Resp:
        def __init__(self, code): self.status_code = code
        def raise_for_status(self):
            if self.status_code >= 400: raise RuntimeError(self.status_code)
        def json(self): return {"ok": True}

    codes = iter([429, 429, 200])

    class Session:
        def get(self, *a, **k): return Resp(next(codes))

    assert ch.ChannelHistory("ACC", session=Session())._get("x") == {"ok": True}


def test_lookups_past_the_time_budget_wait_for_the_next_run():
    class Fake:
        def for_subscription(self, domain, sid):
            return {"suspended_at": "2026-12-08T00:00:00Z"}

    subs = [{"subscription_id": str(i), "domain": f"{i}.test", "status": "SUSPENDED", "reseller_id": "R"} for i in range(3)]
    subscription_report._attach_history(subs, None, Fake(), budget_seconds=-1)
    assert not any(s.get("history") for s in subs)



class TestCounterRange:
    """Orders arrive while Google's list is read, so the counter is read before and after."""

    @staticmethod
    def _p(used):
        from types import SimpleNamespace
        return [SimpleNamespace(reseller_id="R", licences_used=used, max_licence_cap=1000)]

    SUBS = [{"reseller_id": "R", "status": "ACTIVE", "seats": 105}]

    def test_google_between_start_and_end_is_a_match(self):
        r = subscription_report.reconcile(self.SUBS, self._p(100), self._p(110))["R"]
        assert r["difference"] == 0 and r["counter_at_start"] == 100 and r["counter"] == 110

    def test_counter_above_the_range_is_reported_by_how_far(self):
        assert subscription_report.reconcile(self.SUBS, self._p(108), self._p(115))["R"]["difference"] == 3

    def test_counter_below_the_range_is_reported_by_how_far(self):
        assert subscription_report.reconcile(self.SUBS, self._p(90), self._p(100))["R"]["difference"] == -5

    def test_no_orders_during_the_fetch_must_match_exactly(self):
        assert subscription_report.reconcile(self.SUBS, self._p(106), self._p(106))["R"]["difference"] == 1
