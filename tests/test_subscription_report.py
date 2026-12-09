"""Subscription report: cost estimate, joining with our partner records, filters, exports."""

from __future__ import annotations

import io
import json

import pytest

from app.core.auth_middleware import require_admin
from app.core.config import get_settings
from app.dependencies import get_company_repo, get_reseller_repo, get_reseller_service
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
    yield
    subscription_report.reset_cache()


@pytest.fixture
def admin_client(client):
    from app.main import app
    app.dependency_overrides[require_admin] = lambda: {"email": "boss@econz.test"}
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
        assert t["monthly_cost"] == 6 * 3 + 5 * 2 + 6 * 1 + 6 * 5
        assert t["term_cost"] == 120.0
        assert t["unpriced_subscriptions"] == 0

    def test_rows_carry_partner_company_and_per_subscription_cost(self, admin_client, seeded, priced):
        rows = {r["domain"]: r for r in admin_client.get(URL).json()["rows"]}
        assert rows["one.test"]["partner"] == "Partner A" and rows["one.test"]["company_name"] == "Co C1"
        assert rows["one.test"]["monthly_cost"] == 18.0 and rows["one.test"]["licences"] == 3
        assert rows["other.test"]["partner"] == subscription_report.NOT_ON_PLATFORM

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

    def test_one_scan_is_reused_until_refresh(self, admin_client, seeded, monkeypatch):
        svc = get_reseller_service()
        calls = {"n": 0}
        real = svc.iter_all_subscriptions

        def counting():
            calls["n"] += 1
            return real()
        monkeypatch.setattr(svc, "iter_all_subscriptions", counting)
        admin_client.get(URL)
        admin_client.get(URL + "?format=csv")
        assert calls["n"] == 1
        admin_client.get(URL + "?refresh=true")
        assert calls["n"] == 2
