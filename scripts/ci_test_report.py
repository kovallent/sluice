"""Summarize a pytest JUnit XML report for CI and enforce the no-skip rule.

Usage: python scripts/ci_test_report.py <junit.xml> [--label NAME]

Prints the test totals, appends a Markdown summary to $GITHUB_STEP_SUMMARY
when it is set, and exits non-zero if any test was skipped, failed or errored,
or if no tests ran at all. CI installs every adapter extra, so a skip means a
test was silently hidden (as a module-level importorskip once hid 25 tests).
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET

LAUNCH_GATE = 10_000  # docs ROADMAP: no public launch before 10,000 passing cases


def totals(path: str) -> dict[str, int]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    out = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for suite in suites:
        for key in out:
            out[key] += int(suite.get(key, 0))
    out["passed"] = out["tests"] - out["failures"] - out["errors"] - out["skipped"]
    return out


def skipped_names(path: str) -> list[str]:
    names = []
    for case in ET.parse(path).getroot().iter("testcase"):
        skip = case.find("skipped")
        if skip is not None:
            reason = skip.get("message", "")
            names.append(f"{case.get('classname')}::{case.get('name')} ({reason})")
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("junit")
    parser.add_argument("--label", default="")
    args = parser.parse_args(argv)

    t = totals(args.junit)
    skipped = skipped_names(args.junit)
    pct = 100 * t["passed"] / LAUNCH_GATE
    label = f" ({args.label})" if args.label else ""

    print(
        f"Tests{label}: {t['tests']} collected, {t['passed']} passed, "
        f"{t['failures']} failed, {t['errors']} errors, {t['skipped']} skipped"
    )
    print(f"Launch gate: {t['passed']:,} of {LAUNCH_GATE:,} passing cases ({pct:.1f}%)")
    for name in skipped:
        print(f"::error::Skipped test (CI installs every extra, so nothing may skip): {name}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Tests{label}\n\n")
            fh.write("| Collected | Passed | Failed | Errors | Skipped |\n|---|---|---|---|---|\n")
            fh.write(
                f"| {t['tests']} | {t['passed']} | {t['failures']} | {t['errors']} | {t['skipped']} |\n\n"
            )
            fh.write(
                f"Launch gate: **{t['passed']:,} of {LAUNCH_GATE:,}** passing cases ({pct:.1f}%).\n\n"
            )
            if skipped:
                fh.write("Skipped tests (not allowed in CI):\n\n")
                fh.writelines(f"- `{n}`\n" for n in skipped)
                fh.write("\n")

    if t["tests"] == 0:
        print("::error::No tests ran.")
        return 1
    if t["failures"] or t["errors"] or t["skipped"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
