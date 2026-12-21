"""Unit tests for v0.65.1 fixes:
1. Connection.dispatch never deadlocks on reply Result or ErrorDetails ValidationError.
2. _cdp/bridge.py Browser.getCookies normalization & Browser.setCookies top-level browserContextId + partitionKey.
3. _juggler/server.py op_cookies/op_storage_state normalization and required t_string/t_binary None guards.
4. _cdp/bridge.py Page.screenshot abort-and-retry on navigation without starving _vp_mutator, and _clip_needs_beyond_viewport fallback.
5. Cross-origin util_id epoch qualification preventing V8 executionContextId collisions across renderer swaps.
"""
from __future__ import annotations

import asyncio
import collections
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

import pytest

from invisible_core.juggler import connection as juggler_conn
from invisible_core.juggler.injected import InjectedScript, UTILITY_WORLD
from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._cdp.bridge import (
    CDPBridgeConnection,
    _PageSessionState,
    _RawCDPPipe,
    _ScreenshotNavInterrupted,
    _normalize_cdp_cookie,
)
from invisible_playwright._juggler.dispatcher import Server
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher,
    ElementHandleDispatcher,
    FrameDispatcher,
    PageDispatcher,
)
from invisible_playwright._pw._impl import connection as pw_connection
from invisible_playwright._pw._impl.connection import Connection, _Callback
from invisible_playwright._pw._impl.protocol.validator import (
    ValidationError,
    ValidatorContext,
    scheme,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. Connection.dispatch reply validation / error handling never deadlocks
# ---------------------------------------------------------------------------
def test_connection_dispatch_rejects_callback_on_result_validation_error() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        conn = Connection(loop)
        fut: asyncio.Future[Any] = loop.create_future()
        conn._callbacks[1] = _Callback(fut, None, "BrowserContext", "cookies")

        # Missing required `sameSite` triggers ValidationError in NetworkCookie validator.
        conn.dispatch(
            {
                "id": 1,
                "result": {
                    "cookies": [
                        {
                            "name": "plain",
                            "value": "1",
                            "domain": "example.test",
                            "path": "/",
                            "expires": -1,
                            "httpOnly": False,
                            "secure": False,
                        }
                    ]
                },
            }
        )
        assert 1 not in conn._callbacks
        assert fut.done()
        with pytest.raises(ValidationError, match="sameSite"):
            await asyncio.wait_for(fut, timeout=1.0)

    asyncio.run(_run())


def test_connection_dispatch_rejects_callback_on_error_details_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        conn = Connection(loop)
        fut: asyncio.Future[Any] = loop.create_future()
        conn._callbacks[2] = _Callback(fut, None, "Page", "goto")

        def _bad_details_validator(arg: Any, path: str, ctx: Any) -> Any:
            raise ValidationError("bad errorDetails payload")

        monkeypatch.setattr(
            pw_connection,
            "maybe_find_validator",
            lambda _t, _m, kind: _bad_details_validator if kind == "ErrorDetails" else None,
        )

        conn.dispatch(
            {
                "id": 2,
                "error": {"error": {"name": "Error", "message": "boom"}},
                "errorDetails": {"unexpected": True},
            }
        )
        assert 2 not in conn._callbacks
        assert fut.done()
        with pytest.raises(ValidationError, match="bad errorDetails payload"):
            await asyncio.wait_for(fut, timeout=1.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. _cdp/bridge.py Browser.getCookies & Browser.setCookies
# ---------------------------------------------------------------------------
class _FakeRawCDP:
    def __init__(self, handler: Optional[Any] = None) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.aborted_screenshot_sessions: List[Optional[str]] = []
        self._handler = handler

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload, session))
        if self._handler is not None:
            return self._handler(method, payload, session)
        return {}

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        on_result: Any = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))

    def abort_pending_screenshots(self, session_id: Optional[str]) -> int:
        self.aborted_screenshot_sessions.append(session_id)
        return 0


