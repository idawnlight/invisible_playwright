"""Unit tests for the official dual-engine Playwright v1.66.1 TCK harness and CDP event barrier."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import queue
import sys
import threading
import time
import types
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._juggler.server import PageDispatcher

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
GATES_DIR = ROOT / "tests" / "gates"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load_script(module_name: str) -> Any:
    path = SCRIPTS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


fetch_upstream_tck = _load_script("fetch_upstream_tck")
upstream_regressions = _load_script("upstream_regressions")
upstream_baseline = _load_script("upstream_baseline")


# ── 1. fetch_upstream_tck.py pin & idempotency ───────────────────────────────


def test_fetch_upstream_tck_pin_matches_playwright_pin_txt() -> None:
    pin_txt = (SCRIPTS_DIR / "playwright_pin.txt").read_text(encoding="utf-8").strip()
    assert fetch_upstream_tck.pinned_version() == pin_txt
    ver, tag, sha = fetch_upstream_tck.expected_commit()
    assert ver == pin_txt
    assert tag == f"v{pin_txt}"
    assert len(sha) == 40
    assert all(ch in "0123456789abcdef" for ch in sha)
    assert fetch_upstream_tck.PINNED_COMMITS[pin_txt] == sha


def test_fetch_upstream_tck_rejects_unpinned_version() -> None:
    with pytest.raises(ValueError, match="no locked commit SHA"):
        fetch_upstream_tck.expected_commit("9.99.99")


def test_fetch_upstream_tck_reports_up_to_date_and_guards_mismatch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ver, _tag, expected_sha = fetch_upstream_tck.expected_commit()
    dest = tmp_path / "playwright-upstream"
    dest.mkdir()

    monkeypatch.setattr(fetch_upstream_tck, "git_head", lambda _p: expected_sha)
    status, sha = fetch_upstream_tck.fetch_tck(dest=dest)
    assert status == "UP_TO_DATE"
    assert sha == expected_sha

    monkeypatch.setattr(fetch_upstream_tck, "git_head", lambda _p: "0" * 40)
    with pytest.raises(RuntimeError, match="already exists at commit"):
        fetch_upstream_tck.fetch_tck(dest=dest)


# ── 2. tck_exclusions.json schema & curated set invariants ───────────────────


def test_tck_exclusions_schema_and_disjoint_categories() -> None:
    manifest_path = GATES_DIR / "tck_exclusions.json"
    assert manifest_path.is_file()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    ver, _tag, sha = fetch_upstream_tck.expected_commit()
    assert data["playwright_version"] == ver
    assert data["upstream_commit"] == sha

    curated = data["curated_sync_files"]
    assert isinstance(curated, list)
    assert len(curated) >= 40
    assert curated == sorted(set(curated))
    for rel in curated:
        assert isinstance(rel, str)
        assert rel.startswith("tests/sync/")
        assert rel.endswith(".py")

    excluded_categories = data["excluded_categories"]
    assert isinstance(excluded_categories, dict)
    for required_cat in (
        "perimeter",
        "node_driver_and_harness_only",
        "stealth_contracts",
    ):
        assert required_cat in excluded_categories
        cat = excluded_categories[required_cat]
        assert isinstance(cat.get("description"), str) and cat["description"]
        files = cat.get("files")
        assert isinstance(files, list) and len(files) > 0
        assert files == sorted(set(files))
        assert set(files).isdisjoint(curated)


# ── 3. Dual-engine ratchet baselines schema & high pass counts ───────────────


@pytest.mark.parametrize("browser", ("firefox", "chromium"))
def test_dual_engine_tck_baseline_schema_and_pass_counts(browser: str) -> None:
    ref_path = upstream_regressions.reference_path(browser=browser)
    assert ref_path.is_file()
    data = json.loads(ref_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert len(data) >= 3000

    valid_statuses = {"passed", "failed", "error", "skipped"}
    passed = 0
    for test_id, status in data.items():
        assert isinstance(test_id, str) and "::" in test_id
        assert status in valid_statuses
        if status == "passed":
            passed += 1
    assert passed >= 2000

    # Verify Task 1 console_messages / event tests are recorded as passing on both engines.
    for key in (
        f"tests.sync.page.test_page_event_console::test_CM_015_should_have_increasing_timestamps[{browser}]",
        f"tests.sync.page.test_page_event_console::test_CM_018_clear_console_messages_should_work[{browser}]",
        f"tests.sync.page.test_page_event_console::test_CM_019_console_messages_since_navigation_filter_should_work[{browser}]",
        f"tests.sync.page.test_page_event_console::test_CM_020_page_errors_since_navigation_filter_should_work[{browser}]",
    ):
        assert data.get(key) == "passed", f"{key} should be passed in {ref_path.name}"


# ── 4. upstream_regressions.py comparison & multi-XML loading ────────────────


def test_upstream_regressions_compare_and_path_resolution(
    tmp_path: pathlib.Path,
) -> None:
    assert upstream_regressions.reference_path() == GATES_DIR / "upstream_baseline.json"
    assert (
        upstream_regressions.reference_path(browser="firefox")
        == GATES_DIR / "tck_baseline_firefox.json"
    )
    assert (
        upstream_regressions.reference_path(browser="chromium")
        == GATES_DIR / "tck_baseline_chromium.json"
    )
    custom = tmp_path / "custom.json"
    assert (
        upstream_regressions.reference_path(browser="firefox", reference=custom)
        == custom
    )

    before = {"a::t1": "passed", "a::t2": "passed", "b::t3": "failed"}
    regs, reps, gone = upstream_regressions.compare(before, dict(before))
    assert regs == [] and reps == [] and gone == []

    after_mixed = {"a::t1": "failed", "b::t3": "passed"}
    regs, reps, gone = upstream_regressions.compare(before, after_mixed)
    assert regs == [("a::t1", "passed", "failed")]
    assert reps == [("b::t3", "failed", "passed")]
    assert gone == ["a::t2"]

    xml_dir = tmp_path / "xmls"
    xml_dir.mkdir()
    (xml_dir / "01.xml").write_text(
        '<testsuites><testsuite name="s1">'
        '<testcase classname="a" name="t1" time="0.1"/>'
        '<testcase classname="a" name="t2" time="0.2"><skipped message="s"/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    (xml_dir / "02.xml").write_text(
        '<testsuites><testsuite name="s2">'
        '<testcase classname="b" name="t3" time="0.3"><failure message="boom"/></testcase>'
        '<testcase classname="a" name="t1" time="0.0"><error message="teardown"/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    dir_outcomes = upstream_regressions.outcomes_from_path(xml_dir)
    assert dir_outcomes == {
        "a::t1": "error",
        "a::t2": "skipped",
        "b::t3": "failed",
    }


# ── 5. upstream_baseline.py plugin generation & JUnit merging ────────────────


def test_upstream_baseline_plugin_generation_and_junit_merge(
    tmp_path: pathlib.Path,
) -> None:
    fake_suite = tmp_path / "fake_suite"
    (fake_suite / "tests" / "sync").mkdir(parents=True)
    (fake_suite / "tests" / "sync" / "test_demo.py").write_text(
        "from playwright.sync_api import Page\n"
        "import playwright._impl.browser_type\n",
        encoding="utf-8",
    )
    plugin_file = upstream_baseline.write_plugin(
        suite_dir=fake_suite,
        out_path=tmp_path / "_alias_plugin.py",
    )
    assert plugin_file.is_file()
    source = plugin_file.read_text(encoding="utf-8")
    compile(source, str(plugin_file), "exec")
    assert "playwright.sync_api" in source
    assert "playwright._impl.browser_type" in source
    assert "INVPW_BINARY_PATH" in source
    assert "INVPW_CHROMIUM_BINARY_PATH" in source
    assert "launch_persistent_context" in source

    # Merge two JUnit XMLs + an empty corrupt file gracefully.
    xml_a = tmp_path / "a.xml"
    xml_b = tmp_path / "b.xml"
    xml_empty = tmp_path / "empty.xml"
    xml_a.write_text(
        '<testsuites><testsuite name="a">'
        '<testcase classname="m.a" name="t_ok" time="0.25"/>'
        '<testcase classname="m.a" name="t_skip" time="0.05"><skipped/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    xml_b.write_text(
        '<testsuites><testsuite name="b">'
        '<testcase classname="m.b" name="t_fail" time="0.50"><failure message="x"/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    xml_empty.write_text("", encoding="utf-8")

    merged = tmp_path / "merged.xml"
    stats = upstream_baseline.merge_junit_xmls(
        [xml_a, xml_b, xml_empty], merged, suite_name="upstream-tck-firefox"
    )
    assert stats == {"tests": 3, "passed": 1, "failed": 1, "error": 0, "skipped": 1}
    parsed = ET.fromstring(merged.read_text(encoding="utf-8"))
    ts = parsed.find("testsuite")
    assert ts is not None
    assert ts.get("tests") == "3"
    assert ts.get("failures") == "1"
    assert ts.get("skipped") == "1"
    assert upstream_regressions.outcomes_from_path(merged) == {
        "m.a::t_ok": "passed",
        "m.a::t_skip": "skipped",
        "m.b::t_fail": "failed",
    }

    assert (
        upstream_baseline._resolve_junit_target(
            str(tmp_path / "out.xml"),
            "chromium",
            multi_browser=True,
            fallback_dir=tmp_path,
        )
        == (tmp_path / "out-chromium.xml").resolve()
    )
    assert (
        upstream_baseline._resolve_junit_target(
            str(tmp_path / "out.xml"),
            "firefox",
            multi_browser=False,
            fallback_dir=tmp_path,
        )
        == (tmp_path / "out.xml").resolve()
    )
    assert upstream_baseline.choose_temp_root().is_dir()


# ── 6. CDP event-barrier ordering & PageDispatcher console drain ─────────────


def test_cdp_drain_event_barrier_orders_events_and_handles_shutdown() -> None:
    conn = object.__new__(cdp_bridge.CDPBridgeConnection)
    conn._closed = False
    conn._ev_worker_stopped = False
    conn._ev_queue = queue.Queue()

    # Safe no-op when _ev_worker is absent (e.g. unit-test fake bridges).
    conn._drain_event_barrier(timeout=1.0)

    seen: list[str] = []

    def _fake_handle(_sid: Any, method: str, params: dict[str, Any]) -> None:
        time.sleep(0.01)
        seen.append(f"{method}:{params.get('v')}")

    conn._handle_cdp_event = _fake_handle  # type: ignore[method-assign]
    conn._ev_worker = threading.Thread(
        target=conn._event_worker_loop, daemon=True
    )
    conn._ev_worker.start()
    try:
        conn._enqueue_cdp_event("s1", "Runtime.consoleAPICalled", {"v": "first"})
        conn._enqueue_cdp_event("s1", "Runtime.consoleAPICalled", {"v": "second"})
        conn._drain_event_barrier(timeout=2.0)
        assert seen == [
            "Runtime.consoleAPICalled:first",
            "Runtime.consoleAPICalled:second",
        ]
    finally:
        conn._ev_queue.put(None)
        conn._ev_worker.join(timeout=2.0)

    assert conn._ev_worker_stopped is True
    # Subsequent barriers after shutdown return immediately without stalling.
    t0 = time.monotonic()
    conn._drain_event_barrier(timeout=2.0)
    assert time.monotonic() - t0 < 0.5


def test_page_dispatcher_console_ops_drain_connection_events() -> None:
    drained: list[float | None] = []

    class _FakeConn:
        def _drain_event_barrier(self, timeout: float | None = None) -> None:
            drained.append(timeout)

    page = object.__new__(PageDispatcher)
    page.context = types.SimpleNamespace(
        browser=types.SimpleNamespace(conn=_FakeConn())
    )
    page._console_log = [(0, {"page": {"guid": "p1"}, "type": "log", "text": "hi"})]
    page._error_log = []
    page._nav_gen = 0

    res = page.op_console_messages({})
    assert res == {"messages": [{"type": "log", "text": "hi"}]}
    assert len(drained) == 1

    page.op_clear_console_messages({})
    assert page._console_log == []
    assert len(drained) == 2
