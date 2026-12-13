"""The daily Google subscription snapshot behind the admin Reports page.

A scheduled job (Cloud Scheduler, once a day) walks Google's whole subscription list and stores
the result here; the Reports page then reads this instead of calling Google. About 40,000
subscriptions do not fit in one Firestore document (1 MiB), so they are stored as JSON chunks plus
one small "meta" document that points at the current set of chunks. A new run writes its chunks
under a new generation id and only then switches the meta over, so a reader never sees a
half-written snapshot. The run before the previous one is deleted afterwards.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.repositories.firestore_client import BaseStore

COLLECTION = "report_snapshots"
META_ID = "subscriptions_meta"
CHUNK_SIZE = 1000


def _chunk_id(generation: str, n: int) -> str:
    return f"subscriptions_{generation}_{n:04d}"


class ReportSnapshotRepository:
    def __init__(self, store: BaseStore) -> None:
        self._store = store

    def meta(self) -> Optional[Dict[str, Any]]:
        return self._store.get(COLLECTION, META_ID)

    def save(self, subscriptions: List[Dict[str, Any]], partner_names: Dict[str, str],
             reconciliation: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        old = self.meta() or {}
        generation = uuid.uuid4().hex[:12]
        chunks = [subscriptions[i:i + CHUNK_SIZE] for i in range(0, len(subscriptions), CHUNK_SIZE)]
        for n, chunk in enumerate(chunks):
            self._store.set(COLLECTION, _chunk_id(generation, n),
                            {"data": json.dumps(chunk, separators=(",", ":"))})
        meta = {
            "generation": generation,
            "chunks": len(chunks),
            "count": len(subscriptions),
            "partner_names": partner_names,
            "reconciliation": reconciliation or {},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "previous_generation": old.get("generation", ""),
            "previous_chunks": old.get("chunks", 0),
        }
        self._store.set(COLLECTION, META_ID, meta)
        stale_gen, stale_chunks = old.get("previous_generation"), old.get("previous_chunks", 0)
        if stale_gen:
            for n in range(stale_chunks):
                self._store.delete(COLLECTION, _chunk_id(stale_gen, n))
        return meta

    def load(self) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        """(meta, subscriptions), or None before the first daily run has happened."""
        meta = self.meta()
        if not meta:
            return None
        subs: List[Dict[str, Any]] = []
        for n in range(meta["chunks"]):
            doc = self._store.get(COLLECTION, _chunk_id(meta["generation"], n))
            if doc:
                subs.extend(json.loads(doc["data"]))
        return meta, subs
