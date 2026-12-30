"""Unit tests for all Track 1 P0/P1 adversarial review fixes in invisible_playwright.

Covers:
- P0-1: RequestDispatcher.op_response() on overwritten requestId & Chromium redirect chain
- P0-2: Chromium COOP page-swap (prerender non-hijack, slow COOP >2s + new main_frame_id,
        _SessionSwapped on swapped-out detach across navigate/reload/history/screenshot/mouse)
- P0-3: Crash recovery clearing InjectedScript._crashed in op_goto / _history / _on_lifecycle
- P0-4: Ambient INVISIBLE_CHROMIUM_PROXY_AUTH env var scrub in _cdp/bridge.py
- P0-5: _with_scratch_page (service_workers_enabled=False refusal, concurrent noopener popup,
        leaked tab close when session_for fails, context init_scripts suppression,
        offline=True toggle, no silent swallowing in op_storage_state)
- P1-1: state.attempted_auth eviction on Network.loadingFinished / Network.loadingFailed
- P1-2: ArtifactDispatcher _file_lock serialization, delete in _LATER_METHODS,
        in-flight op_failure resolving "canceled" on context close vs post-close TargetClosedError
- P1-3: Rotated (45/90/180 deg) multi-line inline Page.getContentQuads local edge vectors
- P1-4: UTILITY_WORLD for localStorage on Chromium, CALLER_WORLD on Firefox
- P1-5: ResponseDispatcher.op_body() crash/close guard before Network.getResponseBody
- P1-6: chromium_cache_root() 0o700 / ownership / non-symlink security fallback
"""
from __future__ import annotations

import collections
import math
import os
import pathlib
import queue
import stat
import sys
import threading
import time
import types
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

import pytest

from invisible_core.juggler import connection as juggler
from invisible_core.juggler.connection import EventListeners, ProtocolError, TargetClosedError
from invisible_core.juggler.injected import CALLER_WORLD, UTILITY_WORLD, InjectedScript
from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._cdp import engine as cdp_engine
from invisible_playwright._juggler.dispatcher import ProtocolException, Server
from invisible_playwright._juggler.server import (
    ArtifactDispatcher,
    BrowserContextDispatcher,
    BrowserDispatcher,
    FrameDispatcher,
    PageDispatcher,
    RequestDispatcher,
    ResponseDispatcher,
)
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


# ── helpers ───────────────────────────────────────────────────────────────────


class _WireRecorder:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def emit_message(self, message: Dict[str, Any]) -> None:
        with self._lock:
            self.messages.append(message)


class _FakeRawCDP:
    def __init__(self) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.failed_batches: List[Tuple[set[str], str, bool, bool]] = []
        self.handlers: Dict[str, Callable[[Dict[str, Any], Optional[str]], Any]] = {}
        self._pending: Dict[int, Any] = {}
        self._lock = threading.Lock()

    def fail_sessions_pending(
        self,
        sessions: set[str],
        reason: str,
        *,
        closed: bool = False,
        swapped: bool = False,
    ) -> None:
        self.failed_batches.append((set(sessions), reason, closed, swapped))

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
        h = self.handlers.get(method)
        if h is not None:
            res = h(payload, session)
            if isinstance(res, BaseException):
                raise res
            return res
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


def _make_cdp_bridge(
    raw: _FakeRawCDP,
) -> Tuple[cdp_bridge.CDPBridgeConnection, List[Tuple[str, Dict[str, Any], Optional[str]]]]:
    conn = object.__new__(cdp_bridge.CDPBridgeConnection)
    juggler.EventListeners.__init__(conn)
    conn._raw = raw
    conn._lock = threading.RLock()
    conn._ctx_cv = threading.Condition()
    conn._contexts = {
        None: cdp_bridge._ContextState(context_id=None, cdp_context_id=None)
    }
    conn._cdp_to_juggler_cid = {}
    conn._disposed_cids = collections.OrderedDict()
    conn._disposed_cdp_cids = collections.OrderedDict()
    conn._pages = {}
    conn._cdp_to_page = {}
    conn._child_to_page = {}
    conn._target_to_session = {}
    conn._initial_blank_targets = set()
    conn._seen_downloads = set()
    conn._download_ctx_by_guid = {}
    conn._target_init_errors = {}
    conn._event_errors = []
    conn._adopt_started = True
    conn._closed = False
    conn._close_called = False
    conn._ev_queue = queue.Queue()
    conn._launch_proxy_auth = None
    conn._launch_proxy_server = None
    conn._window_id = None
    conn._workarea_size = None
    events: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
    conn.add_listener(lambda m, p, s: events.append((m, p, s)))
    return conn, events


def _make_page_on_server(
    browser_name: str = "chromium",
) -> Tuple[Server, _WireRecorder, PageDispatcher]:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(server, None, conn, "159.0", browser_name=browser_name)
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    page = object.__new__(PageDispatcher)
    page.server = server
    page.context = ctx
    page.session = "S-PAGE"
    page.target_id = "T-PAGE"
    page._crashed = False
    page._announced_closed = False
    page._requests = {}
    page._request_log = []
    page._navigation_requests = {}
    page._frames = {}
    page._frames_lock = threading.RLock()
    page._routes = []
    page.disposed = False
    page.guid = "page@1"
    page.parent = ctx
    page.type = "Page"
    page.initializer = {}
    server._objects[page.guid] = page

    frame = object.__new__(FrameDispatcher)
    frame.server = server
    frame.page = page
    frame.frame_id = "F-MAIN"
    frame.parent_frame = None
    frame.disposed = False
    frame.detached = False
    frame.told_states = set()
    frame.told_commit = None
    frame.url = ""
    frame.name = ""
    frame.guid = "frame@1"
    frame.parent = page
    frame.type = "Frame"
    frame.initializer = {}
    server._objects[frame.guid] = frame
    page.frame = frame
    page._frames["F-MAIN"] = frame
    page.frame_for = lambda fid: frame  # type: ignore[method-assign]
    return server, wire, page


