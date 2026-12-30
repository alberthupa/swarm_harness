"""Web cockpit guards (M11-T2, ADR 0021): a sibling of the TUI, static, and no authority.

- **Same API.** Every JSON-RPC method the page calls is one the gateway serves *and* one the
  Python SDK (which the TUI uses) calls: the browser has no private back door.
- **Registry-driven.** The page names a primitive only as data it passes on, and only the same
  few the CLI/TUI shortcuts name; its palette comes from `registry.describe`.
- **Static only.** The shipped directory holds HTML/CSS/JS and nothing executable server-side;
  the page has no inline script or handler (so the strict CSP holds) and never turns swarmhd
  data into HTML.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from swarmh.core.kernel.registry import load_primitive_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "swarmh"
STATIC = SRC / "clients" / "web" / "static"
APP_JS = STATIC / "app.js"
INDEX = STATIC / "index.html"

_CALL = re.compile(r"""\.call\(\s*["']([A-Za-z_./]+)["']""")
_STRING = re.compile(r"""["']([a-z_]+(?:\.[a-z_]+)+)["']""")


def web_methods(js: str) -> frozenset[str]:
    return frozenset(_CALL.findall(js))


def gateway_methods() -> frozenset[str]:
    """Method names the gateway dispatches on (`method == "x"` / `method in {...}`).

    Plus the read-only extension swarmhd's composition root registers for every client
    (`run.plan`, the launch resolution `swarmh start` runs locally).
    """
    source = (SRC / "core" / "api" / "gateway.py").read_text(encoding="utf-8")
    body = source.split("def _call_locked", 1)[1].split("def _extension", 1)[0]
    serve = (SRC / "core" / "daemon" / "serve.py").read_text(encoding="utf-8")
    extensions = re.findall(r'"([a-z_.]+)": ExtensionMethod\(', serve)
    assert extensions == [
        "run.plan",
        "intake.advise",
        "rsi.portfolio",
        "rsi.failure_clusters",
        "rsi.memory_lookup",
        "rsi.validate_genome",
        "rsi.status",
        "rsi.genomes",
        "rsi.verdicts",
        "rsi.frontier",
        "rsi.rollback",
        "agent.brief",
        "pack.list",
        "pack.add",
        "surface.doctor",
        "agents.probe",
        "telemetry.status",
        "telemetry.configure",
        "telemetry.flush",
        "front.ensure",
        "front.status",
        "front.send",
        "front.keys",
        "front.interrupt",
        "front.read",
        "front.stop",
    ], extensions
    return frozenset(re.findall(r'"([A-Za-z_./]+)"', body)) | frozenset(extensions)


def sdk_methods() -> frozenset[str]:
    return frozenset(_CALL.findall((SRC / "sdk" / "client.py").read_text(encoding="utf-8")))


@pytest.mark.arch
def test_web_client_calls_only_methods_the_tui_sdk_also_uses() -> None:
    methods = web_methods(APP_JS.read_text(encoding="utf-8"))
    assert methods, "the method scan found nothing: the guard would be vacuous"
    assert methods <= gateway_methods(), sorted(methods - gateway_methods())
    assert methods <= sdk_methods(), sorted(methods - sdk_methods())


@pytest.mark.arch
def test_method_guard_catches_a_private_method() -> None:
    rogue = APP_JS.read_text(encoding="utf-8") + '\nrpc.call("admin.backdoor", {});\n'
    assert "admin.backdoor" in web_methods(rogue) - gateway_methods()


def _named_primitives(text: str) -> frozenset[str]:
    names = load_primitive_registry().names()
    return frozenset(s for s in _STRING.findall(text) if s in names)


@pytest.mark.arch
def test_web_client_names_only_the_primitives_the_cli_and_tui_shortcuts_name() -> None:
    in_web = _named_primitives(APP_JS.read_text(encoding="utf-8"))
    in_py_clients = frozenset().union(
        *(
            _named_primitives(py.read_text(encoding="utf-8"))
            for py in (SRC / "clients").rglob("*.py")
        )
    )
    # Envelopes: the `new` / `approve` / `deny` shortcuts, the `swarmh start` sequence, and the
    # run lifecycle buttons (pause / resume / stop). `agent.heartbeat` is the event type both
    # cockpits keep out of the panels' refresh (it shares its name with a primitive).
    assert in_web == {
        "run.create",
        "approval.grant",
        "approval.deny",
        "objective.propose",
        "objective.approve",
        "config.propose",
        "config.approve",
        "run.terminate",
        "run.pause",
        "run.resume",
        "evaluation.checkpoint",
        "agent.heartbeat",
    }
    assert in_web <= in_py_clients


@pytest.mark.arch
def test_web_static_dir_holds_only_static_assets() -> None:
    allowed = {".html", ".js", ".css", ".svg", ".ico", ".json"}
    files = [p for p in STATIC.rglob("*") if p.is_file()]
    assert {p.name for p in files} >= {"index.html", "app.js", "style.css"}
    assert [p.name for p in files if p.suffix not in allowed] == []


@pytest.mark.arch
def test_web_page_is_csp_clean_and_never_renders_data_as_html() -> None:
    html = INDEX.read_text(encoding="utf-8")
    for script in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.S):
        attrs, body = script
        assert "src=" in attrs and body.strip() == "", "inline <script> breaks the CSP"
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handlers break the CSP"
    assert not re.search(r"\sstyle\s*=", html), "inline styles break the CSP"
    assert "<style" not in html

    js = APP_JS.read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, f"app.js uses {sink}"
    assert not re.search(r"new\s+Function\s*\(", js)
    # The page holds no authority: it never sends an actor (swarmhd binds it from the token).
    assert not re.search(r"\bactor\s*:", js)