def _make_bridge(raw: Any) -> Tuple[CDPBridgeConnection, _PageSessionState]:
    conn = object.__new__(CDPBridgeConnection)
    juggler_conn.EventListeners.__init__(conn)
    conn._raw = raw
    conn._lock = threading.RLock()
    conn._ctx_cv = threading.Condition()
    conn._contexts = {
        None: cdp_bridge._ContextState(context_id=None, cdp_context_id=None),
        "ctx-1": cdp_bridge._ContextState(context_id="ctx-1", cdp_context_id="cdp-ctx-1"),
    }
    conn._cdp_to_juggler_cid = {"cdp-ctx-1": "ctx-1"}
    conn._disposed_cids = collections.OrderedDict()
    conn._disposed_cdp_cids = collections.OrderedDict()
    conn._closed = False
    conn._intrinsics_ev = "__invpw_intrinsics_test"
    state = _PageSessionState(
        session_id="page-1",
        target_id="target-1",
        context_id="ctx-1",
        main_frame_id="frame-main",
    )
    state.frame_sessions["frame-main"] = "page-1"
    conn._pages = {"page-1": state}
    conn._child_to_page = {}
    return conn, state


def test_cdp_get_cookies_normalizes_samesite_partition_key_and_types() -> None:
    raw_cookies = [
        {
            "name": "plain",
            "value": "1",
            "domain": "example.test",
            "path": "/",
            "expires": None,
            "httpOnly": 0,
            "secure": 1,
            # sameSite omitted completely by Chromium CDP
            "partitionKey": None,
            "size": 6,
            "priority": "Medium",
        },
        {
            "name": "chips",
            "value": "abc",
            "domain": "sub.example.test",
            "path": "/app",
            "expires": 1900000000,
            "httpOnly": True,
            "secure": True,
            "sameSite": "None",
            "partitionKey": {
                "topLevelSite": "https://top.example.test",
                "hasCrossSiteAncestor": True,
            },
        },
        {
            "name": "strict_one",
            "value": "2",
            "domain": "example.test",
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": False,
            "sameSite": "Strict",
            "partitionKey": {},
        },
    ]

    def _handler(method: str, params: Dict[str, Any], _session: Optional[str]) -> Dict[str, Any]:
        assert method == "Storage.getCookies"
        assert params == {"browserContextId": "cdp-ctx-1"}
        return {"cookies": raw_cookies}

    raw = _FakeRawCDP(_handler)
    conn, _state = _make_bridge(raw)

    res = conn._send_browser_command(
        "Browser.getCookies", {"browserContextId": "ctx-1"}, timeout=5.0
    )
    cookies = res["cookies"]
    assert len(cookies) == 3

    assert cookies[0] == {
        "name": "plain",
        "value": "1",
        "domain": "example.test",
        "path": "/",
        "expires": -1.0,
        "httpOnly": False,
        "secure": True,
        "sameSite": "Lax",
    }
    assert isinstance(cookies[0]["expires"], float)
    assert "partitionKey" not in cookies[0]

    assert cookies[1] == {
        "name": "chips",
        "value": "abc",
        "domain": "sub.example.test",
        "path": "/app",
        "expires": 1900000000.0,
        "httpOnly": True,
        "secure": True,
        "sameSite": "None",
        "partitionKey": "https://top.example.test",
        "_crHasCrossSiteAncestor": True,
    }
    assert isinstance(cookies[1]["expires"], float)

    assert cookies[2]["sameSite"] == "Strict"
    assert "partitionKey" not in cookies[2]

    # Every normalized cookie passes Playwright's strict NetworkCookie protocol validator.
    vctx = ValidatorContext(lambda *_a: None, "base64", lambda: False)
    for cookie in cookies:
        validated = scheme["NetworkCookie"](cookie, "cookies[]", vctx)
        assert validated["sameSite"] in ("Strict", "Lax", "None")

    # Direct helper check on unknown sameSite string.
    weird = _normalize_cdp_cookie({"name": "x", "value": "y", "domain": "d", "path": "/", "sameSite": "Extended"})
    assert weird["sameSite"] == "Lax"