class _FakeJugglerConn(EventListeners):
    def __init__(self) -> None:
        super().__init__()
        closes_with_the_test(self)
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self._page_seq = 0
        self._nav_seq = 0
        self._ctx_seq = 0
        self.eval_return: Any = []
        self.eval_calls: List[Tuple[str, str]] = []
        self.on_new_page_hook: Optional[Callable[[str, str, Optional[str]], None]] = None
        self.emit_attach_on_new_page = True
        self.fail_eval: Optional[Exception] = None

    def startup_send(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.send(method, params, timeout=None)

    def send_placed(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = 30.0,
    ) -> Tuple[Dict[str, Any], int]:
        return self.send(method, params, session=session, timeout=timeout), self.delivered

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
    ) -> None:
        payload = dict(params or {})
        self.posted.append((method, payload, session))
        if method == "Network.fulfillInterceptedRequest" and session:
            nav_info = getattr(self, "_inflight_nav", None)
            if nav_info and nav_info["req_id"] == payload.get("requestId"):
                fid = nav_info["frame_id"]
                self.dispatch_event(
                    "Page.navigationCommitted",
                    {
                        "frameId": fid,
                        "navigationId": nav_info["nav_id"],
                        "url": nav_info["url"],
                        "name": "",
                    },
                    session,
                )
                self._ctx_seq += 1
                self.dispatch_event(
                    "Runtime.executionContextCreated",
                    {
                        "executionContextId": f"caller-{self._ctx_seq}",
                        "auxData": {"frameId": fid, "name": CALLER_WORLD},
                    },
                    session,
                )
                self.dispatch_event(
                    "Runtime.executionContextCreated",
                    {
                        "executionContextId": f"util-{self._ctx_seq}",
                        "auxData": {"frameId": fid, "name": UTILITY_WORLD},
                    },
                    session,
                )
                self.dispatch_event(
                    "Page.eventFired",
                    {"frameId": fid, "name": "DOMContentLoaded"},
                    session,
                )

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = 30.0,
    ) -> Dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload, session))
        if method == "Browser.newPage":
            self._page_seq += 1
            tid = f"T-SCRATCH-{self._page_seq}"
            sid = f"S-SCRATCH-{self._page_seq}"
            fid = f"F-SCRATCH-{self._page_seq}"
            cid = payload.get("browserContextId")
            if self.on_new_page_hook is not None:
                self.on_new_page_hook(tid, sid, cid)
            if self.emit_attach_on_new_page:
                self.dispatch_event(
                    "Browser.attachedToTarget",
                    {
                        "sessionId": sid,
                        "targetInfo": {
                            "targetId": tid,
                            "type": "page",
                            "browserContextId": cid,
                        },
                    },
                    None,
                )
                self.dispatch_event("Page.frameAttached", {"frameId": fid}, sid)
                self.dispatch_event("Page.ready", {}, sid)
            return {"targetId": tid}
        if method == "Page.navigate" and session:
            self._nav_seq += 1
            nav_id = f"NAV-{self._nav_seq}"
            req_id = f"REQ-{self._nav_seq}"
            fid = payload["frameId"]
            url = payload["url"]
            self._inflight_nav = {
                "req_id": req_id,
                "frame_id": fid,
                "nav_id": nav_id,
                "url": url,
            }
            self.dispatch_event(
                "Page.navigationStarted",
                {"frameId": fid, "navigationId": nav_id},
                session,
            )
            self.dispatch_event(
                "Network.requestWillBeSent",
                {
                    "requestId": req_id,
                    "url": url,
                    "method": "GET",
                    "headers": [],
                    "frameId": fid,
                    "navigationId": nav_id,
                    "isIntercepted": True,
                },
                session,
            )
            return {"navigationId": nav_id}
        if method == "Runtime.evaluate" and session:
            self.eval_calls.append(
                (str(payload.get("executionContextId")), str(payload.get("expression")))
            )
            if self.fail_eval is not None:
                raise self.fail_eval
            return {"result": {"type": "object", "value": self.eval_return}}
        if method == "Page.close" and session:
            tid = session.replace("S-SCRATCH-", "T-SCRATCH-")
            self.dispatch_event(
                "Browser.detachedFromTarget",
                {"targetId": tid, "sessionId": session},
                None,
            )
            return {}
        return {}


# ── P0-1: RequestDispatcher.op_response() + Chromium HTTP redirect chain ─────


def test_p0_1_server_overwritten_request_id_marks_previous_ended() -> None:
    server, _wire, page = _make_page_on_server()
    page.lifecycle = types.SimpleNamespace(
        favicons=types.SimpleNamespace(is_favicon=lambda _rid: False),
        _gone=False,
    )
    try:
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {
                "requestId": "R1",
                "url": "http://example.test/start",
                "method": "GET",
                "headers": [],
                "frameId": "F-MAIN",
            },
        )
        req1 = page._requests["R1"]
        assert not req1._response_ready.is_set()

        # Overwrite same requestId: prev must be marked ended so op_response never hangs.
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {
                "requestId": "R1",
                "url": "http://example.test/next",
                "method": "GET",
                "headers": [],
                "frameId": "F-MAIN",
            },
        )
        assert req1._response_ready.is_set()
        assert req1.op_response({}) == {"response": None}
    finally:
        server.shutdown()


