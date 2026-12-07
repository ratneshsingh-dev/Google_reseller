"""The dashboard cache: the refresh endpoint's secret check, and that the dashboard/licence-usage
routes serve the cached payload instead of recomputing when it is fresh."""

from __future__ import annotations

import pytest

from app.core.auth_middleware import require_admin
from app.core.config import get_settings
from app.dependencies import get_dashboard_cache_repo


@pytest.fixture
def admin_client(client):
    from app.main import app
    app.dependency_overrides[require_admin] = lambda: {"email": "boss@econz.test"}
    yield client
    app.dependency_overrides.pop(require_admin, None)


@pytest.fixture
def refresh_key(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("DASHBOARD_CACHE_REFRESH_KEY", "test-refresh-secret")
    yield "test-refresh-secret"
    get_settings.cache_clear()


class TestRefreshEndpointAuth:
    def test_refuses_without_the_header(self, client, refresh_key):
        resp = client.post("/api/v1/admin/internal/refresh-dashboard-cache")
        assert resp.status_code == 403

    def test_refuses_the_wrong_key(self, client, refresh_key):
        resp = client.post("/api/v1/admin/internal/refresh-dashboard-cache",
                           headers={"X-Refresh-Key": "wrong"})
        assert resp.status_code == 403

    def test_refuses_everything_when_no_key_is_configured(self, client, monkeypatch):
        get_settings.cache_clear()
        monkeypatch.setenv("DASHBOARD_CACHE_REFRESH_KEY", "")
        resp = client.post("/api/v1/admin/internal/refresh-dashboard-cache",
                           headers={"X-Refresh-Key": ""})
        assert resp.status_code == 503
        get_settings.cache_clear()

    def test_accepts_the_right_key_and_populates_the_cache(self, client, refresh_key):
        resp = client.post("/api/v1/admin/internal/refresh-dashboard-cache",
                           headers={"X-Refresh-Key": refresh_key})
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert get_dashboard_cache_repo().get("dashboard_summary") is not None
        assert get_dashboard_cache_repo().get("licence_usage_30") is not None


class TestServedFromCache:
    def test_dashboard_summary_reads_the_cached_value_without_recomputing(self, admin_client, monkeypatch):
        import app.api.routes.admin as admin_routes

        cached_payload = {
            "total_resellers": 999, "active_resellers": 999, "suspended_resellers": 0,
            "total_licences_provisioned": 0, "total_licence_cap": 0, "overall_utilization_percent": 0.0,
            "resellers": [], "plan_breakdown": {
                "flexible": 0, "annual_monthly_pay": 0, "annual_yearly_pay": 0, "trial": 0, "other": 0,
                "total": 0, "annual_total": 0, "annual_percent": 0.0, "flexible_licences": 0, "annual_licences": 0,
            },
            "plan_breakdown_by_reseller": {}, "plan_mix_enabled": False, "plan_mix_target_percent": 0.0,
        }
        get_dashboard_cache_repo().put("dashboard_summary", cached_payload)

        def _boom():
            raise AssertionError("should not recompute when a fresh cache entry exists")
        monkeypatch.setattr(admin_routes, "_compute_dashboard_summary", _boom)

        resp = admin_client.get("/api/v1/admin/dashboard/summary")
        assert resp.status_code == 200
        assert resp.json()["total_resellers"] == 999

    def test_a_stale_cache_falls_back_to_a_live_computation(self, admin_client, monkeypatch):
        import app.api.routes.admin as admin_routes
        from datetime import datetime, timedelta, timezone

        get_dashboard_cache_repo()._store.set("dashboard_cache", "dashboard_summary", {
            "payload": {}, "computed_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        })
        called = {"n": 0}
        real = admin_routes._compute_dashboard_summary

        def _spy():
            called["n"] += 1
            return real()
        monkeypatch.setattr(admin_routes, "_compute_dashboard_summary", _spy)

        resp = admin_client.get("/api/v1/admin/dashboard/summary")
        assert resp.status_code == 200
        assert called["n"] == 1

    def test_licence_usage_default_view_is_cached_but_a_filtered_view_is_not(self, admin_client, monkeypatch):
        import app.api.routes.admin as admin_routes

        get_dashboard_cache_repo().put("licence_usage_30", {"marker": "from-cache"})

        def _boom(*a, **k):
            raise AssertionError("should not recompute the default (30-day, no filter) view")
        monkeypatch.setattr(admin_routes, "_compute_licence_usage", _boom)

        cached_resp = admin_client.get("/api/v1/admin/licence-usage")
        assert cached_resp.status_code == 200
        assert cached_resp.json() == {"marker": "from-cache"}

        # A non-default request (custom days) must not blow up just because the cache computer is stubbed.
        monkeypatch.setattr(admin_routes, "_compute_licence_usage", lambda days, reseller_id: {"marker": "live", "days": days})
        live_resp = admin_client.get("/api/v1/admin/licence-usage?days=7")
        assert live_resp.status_code == 200
        assert live_resp.json() == {"marker": "live", "days": 7}
