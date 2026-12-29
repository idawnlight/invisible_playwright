"""No test that passes today may fail tomorrow.

⛔ THIS IS THE NET A REFACTOR NEEDS, and "the suite stays green" is not
available as one on the full suite: many upstream tests hit out-of-perimeter
APIs (`perimeter.py`), removed Node-driver hooks, or deliberate stealth
contracts. So the ratchet question is narrower and answerable on every run:
**did anything that worked stop working?**

⛔ READ FROM JUNIT XML, NEVER FROM THE PROGRESS LINE. On real pytest runs a
test that fails and then errors in teardown prints TWO progress characters,
shifting every subsequent outcome if zipped against `--collect-only`. A JUnit
XML has one `<testcase>` record per test with its exact outcome.

    python scripts/upstream_baseline.py --browser firefox --junit-xml out.xml
    python scripts/upstream_regressions.py --browser firefox --record out.xml
    python scripts/upstream_regressions.py --browser firefox --check  out.xml
    python scripts/upstream_regressions.py --browser chromium --check out-dir/
    python scripts/upstream_regressions.py --selftest
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import tempfile
import xml.etree.ElementTree as ET

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = pathlib.Path(__file__).resolve().parent.parent
#: Legacy single-engine reference path kept for backward compatibility.
REFERENCE = ROOT / "tests" / "gates" / "upstream_baseline.json"
#: Dual-engine ratchet baselines committed under tests/gates/.
BROWSER_REFERENCES: dict[str, pathlib.Path] = {
    "firefox": ROOT / "tests" / "gates" / "tck_baseline_firefox.json",
    "chromium": ROOT / "tests" / "gates" / "tck_baseline_chromium.json",
}


def reference_path(
    browser: str | None = None,
    reference: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve the ratchet baseline JSON path for a browser or explicit override."""
    if reference is not None:
        return pathlib.Path(reference)
    if browser is not None:
        if browser not in BROWSER_REFERENCES:
            raise ValueError(
                f"Unknown browser {browser!r}; expected one of {sorted(BROWSER_REFERENCES)}"
            )
        return BROWSER_REFERENCES[browser]
    return REFERENCE


def _merge_outcome(out: dict[str, str], name: str, status: str) -> None:
    # ⛔ A test can be recorded twice - a failure in the call phase and an
    # error in teardown. The WORSE outcome wins, so a teardown error can
    # never mask a passing call phase, and a pass can never mask a failure.
    if out.get(name, "passed") == "passed":
        out[name] = status


def outcomes(xml_text: str) -> dict[str, str]:
    """test id -> "passed" | "failed" | "error" | "skipped".

    ⛔ A `<testcase>` WITH NO CHILD IS THE ONLY PASS. JUnit says what went
    wrong by adding a child element - `failure`, `error`, `skipped` - and says
    a pass by adding nothing. Reading it the other way round, looking for a
    positive marker, silently turns every pass into an unknown.
    """
    root = ET.fromstring(xml_text)
    out: dict[str, str] = {}
    for case in root.iter("testcase"):
        name = "%s::%s" % (case.get("classname", ""), case.get("name", ""))
        status = "passed"
        for child in case:
            tag = child.tag
            if tag in ("failure", "error", "skipped"):
                status = tag if tag != "failure" else "failed"
                break
        _merge_outcome(out, name, status)
    return out


def outcomes_from_path(report_path: str | pathlib.Path) -> dict[str, str]:
    """Load outcomes from a single JUnit XML file OR a directory of XML files."""
    path = pathlib.Path(report_path)
    if path.is_dir():
        xml_files = sorted(path.glob("*.xml"))
        if not xml_files:
            raise FileNotFoundError(f"No JUnit XML files found in directory: {path}")
        merged: dict[str, str] = {}
        for xml_file in xml_files:
            file_outcomes = outcomes(
                xml_file.read_text(encoding="utf-8", errors="replace")
            )
            for test_id, status in file_outcomes.items():
                _merge_outcome(merged, test_id, status)
        return merged
    return outcomes(path.read_text(encoding="utf-8", errors="replace"))


def compare(before: dict, after: dict) -> tuple:
    """(regressions, repairs, disappeared). Only the first fails the gate."""
    regressions, repairs, gone = [], [], []
    for test, was in sorted(before.items()):
        now = after.get(test)
        if now is None:
            gone.append(test)
        elif was == "passed" and now != "passed":
            regressions.append((test, was, now))
        elif was != "passed" and now == "passed":
            repairs.append((test, was, now))
    return regressions, repairs, gone


def _xml(*cases: tuple) -> str:
    parts = ['<testsuites><testsuite name="p">']
    for classname, name, child in cases:
        parts.append('<testcase classname="%s" name="%s">' % (classname, name))
        if child:
            parts.append("<%s message='x'/>" % child)
        parts.append("</testcase>")
    parts.append("</testsuite></testsuites>")
    return "".join(parts)