def test_p0_1_cdp_bridge_redirect_chain_emits_per_hop_response_and_links_redirected_from() -> None:
    raw = _FakeRawCDP()
    raw.handlers["Network.getResponseBody"] = lambda p, _s: {
        "body": f"BODY:{p['requestId']}",
        "base64Encoded": False,
    }
    conn, events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="F1", context_id=None)
    st.main_frame_id = "F1"
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st

    # Hop 0: /start
    conn._handle_cdp_event(
        "S1",
        "Network.requestWillBeSent",
        {
            "requestId": "R1",
            "loaderId": "NAV-1",
            "type": "Document",
            "frameId": "F1",
            "request": {"url": "http://x.test/start", "method": "GET", "headers": {}},
        },
    )
    # Hop 1: 302 -> /mid
    conn._handle_cdp_event(
        "S1",
        "Network.requestWillBeSent",
        {
            "requestId": "R1",
            "loaderId": "NAV-1",
            "type": "Document",
            "frameId": "F1",
            "timestamp": 1.0,
            "redirectResponse": {
                "status": 302,
                "statusText": "Found",
                "headers": {"location": "/mid"},
                "encodedDataLength": 120,
            },
            "request": {"url": "http://x.test/mid", "method": "GET", "headers": {}},
        },
    )
    # Hop 2: 301 -> /final
    conn._handle_cdp_event(
        "S1",
        "Network.requestWillBeSent",
        {
            "requestId": "R1",
            "loaderId": "NAV-1",
            "type": "Document",
            "frameId": "F1",
            "timestamp": 2.0,
            "redirectResponse": {
                "status": 301,
                "statusText": "Moved Permanently",
                "headers": {"location": "/final"},
                "encodedDataLength": 130,
            },
            "request": {"url": "http://x.test/final", "method": "GET", "headers": {}},
        },
    )
    # Final 200 response + loadingFinished
    conn._handle_cdp_event(
        "S1",
        "Network.responseReceived",
        {
            "requestId": "R1",
            "response": {"status": 200, "statusText": "OK", "headers": {"content-type": "text/html"}},
        },
    )
    conn._handle_cdp_event(
        "S1",
        "Network.loadingFinished",
        {"requestId": "R1", "encodedDataLength": 256, "timestamp": 3.0},
    )

    reqs = [p for m, p, _s in events if m == "Network.requestWillBeSent"]
    resps = [p for m, p, _s in events if m == "Network.responseReceived"]
    fins = [p for m, p, _s in events if m == "Network.requestFinished"]

    assert [r["requestId"] for r in reqs] == ["R1", "R1-redirect-1", "R1-redirect-2"]
    assert reqs[0].get("redirectedFrom") is None
    assert reqs[1]["redirectedFrom"] == "R1"
    assert reqs[2]["redirectedFrom"] == "R1-redirect-1"
    assert [(r["requestId"], r["status"]) for r in resps] == [
        ("R1", 302),
        ("R1-redirect-1", 301),
        ("R1-redirect-2", 200),
    ]
    assert [f["requestId"] for f in fins] == ["R1", "R1-redirect-1", "R1-redirect-2"]

    # Feed all events into PageDispatcher and verify every hop's op_response() resolves cleanly!
    server, _wire, page = _make_page_on_server()
    page.lifecycle = types.SimpleNamespace(
        favicons=types.SimpleNamespace(is_favicon=lambda _rid: False),
        _gone=False,
    )
    try:
        for m, p, _s in events:
            if m.startswith("Network."):
                page._on_juggler_event(m, p)
        assert len(page._request_log) == 3
        r0, r1, r2 = page._request_log
        assert r0.op_response({})["response"] is not None
        assert r0.response is not None and r0.response.initializer["status"] == 302
        assert r1.op_response({})["response"] is not None
        assert r1.response is not None and r1.response.initializer["status"] == 301
        assert r2.op_response({})["response"] is not None
        assert r2.response is not None and r2.response.initializer["status"] == 200
        # Final navigation_response is the 200 response, not the 302!
        assert page.navigation_response("NAV-1") == r2.response.channel
    finally:
        server.shutdown()

    # Network.getResponseBody for final hop maps back to underlying CDP requestId "R1"!
    body_res = conn.send("Network.getResponseBody", {"requestId": "R1-redirect-2"}, session="S1")
    import base64
    assert base64.b64decode(body_res["base64body"]) == b"BODY:R1"


# ── P0-2: Chromium COOP page-swap (all 3 defects) ────────────────────────────


def test_p0_2_prerender_target_does_not_hijack_page_session() -> None:
    raw = _FakeRawCDP()
    conn, events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="T1", context_id=None)
    st.cdp_session_id = "S1"
    st.main_frame_id = "T1"
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st
    conn._target_to_session["T1"] = "S1"

    conn._handle_cdp_event(
        "S1",
        "Target.attachedToTarget",
        {
            "sessionId": "S-PRERENDER",
            "targetInfo": {
                "type": "page",
                "subtype": "prerender",
                "targetId": "T-PRE",
                "url": "http://example.test/next",
            },
            "waitingForDebugger": True,
        },
    )
    assert st.cdp_session_id == "S1"
    assert "S-PRERENDER" not in conn._pages
    assert "S-PRERENDER" not in conn._cdp_to_page
    assert ("Runtime.runIfWaitingForDebugger", {}, "S-PRERENDER") in raw.posted
    assert not any(m == "Runtime.executionContextsCleared" for m, _p, _s in events)
    assert not any(m == "Browser.attachedToTarget" for m, _p, _s in events)


