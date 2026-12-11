"""Domains whose Flexible licence limit an admin lowered to the users they already have, so unused
licences cannot turn into billed users. Each record keeps the original limit so it can be put back
when the partner agrees to pay for the licences again."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.repositories.firestore_client import BaseStore

COLLECTION = "restricted_domains"


class RestrictedDomainRepository:
    """One document per domain, keyed by the domain name."""

    def __init__(self, store: BaseStore) -> None:
        self._store = store

    def put(self, domain: str, record: Dict[str, Any]) -> None:
        self._store.set(COLLECTION, domain.lower(), {**record, "domain": domain.lower()})

    def get(self, domain: str) -> Optional[Dict[str, Any]]:
        return self._store.get(COLLECTION, domain.lower())

    def list(self, reseller_id: Optional[str] = None, status: str = "RESTRICTED") -> List[Dict[str, Any]]:
        out = [r for r in self._store.list_all(COLLECTION)
               if (not status or r.get("status") == status) and (not reseller_id or r.get("reseller_id") == reseller_id)]
        return sorted(out, key=lambda r: r.get("domain", ""))
