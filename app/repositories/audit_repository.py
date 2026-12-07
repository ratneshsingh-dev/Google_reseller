"""
Repository for the 'audit_log' Firestore collection.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List

from app.models.reseller_models import AuditLogDocument
from app.repositories.firestore_client import BaseStore


class AuditRepository:
    """CRUD for reseller audit log entries."""

    COLLECTION = "audit_log"

    def __init__(self, store: BaseStore) -> None:
        self._store = store

    def create(self, doc: AuditLogDocument) -> AuditLogDocument:
        """Persist a new audit log entry."""
        self._store.set(
            self.COLLECTION, doc.log_id, doc.model_dump(mode="json")
        )
        return doc

    def get_by_reseller(self, reseller_id: str) -> List[AuditLogDocument]:
        """Fetch all audit entries for a specific reseller, newest first."""
        results = self._store.query(
            self.COLLECTION, "reseller_id", "==", reseller_id
        )
        docs = [AuditLogDocument(**r) for r in results]
        # Sort newest first
        docs.sort(key=lambda d: d.timestamp or "", reverse=True)
        return docs

    def list_by_action(self, action: str) -> List[AuditLogDocument]:
        """All entries of one kind (single-field equality query, so no full scan), newest first."""
        results = self._store.query(self.COLLECTION, "action", "==", action)
        docs = [AuditLogDocument(**r) for r in results]
        docs.sort(key=lambda d: d.timestamp or "", reverse=True)
        return docs

    def list_all(self) -> List[AuditLogDocument]:
        """List all audit entries across all resellers."""
        results = self._store.list_all(self.COLLECTION)
        docs = [AuditLogDocument(**r) for r in results]
        docs.sort(key=lambda d: d.timestamp or "", reverse=True)
        return docs

    def list_since(self, cutoff: datetime) -> List[AuditLogDocument]:
        """Entries at or after cutoff, as a single Firestore range query - for a report over the
        last N days this reads a slice instead of the whole audit log (`timestamp` is always
        stored in the same 'YYYY-MM-DDTHH:MM:SS.ffffffZ' shape, so string comparison sorts the
        same as the real dates)."""
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        cutoff_str = cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        results = self._store.query(self.COLLECTION, "timestamp", ">=", cutoff_str)
        docs = [AuditLogDocument(**r) for r in results]
        docs.sort(key=lambda d: d.timestamp or "", reverse=True)
        return docs
