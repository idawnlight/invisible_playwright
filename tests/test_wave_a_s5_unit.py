"""Unit tests for Track 1 / Slice S5 changes in `invisible_playwright`.

Covers all 7 S5 items offline without launching a browser:
1. `BrowserDispatcher._handle_detach` announces close before calling
   `conn.fail_session_pending`, dispatcher translation of `"did not handle mouse
   event"` on closed pages, and `_cdp/bridge.py` `_read_mouse_landing`
   distinguishing page close from COOP process swap;
2. `Pointer.approach` offscreen scroll-first, overflow-clipped scroll-first, and
   preserving chosen off-centre `override` when `_walk_onto` raises `_PROBE_ERRORS`;
4. `_cdp/bridge.py` `Page.getContentQuads` `box="border"` vs `box="padding"`
   (single-box `DOM.getBoxModel`, OOPIF affine transform, multi-quad inline
   adjustment) and `Pointer` padding-box offsets (`_choose_landing` + `_still_lands`);
5. `FrameDispatcher.op_drag_and_drop` child frame `enter_frames`, `sourcePosition` /
   `targetPosition`, and `Pointer.drag` humanize seeding/offsets/hand sync;
6. `Pointer._scroll_plan` & `_split_axis` whole-integer wheel notches >= 1 summing
   exactly to requested deltas;
7. `cli.py` `_cmd_fetch` GeoIP prefetch (Firefox & Chromium branches, ordering
   before last stdout line, non-fatal warning on failure) & `chromium_cache_root()`
   unwritable `$HOME` fallback respecting explicit overrides.
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from invisible_core.juggler.connection import ProtocolError, TargetClosedError
from invisible_playwright import _cursor, cli
from invisible_playwright._cdp import bridge as cdp_bridge_mod
from invisible_playwright._cdp import engine as cdp_engine
from invisible_playwright._juggler import pointer as pointer_mod
from invisible_playwright._juggler.pointer import Pointer, _split_axis
from invisible_playwright._juggler.server import (
    BrowserDispatcher,
    FrameDispatcher,
    PageDispatcher,
)
from _pointer_fakes import VirtualClock, make_pointer, use_clock

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_warnings():
    _cursor._reset_warnings()
    yield
    _cursor._reset_warnings()


# ── Item 1: _handle_detach, mouse-event translation, CDP _read_mouse_landing ──

def test_handle_detach_announces_close_before_failing_session_pending() -> None:
    order: List[str] = []

    class _Conn:
        def fail_session_pending(self, sid: str) -> int:
            order.append(f"fail:{sid}")
            return 1

    class _Page:
        session = "S-popup"
        target_id = "T-popup"

        def announce_closed(self) -> None:
            order.append("announce_closed")

    browser = BrowserDispatcher.__new__(BrowserDispatcher)
    browser.conn = _Conn()
    browser._targets_lock = threading.Lock()
    browser._internal_targets = set()
    browser._gone_openers = {}
    browser._adoptions = {}
    browser._page_targets = {"T-popup": _Page()}
    browser._sessions_ready = threading.Condition()
    browser._sessions = {"T-popup": "S-popup"}

    browser._handle_detach("T-popup", "S-popup")
    assert order == ["announce_closed", "fail:S-popup"]


def test_frame_and_page_dispatchers_translate_detached_mouse_timeout() -> None:
    page = PageDispatcher.__new__(PageDispatcher)
    page._crashed = False
    page._announced_closed = True
    page.disposed = True
    page.METHODS = {"click": "op_fake"}
    page.op_fake = lambda params: (_ for _ in ()).throw(
        ProtocolError("Page.dispatchMouseEvent: the page did not handle mouse event 6 within 5 s")
    )

    with pytest.raises(TargetClosedError, match="closed"):
        page.call("click", {})

    frame = FrameDispatcher.__new__(FrameDispatcher)
    frame.page = page
    frame.METHODS = {"click": "op_fake"}
    frame.op_fake = page.op_fake

    with pytest.raises(TargetClosedError, match="closed"):
        frame.call("click", {})


def test_cdp_read_mouse_landing_raises_on_closed_page_but_ignores_coop_swap() -> None:
    bridge = cdp_bridge_mod.CDPBridgeConnection.__new__(cdp_bridge_mod.CDPBridgeConnection)
    bridge._lock = threading.RLock()
    bridge._closed = False
    state = cdp_bridge_mod._PageSessionState(
        session_id="page-1",
        target_id="t-1",
        cdp_session_id="cdp-1",
        context_id="ctx-1",
        main_frame_id="f-main",
    )

    # 1. Target already detached (`session_id` removed from `_pages`) -> TargetClosedError.
    bridge._pages = {}
    with pytest.raises(TargetClosedError, match="closed"):
        bridge._read_mouse_landing(state, None)

    # 2. Target detaches mid-Runtime.evaluate -> TargetClosedError.
    class _RawClosed:
        def send(self, method: str, params: Any, session: str, timeout: float):
            bridge._pages.pop("page-1", None)
            raise TargetClosedError("Target closed")

    bridge._pages = {"page-1": state}
    bridge._raw = _RawClosed()
    armed = ("cdp-1", 1, "f-main", None, 1, "mouseup", 0)
    with pytest.raises(TargetClosedError, match="closed"):
        bridge._read_mouse_landing(state, armed)

    # 3. COOP process swap: old session raises TargetClosedError, but `page-1` stays in `_pages` -> None.
    class _RawCoopSwap:
        def send(self, method: str, params: Any, session: str, timeout: float):
            raise TargetClosedError("old swapped session detached")

    bridge._pages = {"page-1": state}
    bridge._raw = _RawCoopSwap()
    assert bridge._read_mouse_landing(state, armed) is None


# ── Item 2: Pointer offscreen scroll-first, clipped scroll-first, fallback ────

def test_pointer_approach_scrolls_offscreen_target_first_and_walks(monkeypatch: pytest.MonkeyPatch) -> None:
    use_clock(monkeypatch, VirtualClock())
    page, pointer = make_pointer(
        seed=101, max_seconds=1.5, width=1280, height=720,
        box={"x": 200.0, "y": 2400.0, "width": 140.0, "height": 50.0},
    )
    scroll_log: List[Any] = []

    def fake_scroll(frame_id: str, handle: str, rect: Any = None) -> None:
        scroll_log.append((frame_id, handle, rect))
        # Simulate browser centering the element into the viewport.
        page.box = {"x": 200.0, "y": 335.0, "width": 140.0, "height": 50.0}

    page.injected.scroll_into_view = fake_scroll
    override = pointer.approach("main", "#far", None)

    assert len(scroll_log) == 1
    assert override is not None
    assert 0.0 < override["x"] < 140.0 and 0.0 < override["y"] < 50.0
    assert (override["x"], override["y"]) != (70.0, 25.0)
    assert len(page.moves) > 1
    # Last move landed near the now-visible box (around y=335..385), NOT y=2400!
    assert 200.0 <= page.moves[-1][0] <= 340.0
    assert 335.0 <= page.moves[-1][1] <= 385.0


def test_pointer_approach_scrolls_overflow_clipped_target_inside_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
    use_clock(monkeypatch, VirtualClock())
    page, pointer = make_pointer(
        seed=102, max_seconds=1.5, width=1280, height=720,
        box={"x": 100.0, "y": 350.0, "width": 120.0, "height": 40.0},
    )
    clipped = [True]
    scrolled: List[str] = []

    page.injected.is_clipped_by_scroll_container = lambda f, h, r=None: clipped[0]

    def fake_scroll(frame_id: str, handle: str, rect: Any = None) -> None:
        scrolled.append(handle)
        clipped[0] = False
        page.box = {"x": 100.0, "y": 140.0, "width": 120.0, "height": 40.0}

    page.injected.scroll_into_view = fake_scroll
    override = pointer.approach("main", "#in-panel", None)

    assert scrolled == ["el"]
    assert override is not None
    assert len(page.moves) > 1
    assert 140.0 <= page.moves[-1][1] <= 180.0


def test_pointer_approach_keeps_chosen_override_when_walk_onto_raises_probe_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_clock(monkeypatch, VirtualClock())
    page, pointer = make_pointer(seed=103, max_seconds=1.5)

    def broken_walk(_aim: Any) -> None:
        raise ProtocolError("transient dispatch error")

    monkeypatch.setattr(pointer, "_walk_onto", broken_walk)
    with pytest.warns(RuntimeWarning, match="approach raised"):
        override = pointer.approach("main", "#btn", None)

    assert override is not None, "fallback dropped off-centre landing back to geometric centre"
    assert (override["x"], override["y"]) != (50.0, 20.0)


# ── Item 4: CDP Page.getContentQuads box=border/padding & Pointer padding box ──

def test_cdp_get_content_quads_supports_border_and_padding_boxes_and_oopif() -> None:
    class _Raw:
        def __init__(self, *, multi_inline: bool = False, fail_bm: bool = False) -> None:
            self.multi_inline = multi_inline
            self.fail_bm = fail_bm

        def send(self, method: str, params: Any, session: str, timeout: Any = None) -> Dict[str, Any]:
            if method == "DOM.getContentQuads":
                if self.multi_inline:
                    return {"quads": [[10, 20, 50, 20, 50, 35, 10, 35], [0, 36, 40, 36, 40, 51, 0, 51]]}
                return {"quads": [[50, 100, 220, 100, 220, 230, 50, 230]]}
            if method == "DOM.getBoxModel":
                if self.fail_bm:
                    raise ProtocolError("no box model")
                if self.multi_inline:
                    return {"model": {
                        "content": [10, 20, 50, 20, 50, 51, 10, 51],
                        "padding": [7, 17, 53, 17, 53, 54, 7, 54],
                        "border": [3, 13, 57, 13, 57, 58, 3, 58],
                    }}
                return {"model": {
                    "content": [85, 135, 185, 135, 185, 195, 85, 195],
                    "padding": [70, 120, 200, 120, 200, 210, 70, 210],
                    "border": [50, 100, 220, 100, 220, 230, 50, 230],
                }}
            return {}

    def _make_bridge(raw: Any, *, oopif: bool = False) -> tuple[Any, str]:
        bridge = cdp_bridge_mod.CDPBridgeConnection.__new__(cdp_bridge_mod.CDPBridgeConnection)
        bridge._lock = threading.RLock()
        bridge._closed = False
        bridge._raw = raw
        state = cdp_bridge_mod._PageSessionState(
            session_id="page-1",
            target_id="t-1",
            cdp_session_id="cdp-main",
            context_id="ctx-1",
            main_frame_id="f-main",
        )
        if oopif:
            state.obj_sessions["obj-1"] = "cdp-oopif"
            state.session_root_frame["cdp-oopif"] = "f-child"
            orig_send = bridge._send_page_command

            def fake_page_cmd(sid: str, method: str, params: Dict[str, Any], timeout: Any = None):
                if method == "Page.getFrameOrigin":
                    return {"x": 100.0, "y": 50.0, "ex": {"x": 2.0, "y": 0.0}, "ey": {"x": 0.0, "y": 2.0}}
                return orig_send(sid, method, params, timeout=timeout)

            bridge._send_page_command = fake_page_cmd  # type: ignore[method-assign]
        bridge._pages = {"page-1": state}
        return bridge, "page-1"

    # Single box: default/border vs padding.
    b1, sid = _make_bridge(_Raw())
    q_border = b1._send_page_command(sid, "Page.getContentQuads", {"frameId": "f-main", "objectId": "obj-1"}, timeout=5.0)["quads"][0]
    q_padding = b1._send_page_command(sid, "Page.getContentQuads", {"frameId": "f-main", "objectId": "obj-1", "box": "padding"}, timeout=5.0)["quads"][0]
    assert q_border["p1"] == {"x": 50.0, "y": 100.0}
    assert q_border["p3"] == {"x": 220.0, "y": 230.0}
    assert q_padding["p1"] == {"x": 70.0, "y": 120.0}
    assert q_padding["p3"] == {"x": 200.0, "y": 210.0}

    # OOPIF affine transform (origin=(100, 50), scale=2x).
    b2, sid = _make_bridge(_Raw(), oopif=True)
    q_oop_pad = b2._send_page_command(sid, "Page.getContentQuads", {"frameId": "f-child", "objectId": "obj-1", "box": "padding"}, timeout=5.0)["quads"][0]
    assert q_oop_pad["p1"] == {"x": 100.0 + 70.0 * 2.0, "y": 50.0 + 120.0 * 2.0}

    # Multi-line inline element preserves both quads and adjusts outward by padding/border.
    b3, sid = _make_bridge(_Raw(multi_inline=True))
    inline_pad = b3._send_page_command(sid, "Page.getContentQuads", {"frameId": "f-main", "objectId": "obj-1", "box": "padding"}, timeout=5.0)["quads"]
    assert len(inline_pad) == 2
    assert inline_pad[0]["p1"] == {"x": 7.0, "y": 17.0}
    assert inline_pad[1]["p3"] == {"x": 43.0, "y": 54.0}

    # Clean fallback to DOM.getContentQuads when DOM.getBoxModel fails.
    b4, sid = _make_bridge(_Raw(fail_bm=True))
    q_fb = b4._send_page_command(sid, "Page.getContentQuads", {"frameId": "f-main", "objectId": "obj-1", "box": "padding"}, timeout=5.0)["quads"][0]
    assert q_fb["p1"] == {"x": 50.0, "y": 100.0}


def test_pointer_choose_landing_and_still_lands_use_padding_box_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    use_clock(monkeypatch, VirtualClock())
    page, pointer = make_pointer(
        seed=55, max_seconds=1.5,
        box={"x": 50.0, "y": 100.0, "width": 170.0, "height": 130.0},
    )
    # 20px border -> padding box top-left is (70, 120).
    page.injected.padding_box_origin = lambda f, h: (70.0, 120.0)

    # Explicit position={x: 5, y: 5} aims at (75, 125) = (border.left + 25, border.top + 25).
    aim_explicit = pointer._choose_landing("main", "#box", {"x": 5.0, "y": 5.0})
    assert aim_explicit is not None
    assert aim_explicit.landing == (75.0, 125.0)
    assert aim_explicit.override is None

    # Implicit off-centre landing computes override relative to padding origin (70, 120),
    # and _still_lands reconstructs the exact same main-frame coordinate.
    aim_auto = pointer._choose_landing("main", "#box", None)
    assert aim_auto is not None and aim_auto.override is not None
    assert 70.0 + aim_auto.override["x"] == pytest.approx(aim_auto.landing[0])
    assert 120.0 + aim_auto.override["y"] == pytest.approx(aim_auto.landing[1])
    page.hit_asked.clear()
    assert pointer._still_lands("main", "#box", None, aim_auto.override) is True
    assert page.hit_asked[-1][2] == pytest.approx(aim_auto.landing)


# ── Item 5: FrameDispatcher.op_drag_and_drop + Pointer.drag ──────────────────

def test_op_drag_and_drop_resolves_frames_positions_and_humanizes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    use_clock(monkeypatch, clock)

    boxes = {
        "#src": {"x": 100.0, "y": 120.0, "width": 120.0, "height": 60.0},
        "#dst": {"x": 500.0, "y": 320.0, "width": 120.0, "height": 60.0},
    }
    recorded: List[Dict[str, Any]] = []

    class _Actions:
        def __init__(self) -> None:
            self.position = (0.0, 0.0)

        def hit_target(self, f: str, el: str, pt: tuple) -> str:
            return "done"

        def drag_and_drop(self, src: str, dst: str, **kw: Any) -> Any:
            recorded.append({
                "src": src, "dst": dst,
                "start_pos_before_drag": self.position,
                **kw,
            })
            self.position = (560.0, 350.0)
            return self.position

    class _Inj:
        def query_selector(self, f: str, sel: str, strict: bool = False) -> Optional[str]:
            return sel if sel in boxes else None

        def bounding_box(self, f: str, el: str) -> Optional[Dict[str, float]]:
            return dict(boxes[el]) if el in boxes else None

        def padding_box_origin(self, f: str, el: str) -> tuple[float, float]:
            b = boxes[el]
            return (b["x"] + 10.0, b["y"] + 10.0)

        def dispose(self, f: str, el: str) -> None:
            pass

    actions = _Actions()
    inj = _Inj()
    pointer = Pointer(actions, inj, 0, 4242, 1.5, lambda: {"width": 1280, "height": 720}, draws=True)
    page = SimpleNamespace(pointer=pointer, actions=actions)

    frame = FrameDispatcher.__new__(FrameDispatcher)
    frame.page = page
    frame.frame_id = "f-main"
    frame.enter_frames = lambda sel: (
        ("f-child", sel.split(">>", 1)[1].strip()) if ">>" in sel else ("f-main", sel)
    )

    clock.t = 12.5
    # 1. Humanized drag without explicit positions: seeds non-zero start, picks off-centre offsets, updates hand.
    frame.op_drag_and_drop({"source": "#f >> #src", "target": "#f >> #dst"})
    assert len(recorded) == 1
    r = recorded[0]
    assert r["source_frame_id"] == "f-child" and r["src"] == "#src"
    assert r["target_frame_id"] == "f-child" and r["dst"] == "#dst"
    assert r["start_pos_before_drag"] != (0.0, 0.0), "fresh page drag departed from (0, 0)"
    assert r["source_position"] is not None and r["target_position"] is not None
    assert (pointer.hand.x, pointer.hand.y) == (560.0, 350.0)
    assert pointer.hand.synced == (560.0, 350.0)
    assert pointer.hand.last_event_at == 12.5

    # 2. Explicit sourcePosition / targetPosition are honoured verbatim.
    recorded.clear()
    frame.op_drag_and_drop({
        "source": "#src",
        "target": "#dst",
        "sourcePosition": {"x": 5, "y": 6},
        "targetPosition": {"x": 7, "y": 8},
    })
    assert recorded[0]["source_position"] == {"x": 5, "y": 6}
    assert recorded[0]["target_position"] == {"x": 7, "y": 8}


# ── Item 6: mouse.wheel whole notches >= 1 ───────────────────────────────────

@pytest.mark.parametrize("delta,shares", [
    (0.0, [1.0, 1.0, 1.0]),
    (120.0, [0.55, 0.45]),
    (150.0, [0.52, 0.48]),
    (900.0, [0.9, 1.1, 1.0, 0.95, 1.15, 0.95, 1.05, 1.0, 0.9]),
    (-420.0, [1.09, 1.00, 1.04, 1.05]),
    (30.0, [1.09, 1.00, 1.04, 1.05]),
    (2.0, [0.2, 0.3, 0.5, 0.1, 0.4]),
    (-1.0, [0.3, 0.7, 0.5]),
    (5.0, [1.0, 1.0, 1.0, 1.0, 1.0]),
])
def test_split_axis_exact_sums_and_whole_notches_ge_1(delta: float, shares: List[float]) -> None:
    out = _split_axis(delta, shares)
    assert len(out) == len(shares)
    assert sum(out) == delta
    for v in out:
        assert v == int(v), f"non-integer notch {v!r} for delta={delta}"
        if v != 0.0:
            assert abs(v) >= 1.0, f"sub-1 notch {v!r} for delta={delta}"
            assert (v > 0) == (delta > 0)


def test_scroll_plan_caps_ticks_and_never_emits_sub_1_notches(monkeypatch: pytest.MonkeyPatch) -> None:
    use_clock(monkeypatch, VirtualClock())
    for seed in (7, 42, 31337):
        _, pointer = make_pointer(seed=seed, max_seconds=1.5)
        # Tiny deltas with max_axis < 2 return empty plan (caller emits single notch).
        assert pointer._scroll_plan(0.5, 0.5) == []
        assert pointer._scroll_plan(1.0, 1.0) == []

        for dx, dy in [(0.0, 120.0), (0.0, 300.0), (0.0, 900.0), (2.0, 500.0), (30.0, -420.0), (-3.0, 260.0)]:
            steps = pointer._scroll_plan(dx, dy)
            wheels = [s for s in steps if s.kind == "wheel"]
            if not wheels:
                continue
            assert sum(w.dx for w in wheels) == dx
            assert sum(w.dy for w in wheels) == dy
            for w in wheels:
                assert w.dx == int(w.dx) and w.dy == int(w.dy)
                if w.dx != 0.0:
                    assert abs(w.dx) >= 1.0
                if w.dy != 0.0:
                    assert abs(w.dy) >= 1.0


# ── Item 7: cli.py fetch GeoIP prefetch & chromium_cache_root fallback ───────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_cli_fetch_prefetches_geoip_before_printing_path(
    backend: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    events: List[str] = []
    fake_bin = tmp_path / ("chrome" if backend == "chromium" else "firefox")
    fake_bin.write_bytes(b"bin")

    monkeypatch.setattr("invisible_playwright._session.resolve_backend", lambda _b: backend)
    if backend == "chromium":
        monkeypatch.setattr("invisible_playwright._cdp.engine.ensure_chromium_binary", lambda: (events.append("engine"), fake_bin)[1])
    else:
        monkeypatch.setattr("invisible_core.download.iter_cached_engines", lambda: [])
        monkeypatch.setattr(cli, "ensure_binary", lambda: (events.append("engine"), fake_bin)[1])
        monkeypatch.setattr(cli, "update_security_state", lambda **kw: (events.append("security"), (None, False))[1])

    def fake_geoip() -> pathlib.Path:
        events.append("geoip")
        assert capsys.readouterr().out == "", "engine path printed before GeoIP prefetch"
        return tmp_path / "country.mmdb"

    monkeypatch.setattr(cli, "ensure_geoip_mmdb", fake_geoip)

    rc = cli.main(["fetch"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "geoip" in events and events.index("engine") < events.index("geoip")
    assert captured.out.strip().splitlines()[-1] == str(fake_bin)


def test_cli_fetch_geoip_failure_is_non_fatal_warning(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bin = tmp_path / "chrome"
    fake_bin.write_bytes(b"bin")
    monkeypatch.setattr("invisible_playwright._session.resolve_backend", lambda _b: "chromium")
    monkeypatch.setattr("invisible_playwright._cdp.engine.ensure_chromium_binary", lambda: fake_bin)
    monkeypatch.setattr(cli, "ensure_geoip_mmdb", lambda: (_ for _ in ()).throw(RuntimeError("offline")))

    rc = cli.main(["fetch"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "warning:" in captured.err and "GeoIP" in captured.err and "offline" in captured.err
    assert captured.out.strip().splitlines()[-1] == str(fake_bin)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="requires non-root POSIX permissions")
def test_chromium_cache_root_unwritable_home_fallback_and_explicit_overrides(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    ro_override = tmp_path / "ro_override"
    ro_override.mkdir()
    ro_override.chmod(0o555)
    isolated_tmp = tmp_path / "isolated_tmp"
    isolated_tmp.mkdir()
    try:
        monkeypatch.delenv(cdp_engine.CHROMIUM_CACHE_ENV, raising=False)
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(ro_home))
        monkeypatch.setattr(cdp_engine.tempfile, "gettempdir", lambda: str(isolated_tmp))
        expected = isolated_tmp / f"invisible-chromium-{os.getuid()}"
        assert cdp_engine.chromium_cache_root() == expected

        monkeypatch.setenv(cdp_engine.CHROMIUM_CACHE_ENV, str(ro_override))
        assert cdp_engine.chromium_cache_root() == ro_override.resolve()

        monkeypatch.delenv(cdp_engine.CHROMIUM_CACHE_ENV, raising=False)
        monkeypatch.setenv("XDG_CACHE_HOME", str(ro_override))
        assert cdp_engine.chromium_cache_root() == ro_override / "invisible-chromium"
    finally:
        ro_home.chmod(0o755)
        ro_override.chmod(0o755)