def test_p0_2_slow_coop_swap_uses_full_timeout_and_new_main_frame_id_without_duplicate_navigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _FakeRawCDP()
    conn, _events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="T1", context_id=None)
    st.cdp_session_id = "S1"
    st.active_target_id = "T1"
    st.main_frame_id = "OLD-MAIN"
    st.nav_loaders["OLD-MAIN"] = "L-OLD"
    st.frame_sessions["OLD-MAIN"] = "S1"
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st
    conn._target_to_session["T1"] = "S1"

    fake_now = [100.0]

    def _fake_monotonic() -> float:
        return fake_now[0]

    monkeypatch.setattr(cdp_bridge.time, "monotonic", _fake_monotonic)

    nav_calls: List[Tuple[str, Optional[str]]] = []

    def _on_navigate(params: Dict[str, Any], sid: Optional[str]) -> Dict[str, Any]:
        nav_calls.append((params["url"], sid))
        # Simulate COOP swap to S2 and S1 detaching with _SessionSwapped!
        st.swapped_sessions.add("S1")
        st.cdp_session_id = "S2"
        st.active_target_id = "T2"
        conn._cdp_to_page["S2"] = st
        raise cdp_bridge._SessionSwapped("Session swapped")

    raw.handlers["Page.navigate"] = _on_navigate

    # Advance virtual time past 2.5s (> old 2.0s cap!) and then commit on NEW-MAIN!
    def _delayed_commit() -> None:
        time.sleep(0.05)
        fake_now[0] = 102.6  # 2.6 seconds elapsed — would have tripped old 2.0s cap!
        time.sleep(0.05)
        st.main_frame_id = "NEW-MAIN"
        st.nav_loaders["NEW-MAIN"] = "L-COOP-NEW"
        with conn._ctx_cv:
            conn._ctx_cv.notify_all()

    t = threading.Thread(target=_delayed_commit, daemon=True)
    t.start()
    res = conn.send(
        "Page.navigate",
        {"frameId": "OLD-MAIN", "url": "http://coop.test/"},
        session="S1",
        timeout=10.0,
    )
    t.join(timeout=5.0)
    assert res == {"navigationId": "L-COOP-NEW"}
    # Crucially: ZERO duplicate Page.navigate sent onto S2!
    assert nav_calls == [("http://coop.test/", "S1")]


def test_p0_2_session_swapped_detach_and_recovery_across_commands() -> None:
    # 1. Verify _RawCDPPipe.fail_sessions_pending(swapped=True) raises _SessionSwapped, not TargetClosedError.
    pipe = object.__new__(cdp_bridge._RawCDPPipe)
    pipe._lock = threading.Lock()
    done = threading.Event()
    box: List[Any] = []
    pipe._pending = {1: (done, box, "Page.reload", "S1", None)}
    pending = cdp_bridge._RawPending(pipe, "Page.reload", 1, done, box, session="S1")
    pipe.fail_sessions_pending({"S1"}, "Session swapped", swapped=True)
    with pytest.raises(cdp_bridge._SessionSwapped):
        pending.wait(timeout=1.0)

    # 2. Verify Target.detachedFromTarget on swapped-out S1 passes swapped=True.
    raw = _FakeRawCDP()
    conn, _events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="T1", context_id=None)
    st.cdp_session_id = "S2"
    st.active_target_id = "T2"
    st.main_frame_id = "T2"
    st.swapped_sessions.add("S1")
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st
    conn._cdp_to_page["S2"] = st

    conn._handle_cdp_event(None, "Target.detachedFromTarget", {"sessionId": "S1"})
    assert raw.failed_batches == [({"S1"}, "Session swapped", False, True)]

    # 3. Verify Page.reload, Page.goBack, Page.screenshot (after _ScreenshotNavInterrupted +
    #    _SessionSwapped refreshing cdp_sid!), and Page.dispatchMouseEvent all survive _SessionSwapped.
    st.cdp_session_id = "S2"
    raw.handlers["Page.reload"] = lambda _p, _s: cdp_bridge._SessionSwapped("swapped")
    assert conn.send("Page.reload", {}, session="S1") == {}

    hist_attempts: List[Optional[str]] = []

    def _on_hist(_p: Dict[str, Any], sid: Optional[str]) -> Any:
        hist_attempts.append(sid)
        if sid == "S2":
            st.cdp_session_id = "S3"
            return cdp_bridge._SessionSwapped("swapped")
        return {"currentIndex": 1, "entries": [{"id": 10}, {"id": 11}]}

    raw.handlers["Page.getNavigationHistory"] = _on_hist
    raw.handlers["Page.navigateToHistoryEntry"] = lambda _p, _s: cdp_bridge._SessionSwapped("swapped")
    assert conn.send("Page.goBack", {"frameId": "T2"}, session="S1") == {"success": True}
    assert hist_attempts == ["S2", "S3"]

    ss_sids: List[Optional[str]] = []

    def _on_ss(_p: Dict[str, Any], sid: Optional[str]) -> Any:
        ss_sids.append(sid)
        if len(ss_sids) == 1:
            # Simulate nav interrupt + swap onto S4 before next iteration!
            st.cdp_session_id = "S4"
            return cdp_bridge._ScreenshotNavInterrupted("nav")
        if len(ss_sids) == 2:
            st.cdp_session_id = "S5"
            return cdp_bridge._SessionSwapped("swapped")
        return {"data": "iVBORw0KGgo="}

    raw.handlers["Page.getLayoutMetrics"] = lambda _p, _s: {
        "cssVisualViewport": {"pageX": 0, "pageY": 0, "clientWidth": 800, "clientHeight": 600},
        "cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": 800, "clientHeight": 600},
    }
    raw.handlers["Page.captureScreenshot"] = _on_ss
    ss_res = conn.send(
        "Page.screenshot",
        {"clip": {"x": 0, "y": 0, "width": 100, "height": 100}},
        session="S1",
        timeout=5.0,
    )
    assert ss_res == {"data": "iVBORw0KGgo="}
    assert ss_sids == ["S3", "S4", "S5"]

    mouse_sids: List[Tuple[str, Optional[str]]] = []

    def _on_mouse(p: Dict[str, Any], sid: Optional[str]) -> Any:
        mouse_sids.append((p["type"], sid))
        if sid == "S5":
            st.cdp_session_id = "S6"
            return cdp_bridge._SessionSwapped("swapped")
        return {}

    raw.handlers["Input.dispatchMouseEvent"] = _on_mouse
    # mousemove retries on S6
    assert conn.send("Page.dispatchMouseEvent", {"type": "mousemove", "x": 10, "y": 10}, session="S1") == {}
    assert mouse_sids == [("mouseMoved", "S5"), ("mouseMoved", "S6")]
    # mousedown does NOT double-send if swapped!
    mouse_sids.clear()
    st.cdp_session_id = "S5"
    assert conn.send("Page.dispatchMouseEvent", {"type": "mousedown", "x": 10, "y": 10}, session="S1") == {}
    assert mouse_sids == [("mousePressed", "S5")]


