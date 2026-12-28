"""Release guards (M11-T3..T5, ADR 0021): versions agree, license is shipped, hub is static.

These keep a release from going out half-made: a version bump without notes, a missing
license file, a CI matrix that silently lost an OS, or a "static" hub that grew a script or a
form (it must never run user code or collect credentials, arch §18.4).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import swarmh

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pyproject() -> dict[str, object]:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def _project() -> dict[str, object]:
    project = _pyproject()["project"]
    assert isinstance(project, dict)
    return project


@pytest.mark.arch
def test_version_is_consistent_across_package_changelog_and_release_notes() -> None:
    version = str(_project()["version"])
    assert swarmh.__version__ == version
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(version)}\]", changelog, flags=re.M)
    assert (REPO_ROOT / "docs" / "releases" / f"v{version}.md").is_file()


@pytest.mark.arch
def test_apache_license_and_notice_ship_with_the_package() -> None:
    project = _project()
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in license_text and "Version 2.0" in license_text
    assert (REPO_ROOT / "NOTICE").is_file()


@pytest.mark.arch
def test_ci_and_release_cover_linux_and_macos_with_the_install_smoke() -> None:
    workflows = REPO_ROOT / ".github" / "workflows"
    for name in ("ci.yml", "release.yml"):
        text = (workflows / name).read_text(encoding="utf-8")
        assert "ubuntu-latest" in text and "macos-latest" in text, name
        assert "task check" in text and "task package:smoke" in text, name
    release = (workflows / "release.yml").read_text(encoding="utf-8")
    assert "attest-build-provenance" in release


@pytest.mark.arch
def test_hub_site_is_static_and_collects_nothing() -> None:
    site = REPO_ROOT / "site"
    files = [p for p in site.rglob("*") if p.is_file()]
    assert {p.suffix for p in files} <= {
        ".html",
        ".css",
        ".js",
        ".md",
        ".svg",
        ".ico",
        ".woff2",
    }
    script_re = re.compile(r"<script\b([^>]*)>(.*?)</script>", flags=re.IGNORECASE | re.DOTALL)
    src_re = re.compile(r'\bsrc\s*=\s*["\']([^"\']+)["\']', flags=re.IGNORECASE)
    for page in (p for p in files if p.suffix == ".html"):
        html = page.read_text(encoding="utf-8")
        lower = html.lower()
        assert "<form" not in lower and "<input" not in lower, page
        assert "content-security-policy" in lower, page
        for attrs, body in script_re.findall(html):
            assert body.strip() == "", f"inline <script> is forbidden in {page}"
            src_match = src_re.search(attrs)
            assert src_match is not None, f"<script> without local src in {page}"
            src = src_match.group(1)
            assert not src.startswith(("http://", "https://", "//", "data:")), (
                f"external script {src!r} is forbidden in {page}"
            )
            assert (page.parent / src).is_file(), f"missing local script {src!r} in {page}"
