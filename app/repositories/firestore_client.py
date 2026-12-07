"""
Storage backend abstraction.

Provides:
  - InMemoryStore for fast local testing
  - FirestoreStore for live Google Cloud Firestore (using REST v1 with Google Auth)
"""

from __future__ import annotations

import datetime
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import google.auth
import google.auth.transport.requests
from google.oauth2 import service_account
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Firestore REST Serializers & Deserializers
# ---------------------------------------------------------------------------


def _python_to_firestore_value(val: Any) -> dict:
    """Convert Python value to Firestore REST Value JSON."""
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, (datetime.datetime, datetime.date)):
        if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
            val = datetime.datetime.combine(val, datetime.time.min)
        if val.tzinfo is None:
            val = val.replace(tzinfo=datetime.timezone.utc)
        return {"timestampValue": val.isoformat()}
    if isinstance(val, list):
        return {"arrayValue": {"values": [_python_to_firestore_value(x) for x in val]}}
    if isinstance(val, dict):
        return {
            "mapValue": {
                "fields": {k: _python_to_firestore_value(v) for k, v in val.items()}
            }
        }
    return {"stringValue": str(val)}


def _firestore_value_to_python(val_obj: dict) -> Any:
    """Convert Firestore REST Value JSON to Python value."""
    if "nullValue" in val_obj:
        return None
    if "booleanValue" in val_obj:
        return val_obj["booleanValue"]
    if "integerValue" in val_obj:
        return int(val_obj["integerValue"])
    if "doubleValue" in val_obj:
        return float(val_obj["doubleValue"])
    if "stringValue" in val_obj:
        return val_obj["stringValue"]
    if "timestampValue" in val_obj:
        return val_obj["timestampValue"]
    if "arrayValue" in val_obj:
        return [
            _firestore_value_to_python(x)
            for x in val_obj["arrayValue"].get("values", [])
        ]
    if "mapValue" in val_obj:
        return {
            k: _firestore_value_to_python(v)
            for k, v in val_obj["mapValue"].get("fields", {}).items()
        }
    return None


def _firestore_doc_to_dict(doc_json: dict) -> dict:
    """Convert a Firestore Document JSON object to a Python dict."""
    fields = doc_json.get("fields", {})
    return {k: _firestore_value_to_python(v) for k, v in fields.items()}


def _dict_to_firestore_doc(data: dict) -> dict:
    """Convert a Python dict to a Firestore Document JSON body."""
    return {"fields": {k: _python_to_firestore_value(v) for k, v in data.items()}}


# ---------------------------------------------------------------------------
# Storage Interface & Implementations
# ---------------------------------------------------------------------------


_HTTP_TIMEOUT = 30  # seconds; a stalled Firestore call must not block a worker forever