def test_cdp_set_cookies_passes_top_level_context_id_and_converts_partition_key() -> None:
    raw = _FakeRawCDP()
    conn, _state = _make_bridge(raw)

    conn._send_browser_command(
        "Browser.setCookies",
        {
            "browserContextId": "ctx-1",
            "cookies": [
                {
                    "name": "partitioned",
                    "value": "v1",
                    "domain": "sub.example.test",
                    "path": "/",
                    "partitionKey": "https://top.example.test",
                    "_crHasCrossSiteAncestor": True,
                },
                {
                    "name": "plain",
                    "value": "v2",
                    "domain": "example.test",
                    "path": "/",
                    "_crHasCrossSiteAncestor": False,
                },
            ],
        },
        timeout=5.0,
    )

    assert len(raw.sent) == 1
    method, params, session = raw.sent[0]
    assert method == "Storage.setCookies"
    assert session is None
    assert params["browserContextId"] == "cdp-ctx-1"
    sent_cookies = params["cookies"]
    assert len(sent_cookies) == 2
    for entry in sent_cookies:
        assert "browserContextId" not in entry
        assert "_crHasCrossSiteAncestor" not in entry

    assert sent_cookies[0]["partitionKey"] == {
        "topLevelSite": "https://top.example.test",
        "hasCrossSiteAncestor": True,
    }
    assert "partitionKey" not in sent_cookies[1]


# ---------------------------------------------------------------------------
# 3. _juggler/server.py cookie normalization and required string/binary guards
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "browser_name, expected_default",
    [("chromium", "Lax"), ("firefox", "None")],
)
def test_server_op_cookies_and_storage_state_normalize_missing_samesite(
    browser_name: str, expected_default: str
) -> None:
    class _FakeBrowser:
        def __init__(self, name: str) -> None:
            self.browser_name = name

    ctx = object.__new__(BrowserContextDispatcher)
    ctx.browser = _FakeBrowser(browser_name)
    ctx._browser_send = lambda _cmd, _p: {  # type: ignore[assignment]
        "cookies": [
            {
                "name": "no_ss",
                "value": "1",
                "domain": "example.test",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
            },
            {
                "name": "strict_ss",
                "value": "2",
                "domain": "example.test",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
                "sameSite": "Strict",
            },
        ]
    }

    got_cookies = ctx.op_cookies({})["cookies"]
    assert [c["sameSite"] for c in got_cookies] == [expected_default, "Strict"]

    got_state = ctx.op_storage_state({})
    assert [c["sameSite"] for c in got_state["cookies"]] == [expected_default, "Strict"]


