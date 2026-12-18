"""Persistent `StoragePort` blob cache for canonical verification reports."""

from __future__ import annotations

import json

from swarmh.core.domain import BlobNotFoundError, RunId, StoragePort
from swarmh.verifier import CanonicalReport

CACHE_BLOB_PREFIX = "eval_cache"


def cache_blob_key(verification_key: str) -> str:
    return f"{CACHE_BLOB_PREFIX}/{verification_key}.json"


class BlobReportCache:
    """Content-addressed `CanonicalReport` cache persisted as blobs in `StoragePort`.

    Falls back to an in-memory dict only when `storage` is `None` (standalone tests).
    Only caches reports where `report.cacheable is True` and `report.verdict in {"pass", "fail"}`.
    """

    def __init__(self, storage: StoragePort | None = None) -> None:
        self._storage = storage
        self._mem: dict[tuple[str, str], bytes] = {}

    def get(self, run_id: RunId, verification_key: str) -> CanonicalReport | None:
        key = cache_blob_key(verification_key)
        raw: bytes | None = None
        if self._storage is not None:
            try:
                raw = self._storage.load_blob(run_id, key)
            except BlobNotFoundError:
                return None
            except Exception:
                return None
        else:
            raw = self._mem.get((str(run_id), verification_key))
            if raw is None:
                return None

        try:
            decoded = json.loads(raw.decode("utf-8"))
            report = CanonicalReport.from_dict(decoded)
        except Exception:
            return None
        if report.verification_key != verification_key:
            return None
        return report

    def put(self, run_id: RunId, report: CanonicalReport) -> bool:
        if not report.cacheable or report.verdict not in {"pass", "fail"}:
            return False
        payload = report.canonical_bytes()
        if self._storage is not None:
            self._storage.save_blob(run_id, cache_blob_key(report.verification_key), payload)
        else:
            self._mem[(str(run_id), report.verification_key)] = payload
        return True


__all__ = ["CACHE_BLOB_PREFIX", "BlobReportCache", "cache_blob_key"]