# ── P0-3: Crash recovery clearing InjectedScript._crashed ────────────────────


def test_p0_3_server_crash_recovery_clears_injected_crashed_flag() -> None:
    server, _wire, page = _make_page_on_server()
    conn = page.conn
    inj = InjectedScript(conn, page.session)
    cleared_lc: List[bool] = []
    lc = types.SimpleNamespace(
        clear_crashed=lambda: cleared_lc.append(True),
        goto=lambda url, **kw: {"navigationId": "NAV-REC"},
        mark=lambda _fid: 0,
        wait_for_new_navigation=lambda *_a, **_kw: "NAV-REC",
        frame=lambda _fid: None,
    )
    page.injected = inj
    page.lifecycle = lc
    page.send = lambda cmd, _p: {"success": True}  # type: ignore[method-assign]
    page._forget_said_before_announcement = lambda _c: None  # type: ignore[method-assign]
    page._last_commit = lambda _f: None  # type: ignore[method-assign]
    try:
        # 1. op_goto clears injected._crashed
        conn.dispatch_event("Page.crashed", {}, page.session)
        page._crashed = True
        assert inj._crashed is True
        page.frame.op_goto({"url": "http://recovered.test/", "waitUntil": "commit"})
        assert inj._crashed is False
        assert page._crashed is False

        # 2. _history (reload/goBack/goForward) clears injected._crashed
        conn.dispatch_event("Page.crashed", {}, page.session)
        page._crashed = True
        assert inj._crashed is True
        page._history("Page.reload", {"waitUntil": "commit"})
        assert inj._crashed is False

        # 3. _on_lifecycle("commit") clears injected._crashed
        conn.dispatch_event("Page.crashed", {}, page.session)
        page._crashed = True
        assert inj._crashed is True
        page._on_lifecycle("commit", "F-MAIN", "http://recovered.test/", navigation="NAV-REC")
        assert inj._crashed is False
    finally:
        inj.detach()
        server.shutdown()


# ── P0-4: Ambient INVISIBLE_CHROMIUM_PROXY_AUTH scrub in _cdp/bridge.py ──────


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="POSIX posix_spawn launch test")
def test_p0_4_cdp_bridge_scrubs_ambient_proxy_auth_when_no_launch_proxy_auth(
    tmp_path: pathlib.Path,
) -> None:
    spawned_envs: List[Dict[str, str]] = []

    def _fake_spawn(exe: str, args: List[str], env: Dict[str, str], **kwargs: Any) -> int:
        spawned_envs.append(dict(env))
        raise RuntimeError("stop-after-capture")

    with (
        mock.patch.object(cdp_bridge.os, "posix_spawn", side_effect=_fake_spawn),
        pytest.raises(RuntimeError, match="stop-after-capture"),
    ):
        cdp_bridge.CDPBridgeConnection.launch(
            tmp_path / "chrome",
            tmp_path / "profile",
            env={"DISPLAY": ":99", "INVISIBLE_CHROMIUM_PROXY_AUTH": '{"username":"leak","password":"bad"}'},
            argv_extra=[],
            ready_timeout=5.0,
            proxy=None,
            no_sandbox=True,
            window_size=(1280, 720),
        )
    assert len(spawned_envs) == 1
    assert "INVISIBLE_CHROMIUM_PROXY_AUTH" not in spawned_envs[0]


# ── P0-5: _with_scratch_page (all 5 bugs) + P1-4 (UTILITY_WORLD on Chromium) ─


def test_p0_5_scratch_page_refuses_when_service_workers_disabled() -> None:
    server = Server()
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(
        server, None, conn, "162.0", service_workers_enabled=False
    )
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)
    conn.sent.clear()
    try:
        with pytest.raises(ProtocolException, match="dom.serviceWorkers.enabled=false"):
            browser._with_scratch_page("CTX-1", lambda _l, _i, _f: None)
        assert not any(m == "Browser.newPage" for m, _p, _s in conn.sent)
    finally:
        server.shutdown()


