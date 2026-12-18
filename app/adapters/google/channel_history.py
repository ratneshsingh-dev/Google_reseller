"""When a subscription was activated and suspended, from Google's Cloud Channel API (read-only).

The Reseller API only says a subscription IS suspended, not since when. Cloud Channel keeps every
change to an entitlement (the same thing as a reseller subscription) with its time and who made it:
CREATED, ACTIVATED (e.g. the customer accepted the Terms of Service), SUSPENDED (by Google, the
reseller or for pending Terms of Service), and so on. That history gives the dates to bill on.

Uses the same service account and delegated admin as the Reseller API, scope apps.order.
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from app.core.config import get_settings

logger = structlog.get_logger(__name__)

BASE = "https://cloudchannel.googleapis.com/v1/"
_SCOPES = ["https://www.googleapis.com/auth/apps.order"]


def _session() -> AuthorizedSession:
    info = os.getenv("GOOGLE_CREDENTIALS_JSON", "")
    if info:
        creds = service_account.Credentials.from_service_account_info(json.loads(info), scopes=_SCOPES)
    else:
        creds = service_account.Credentials.from_service_account_file(
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json"), scopes=_SCOPES)
    return AuthorizedSession(creds.with_subject(os.getenv("GOOGLE_ADMIN_EMAIL", "")))


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def summarise(changes: List[Dict[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Dates for the report from an entitlement's change list (any order).

    active_days counts every period the subscription was active (CREATED/ACTIVATED until the next
    SUSPENDED); a subscription created while waiting for the Terms of Service starts suspended,
    because Google logs a SUSPENDED change at the same moment as CREATED."""
    now = now or datetime.now(timezone.utc)
    events = sorted((c for c in changes if c.get("createTime")), key=lambda c: c["createTime"])
    active_since: Optional[datetime] = None
    active_seconds = 0.0
    created = activated = suspended = ""
    suspended_by = suspended_reason = ""
    for c in events:
        kind, at = c.get("changeType", ""), _ts(c["createTime"])
        if kind == "CREATED":
            created = c["createTime"]
            active_since = at
        elif kind == "ACTIVATED":
            activated = c["createTime"]
            if active_since is None:
                active_since = at
        elif kind == "SUSPENDED":
            if active_since is not None:
                active_seconds += max(0.0, (at - active_since).total_seconds())
                active_since = None
            suspended = c["createTime"]
            suspended_reason = c.get("suspensionReason", "")
            suspended_by = c.get("operatorType", "")
    if active_since is not None:   # still active now
        active_seconds += max(0.0, (now - active_since).total_seconds())
        suspended = suspended_by = suspended_reason = ""
    return {
        "created_at": created, "activated_at": activated, "suspended_at": suspended,
        "suspended_by": suspended_by, "suspended_reason": suspended_reason,
        "active_days": round(active_seconds / 86400, 2),
    }


class ChannelHistory:
    """Looks up one subscription's change history. Every call is a GET."""

    def __init__(self, account_id: Optional[str] = None, session: Optional[AuthorizedSession] = None) -> None:
        self._account = account_id or get_settings().channel_account_id
        self._s = session or _session()
        self._timeout = get_settings().google_call_timeout_seconds

    def _get(self, path: str, **params) -> Dict[str, Any]:
        """GET with backoff on Google's rate limit (429) and passing server errors."""
        for attempt in range(6):
            r = self._s.get(BASE + path, params=params, timeout=self._timeout)
            if r.status_code not in (429, 500, 502, 503) or attempt == 5:
                r.raise_for_status()
                return r.json()
            time.sleep(min(60, 5 * 2 ** attempt) + random.random())
        raise RuntimeError("unreachable")

    def for_subscription(self, domain: str, subscription_id: str) -> Optional[Dict[str, Any]]:
        """Summary for the subscription, or None when Cloud Channel does not know it."""
        customers = self._get(f"accounts/{self._account}/customers", filter=f'domain="{domain}"').get("customers", [])
        for cust in customers:
            ents = self._get(f"{cust['name']}/entitlements").get("entitlements", [])
            match = [e for e in ents if (e.get("provisionedService") or {}).get("provisioningId") == subscription_id]
            if not match and len(ents) == 1:
                match = ents
            for ent in match:
                changes, token = [], None
                while True:
                    page = self._get(f"{ent['name']}:listEntitlementChanges", **({"pageToken": token} if token else {}))
                    changes += page.get("entitlementChanges", [])
                    token = page.get("nextPageToken")
                    if not token:
                        break
                return summarise(changes)
        return None