def test_server_string_and_binary_operations_coerce_none_to_empty_string() -> None:
    class _NoneInjected:
        def __init__(self) -> None:
            self.eval_calls: List[Tuple[str, str, Optional[float]]] = []

        def inner_text(self, _fid: str, _oid: str) -> Any:
            return None

        def inner_html(self, _fid: str, _oid: str) -> Any:
            return None

        def input_value(self, _fid: str, _oid: str) -> Any:
            return None

        def title(self, _fid: str) -> Any:
            return None

        def content(self, _fid: str) -> Any:
            return None

        def call(self, _fid: str, _decl: str, *_a: Any, **_kw: Any) -> Any:
            return None

        def read_match(self, *_a: Any, **_kw: Any) -> Tuple[bool, Any]:
            return True, None

        def evaluate(self, fid: str, expr: str, *, timeout: Optional[float] = 30.0) -> Any:
            self.eval_calls.append((fid, expr, timeout))
            return None

        def evaluate_in_caller(self, _fid: str, expr: str) -> Any:
            self.last_caller_expr = expr
            return []

    injected = _NoneInjected()
    server = Server()

    page = object.__new__(PageDispatcher)
    page._crashed = False
    page.injected = injected
    page._remove_screenshot_masks = lambda _mid: None  # type: ignore[assignment]

    frame = object.__new__(FrameDispatcher)
    frame.server = server
    frame.page = page
    frame.frame_id = "f-1"
    frame._default_timeout_ms = 30_000
    frame.enter_frames = lambda sel, **_kw: ("f-1", sel)  # type: ignore[assignment]
    frame._act_opts = lambda _p: {"strict": False, "force": False, "trial": False}  # type: ignore[assignment]
    frame._timeout = lambda params: (  # type: ignore[assignment]
        params["timeout"] / 1000.0 if params.get("timeout") is not None else 30.0
    )
    page.frame = frame

    assert frame.op_title({}) == {"value": ""}
    assert frame.op_content({}) == {"value": ""}
    assert frame.op_inner_text({"selector": "div"}) == {"value": ""}
    assert frame.op_inner_html({"selector": "div"}) == {"value": ""}
    assert frame.op_input_value({"selector": "input"}) == {"value": ""}
    assert frame.op_aria_snapshot({}) == {"snapshot": ""}
    assert frame.op_aria_snapshot({"selector": "div"}) == {"snapshot": ""}

    eh = object.__new__(ElementHandleDispatcher)
    eh.frame = frame
    eh.object_id = "obj-1"
    assert eh.op_inner_text({}) == {"value": ""}
    assert eh.op_inner_html({}) == {"value": ""}
    assert eh.op_input_value({}) == {"value": ""}

    sent_timeouts: List[Optional[float]] = []

    def _fake_send(method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        assert method == "Page.screenshot"
        sent_timeouts.append(timeout)
        return {"data": None}

    page.send = _fake_send  # type: ignore[assignment]
    shot = page.op_screenshot({"timeout": 5000})
    assert shot == {"binary": ""}
    assert len(injected.eval_calls) == 1
    _fid, measure_expr, eval_timeout = injected.eval_calls[0]
    assert "document.documentElement ?" in measure_expr
    assert eval_timeout is not None and 0.0 < eval_timeout <= 5.0
    assert sent_timeouts[0] is not None and 0.0 < sent_timeouts[0] <= 5.0

    # Verify op_storage_items null-coalesces s.getItem(k) to ''
    page.op_storage_items({"kind": "localStorage"})
    assert "s.getItem(k) ?? ''" in injected.last_caller_expr


# ---------------------------------------------------------------------------
# 4. _cdp/bridge.py Page.screenshot abort/retry + _clip_needs_beyond_viewport
# ---------------------------------------------------------------------------
def test_raw_cdp_pipe_abort_pending_screenshots_wakes_only_matching_session() -> None:
    c_read, p_write = os.pipe()
    p_read, c_write = os.pipe()
    pipe = _RawCDPPipe(p_write, p_read, lambda *_a: None, lambda: None)
    try:
        shot_a = pipe.send_async("Page.captureScreenshot", {"format": "png"}, session="sid-a")
        eval_a = pipe.send_async("Runtime.evaluate", {"expression": "1"}, session="sid-a")
        shot_b = pipe.send_async("Page.captureScreenshot", {"format": "png"}, session="sid-b")
        assert shot_a.method == "Page.captureScreenshot"
        assert shot_a.session == "sid-a"

        aborted = pipe.abort_pending_screenshots("sid-a")
        assert aborted == 1

        with pytest.raises(_ScreenshotNavInterrupted):
            shot_a.wait(timeout=0.5)

        assert not eval_a._done.is_set()
        assert not shot_b._done.is_set()

        os.write(c_write, b'{"id":2,"result":{"result":{"value":1}}}\x00')
        os.write(c_write, b'{"id":3,"result":{"data":"QkJC"}}\x00')
        assert eval_a.wait(timeout=1.0) == {"result": {"value": 1}}
        assert shot_b.wait(timeout=1.0) == {"data": "QkJC"}
    finally:
        for fd in (c_read, c_write):
            try:
                os.close(fd)
            except OSError:
                pass
        pipe.close()


def test_screenshot_aborts_on_navigation_releases_vp_mutator_and_retries() -> None:
    c_read, p_write = os.pipe()
    p_read, c_write = os.pipe()
    pipe = _RawCDPPipe(p_write, p_read, lambda *_a: None, lambda: None)
    try:
        conn, state = _make_bridge(pipe)
        # Force beyond=True on attempt 1 so _vp_mutator is acquired, and verify
        # a concurrent _vp_reader is NOT starved when navigation interrupts it.
        attempt_calls = {"count": 0}
        metrics_calls = {"count": 0}
        entered_first = threading.Event()
        reader_acquired = threading.Event()
        allow_second_reply = threading.Event()

        real_send = pipe.send

        def _wrapped_send(
            method: str,
            params: Optional[Dict[str, Any]] = None,
            *,
            session: Optional[str] = None,
            timeout: Optional[float] = 30.0,
        ) -> Dict[str, Any]:
            if method == "Page.getLayoutMetrics":
                metrics_calls["count"] += 1
                if metrics_calls["count"] == 2:
                    # Attempt 2 is back in _vp_reader after exiting _vp_mutator;
                    # wait here so the concurrent _vp_reader proves _vp_mutator was freed.
                    allow_second_reply.wait(timeout=2.0)
                return {
                    "cssLayoutViewport": {
                        "pageX": 0,
                        "pageY": 0,
                        "clientWidth": 800,
                        "clientHeight": 600,
                    }
                }
            if method == "Page.captureScreenshot":
                attempt_calls["count"] += 1
                if attempt_calls["count"] == 1:
                    pending = pipe.send_async(method, params, session=session)
                    entered_first.set()
                    return pending.wait(timeout=timeout)
                return {"data": "UkVUUlk="}
            return real_send(method, params, session=session, timeout=timeout)

        pipe.send = _wrapped_send  # type: ignore[assignment]

        result_box: List[Any] = []
        error_box: List[BaseException] = []

        def _take_screenshot() -> None:
            try:
                res = conn._send_page_command(
                    "page-1",
                    "Page.screenshot",
                    {"clip": {"x": 0, "y": 0, "width": 800, "height": 2000}},
                    timeout=5.0,
                )
                result_box.append(res)
            except BaseException as exc:  # pragma: no cover - diagnostic
                error_box.append(exc)

        t_shot = threading.Thread(target=_take_screenshot)
        t_shot.start()
        assert entered_first.wait(timeout=2.0)

        # Start a concurrent reader while _vp_mutator is held by attempt 1.
        def _concurrent_reader() -> None:
            with conn._vp_reader(state, timeout=2.0):
                reader_acquired.set()

        t_reader = threading.Thread(target=_concurrent_reader)
        t_reader.start()

        # Main-frame navigation interrupts the hung captureScreenshot and releases _vp_mutator!
        conn._handle_cdp_event(
            "page-1",
            "Page.frameNavigated",
            {"frame": {"id": "frame-main", "url": "http://origin-b.test/"}},
        )
        assert reader_acquired.wait(timeout=2.0), "_vp_mutator was not released on nav abort"
        allow_second_reply.set()

        t_reader.join(timeout=2.0)
        t_shot.join(timeout=2.0)
        assert not error_box
        assert result_box == [{"data": "UkVUUlk="}]
        assert attempt_calls["count"] == 2
    finally:
        for fd in (c_read, c_write):
            try:
                os.close(fd)
            except OSError:
                pass
        pipe.close()


def test_execution_contexts_cleared_also_aborts_pending_screenshots() -> None:
    raw = _FakeRawCDP()
    conn, _state = _make_bridge(raw)

    conn._handle_cdp_event("page-1", "Runtime.executionContextsCleared", {})
    assert raw.aborted_screenshot_sessions == ["page-1"]


def test_clip_needs_beyond_viewport_returns_false_on_transient_probe_errors() -> None:
    def _failing_handler(method: str, _params: Dict[str, Any], _session: Optional[str]) -> Dict[str, Any]:
        raise juggler_conn.ProtocolError(f"{method}: Execution context was destroyed")

    raw = _FakeRawCDP(_failing_handler)
    conn, state = _make_bridge(raw)
    state.utility_contexts["frame-main"] = "util:page-1:2:1"
    state.utility_v8_contexts["util:page-1:2:1"] = ("page-1", 2)

    beyond = conn._clip_needs_beyond_viewport(
        state,
        "page-1",
        {"x": 0, "y": 0, "width": 800, "height": 600},
        timeout=5.0,
    )
    assert beyond is False


# ---------------------------------------------------------------------------
# 5. Cross-origin util_id epoch qualification prevents V8 context ID collisions
# ---------------------------------------------------------------------------
def test_cross_origin_util_id_epoch_prevents_collision_and_stale_reuse() -> None:
    raw = _FakeRawCDP()
    conn, state = _make_bridge(raw)
    injected = InjectedScript(conn, "page-1")

    # Renderer 1 (Origin A): V8 assigns utility executionContextId = 2.
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {
            "context": {
                "id": 2,
                "name": UTILITY_WORLD,
                "auxData": {"frameId": "frame-main", "isDefault": False},
            }
        },
    )
    util_a = state.utility_contexts["frame-main"]
    assert injected.contexts[("frame-main", UTILITY_WORLD)] == util_a
    assert conn._parse_util_ctx(state, util_a) == ("page-1", 2)
    # Simulate InjectedScript caching its handle under Origin A's utility context.
    injected._handle["frame-main"] = (util_a, "injected-obj-origin-a")

    # Cross-origin renderer swap on SAME CDP session "page-1":
    # Renderer 2 (Origin B) also assigns V8 executionContextId = 2!
    conn._handle_cdp_event("page-1", "Runtime.executionContextsCleared", {})
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {
            "context": {
                "id": 2,
                "name": UTILITY_WORLD,
                "auxData": {"frameId": "frame-main", "isDefault": False},
            }
        },
    )
    util_b = state.utility_contexts["frame-main"]
    assert util_b != util_a
    assert injected.contexts[("frame-main", UTILITY_WORLD)] == util_b
    assert injected._handle["frame-main"][0] != util_b
    assert conn._parse_util_ctx(state, util_b) == ("page-1", 2)

    # Attempting to use stale util_a MUST raise Execution context was destroyed
    # instead of silently crossing into Renderer 2's V8 context id 2!
    with pytest.raises(juggler_conn.ProtocolError, match="Execution context was destroyed"):
        conn._parse_util_ctx(state, util_a)

    # Direct replacement without an intervening executionContextsCleared also never collides.
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {
            "context": {
                "id": 2,
                "name": UTILITY_WORLD,
                "auxData": {"frameId": "frame-main", "isDefault": False},
            }
        },
    )
    util_c = state.utility_contexts["frame-main"]
    assert util_c not in (util_a, util_b)
    with pytest.raises(juggler_conn.ProtocolError, match="Execution context was destroyed"):
        conn._parse_util_ctx(state, util_b)
    assert conn._parse_util_ctx(state, util_c) == ("page-1", 2)


