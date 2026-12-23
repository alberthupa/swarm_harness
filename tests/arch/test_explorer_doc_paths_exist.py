"""Executable documentation drift guard for `docs/guides/swarm-explorer.html` (M18).

Parses the interactive Architecture Explorer (`components` and `vSteps`) in
`docs/guides/swarm-explorer.html` and asserts that:
1. Every component declares a valid RSI scope badge (`evolvable` | `frozen` | `outside`).
2. Every `src/swarmh/<path>` referenced in `components[*].parts` and `vSteps` physically exists.
3. Every `tests/<path>.py` referenced in `components[*].tests` physically exists.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPLORER_HTML = REPO_ROOT / "docs" / "guides" / "swarm-explorer.html"
SRC_ROOT = REPO_ROOT / "src" / "swarmh"
TESTS_ROOT = REPO_ROOT / "tests"

VALID_RSI_SCOPES = frozenset({"evolvable", "frozen", "outside"})

_COMPONENTS_RE = re.compile(
    r"const\s+components\s*=\s*\{(?P<body>.*?)\n\};\s*\n",
    re.DOTALL,
)
_COMPONENT_BLOCK_RE = re.compile(
    r"^\s{2}(?P<id>[a-z_]+):\s*\{(?P<block>.*?)^\s{2}\},?\s*$",
    re.MULTILINE | re.DOTALL,
)
_RSI_RE = re.compile(r"\brsi\s*:\s*['\"](?P<scope>[a-z_]+)['\"]")
_PARTS_BLOCK_RE = re.compile(r"\bparts\s*:\s*\[(?P<items>.*?)\]\s*,\s*\n\s*tests\s*:", re.DOTALL)
_PART_PATH_RE = re.compile(r"\[\s*'[^']+'\s*,\s*'(?P<path>[^']+)'\s*,")
_TESTS_BLOCK_RE = re.compile(r"\btests\s*:\s*\[(?P<items>[^\]]*)\]", re.DOTALL)
_QUOTED_RE = re.compile(r"['\"]([^'\"]+)['\"]")
_VSTEPS_RE = re.compile(r"const\s+vSteps\s*=\s*\{(?P<body>.*?)\n\};\s*\n", re.DOTALL)
_VSTEP_PATH_RE = re.compile(
    r",\s*'(?P<path>(?:core|adapters|verifier|clients|plugins|sdk)/[^']+\.py)'\s*\]"
)


def extract_explorer_references(
    html: str,
) -> tuple[dict[str, str], list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    """Return `(rsi_scopes, component_src_paths, component_test_paths, vstep_src_paths)`."""
    comp_match = _COMPONENTS_RE.search(html)
    assert comp_match is not None, "Could not locate `const components = { ... };` in explorer HTML"
    body = comp_match.group("body")

    rsi_scopes: dict[str, str] = {}
    src_refs: list[tuple[str, str]] = []
    test_refs: list[tuple[str, str]] = []

    for m in _COMPONENT_BLOCK_RE.finditer(body):
        cid = m.group("id")
        block = m.group("block")
        rsi_m = _RSI_RE.search(block)
        rsi_scopes[cid] = rsi_m.group("scope") if rsi_m else ""
        parts_m = _PARTS_BLOCK_RE.search(block)
        if parts_m is not None:
            for pm in _PART_PATH_RE.finditer(parts_m.group("items")):
                src_refs.append((cid, pm.group("path")))
        tm = _TESTS_BLOCK_RE.search(block)
        if tm is not None:
            for item in _QUOTED_RE.findall(tm.group("items")):
                test_refs.append((cid, item))

    vstep_paths: list[str] = []
    vm = _VSTEPS_RE.search(html)
    if vm is not None:
        vstep_paths = [pm.group("path") for pm in _VSTEP_PATH_RE.finditer(vm.group("body"))]

    return rsi_scopes, src_refs, test_refs, vstep_paths


@pytest.mark.arch
def test_explorer_components_declare_valid_rsi_badges_and_existing_paths() -> None:
    html = EXPLORER_HTML.read_text(encoding="utf-8")
    rsi_scopes, src_refs, test_refs, vstep_paths = extract_explorer_references(html)

    assert len(rsi_scopes) >= 12, f"Expected >= 12 architecture components, got {len(rsi_scopes)}"
    assert len(src_refs) >= 30, f"Expected >= 30 source path references, got {len(src_refs)}"
    assert len(test_refs) >= 30, f"Expected >= 30 test path references, got {len(test_refs)}"
    assert len(vstep_paths) >= 10, f"Expected >= 10 verifier step paths, got {len(vstep_paths)}"

    bad_scopes = {cid: scope for cid, scope in rsi_scopes.items() if scope not in VALID_RSI_SCOPES}
    assert bad_scopes == {}, f"Missing or invalid RSI scope badges: {bad_scopes}"

    missing_src = [
        f"{cid} -> src/swarmh/{rel}" for cid, rel in src_refs if not (SRC_ROOT / rel).exists()
    ]
    assert missing_src == [], f"Explorer references missing source files: {missing_src}"

    missing_tests = [
        f"{cid} -> tests/{rel}.py"
        for cid, rel in test_refs
        if not (TESTS_ROOT / f"{rel}.py").is_file()
    ]
    assert missing_tests == [], f"Explorer references missing test files: {missing_tests}"

    missing_vsteps = [
        f"vSteps -> src/swarmh/{rel}" for rel in vstep_paths if not (SRC_ROOT / rel).exists()
    ]
    assert missing_vsteps == [], f"Explorer vSteps references missing files: {missing_vsteps}"


@pytest.mark.arch
def test_explorer_path_guard_catches_broken_path() -> None:
    fake_html = """
const components = {
  broken:{
    title:'Broken',rsi:'frozen',
    parts:[
      ['Ghost','core/does_not_exist.py','Missing file']
    ],
    tests:['unit/test_does_not_exist']
  }
};
"""
    scopes, src_refs, test_refs, _ = extract_explorer_references(fake_html)
    assert scopes == {"broken": "frozen"}
    assert src_refs == [("broken", "core/does_not_exist.py")]
    assert test_refs == [("broken", "unit/test_does_not_exist")]
    assert not (SRC_ROOT / src_refs[0][1]).exists()
    assert not (TESTS_ROOT / f"{test_refs[0][1]}.py").is_file()


@pytest.mark.arch
def test_explorer_covers_all_three_rsi_scope_categories() -> None:
    html = EXPLORER_HTML.read_text(encoding="utf-8")
    rsi_scopes, _, _, _ = extract_explorer_references(html)
    assert set(rsi_scopes.values()) == VALID_RSI_SCOPES
