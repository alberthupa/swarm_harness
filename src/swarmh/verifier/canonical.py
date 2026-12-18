"""Canonical JSON encoding and SHA-256 hashing for deterministic verification."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

ENGINE_VERSION: str = "1.0.0"


def _validate_finite_float(value: float) -> float:
    if not math.isfinite(value):
        msg = f"Non-finite float value is not permitted in canonical verifier data: {value!r}"
        raise ValueError(msg)
    # Normalize -0.0 to 0.0 so canonical JSON is always byte-identical.
    if value == 0.0:
        return 0.0
    return value


def freeze_value(value: Any) -> Any:
    """Recursively convert JSON-compatible structures into deeply immutable values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return _validate_finite_float(value)
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): freeze_value(v) for k, v in sorted(value.items())})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_value(item) for item in value)
    msg = f"Unsupported canonical verifier value type: {type(value).__name__}"
    raise TypeError(msg)


def thaw_value(value: Any) -> Any:
    """Recursively convert frozen verifier values into plain JSON-serializable Python types."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return _validate_finite_float(value)
    if isinstance(value, Mapping):
        return {str(k): thaw_value(v) for k, v in sorted(value.items())}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [thaw_value(item) for item in value]
    msg = f"Unsupported value type for canonical serialization: {type(value).__name__}"
    raise TypeError(msg)


def canonical_json_str(obj: Any) -> str:
    """Encode object as canonical UTF-8 JSON (sorted keys, compact separators, finite numbers)."""
    plain = thaw_value(obj)
    return json.dumps(
        plain,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json_bytes(obj: Any) -> bytes:
    """Encode an object as canonical UTF-8 JSON bytes."""
    return canonical_json_str(obj).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_canonical(obj: Any) -> str:
    """Return lowercase hexadecimal SHA-256 digest of an object's canonical JSON encoding."""
    return sha256_bytes(canonical_json_bytes(obj))


__all__ = [
    "ENGINE_VERSION",
    "canonical_json_bytes",
    "canonical_json_str",
    "freeze_value",
    "sha256_bytes",
    "sha256_canonical",
    "thaw_value",
]