def test_call_function_inspected_target_navigated_always_reports_context_destroyed() -> None:
    def _handler(method: str, params: Dict[str, Any], _session: Optional[str]) -> Dict[str, Any]:
        if method == "Runtime.callFunctionOn":
            raise juggler_conn.ProtocolError(
                "Runtime.callFunctionOn: Inspected target navigated or closed"
            )
        if method == "Runtime.evaluate":
            # Even if the replacement renderer already has a V8 context with the same id,
            # "Inspected target navigated or closed" must NOT probe it as alive.
            return {"result": {"type": "number", "value": 1}}
        return {}

    raw = _FakeRawCDP(_handler)
    conn, state = _make_bridge(raw)
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {
            "context": {
                "id": 2,
                "name": UTILITY_WORLD,
                "auxData": {"frameId": "frame-main", "isDefault": False},
            }
        },
    )
    util_ctx = state.utility_contexts["frame-main"]
    with pytest.raises(juggler_conn.ProtocolError, match="Execution context was destroyed!"):
        conn.send(
            "Runtime.callFunction",
            {
                "executionContextId": util_ctx,
                "functionDeclaration": "(injected) => 1",
                "args": [{"objectId": "old-renderer.2.1"}],
            },
            session="page-1",
        )
    assert not any(m == "Runtime.evaluate" for m, _, _ in raw.sent)
