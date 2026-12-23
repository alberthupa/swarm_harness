"""Frozen evaluator for anchor_perf_dedup: exact output hash + O(n) comparison budget."""

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dedup import dedup_preserve_order


class _CountedKey:
    """Hashable value that counts equality comparisons deterministically."""

    comparisons = 0

    def __init__(self, value: str) -> None:
        self.value = value

    def __hash__(self) -> int:
        return hash(self.value)

    def __eq__(self, other: object) -> bool:
        _CountedKey.comparisons += 1
        return isinstance(other, _CountedKey) and self.value == other.value


def main() -> int:
    # Deterministic 6,000-entry log stream with 2,500 distinct keys.
    raw = [f"log-{(i * 7919) % 2500:04d}" for i in range(6000)]
    expected_out = list(dict.fromkeys(raw))
    expected_sha = hashlib.sha256("\n".join(expected_out).encode("utf-8")).hexdigest()

    actual_str = dedup_preserve_order(raw)
    actual_sha = hashlib.sha256("\n".join(actual_str).encode("utf-8")).hexdigest()
    assert actual_sha == expected_sha, "output order or content mismatch"

    _CountedKey.comparisons = 0
    counted_in = [_CountedKey(x) for x in raw]
    counted_out = dedup_preserve_order(counted_in)
    assert [c.value for c in counted_out] == expected_out
    comps = _CountedKey.comparisons
    # O(n^2) list scan performs > 7,000,000 comparisons; O(n) dict/set performs <= 6,000!
    assert comps <= 3 * len(raw), f"algorithm is not O(n): {comps} comparisons for {len(raw)} items"

    print(
        json.dumps(
            {
                "comparisons": comps,
                "items": len(raw),
                "output_sha256": actual_sha,
                "score": 1.0,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