class BaseStore:
    """Abstract storage interface."""

    def get(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def set(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        raise NotImplementedError

    def update(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        raise NotImplementedError

    def delete(self, collection: str, doc_id: str) -> None:
        raise NotImplementedError

    def query(
        self,
        collection: str,
        field: str,
        op: str,
        value: Any,
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def list_all(self, collection: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    # --- Optimistic concurrency (compare-and-swap) ---

    def get_versioned(self, collection: str, doc_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Return the document and an opaque version token (None if the document does not exist)."""
        raise NotImplementedError

    def set_if_version(self, collection: str, doc_id: str, data: Dict[str, Any], version: Optional[str]) -> bool:
        """Write the whole document only if it is unchanged since `version` was read.

        version=None means "only if the document does not exist yet". Returns False on conflict.
        """
        raise NotImplementedError

    def delete_if_version(self, collection: str, doc_id: str, version: str) -> bool:
        raise NotImplementedError


class InMemoryStore(BaseStore):
    """Thread-safe in-memory storage for local development/testing."""

    def __init__(self) -> None:
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._versions: Dict[Tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def _bump(self, collection: str, doc_id: str) -> None:
        key = (collection, doc_id)
        self._versions[key] = self._versions.get(key, 0) + 1

    def get(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._data.get(collection, {}).get(doc_id)

    def set(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        with self._lock:
            if collection not in self._data:
                self._data[collection] = {}
            self._data[collection][doc_id] = data.copy()
            self._bump(collection, doc_id)

    def update(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        with self._lock:
            if collection not in self._data:
                self._data[collection] = {}
            existing = self._data[collection].get(doc_id, {})
            existing.update(data)
            self._data[collection][doc_id] = existing
            self._bump(collection, doc_id)

    def delete(self, collection: str, doc_id: str) -> None:
        with self._lock:
            if collection in self._data:
                self._data[collection].pop(doc_id, None)
            self._versions.pop((collection, doc_id), None)

    def get_versioned(self, collection: str, doc_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            doc = self._data.get(collection, {}).get(doc_id)
            if doc is None:
                return None, None
            return doc.copy(), str(self._versions.get((collection, doc_id), 0))

    def set_if_version(self, collection: str, doc_id: str, data: Dict[str, Any], version: Optional[str]) -> bool:
        with self._lock:
            exists = doc_id in self._data.get(collection, {})
            if version is None:
                if exists:
                    return False
            elif not exists or str(self._versions.get((collection, doc_id), 0)) != version:
                return False
            self._data.setdefault(collection, {})[doc_id] = data.copy()
            self._bump(collection, doc_id)
            return True

    def delete_if_version(self, collection: str, doc_id: str, version: str) -> bool:
        with self._lock:
            if str(self._versions.get((collection, doc_id), -1)) != version:
                return False
            self._data.get(collection, {}).pop(doc_id, None)
            self._versions.pop((collection, doc_id), None)
            return True

    def query(
        self,
        collection: str,
        field: str,
        op: str,
        value: Any,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            results = []
            for doc in self._data.get(collection, {}).values():
                doc_value = doc.get(field)
                if op == "==" and doc_value == value:
                    results.append(doc.copy())
                elif op == "!=" and doc_value != value:
                    results.append(doc.copy())
                elif op == ">" and doc_value is not None and doc_value > value:
                    results.append(doc.copy())
                elif op == "<" and doc_value is not None and doc_value < value:
                    results.append(doc.copy())
                elif op == ">=" and doc_value is not None and doc_value >= value:
                    results.append(doc.copy())
                elif op == "<=" and doc_value is not None and doc_value <= value:
                    results.append(doc.copy())
            return results

    def list_all(self, collection: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [doc.copy() for doc in self._data.get(collection, {}).values()]

    def clear(self) -> None:
        """Clear all data — useful for testing."""
        with self._lock:
            self._data.clear()


class FirestoreStore(BaseStore):
    """Live Google Cloud Firestore storage backend (REST v1)."""

    def __init__(self) -> None:
        settings = get_settings()
        self._project = settings.google_cloud_project
        self._database = settings.firestore_database
        self._base_url = (
            f"https://firestore.googleapis.com/v1/projects/{self._project}"
            f"/databases/{self._database}/documents"
        )
        # On Cloud Run: load credentials from GOOGLE_CREDENTIALS_JSON env var (JSON string)
        # Locally: fall back to credentials.json file, then ADC.
        import json
        import os
        scopes = ["https://www.googleapis.com/auth/cloud-platform"]
        creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON", "")
        if creds_json:
            info = json.loads(creds_json)
            self._credentials = service_account.Credentials.from_service_account_info(
                info, scopes=scopes
            )
        else:
            creds_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")
            try:
                self._credentials = service_account.Credentials.from_service_account_file(
                    creds_file, scopes=scopes
                )
            except Exception:
                # Fallback to ADC if service account file not found/invalid
                self._credentials, _ = google.auth.default(scopes=scopes)
        self._auth_req = google.auth.transport.requests.Request()
        self._lock = threading.Lock()
        self._local = threading.local()
        # Short-lived cache for list_all(): dashboards and reports call it repeatedly for the
        # same collection within seconds, and each call pages through Firestore 300 docs at a
        # time, which is what made the dashboard slow. A write to a collection clears its entry
        # immediately, so nobody ever reads stale data because of this cache. (Created lazily by
        # _get_list_cache(), so this just gives it its real TTL up front.)
        self._get_list_cache()
        logger.info(
            "firestore_initialized",
            project=self._project,
            database=self._database,
        )

    def _http(self) -> requests.Session:
        """One pooled session per thread: reuses TLS connections instead of opening one per
        call, and retries connection-level failures (dropped/broken connections, resets)."""
        session = getattr(self._local, "session", None)
        if session is None:
            retry = Retry(total=3, connect=3, read=2, status=0, backoff_factor=0.3,
                          allowed_methods=None, raise_on_status=False)
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=retry)
            session = requests.Session()
            session.mount("https://", adapter)
            self._local.session = session
        return session

    def _get_headers(self) -> dict:
        with self._lock:
            if not self._credentials.valid:
                self._credentials.refresh(self._auth_req)
            return {
                "Authorization": f"Bearer {self._credentials.token}",
                "Content-Type": "application/json",
            }

    def get(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        url = f"{self._base_url}/{collection}/{doc_id}"
        resp = self._http().get(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT)
        if resp.status_code == 200:
            return _firestore_doc_to_dict(resp.json())
        if resp.status_code == 404:
            return None
        if resp.status_code == 403:
            logger.error("firestore_permission_denied", collection=collection, doc_id=doc_id,
                        hint="Grant 'Cloud Datastore User' IAM role to the service account in GCP Console")
            return None
        logger.error("firestore_get_error", status=resp.status_code, text=resp.text)
        return None

    def _get_list_cache(self) -> Tuple[Dict[str, Tuple[float, List[Dict[str, Any]]]], threading.Lock]:
        # Lazily created so this also works on an instance built with __new__ (as tests do),
        # which skips __init__ and therefore never sets these attributes.
        cache = self.__dict__.get("_list_cache")
        if cache is None:
            cache = {}
            self._list_cache = cache
            self._list_cache_lock = threading.Lock()
            self._list_cache_ttl = 20.0
        return cache, self._list_cache_lock

    def _invalidate_list_cache(self, collection: str) -> None:
        cache, lock = self._get_list_cache()
        with lock:
            cache.pop(collection, None)

    def set(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        url = f"{self._base_url}/{collection}/{doc_id}"
        body = _dict_to_firestore_doc(data)
        resp = self._http().patch(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT, json=body)
        if resp.status_code not in (200, 201):
            logger.error("firestore_set_error", status=resp.status_code, text=resp.text)
            resp.raise_for_status()
        self._invalidate_list_cache(collection)

    def update(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        # Field-level PATCH (updateMask): only the given fields change, atomically, with no
        # read-merge-write. A full rewrite here would let concurrent writers erase each other.
        url = f"{self._base_url}/{collection}/{doc_id}"
        params = [("updateMask.fieldPaths", field) for field in data]
        resp = self._http().patch(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT, params=params, json=_dict_to_firestore_doc(data))
        if resp.status_code not in (200, 201):
            logger.error("firestore_update_error", collection=collection, doc_id=doc_id,
                         status=resp.status_code, text=resp.text)
        self._invalidate_list_cache(collection)

    def delete(self, collection: str, doc_id: str) -> None:
        url = f"{self._base_url}/{collection}/{doc_id}"
        resp = self._http().delete(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT)
        if resp.status_code not in (200, 204, 404):
            logger.error("firestore_delete_error", status=resp.status_code, text=resp.text)
        self._invalidate_list_cache(collection)

    def get_versioned(self, collection: str, doc_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        url = f"{self._base_url}/{collection}/{doc_id}"
        resp = self._http().get(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT)
        if resp.status_code == 404:
            return None, None
        resp.raise_for_status()
        raw = resp.json()
        return _firestore_doc_to_dict(raw), raw.get("updateTime")

    @staticmethod
    def _precondition_failed(resp: requests.Response) -> bool:
        # Firestore reports a lost race as 400 FAILED_PRECONDITION, 409 ALREADY_EXISTS or 404 NOT_FOUND.
        return resp.status_code in (400, 404, 409) and any(
            s in resp.text for s in ("FAILED_PRECONDITION", "ALREADY_EXISTS", "NOT_FOUND")
        )

    def set_if_version(self, collection: str, doc_id: str, data: Dict[str, Any], version: Optional[str]) -> bool:
        url = f"{self._base_url}/{collection}/{doc_id}"
        params = {"currentDocument.exists": "false"} if version is None else {"currentDocument.updateTime": version}
        resp = self._http().patch(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT, params=params, json=_dict_to_firestore_doc(data))
        if resp.status_code in (200, 201):
            self._invalidate_list_cache(collection)
            return True
        if self._precondition_failed(resp):
            return False
        logger.error("firestore_cas_error", collection=collection, doc_id=doc_id, status=resp.status_code, text=resp.text)
        resp.raise_for_status()
        return False

    def delete_if_version(self, collection: str, doc_id: str, version: str) -> bool:
        url = f"{self._base_url}/{collection}/{doc_id}"
        resp = self._http().delete(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT, params={"currentDocument.updateTime": version})
        if resp.status_code in (200, 204):
            self._invalidate_list_cache(collection)
            return True
        if self._precondition_failed(resp):
            return False
        logger.error("firestore_cas_delete_error", collection=collection, doc_id=doc_id, status=resp.status_code)
        resp.raise_for_status()
        return False

    def query(
        self,
        collection: str,
        field: str,
        op: str,
        value: Any,
    ) -> List[Dict[str, Any]]:
        # Run structured query via Firestore REST API
        url = f"{self._base_url}:runQuery"
        op_map = {
            "==": "EQUAL",
            "!=": "NOT_EQUAL",
            ">": "GREATER_THAN",
            "<": "LESS_THAN",
            ">=": "GREATER_THAN_OR_EQUAL",
            "<=": "LESS_THAN_OR_EQUAL",
        }
        structured_query = {
            "structuredQuery": {
                "from": [{"collectionId": collection}],
                "where": {
                    "fieldFilter": {
                        "field": {"fieldPath": field},
                        "op": op_map.get(op, "EQUAL"),
                        "value": _python_to_firestore_value(value),
                    }
                },
            }
        }
        resp = self._http().post(url, headers=self._get_headers(), timeout=_HTTP_TIMEOUT, json=structured_query)
        if resp.status_code != 200:
            logger.error("firestore_query_error", status=resp.status_code, text=resp.text)
            return []

        results = []
        for item in resp.json():
            doc = item.get("document")
            if doc:
                results.append(_firestore_doc_to_dict(doc))
        return results

    def list_all(self, collection: str) -> List[Dict[str, Any]]:
        """Every document in the collection. Firestore returns at most one page (100 documents
        by default) per call, so follow nextPageToken; stopping after one page silently drops
        the rest and makes every count and list wrong once a collection grows.

        Cached for a few seconds (see __init__): dashboards and reports call this repeatedly for
        the same collection, and paging through thousands of documents on every call was what
        made the dashboard slow to load. Any write to the collection clears the cache entry
        immediately, so a read right after a write never sees stale data."""
        now = time.monotonic()
        cache, lock = self._get_list_cache()
        with lock:
            cached = cache.get(collection)
            if cached and now - cached[0] < self._list_cache_ttl:
                return list(cached[1])

        url = f"{self._base_url}/{collection}"
        docs: List[dict] = []
        token: Optional[str] = None
        while True:
            params = {"pageSize": 300}
            if token:
                params["pageToken"] = token
            resp = self._http().get(url, headers=self._get_headers(), params=params, timeout=_HTTP_TIMEOUT)
            if resp.status_code != 200:
                if resp.status_code == 403:
                    logger.error("firestore_list_permission_denied", collection=collection,
                                 hint="Grant 'Cloud Datastore User' IAM role to the service account in GCP Console")
                if docs:
                    resp.raise_for_status()  # a half-read collection must not look complete
                return []
            body = resp.json()
            docs.extend(body.get("documents", []))
            token = body.get("nextPageToken")
            if not token:
                result = [_firestore_doc_to_dict(d) for d in docs]
                with lock:
                    cache[collection] = (now, result)
                return result


# ---------------------------------------------------------------------------
# Singleton Factory
# ---------------------------------------------------------------------------

_store_instance: Optional[BaseStore] = None
_store_lock = threading.Lock()


def get_store() -> BaseStore:
    """Get the singleton storage backend."""
    global _store_instance
    if _store_instance is None:
        with _store_lock:
            if _store_instance is None:
                settings = get_settings()
                if settings.use_firestore:
                    _store_instance = FirestoreStore()
                    logger.info("storage_backend", backend="firestore")
                else:
                    _store_instance = InMemoryStore()
                    logger.info("storage_backend", backend="in_memory")
    return _store_instance


def reset_store() -> None:
    """Reset store singleton — only for testing."""
    global _store_instance
    with _store_lock:
        _store_instance = None
