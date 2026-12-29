"""Regression unit tests for screenshot masks, download failure wakeup, Chromium install lock, and wait_for_function polling."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import threading
import types
from pathlib import Path

import pytest

from invisible_core.juggler import deadline as deadline_mod
from invisible_playwright._cdp import engine as cdp_engine
from invisible_playwright._juggler import server as juggler_server


# ---------------------------------------------------------------------------
# #1: screenshot(mask=..., mask_color=...) unit checks
# ---------------------------------------------------------------------------


def test_op_screenshot_applies_and_removes_masks_even_when_screenshot_fails():
    calls: list[tuple[str, tuple]] = []

    class FakeInjected:
        def evaluate(self, frame_id, expr, **_kw):
            calls.append(("evaluate", (frame_id, expr)))
            if "fullWidth" in expr:
                return {"x": 10, "y": 20, "width": 800, "height": 600, "fullWidth": 800, "fullHeight": 600}
            return {"x": 10, "y": 20}

        def query_selector_all(self, frame_id, selector):
            calls.append(("query_selector_all", (frame_id, selector)))
            return ["obj-1"]

        def bounding_box(self, frame_id, oid):
            calls.append(("bounding_box", (frame_id, oid)))
            return {"x": 30, "y": 40, "width": 80, "height": 80}

        def dispose(self, frame_id, oid):
            calls.append(("dispose", (frame_id, oid)))

        def call(self, frame_id, decl, *args):
            calls.append(("call", (frame_id, args)))
            if "appendChild" in decl:
                return True
            return None

    class FakeFrame:
        frame_id = "main-frame"

        def _timeout(self, _params):
            return 30.0

    class FakeServer:
        def object(self, guid):
            assert guid == "frame@1"
            return FakeFrame()

    page = juggler_server.PageDispatcher.__new__(juggler_server.PageDispatcher)
    page._crashed = False
    page.injected = FakeInjected()
    page.frame = FakeFrame()
    page.server = FakeServer()

    def failing_send(method, payload, timeout=None):
        calls.append(("send", (method, payload)))
        raise RuntimeError("boom during capture")

    page.send = failing_send

    with pytest.raises(RuntimeError, match="boom during capture"):
        page.op_screenshot({
            "mask": [{"frame": {"guid": "frame@1"}, "selector": "#secret"}],
            "maskColor": "#00FF00",
        })

    # Overlay was installed with document-shifted coordinates (30+10, 40+20),
    # screenshot ran, and overlay removal ran in finally.
    install_calls = [c for c in calls if c[0] == "call" and len(c[1][1]) == 3]
    remove_calls = [c for c in calls if c[0] == "call" and len(c[1][1]) == 1]
    assert len(install_calls) == 1
    mask_id, color, rects = install_calls[0][1][1]
    assert color == "#00FF00"
    assert rects == [{"x": 40.0, "y": 60.0, "width": 80.0, "height": 80.0}]
    assert len(remove_calls) == 1 and remove_calls[0][1][1] == (mask_id,)


def test_op_screenshot_raises_when_mask_overlay_fails_instead_of_returning_unmasked():
    class FakeInjected:
        def evaluate(self, _fid, _expr, **_kw):
            return {"x": 0, "y": 0}

        def query_selector_all(self, _fid, _sel):
            return ["obj-1"]

        def bounding_box(self, _fid, _oid):
            return {"x": 5, "y": 5, "width": 50, "height": 50}

        def dispose(self, _fid, _oid):
            pass

        def call(self, _fid, _decl, *_args):
            return False  # simulate failed DOM injection

    class FakeFrame:
        frame_id = "main-frame"

        def _timeout(self, _params):
            return 30.0

    class FakeServer:
        def object(self, _guid):
            return FakeFrame()

    page = juggler_server.PageDispatcher.__new__(juggler_server.PageDispatcher)
    page._crashed = False
    page.injected = FakeInjected()
    page.frame = FakeFrame()
    page.server = FakeServer()
    page.send = lambda *a, **k: pytest.fail("Page.screenshot must not run when mask fails")

    with pytest.raises(juggler_server.ProtocolException, match="Failed to apply screenshot mask"):
        page.op_screenshot({
            "clip": {"x": 0, "y": 0, "width": 100, "height": 100},
            "mask": [{"frame": {"guid": "frame@1"}, "selector": "#secret"}],
        })


# ---------------------------------------------------------------------------
# #3: ArtifactDispatcher download.failure() wakeup on context close
# ---------------------------------------------------------------------------


def _make_artifact(uuid: str = "dl-1"):
    artifacts: dict = {}
    browser = types.SimpleNamespace(_artifacts=artifacts)
    parent = types.SimpleNamespace(browser=browser, _children=[])
    server = types.SimpleNamespace(
        register=lambda obj: None,
        emit_create=lambda obj: None,
    )
    art = juggler_server.ArtifactDispatcher.__new__(juggler_server.ArtifactDispatcher)
    art.uuid = uuid
    art.path = "/tmp/fake-download"
    art.finished = threading.Event()
    art.error = None
    art.parent = parent
    art.disposed = False
    artifacts[uuid] = art
    return art, artifacts


def test_download_failure_wakes_immediately_when_context_releases_artifact():
    from invisible_core.juggler.connection import TargetClosedError

    art, artifacts = _make_artifact("dl-close-first")
    results: list = []
    errors: list = []
    entered = threading.Event()

    def waiter():
        entered.set()
        try:
            results.append(art.op_failure({}))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    art.released()
    art.disposed = True
    t.join(timeout=2.0)

    assert not t.is_alive(), "op_failure() stayed blocked after artifact was released"
    assert results == [{"error": "canceled"}] or (
        len(errors) == 1 and isinstance(errors[0], TargetClosedError)
    )
    assert "dl-close-first" not in artifacts
    with pytest.raises(TargetClosedError):
        art.op_failure({})

    # A late duplicate callback does not overwrite or crash.
    art.report_finished("late-error")
    assert art.error == "canceled"


def test_download_failure_preserves_result_when_finished_before_release_and_ignores_duplicates():
    from invisible_core.juggler.connection import TargetClosedError

    art, _ = _make_artifact("dl-finish-first")
    art.report_finished("disk-full")
    art.report_finished("ignored-second")
    assert art.op_failure({}) == {"error": "disk-full"}
    art.disposed = True
    art.released()
    assert art.error == "disk-full"
    with pytest.raises(TargetClosedError):
        art.op_failure({})

    ok_art, _ = _make_artifact("dl-ok-first")
    ok_art.report_finished(None)
    assert ok_art.op_failure({}) == {"error": None}
    ok_art.disposed = True
    ok_art.released()
    assert ok_art.error is None
    with pytest.raises(TargetClosedError):
        ok_art.op_failure({})


# ---------------------------------------------------------------------------
# #6: op_wait_for_function polling interval & deadline enforcement (fake clock)
# ---------------------------------------------------------------------------


def _run_wait_with_fake_clock(monkeypatch, *, truthy_on_turn: int, timeout_ms: float, polling_ms=None):
    now = [0.0]
    sleeps: list[float] = []
    turns = [0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(deadline_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(juggler_server.time, "sleep", fake_sleep)

    class FakePredicate:
        released = False

        def __init__(self, *_a, **_kw):
            pass

        def turn(self):
            turns[0] += 1
            if turns[0] >= truthy_on_turn:
                return {"objectId": "obj-ok"}
            return None

        def release(self):
            self.released = True

    monkeypatch.setattr(juggler_server, "_Predicate", FakePredicate)

    frame = juggler_server.FrameDispatcher.__new__(juggler_server.FrameDispatcher)
    frame.page = types.SimpleNamespace(injected=object())
    frame.frame_id = "f1"
    frame._timeout = lambda p: (p.get("timeout", 30000) / 1000.0) if p.get("timeout") != 0 else None
    frame._handle_from_caller = lambda _r: types.SimpleNamespace(channel={"guid": "h@1"})
    frame.server = types.SimpleNamespace(object=lambda _g: None)

    params = {"expression": "() => window.__ready", "timeout": timeout_ms}
    if polling_ms is not None:
        params["pollingInterval"] = polling_ms

    try:
        out = frame.op_wait_for_function(params)
        return "ok", out, turns[0], sleeps, now[0]
    except TimeoutError:
        return "timeout", None, turns[0], sleeps, now[0]


def test_wait_for_function_respects_numeric_polling_and_never_evaluates_past_deadline(monkeypatch):
    # Predicate becomes truthy on 2nd call, but polling=1000ms exceeds timeout=175ms:
    # must time out after 1 evaluation, never calling a 2nd time at 50ms.
    status, _out, turns, sleeps, elapsed = _run_wait_with_fake_clock(
        monkeypatch, truthy_on_turn=2, timeout_ms=175, polling_ms=1000
    )
    assert status == "timeout"
    assert turns == 1
    assert pytest.approx(elapsed, abs=1e-6) == 0.175
    assert sleeps == [pytest.approx(0.175, abs=1e-6)]

    # Default polling (50ms) with timeout=25ms: must time out after 1 evaluation at 25ms.
    status2, _out2, turns2, sleeps2, elapsed2 = _run_wait_with_fake_clock(
        monkeypatch, truthy_on_turn=2, timeout_ms=25, polling_ms=None
    )
    assert status2 == "timeout"
    assert turns2 == 1
    assert pytest.approx(elapsed2, abs=1e-6) == 0.025

    # Predicate truthy on 3rd call with polling=200ms and timeout=1000ms: succeeds on turn 3 at 400ms.
    status3, out3, turns3, sleeps3, elapsed3 = _run_wait_with_fake_clock(
        monkeypatch, truthy_on_turn=3, timeout_ms=1000, polling_ms=200
    )
    assert status3 == "ok" and out3 == {"handle": {"guid": "h@1"}}
    assert turns3 == 3
    assert sleeps3 == [pytest.approx(0.2), pytest.approx(0.2)]
    assert pytest.approx(elapsed3, abs=1e-6) == 0.4


def test_wait_for_function_rejects_negative_polling():
    frame = juggler_server.FrameDispatcher.__new__(juggler_server.FrameDispatcher)
    frame.page = types.SimpleNamespace(injected=object())
    frame.frame_id = "f1"
    frame._timeout = lambda _p: 5.0
    with pytest.raises(juggler_server.ProtocolException, match="non-positive"):
        frame.op_wait_for_function({"expression": "() => true", "pollingInterval": -10})


# ---------------------------------------------------------------------------
# #5: _cdp/engine.py concurrent Chromium install lock & rollback
# ---------------------------------------------------------------------------


def _build_chromium_archive(tmp_path: Path) -> tuple[bytes, str, str, int]:
    staging = tmp_path / "cr_pkg"
    staging.mkdir()
    exe = staging / "chrome"
    body = b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\nexit 0\n"
    exe.write_bytes(body)
    exe.chmod(0o755)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(exe, arcname="chrome")
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest(), hashlib.sha256(body).hexdigest(), len(body)


def test_cdp_engine_concurrent_install_lock_and_rollback(tmp_path: Path, monkeypatch):
    import platform

    archive_bytes, expected_sha, binary_sha, binary_size = _build_chromium_archive(tmp_path)
    cache_dir = tmp_path / "cr-cache"
    monkeypatch.setenv("INVISIBLE_CHROMIUM_CACHE_DIR", str(cache_dir))

    sys_key = f"{platform.system().lower()}-{platform.machine().lower()}"
    if sys_key == "linux-amd64":
        sys_key = "linux-x86_64"

    seal_path = tmp_path / "seal.json"
    seal_path.write_text(
        json.dumps({
            "schema": 2,
            "tag": "chromium-lock-test-r1",
            "version": "159.0.8154.58",
            "assets": {
                sys_key: {
                    "url": "https://example.invalid/chrome.tar.gz",
                    "sha256": expected_sha,
                    "size_bytes": len(archive_bytes),
                    "binary_sha256": binary_sha,
                    "binary_size": binary_size,
                    "entry_rel": "chrome",
                }
            },
        }),
        encoding="utf-8",
    )

    downloads = {"count": 0}

    def fake_download(_url: str, dest: Path) -> None:
        downloads["count"] += 1
        dest.write_bytes(archive_bytes)

    monkeypatch.setattr(cdp_engine, "_download_public_release_archive", fake_download)

    barrier = threading.Barrier(2)
    results: list[Path] = []
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait(timeout=5.0)
            results.append(cdp_engine.ensure_chromium_binary(seal_path=seal_path))
        except BaseException as exc:
            errors.append(exc)

    ts = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=15.0)

    assert not errors and len(results) == 2 and results[0] == results[1]
    assert downloads["count"] == 1

    # Re-extracting onto an already verified tree keeps winner intact.
    dest_dir = cache_dir / "chromium-lock-test-r1"
    sentinel = dest_dir / ".winner-kept"
    sentinel.write_text("yes", encoding="utf-8")
    tmp_arc = tmp_path / "arc.tar.gz"
    tmp_arc.write_bytes(archive_bytes)
    cdp_engine._extract_verified_archive(
        tmp_arc,
        expected_sha256=expected_sha,
        expected_size=len(archive_bytes),
        dest_dir=dest_dir,
    )
    assert sentinel.exists()

    # Failed swap over a broken destination restores the prior directory.
    broken = tmp_path / "broken_cr"
    broken.mkdir()
    prior = broken / "prior.txt"
    prior.write_text("saved", encoding="utf-8")
    real_replace = os.replace

    def fail_swap(src, dst, *a, **kw):
        if Path(src).name.startswith(".broken_cr-extract-") and Path(dst) == broken:
            raise OSError(13, "Simulated swap error")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(cdp_engine.os, "replace", fail_swap)
    with pytest.raises(OSError):
        cdp_engine._extract_verified_archive(
            tmp_arc,
            expected_sha256=expected_sha,
            expected_size=len(archive_bytes),
            dest_dir=broken,
        )
    assert prior.exists() and prior.read_text(encoding="utf-8") == "saved"
