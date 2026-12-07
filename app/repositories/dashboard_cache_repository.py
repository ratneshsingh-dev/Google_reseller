"""Pre-computed dashboard results, refreshed on a timer instead of recomputed on every page load.

The admin dashboard used to recompute its numbers from scratch on every request by scanning the
whole `provisioning_jobs`, `audit_log`, `companies` and `subscriptions` collections. On a large
account that scan alone took 90-100+ seconds, so every visit to the dashboard - no matter how
light the traffic - paid that cost. A short TTL cache does not help here: the very first request
after the cache expires still pays the full 90+ seconds.

Instead, a scheduled job (Cloud Scheduler, see docs/dashboard_cache.md) calls
`POST /api/v1/admin/internal/refresh-dashboard-cache` every 5-10 minutes. That endpoint does the
expensive work once and stores the result here, in a single small Firestore document. The
dashboard routes then just read that one document - a few milliseconds - instead of recomputing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.repositories.firestore_client import BaseStore

COLLECTION = "dashboard_cache"


class DashboardCacheRepository:
    """One Firestore document per cached report, each holding its own payload and timestamp."""

    def __init__(self, store: BaseStore) -> None:
        self._store = store

    def put(self, key: str, payload: Dict[str, Any]) -> None:
        self._store.set(COLLECTION, key, {
            "payload": payload,
            "computed_at": datetime.now(timezone.utc).isoformat(),
        })

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        """The stored {"payload": ..., "computed_at": ...}, or None if nothing has been cached
        yet (first deploy, before the scheduler's first run)."""
        return self._store.get(COLLECTION, key)
