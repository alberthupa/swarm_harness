"""Format JUnit XML reports into a Markdown test summary for CI."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def summarize_junit_dir(junit_dir: Path) -> str:
    """Return a Markdown summary table for all *.xml JUnit reports in `junit_dir`."""
    xml_files = sorted(junit_dir.glob("*.xml")) if junit_dir.is_dir() else []
    if not xml_files:
        return "### Test Summary\n\nNo JUnit XML reports were produced.\n"

    lines = [
        "### Test Summary",
        "",
        "| Suite | Tests | Failures | Errors | Skipped | Time (s) |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    total_tests = total_failures = total_errors = total_skipped = 0
    total_time = 0.0

    for xml_file in xml_files:
        root = ET.parse(xml_file).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        s_tests = sum(int(s.attrib.get("tests", "0")) for s in suites)
        s_failures = sum(int(s.attrib.get("failures", "0")) for s in suites)
        s_errors = sum(int(s.attrib.get("errors", "0")) for s in suites)
        s_skipped = sum(int(s.attrib.get("skipped", "0")) for s in suites)
        s_time = sum(float(s.attrib.get("time", "0.0")) for s in suites)

        total_tests += s_tests
        total_failures += s_failures
        total_errors += s_errors
        total_skipped += s_skipped
        total_time += s_time

        lines.append(
            f"| `{xml_file.stem}` | {s_tests} | {s_failures} | {s_errors} | "
            f"{s_skipped} | {s_time:.2f} |"
        )

    lines.append(
        f"| **Total** | **{total_tests}** | **{total_failures}** | **{total_errors}** | "
        f"**{total_skipped}** | **{total_time:.2f}** |"
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    junit_dir = Path(argv[1]) if len(argv) > 1 else Path("test-results")
    print(summarize_junit_dir(junit_dir), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