def _selftest() -> int:
    before = outcomes(_xml(("a", "t1", None), ("a", "t2", None),
                           ("b", "t3", "failure")))
    cases = [
        ("identical", _xml(("a", "t1", None), ("a", "t2", None),
                           ("b", "t3", "failure")), 0),
        ("a passing test turns red", _xml(("a", "t1", None), ("a", "t2", "failure"),
                                          ("b", "t3", "failure")), 1),
        ("a passing test turns into an error",
         _xml(("a", "t1", None), ("a", "t2", "error"), ("b", "t3", "failure")), 1),
        ("a red one heals: NOT a regression",
         _xml(("a", "t1", None), ("a", "t2", None), ("b", "t3", None)), 0),
        ("a passing test turns into a skip: IS a regression",
         _xml(("a", "t1", None), ("a", "t2", "skipped"), ("b", "t3", "failure")), 1),
    ]
    broken = 0
    for label, xml, expected in cases:
        found, _, _ = compare(before, outcomes(xml))
        if len(found) != expected:
            broken += 1
        print("  %-50s %s (%d regressions, expected %d)"
              % (label, "ok" if len(found) == expected else "BROKEN",
                 len(found), expected))

    # ⛔ the case the progress-line version got wrong: one test recorded twice,
    # a failing call phase and an erroring teardown. It must not read as a pass.
    twice = _xml(("a", "t1", "failure"), ("a", "t1", "error"))
    read_back = outcomes(twice)
    ok = read_back.get("a::t1") == "failed"
    if not ok:
        broken += 1
    print("  %-50s %s (read %r)"
          % ("a test recorded twice is not a pass", "ok" if ok else "BROKEN",
             read_back.get("a::t1")))

    # and a test the reference knows that is no longer collected must not be
    # silently counted as fine.
    _, _, gone = compare(before, outcomes(_xml(("a", "t1", None))))
    ok2 = len(gone) == 2
    if not ok2:
        broken += 1
    print("  %-50s %s (%d)" % ("tests that vanished are reported",
                               "ok" if ok2 else "BROKEN", len(gone)))

    # directory of per-file XMLs merges cleanly just like a single merged XML.
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)
        (tmp_dir / "part1.xml").write_text(
            _xml(("a", "t1", None), ("a", "t2", None)), encoding="utf-8"
        )
        (tmp_dir / "part2.xml").write_text(
            _xml(("b", "t3", "failure")), encoding="utf-8"
        )
        dir_outcomes = outcomes_from_path(tmp_dir)
    ok3 = dir_outcomes == before
    if not ok3:
        broken += 1
    print("  %-50s %s (%d tests)" % ("directory of per-file XMLs loads identically",
                                     "ok" if ok3 else "BROKEN", len(dir_outcomes)))

    print("selftest: %d cases, %d broken" % (len(cases) + 3, broken))
    return 1 if broken else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "report",
        nargs="?",
        help="a JUnit XML file or directory of per-file JUnit XMLs",
    )
    p.add_argument(
        "--browser",
        choices=("firefox", "chromium"),
        default=None,
        help="select tests/gates/tck_baseline_<browser>.json",
    )
    p.add_argument(
        "--reference",
        default=None,
        help="explicit path to a baseline JSON (overrides --browser)",
    )
    p.add_argument("--record", action="store_true")
    p.add_argument("--check", action="store_true")
    p.add_argument("--selftest", action="store_true")
    a = p.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.report:
        p.error("a JUnit XML file or directory is needed")

    ref = reference_path(browser=a.browser, reference=a.reference)
    now = outcomes_from_path(a.report)
    if a.record:
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_bytes(
            (json.dumps(now, indent=1, sort_keys=True) + "\n").encode("utf-8")
        )
        counts: dict[str, int] = {}
        for v in now.values():
            counts[v] = counts.get(v, 0) + 1
        print("recorded %d tests in %s" % (len(now), ref.name))
        print("  " + "  ".join("%s=%d" % kv for kv in sorted(counts.items())))
        return 0

    if not ref.exists():
        print("no reference recorded yet at %s: run with --record first" % ref)
        return 2
    before = json.loads(ref.read_text(encoding="utf-8"))
    regressions, repairs, gone = compare(before, now)

    for test, was, is_now in regressions:
        print("REGRESSION  %s: %s -> %s" % (test, was, is_now))
    if repairs:
        print("(%d test(s) got BETTER, which this gate does not refuse)"
              % len(repairs))
    if gone:
        print("(%d recorded test(s) were not collected this time)" % len(gone))
    if regressions:
        print()
        print("UPSTREAM REGRESSIONS: %d test(s) that passed no longer do."
              % len(regressions))
        return 1
    print("UPSTREAM REGRESSIONS: none. %d recorded, %d of them passing."
          % (len(before), sum(1 for v in before.values() if v == "passed")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