def test_p0_5_concurrent_noopener_popup_is_not_swallowed_during_scratch_new_page() -> None:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    def _inject_concurrent_popup(_tid: str, _sid: str, cid: Optional[str]) -> None:
        # Simulate a user window.open(..., 'noopener') arriving WHILE _with_scratch_page
        # is inside Browser.newPage!
        conn.dispatch_event(
            "Browser.attachedToTarget",
            {
                "sessionId": "S-POPUP-NOOPENER",
                "targetInfo": {
                    "targetId": "T-POPUP-NOOPENER",
                    "type": "page",
                    "browserContextId": cid,
                },
            },
            None,
        )
        conn.dispatch_event("Page.frameAttached", {"frameId": "F-POPUP"}, "S-POPUP-NOOPENER")
        conn.dispatch_event(
            "Page.navigationCommitted",
            {"frameId": "F-POPUP", "navigationId": "NAV-POP", "url": "http://popup.test/", "name": ""},
            "S-POPUP-NOOPENER",
        )
        conn.dispatch_event("Page.ready", {}, "S-POPUP-NOOPENER")

    conn.on_new_page_hook = _inject_concurrent_popup
    try:
        wire.messages.clear()
        browser._with_scratch_page("CTX-1", lambda _l, _i, _f: "ok")
        # Wait briefly for the concurrent popup adoption daemon thread to finish announcing.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(p.target_id == "T-POPUP-NOOPENER" for p in list(ctx.pages)):
                break
            time.sleep(0.02)
        assert [p.target_id for p in ctx.pages] == ["T-POPUP-NOOPENER"]
        assert "T-POPUP-NOOPENER" not in browser._internal_targets
        assert any(m.get("method") == "page" for m in wire.messages)
    finally:
        server.shutdown()


def test_p0_5_session_for_failure_keeps_internal_and_closes_on_late_attach() -> None:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)
    conn = _FakeJugglerConn()
    conn.emit_attach_on_new_page = False
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    # Make session_for fail immediately as if it timed out.
    orig_session_for = browser.session_for
    browser.session_for = lambda tid, timeout=20.0, context=None: (_ for _ in ()).throw(  # type: ignore[method-assign]
        ProtocolException(f"no session for {tid}")
    )
    try:
        with pytest.raises(ProtocolException, match="no session for T-SCRATCH-1"):
            browser._with_scratch_page("CTX-1", lambda _l, _i, _f: None)

        # Target stays marked internal + needing close so it is never adopted as a stray page.
        assert "T-SCRATCH-1" in browser._internal_targets
        assert "T-SCRATCH-1" in browser._internal_targets_need_close

        # Now late Browser.attachedToTarget arrives -> must NOT adopt, MUST send Page.close!
        browser.session_for = orig_session_for  # type: ignore[method-assign]
        wire.messages.clear()
        conn.sent.clear()
        conn.dispatch_event(
            "Browser.attachedToTarget",
            {
                "sessionId": "S-SCRATCH-1",
                "targetInfo": {
                    "targetId": "T-SCRATCH-1",
                    "type": "page",
                    "browserContextId": "CTX-1",
                },
            },
            None,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(m == "Page.close" and s == "S-SCRATCH-1" for m, _p, s in conn.sent):
                break
            time.sleep(0.02)
        assert any(m == "Page.close" and s == "S-SCRATCH-1" for m, _p, s in conn.sent)
        assert ctx.pages == []
        assert not any(m.get("method") == "page" for m in wire.messages)
    finally:
        server.shutdown()


def test_p0_5_scratch_page_suppresses_init_scripts_toggles_offline_and_does_not_swallow_errors() -> None:
    server = Server()
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(server, None, conn, "162.0", browser_name="firefox")
    ctx = BrowserContextDispatcher(server, browser, {"offline": True}, "CTX-1")
    browser.contexts.append(ctx)
    ctx.op_context_init_script({"source": "window.__userInit = true;"})
    ctx._record_origin("https://closed.test/")
    ctx._browser_send = lambda cmd, p: {"cookies": []} if cmd == "Browser.getCookies" else None  # type: ignore[method-assign]
    conn.sent.clear()
    conn.eval_return = [{"name": "k", "value": "v"}]
    try:
        state = ctx.op_storage_state({})
        assert state["origins"] == [
            {"origin": "https://closed.test", "localStorage": [{"name": "k", "value": "v"}]}
        ]
        cmds = [(m, p) for m, p, _s in conn.sent]
        idx_clear_init = next(
            i for i, (m, p) in enumerate(cmds)
            if m == "Browser.setInitScripts" and p.get("scripts") == []
        )
        idx_new_page = next(i for i, (m, _p) in enumerate(cmds) if m == "Browser.newPage")
        idx_online_off = next(
            i for i, (m, p) in enumerate(cmds)
            if m == "Browser.setOnlineOverride" and p.get("override") is None
        )
        idx_close = next(i for i, (m, _p) in enumerate(cmds) if m == "Page.close")
        idx_restore_offline = next(
            i for i, (m, p) in enumerate(cmds)
            if i > idx_close and m == "Browser.setOnlineOverride" and p.get("override") == "offline"
        )
        idx_restore_init = next(
            i for i, (m, p) in enumerate(cmds)
            if i > idx_close
            and m == "Browser.setInitScripts"
            and p.get("scripts") == [{"script": "window.__userInit = true;"}]
        )
        assert idx_clear_init < idx_new_page < idx_close < idx_restore_init
        assert idx_online_off < idx_new_page < idx_close < idx_restore_offline

        # Errors during scratch read MUST propagate (never silently swallowed).
        conn.fail_eval = ProtocolError("storage read exploded")
        with pytest.raises(ProtocolError, match="storage read exploded"):
            ctx.op_storage_state({})

        # Scratch page on a brand-new context_id not yet registered in browser.contexts
        # (the op_new_context(storage_state=...) path) must keep its session intact.
        conn.fail_eval = None
        conn.eval_return = True
        browser._restore_storage_state_origins(
            "CTX-UNREGISTERED", [("https://unopen-ctx.test", [("k", "v")])]
        )
        assert browser._adoptions == {}
        assert browser._internal_targets == set()
    finally:
        server.shutdown()


def test_p1_4_local_storage_uses_utility_world_on_chromium_and_caller_world_on_firefox() -> None:
    for engine_name, expected_prefix in (("chromium", "util-"), ("firefox", "caller-")):
        server = Server()
        conn = _FakeJugglerConn()
        browser = BrowserDispatcher(server, None, conn, "159.0", browser_name=engine_name)
        ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
        browser.contexts.append(ctx)
        ctx._record_origin("https://closed.test/")
        ctx._browser_send = lambda cmd, p: {"cookies": []} if cmd == "Browser.getCookies" else None  # type: ignore[method-assign]
        conn.eval_return = [{"name": "a", "value": "1"}]
        try:
            state = ctx.op_storage_state({})
            assert state["origins"] == [
                {"origin": "https://closed.test", "localStorage": [{"name": "a", "value": "1"}]}
            ]
            assert conn.eval_calls
            assert conn.eval_calls[-1][0].startswith(expected_prefix), (engine_name, conn.eval_calls)
        finally:
            server.shutdown()


# ── P1-1: Evict state.attempted_auth on loadingFinished / loadingFailed ──────


def test_p1_1_attempted_auth_evicted_on_loading_finished_and_failed() -> None:
    raw = _FakeRawCDP()
    conn, _events = _make_cdp_bridge(raw)
    ctx = conn._contexts[None]
    ctx.http_credentials = [{"username": "u", "password": "p"}]
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="T1", context_id=None)
    st.main_frame_id = "T1"
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st

    for req_id, end_method in (("R-FIN", "Network.loadingFinished"), ("R-FAIL", "Network.loadingFailed")):
        conn._handle_cdp_event(
            "S1",
            "Fetch.authRequired",
            {
                "requestId": f"fetch-{req_id}",
                "networkId": req_id,
                "request": {"url": "http://auth.test/"},
                "authChallenge": {"source": "Server", "origin": "http://auth.test", "realm": "realm1"},
            },
        )
        assert any(k.startswith(f"{req_id}:") for k in st.attempted_auth)
        conn._handle_cdp_event("S1", end_method, {"requestId": req_id})
        assert not any(k.startswith(f"{req_id}:") for k in st.attempted_auth)
    assert st.attempted_auth == set()


