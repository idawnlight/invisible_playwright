"""Unit tests for Chromium CDP landing verification, document-start bootstrap,
PaintHoldingForIframes launch flags, and Page.getFrameOrigin affine/viewport math.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional

from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._cdp.bridge import (
    CDPBridgeConnection,
    UTILITY_WORLD,
    _LANDING_BOOTSTRAP_JS,
    _PageSessionState,
)


class _FakeRawPipe:
    def __init__(self, handler=None) -> None:
        self.sent: List[tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[tuple[str, Dict[str, Any], Optional[str]]] = []
        self._handler = handler

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        on_result: Any = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = 30.0,
    ) -> Dict[str, Any]:
        p = dict(params or {})
        self.sent.append((method, p, session))
        if self._handler is not None:
            return self._handler(method, p, session)
        return {}


def _make_bridge(raw: _FakeRawPipe) -> tuple[CDPBridgeConnection, _PageSessionState]:
    conn = object.__new__(CDPBridgeConnection)
    conn._raw = raw
    conn._lock = threading.Lock()
    conn._closed = False
    conn._intrinsics_bootstrap = "/* intrinsics */"
    state = _PageSessionState(
        session_id="main-sid",
        target_id="main-fid",
        context_id="ctx@1",
        main_frame_id="main-fid",
    )
    state.frame_sessions["main-fid"] = "main-sid"
    state.utility_contexts["main-fid"] = "10"
    conn._pages = {"main-sid": state}
    return conn, state


def test_ensure_utility_world_script_installs_landing_bootstrap_at_document_start() -> None:
    raw = _FakeRawPipe()
    conn, state = _make_bridge(raw)

    conn._ensure_utility_world_script(state, "main-sid", use_post=True)
    conn._ensure_utility_world_script(state, "oopif-sid", use_post=False)

    assert raw.posted[0] == (
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": _LANDING_BOOTSTRAP_JS, "worldName": UTILITY_WORLD},
        "main-sid",
    )
    assert raw.sent[0] == (
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": _LANDING_BOOTSTRAP_JS, "worldName": UTILITY_WORLD},
        "oopif-sid",
    )


def test_arm_mouse_landing_fast_path_and_lazy_fallback() -> None:
    # Fast path: document-start bootstrap already installed -> single callFunctionOn RPC
    def _fast(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        assert method == "Runtime.callFunctionOn"
        return {"result": {"value": 7}}

    raw_fast = _FakeRawPipe(_fast)
    conn_fast, state_fast = _make_bridge(raw_fast)
    armed = conn_fast._arm_mouse_landing(
        state_fast, "mousedown", {"frameId": "main-fid", "objectId": "obj-1"}
    )
    assert armed is not None
    assert len(raw_fast.sent) == 1
    assert armed[4] % 1000000 == 7
    assert armed[5] == "mousedown"

    # Lazy fallback: pre-existing document returned 0 -> injects bootstrap and retries arm
    calls = {"arm": 0}

    def _lazy(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        if method == "Runtime.callFunctionOn":
            calls["arm"] += 1
            return {"result": {"value": 0 if calls["arm"] == 1 else 3}}
        if method == "Runtime.evaluate":
            assert params["expression"] == _LANDING_BOOTSTRAP_JS
            return {"result": {"value": True}}
        return {}

    raw_lazy = _FakeRawPipe(_lazy)
    conn_lazy, state_lazy = _make_bridge(raw_lazy)
    armed2 = conn_lazy._arm_mouse_landing(
        state_lazy, "mousedown", {"frameId": "main-fid", "objectId": "obj-1"}
    )
    assert armed2 is not None
    assert [m for m, _, _ in raw_lazy.sent] == [
        "Runtime.callFunctionOn",
        "Runtime.evaluate",
        "Runtime.callFunctionOn",
    ]
    assert armed2[4] % 1000000 == 3


def test_read_mouse_landing_appends_main_frame_attribution_only_on_subframe_miss() -> None:
    def _handler(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        expr = params.get("expression", "")
        if "read(1)" in expr:
            return {
                "result": {
                    "value": {
                        "landed": False,
                        "on": "no mousedown has reached this document since the landing was armed (no pointerdown either)",
                    }
                }
            }
        if "recent(" in expr:
            assert session == "main-sid"
            return {
                "result": {
                    "value": {"seen": True, "on": "div#backdrop", "dp": False}
                }
            }
        return {}

    raw = _FakeRawPipe(_handler)
    conn, state = _make_bridge(raw)
    state.frame_sessions["child-fid"] = "child-sid"
    state.utility_contexts["child-fid"] = "child-sid:22"
    verdict = conn._read_mouse_landing(
        state, ("child-sid", 22, "child-fid", None, 1, "mousedown", 1700000000000)
    )
    assert verdict == {
        "landed": False,
        "on": (
            "no mousedown has reached this document since the landing was armed "
            "(no pointerdown either) [main frame: mousedown on div#backdrop]"
        ),
    }


def test_get_frame_origin_uses_viewport_box_model_and_composes_nested_affine() -> None:
    # Main -> scaled OOPIF outer (1.2x at 578, 218) -> nested OOPIF inner (at 22, 102 in outer)
    def _handler(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        if method == "DOM.getFrameOwner":
            fid = params["frameId"]
            if fid == "outer-fid" and session == "main-sid":
                return {"backendNodeId": 101}
            if fid == "inner-fid" and session == "outer-sid":
                return {"backendNodeId": 202}
            raise cdp_bridge.juggler_conn.ProtocolError("not owner")
        if method == "DOM.getBoxModel":
            if params["backendNodeId"] == 101:
                return {"model": {"content": [578, 218, 1010, 218, 1010, 650, 578, 650]}}
            if params["backendNodeId"] == 202:
                return {"model": {"content": [22, 102, 302, 102, 302, 382, 22, 382]}}
        if method == "Runtime.evaluate":
            # Must NEVER evaluate window.scrollX/scrollY on owner frame
            assert "scrollX" not in params["expression"]
            if session == "outer-sid":
                return {"result": {"value": {"w": 360, "h": 360}}}
            if session == "inner-sid":
                return {"result": {"value": {"w": 280, "h": 280}}}
        return {}

    raw = _FakeRawPipe(_handler)
    conn, state = _make_bridge(raw)
    state.child_sessions.update({"outer-sid", "inner-sid"})
    state.session_root_frame["outer-sid"] = "outer-fid"
    state.session_root_frame["inner-sid"] = "inner-fid"
    state.frame_sessions["outer-fid"] = "outer-sid"
    state.frame_sessions["inner-fid"] = "inner-sid"
    state.utility_contexts["outer-fid"] = "outer-sid:3"
    state.utility_contexts["inner-fid"] = "inner-sid:4"

    orig = conn._send_page_command(
        "main-sid", "Page.getFrameOrigin", {"frameId": "inner-fid"}, timeout=5.0
    )
    assert abs(orig["x"] - 604.4) < 1e-6
    assert abs(orig["y"] - 340.4) < 1e-6
    assert abs(orig["ex"]["x"] - 1.2) < 1e-6
    assert abs(orig["ex"]["y"] - 0.0) < 1e-6
    assert abs(orig["ey"]["x"] - 0.0) < 1e-6
    assert abs(orig["ey"]["y"] - 1.2) < 1e-6


def test_page_screenshot_omits_capture_beyond_viewport_for_in_viewport_clips() -> None:
    def _handler(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        if method == "Runtime.evaluate":
            # Scrolled viewport (120, 450), full innerWidth/innerHeight including scrollbars
            return {"result": {"value": {"sx": 120, "sy": 450, "iw": 1272, "ih": 709}}}
        if method == "Page.captureScreenshot":
            return {"data": "iVBORw=="}
        return {}

    raw = _FakeRawPipe(_handler)
    conn, _state = _make_bridge(raw)

    # 1. Default viewport clip (scrolled, includes 15px scrollbar width) -> False
    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 120, "y": 450, "width": 1272, "height": 709}},
        timeout=5.0,
    )
    # 2. Sub-clip inside scrolled viewport (with sub-pixel float rounding) -> False
    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 119.7, "y": 500.2, "width": 300, "height": 200}},
        timeout=5.0,
    )
    # 3. Full-page clip taller than viewport -> True
    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 0, "y": 0, "width": 1272, "height": 1800}},
        timeout=5.0,
    )
    # 4. Clip above current scroll position -> True
    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 120, "y": 100, "width": 200, "height": 200}},
        timeout=5.0,
    )

    shots = [p for m, p, _ in raw.sent if m == "Page.captureScreenshot"]
    assert [s["captureBeyondViewport"] for s in shots] == [False, False, True, True]


def test_page_screenshot_falls_back_to_layout_metrics_when_utility_ctx_absent() -> None:
    def _handler(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": 800, "clientHeight": 600}}
        if method == "Page.captureScreenshot":
            return {"data": "iVBORw=="}
        return {}

    raw = _FakeRawPipe(_handler)
    conn, state = _make_bridge(raw)
    state.utility_contexts.clear()

    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 10, "y": 10, "width": 400, "height": 300}},
        timeout=5.0,
    )
    conn._send_page_command(
        "main-sid",
        "Page.screenshot",
        {"mimeType": "image/png", "clip": {"x": 0, "y": 0, "width": 800, "height": 1200}},
        timeout=5.0,
    )
    shots = [p for m, p, _ in raw.sent if m == "Page.captureScreenshot"]
    assert [s["captureBeyondViewport"] for s in shots] == [False, True]


def test_beyond_viewport_screenshot_excludes_concurrent_async_mouse_input() -> None:
    shot_entered = threading.Event()
    release_shot = threading.Event()
    order: List[str] = []

    class _ConcurrentFakePipe(_FakeRawPipe):
        def send_async(
            self,
            method: str,
            params: Optional[Dict[str, Any]] = None,
            *,
            session: Optional[str] = None,
            on_done: Any = None,
        ):
            self.sent.append((method, dict(params or {}), session))
            order.append(f"async:{method}")
            if on_done is not None:
                on_done()

            class _Done:
                def wait(self, timeout=30.0):
                    return {}

            return _Done()

    def _handler(method: str, params: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        if method == "Runtime.evaluate":
            return {"result": {"value": {"sx": 0, "sy": 0, "iw": 800, "ih": 600}}}
        if method == "Page.captureScreenshot":
            order.append("shot:start")
            shot_entered.set()
            assert release_shot.wait(timeout=5.0)
            order.append("shot:end")
            return {"data": "iVBORw=="}
        return {}

    raw = _ConcurrentFakePipe(_handler)
    conn, state = _make_bridge(raw)
    conn.delivered = 1

    t_shot = threading.Thread(
        target=lambda: conn._send_page_command(
            "main-sid",
            "Page.screenshot",
            {"mimeType": "image/png", "clip": {"x": 0, "y": 0, "width": 800, "height": 2000}},
            timeout=5.0,
        )
    )
    t_shot.start()
    assert shot_entered.wait(timeout=5.0)

    mouse_done = threading.Event()

    def _send_mouse() -> None:
        conn.send_async(
            "Page.dispatchMouseEvent",
            {"type": "mousedown", "x": 100, "y": 100, "button": 0, "buttons": 1, "clickCount": 1},
            session="main-sid",
        )
        mouse_done.set()

    t_mouse = threading.Thread(target=_send_mouse)
    t_mouse.start()
    # Mouse must stay blocked while captureBeyondViewport=True screenshot holds mutator gate
    assert not mouse_done.wait(timeout=0.05)

    release_shot.set()
    t_shot.join(timeout=5.0)
    t_mouse.join(timeout=5.0)
    assert mouse_done.is_set()
    assert order == ["shot:start", "shot:end", "async:Input.dispatchMouseEvent"]
    assert state.vp_mutating is False
    assert state.vp_readers == 0