# ── P1-2: ArtifactDispatcher _file_lock, delete in _LATER_METHODS, op_failure ─


def test_p1_2_artifact_dispatcher_delete_deferred_file_lock_and_inflight_failure(
    tmp_path: pathlib.Path,
) -> None:
    assert "delete" in ArtifactDispatcher._LATER_METHODS

    server = Server()
    wire = _WireRecorder()
    server.attach(wire)
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    dl_file = tmp_path / "dl.bin"
    dl_file.write_bytes(b"hello")
    art = ArtifactDispatcher(server, ctx, "uuid-1", str(dl_file))
    art.report_finished(None)

    # Hold _file_lock while releasing artifact to simulate race between save_as and _unlink_files.
    art.disposed = True
    art._unlink_files()
    assert not dl_file.exists()
    with pytest.raises(TargetClosedError):
        art.op_save_as({"path": str(tmp_path / "copy.bin")})
    with pytest.raises(TargetClosedError):
        art.op_save_as_stream({})

    # In-flight op_failure woken by report_finished("canceled") during context close returns "canceled".
    art2 = ArtifactDispatcher(server, ctx, "uuid-2", str(tmp_path / "dl2.bin"))
    outcome: List[Any] = []
    err: List[BaseException] = []

    def _wait_failure() -> None:
        try:
            outcome.append(art2.op_failure({}))
        except BaseException as exc:
            err.append(exc)

    t = threading.Thread(target=_wait_failure, daemon=True)
    t.start()
    time.sleep(0.05)
    ctx._closing = True
    art2.report_finished("canceled")
    art2.disposed = True
    t.join(timeout=5.0)
    assert not err
    assert outcome == [{"error": "canceled"}]

    # Post-close op_failure still raises TargetClosedError.
    with pytest.raises(TargetClosedError):
        art2.op_failure({})

    # Racing op_failure entered after ctx._closing flips True (before dispose) still
    # waits for report_finished("canceled") instead of prematurely raising TargetClosedError.
    ctx_race = BrowserContextDispatcher(server, browser, {}, "CTX-RACE")
    art3 = ArtifactDispatcher(server, ctx_race, "uuid-3", str(tmp_path / "dl3.bin"))
    ctx_race._closing = True
    race_outcome: List[Any] = []
    race_err: List[BaseException] = []

    def _wait_race() -> None:
        try:
            race_outcome.append(art3.op_failure({}))
        except BaseException as exc:
            race_err.append(exc)

    t3 = threading.Thread(target=_wait_race, daemon=True)
    t3.start()
    time.sleep(0.05)
    art3.report_finished("canceled")
    art3.disposed = True
    t3.join(timeout=5.0)
    assert not race_err
    assert race_outcome == [{"error": "canceled"}]
    server.shutdown()


# ── P1-3: Rotated multi-line inline getContentQuads ──────────────────────────


@pytest.mark.parametrize("angle_deg", [45.0, 90.0, 180.0])
def test_p1_3_rotated_multiline_inline_get_content_quads(angle_deg: float) -> None:
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)

    def _rot(x: float, y: float) -> Tuple[float, float]:
        return (100.0 + x * ca - y * sa, 200.0 + x * sa + y * ca)

    def _rect_quad(x1: float, y1: float, x2: float, y2: float) -> List[float]:
        p1 = _rot(x1, y1)
        p2 = _rot(x2, y1)
        p3 = _rot(x2, y2)
        p4 = _rot(x1, y2)
        return [p1[0], p1[1], p2[0], p2[1], p3[0], p3[1], p4[0], p4[1]]

    # 2-line inline span with padding/border: dl=6, dt=4, dr=8, db=5.
    c_line1 = _rect_quad(0.0, 0.0, 80.0, 20.0)
    c_line2 = _rect_quad(0.0, 24.0, 60.0, 44.0)
    bm_content = _rect_quad(0.0, 0.0, 80.0, 44.0)
    bm_border = _rect_quad(-6.0, -4.0, 88.0, 49.0)

    raw = _FakeRawCDP()
    raw.handlers["DOM.getContentQuads"] = lambda _p, _s: {"quads": [c_line1, c_line2]}
    raw.handlers["DOM.getBoxModel"] = lambda _p, _s: {
        "model": {"content": bm_content, "border": bm_border}
    }
    conn, _events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(session_id="S1", target_id="F1", context_id=None)
    st.cdp_session_id = "S1"
    st.main_frame_id = "F1"
    conn._pages["S1"] = st
    conn._cdp_to_page["S1"] = st

    res = conn.send(
        "Page.getContentQuads",
        {"frameId": "F1", "objectId": "OBJ-1", "box": "border"},
        session="S1",
    )
    quads = res["quads"]
    assert len(quads) == 2

    exp1 = _rect_quad(-6.0, -4.0, 80.0, 25.0)
    exp2 = _rect_quad(0.0, 20.0, 68.0, 49.0)
    for got_q, exp_flat in ((quads[0], exp1), (quads[1], exp2)):
        for idx, key in enumerate(("p1", "p2", "p3", "p4")):
            assert got_q[key]["x"] == pytest.approx(exp_flat[idx * 2], abs=1e-6)
            assert got_q[key]["y"] == pytest.approx(exp_flat[idx * 2 + 1], abs=1e-6)


# ── P1-5: ResponseDispatcher.op_body() crash/close guard ─────────────────────


def test_p1_5_response_op_body_guards_crash_and_close() -> None:
    server, _wire, page = _make_page_on_server()
    send_called: List[str] = []
    page.send = lambda cmd, _p: (send_called.append(cmd), {"base64body": ""})[1]  # type: ignore[method-assign]
    page.lifecycle = types.SimpleNamespace(_gone=False)
    try:
        req = RequestDispatcher(
            server,
            page,
            {"requestId": "R-BODY-1", "url": "http://x.test/", "method": "GET", "headers": [], "frameId": "F-MAIN"},
        )
        resp = ResponseDispatcher(server, req, {"status": 200, "statusText": "OK", "headers": []})
        page._crashed = True
        with pytest.raises(TargetClosedError, match="Page crashed"):
            resp.op_body({})
        assert send_called == []

        page._crashed = False
        page._announced_closed = True
        with pytest.raises(TargetClosedError, match="closed"):
            resp.op_body({})
        assert send_called == []
    finally:
        server.shutdown()


# ── P1-6: chromium_cache_root() security fallback ────────────────────────────


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="requires non-root POSIX permissions",
)
def test_p1_6_chromium_cache_root_enforces_0o700_and_rejects_symlink_or_wide_mode(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    uid = os.getuid()
    monkeypatch.delenv(cdp_engine.CHROMIUM_CACHE_ENV, raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(ro_home))
    try:
        # Clean creation -> 0o700
        clean_tmp = tmp_path / "c_clean"
        clean_tmp.mkdir()
        monkeypatch.setattr(cdp_engine.tempfile, "gettempdir", lambda: str(clean_tmp))
        got_clean = cdp_engine.chromium_cache_root()
        assert got_clean == clean_tmp / f"invisible-chromium-{uid}"
        st = os.lstat(got_clean)
        assert stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
        assert st.st_uid == uid and (st.st_mode & 0o777) == 0o700

        # Pre-existing symlink -> process-private 0o700 mkdtemp
        sym_tmp = tmp_path / "c_sym"
        sym_tmp.mkdir()
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        (sym_tmp / f"invisible-chromium-{uid}").symlink_to(decoy)
        monkeypatch.setattr(cdp_engine.tempfile, "gettempdir", lambda: str(sym_tmp))
        got_sym = cdp_engine.chromium_cache_root()
        assert got_sym != sym_tmp / f"invisible-chromium-{uid}"
        st_sym = os.lstat(got_sym)
        assert stat.S_ISDIR(st_sym.st_mode) and not stat.S_ISLNK(st_sym.st_mode)
        assert st_sym.st_uid == uid and (st_sym.st_mode & 0o077) == 0

        # Pre-existing group/world-writable dir -> process-private 0o700 mkdtemp
        wide_tmp = tmp_path / "c_wide"
        wide_tmp.mkdir()
        bad = wide_tmp / f"invisible-chromium-{uid}"
        bad.mkdir()
        bad.chmod(0o755)
        monkeypatch.setattr(cdp_engine.tempfile, "gettempdir", lambda: str(wide_tmp))
        got_wide = cdp_engine.chromium_cache_root()
        assert got_wide != bad
        st_wide = os.lstat(got_wide)
        assert stat.S_ISDIR(st_wide.st_mode) and not stat.S_ISLNK(st_wide.st_mode)
        assert st_wide.st_uid == uid and (st_wide.st_mode & 0o077) == 0
    finally:
        ro_home.chmod(0o755)
