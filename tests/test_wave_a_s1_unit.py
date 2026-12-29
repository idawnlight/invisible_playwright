"""Unit tests for Track 1 / Slice S1:
1. #592 control-plane fast lane + answers_later() + clean deferred shutdown;
2. RequestDispatcher.op_response() awaiting in-flight responses + ResponseDispatcher.op_body() event wait;
3. FrameDispatcher.op_set_content() async IIFE with lifecycle begin_content/finish_content and ReplyTimeout translation.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List, Optional

import pytest

from invisible_core.juggler import connection as juggler
from invisible_core.juggler.connection import EventListeners, ReplyTimeout, TargetClosedError
from invisible_core.juggler.lifecycle import Lifecycle
from invisible_playwright._juggler import remote
from invisible_playwright._juggler.dispatcher import Dispatcher, ProtocolException, Server
from invisible_playwright._juggler.server import (
    ArtifactDispatcher,
    BrowserContextDispatcher,
    BrowserDispatcher,
    FrameDispatcher,
    JugglerServer,
    LocalUtilsDispatcher,
    PageDispatcher,
    RequestDispatcher,
    ResponseDispatcher,
)
from invisible_playwright._juggler.transport import InProcessTransport, _error_payload
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


CONTROL_METHODS = (
    "continue",
    "fulfill",
    "abort",
    "redirectNavigationRequest",
    "accept",
    "dismiss",
    "resolve",
    "reject",
)


class _RecordingWire:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    def emit_message(self, message: Dict[str, Any]) -> None:
        self.messages.append(message)


class _FakeConn(EventListeners):
    def __init__(self, body_b64: str = "aGVsbG8=") -> None:
        super().__init__()
        closes_with_the_test(self)
        self.sent: List[tuple] = []
        self.posted: List[tuple] = []
        self._body_b64 = body_b64
        self._ctx_seq = 0
        self._page_seq = 0

    def startup_send(self, method: str, params: Optional[Dict] = None) -> Any:
        return self.send(method, params, timeout=None)

    def send(self, method: str, params: Optional[Dict] = None, session: Optional[str] = None, timeout: Any = 30) -> Any:
        self.sent.append((method, params or {}, session))
        if method == "Browser.createBrowserContext":
            self._ctx_seq += 1
            return {"browserContextId": "ctx-%d" % self._ctx_seq}
        if method == "Browser.newPage":
            self._page_seq += 1
            tid = "target-%d" % self._page_seq
            sid = "session-%d" % self._page_seq
            ctx_id = (params or {}).get("browserContextId")
            self.dispatch_event(
                "Browser.attachedToTarget",
                {"sessionId": sid, "targetInfo": {"type": "page", "targetId": tid, "browserContextId": ctx_id}},
                None,
            )
            self.dispatch_event("Page.frameAttached", {"frameId": "frame-%d" % self._page_seq}, sid)
            self.dispatch_event(
                "Page.navigationCommitted",
                {"frameId": "frame-%d" % self._page_seq, "navigationId": "nav-init", "url": "about:blank", "name": ""},
                sid,
            )
            self.dispatch_event("Page.eventFired", {"frameId": "frame-%d" % self._page_seq, "name": "DOMContentLoaded"}, sid)
            self.dispatch_event("Page.eventFired", {"frameId": "frame-%d" % self._page_seq, "name": "load"}, sid)
            self.dispatch_event("Page.ready", {}, sid)
            return {"targetId": tid}
        if method == "Network.getResponseBody":
            return {"base64body": self._body_b64, "evicted": False}
        return {}

    def post(self, method: str, params: Optional[Dict] = None, session: Optional[str] = None) -> None:
        self.posted.append((method, params or {}, session))


def _make_page_world(body_b64: str = "aGVsbG8="):
    server = JugglerServer()
    wire = _RecordingWire()
    server.attach(wire)
    conn = _FakeConn(body_b64=body_b64)
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx_guid = browser.op_new_context({})["context"]["guid"]
    context = server.object(ctx_guid)
    page_guid = context.op_new_page({"pageNumber": 0})["page"]["guid"]
    page = server.object(page_guid)
    return server, wire, conn, browser, context, page


# ---------------------------------------------------------------------------
# Item 1: Control-plane fast lane + answers_later() + prompt deferred shutdown
# ---------------------------------------------------------------------------


def test_in_process_transport_fast_lane_unblocks_when_all_regular_workers_are_busy() -> None:
    """Occupy every regular worker with a non-deferred blocking call and verify
    all 8 control-plane methods still complete immediately on the fast lane,
    with zero leaked threads after stop."""
    entered = threading.Semaphore(0)
    release = threading.Event()
    control_threads_seen: List[str] = []

    class _ProbeDispatcher(Dispatcher):
        TYPE = "Probe"
        METHODS = {
            "block": "op_block",
            **{m: "op_ctrl" for m in CONTROL_METHODS},
        }

        def op_block(self, params: Dict) -> Any:
            entered.release()
            assert release.wait(10), "blocking worker was never released"
            return {"slot": params["slot"]}

        def op_ctrl(self, params: Dict) -> Any:
            control_threads_seen.append(threading.current_thread().name)
            return {"ok": params["name"]}

    async def scenario() -> Dict[int, Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        server = Server()
        transport = InProcessTransport(loop, server)
        replies: Dict[int, Dict[str, Any]] = {}
        events: Dict[int, asyncio.Event] = {}

        def on_msg(msg: Dict[str, Any]) -> None:
            mid = msg.get("id")
            if mid in events:
                replies[mid] = msg
                events[mid].set()

        transport.on_message = on_msg
        await transport.connect()
        probe = _ProbeDispatcher(server, None)
        try:
            # Fill every regular worker slot.
            for slot in range(transport.WORKERS):
                mid = slot + 1
                events[mid] = asyncio.Event()
                transport.send({"id": mid, "guid": probe.guid, "method": "block", "params": {"slot": slot}})
            for _ in range(transport.WORKERS):
                assert await loop.run_in_executor(None, entered.acquire, True, 5), "regular workers did not saturate"

            # Now send all 8 control-plane methods while every regular worker is blocked.
            for offset, method in enumerate(CONTROL_METHODS):
                mid = 100 + offset
                events[mid] = asyncio.Event()
                transport.send({"id": mid, "guid": probe.guid, "method": method, "params": {"name": method}})

            for offset in range(len(CONTROL_METHODS)):
                await asyncio.wait_for(events[100 + offset].wait(), 5)

            release.set()
            for slot in range(transport.WORKERS):
                await asyncio.wait_for(events[slot + 1].wait(), 5)
        finally:
            release.set()
            transport.request_stop()
            await asyncio.wait_for(transport.wait_until_stopped(), 15)
        return replies

    replies = asyncio.run(scenario())
    for offset, method in enumerate(CONTROL_METHODS):
        assert replies[100 + offset] == {"id": 100 + offset, "result": {"ok": method}}
    assert len(control_threads_seen) == len(CONTROL_METHODS)
    assert all("ctrl" in name for name in control_threads_seen), control_threads_seen
    leftover = [
        t.name for t in threading.enumerate()
        if t.name.startswith(("juggler-ctrl-", "juggler-shutdown", "invpw-answer-later"))
        or (t.name.startswith("juggler-") and t.name[len("juggler-"):].isdigit())
    ]
    assert leftover == [], leftover


def test_remote_endpoint_fast_lane_unblocks_when_all_regular_workers_are_busy() -> None:
    """RemoteEndpoint must also dedicate control-plane workers so saturated
    regular workers never block route/dialog/binding replies, and close() joins them."""
    entered = threading.Semaphore(0)
    release = threading.Event()
    control_threads_seen: List[str] = []

    class _ProbeDispatcher(Dispatcher):
        TYPE = "Probe"
        METHODS = {
            "block": "op_block",
            **{m: "op_ctrl" for m in CONTROL_METHODS},
        }

        def op_block(self, params: Dict) -> Any:
            entered.release()
            assert release.wait(10), "remote blocking worker was never released"
            return {"slot": params["slot"]}

        def op_ctrl(self, params: Dict) -> Any:
            control_threads_seen.append(threading.current_thread().name)
            return {"ok": params["name"]}

    server = remote._SharedServer()
    bt = remote.SharedBrowserType(server)
    LocalUtilsDispatcher(server)
    conn = _FakeConn()
    browser = remote.SharedBrowserDispatcher(server, bt, conn, "162.0")
    endpoint = remote.RemoteEndpoint(server, bt, browser)

    class _ImmediateLoop:
        def call_soon_threadsafe(self, fn, *args):
            fn(*args)

    client = remote.RemoteClient(endpoint, None, _ImmediateLoop(), {})
    got: Dict[int, threading.Event] = {}
    replies: Dict[int, Dict[str, Any]] = {}

    def capture(msg: Dict[str, Any]) -> None:
        mid = msg.get("id")
        if mid in got:
            replies[mid] = msg
            got[mid].set()

    client.post_message = capture  # type: ignore[assignment]
    probe = _ProbeDispatcher(server, None)

    endpoint.start()
    try:
        for slot in range(endpoint.WORKERS):
            mid = slot + 1
            got[mid] = threading.Event()
            endpoint._jobs.put((client, {"id": mid, "guid": probe.guid, "method": "block", "params": {"slot": slot}}))
        for _ in range(endpoint.WORKERS):
            assert entered.acquire(timeout=5), "remote regular workers did not saturate"

        for offset, method in enumerate(CONTROL_METHODS):
            mid = 100 + offset
            got[mid] = threading.Event()
            endpoint._enqueue(client, {"id": mid, "guid": probe.guid, "method": method, "params": {"name": method}})

        for offset, method in enumerate(CONTROL_METHODS):
            assert got[100 + offset].wait(5), "control-plane method %s stalled on RemoteEndpoint" % method
            assert replies[100 + offset] == {"id": 100 + offset, "result": {"ok": method}}

        release.set()
        for slot in range(endpoint.WORKERS):
            assert got[slot + 1].wait(5)
    finally:
        release.set()
        endpoint.close()
        server.shutdown()

    assert len(control_threads_seen) == len(CONTROL_METHODS)
    assert all("ctrl" in name for name in control_threads_seen), control_threads_seen
    leftover = [t.name for t in threading.enumerate() if t.name.startswith(("invpw-remote-", "invpw-answer-later"))]
    assert leftover == [], leftover


def test_answers_later_declares_all_blocking_operations() -> None:
    server, _wire, _conn, _browser, context, page = _make_page_world()
    try:
        frame = page.frame
        frame_expected = (
            "goto", "setContent", "waitForLoadState", "waitForSelector",
            "waitForFunction", "waitForTimeout", "expect", "click", "dblclick",
            "hover", "tap", "check", "uncheck", "fill", "type", "press",
            "focus", "selectOption", "selectText", "setInputFiles",
            "dragAndDrop", "dispatchEvent",
        )
        for m in frame_expected:
            assert frame.answers_later(m, {}) is True, "FrameDispatcher missing answers_later for %s" % m
        for m in ("title", "content", "evaluateExpression", "querySelector"):
            assert frame.answers_later(m, {}) is False, "FrameDispatcher should not defer %s" % m

        for m in ("goBack", "goForward", "reload", "screenshot"):
            assert page.answers_later(m, {}) is True, "PageDispatcher missing answers_later for %s" % m
        for m in ("close", "bringToFront", "setViewportSize"):
            assert page.answers_later(m, {}) is False

        for m in ("newPage", "storageState", "setStorageState"):
            assert context.answers_later(m, {}) is True, "BrowserContextDispatcher missing answers_later for %s" % m
        for m in ("close", "cookies", "addCookies"):
            assert context.answers_later(m, {}) is False

        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-later", "url": "http://127.0.0.1/x", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req = page._requests["R-later"]
        assert req.answers_later("response", {}) is True
        assert req.answers_later("failure", {}) is False
        page._on_juggler_event(
            "Network.responseReceived",
            {"requestId": "R-later", "status": 200, "statusText": "OK", "headers": []},
        )
        assert req.answers_later("response", {}) is False
        resp = req.response
        assert resp is not None
        for m in ("body", "sizes"):
            assert resp.answers_later(m, {}) is True
        assert resp.answers_later("rawResponseHeaders", {}) is False

        artifact = ArtifactDispatcher(server, context, "art-1", "/tmp/nonexistent-art-1")
        for m in ("pathAfterFinished", "saveAs", "saveAsStream", "stream", "failure", "delete"):
            assert artifact.answers_later(m, {}) is True
        for m in ("cancel",):
            assert artifact.answers_later(m, {}) is False
    finally:
        server.shutdown()


def test_deferred_blocking_calls_exit_promptly_on_server_shutdown() -> None:
    """Deferred waitForTimeout / Request.response / Artifact.failure must exit
    promptly when the transport stops instead of hanging DEFERRED_WAIT_S (15s)."""
    async def scenario() -> float:
        loop = asyncio.get_running_loop()
        server = JugglerServer()
        transport = InProcessTransport(loop, server)
        transport.on_message = lambda _msg: None
        await transport.connect()
        conn = _FakeConn()
        browser = BrowserDispatcher(server, None, conn, "162.0")
        ctx = server.object(browser.op_new_context({})["context"]["guid"])
        page = server.object(ctx.op_new_page({"pageNumber": 0})["page"]["guid"])
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-hang", "url": "http://127.0.0.1/hang", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req = page._requests["R-hang"]
        artifact = ArtifactDispatcher(server, ctx, "art-hang", "/tmp/art-hang")

        transport.send({"id": 1, "guid": page.frame.guid, "method": "waitForTimeout", "params": {"waitTimeout": 30000}})
        transport.send({"id": 2, "guid": req.guid, "method": "response", "params": {}})
        transport.send({"id": 3, "guid": artifact.guid, "method": "failure", "params": {}})
        await asyncio.sleep(0.15)

        t0 = time.monotonic()
        transport.request_stop()
        await asyncio.wait_for(transport.wait_until_stopped(), 10)
        return time.monotonic() - t0

    elapsed = asyncio.run(scenario())
    assert elapsed < 3.0, "shutdown stalled on deferred calls: %.2fs" % elapsed
    assert not [t for t in threading.enumerate() if t.name == "invpw-answer-later"]


# ---------------------------------------------------------------------------
# Item 2: RequestDispatcher.op_response() + ResponseDispatcher.op_body()
# ---------------------------------------------------------------------------


def test_request_response_waits_for_response_received() -> None:
    server, _wire, _conn, _browser, _context, page = _make_page_world()
    try:
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R1", "url": "http://127.0.0.1/slow", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req = page._requests["R1"]
        result: Dict[str, Any] = {}
        done = threading.Event()

        def waiter() -> None:
            result["value"] = req.op_response({})
            done.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.08)
        assert not done.is_set(), "op_response returned before responseReceived"

        page._on_juggler_event(
            "Network.responseReceived",
            {"requestId": "R1", "status": 200, "statusText": "OK", "headers": []},
        )
        assert done.wait(5), "op_response did not wake on responseReceived"
        assert result["value"] == {"response": req.response.channel}
    finally:
        server.shutdown()


def test_request_response_returns_none_on_failed_finished_or_page_closed() -> None:
    server, _wire, _conn, _browser, _context, page = _make_page_world()
    try:
        # 1. Network.requestFailed -> None
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-fail", "url": "http://127.0.0.1/fail", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req_fail = page._requests["R-fail"]
        out_fail: Dict[str, Any] = {}
        t1 = threading.Thread(target=lambda: out_fail.setdefault("v", req_fail.op_response({})), daemon=True)
        t1.start()
        time.sleep(0.05)
        page._on_juggler_event("Network.requestFailed", {"requestId": "R-fail", "errorCode": "aborted"})
        t1.join(5)
        assert out_fail["v"] == {"response": None}

        # 2. Network.requestFinished with no response -> None
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-fin", "url": "http://127.0.0.1/fin", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req_fin = page._requests["R-fin"]
        out_fin: Dict[str, Any] = {}
        t2 = threading.Thread(target=lambda: out_fin.setdefault("v", req_fin.op_response({})), daemon=True)
        t2.start()
        time.sleep(0.05)
        page._on_juggler_event("Network.requestFinished", {"requestId": "R-fin"})
        t2.join(5)
        assert out_fin["v"] == {"response": None}

        # 3. Page closed without crash while in flight -> None
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-close", "url": "http://127.0.0.1/close", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req_close = page._requests["R-close"]
        out_close: Dict[str, Any] = {}
        t3 = threading.Thread(target=lambda: out_close.setdefault("v", req_close.op_response({})), daemon=True)
        t3.start()
        time.sleep(0.05)
        page.announce_closed()
        t3.join(5)
        assert out_close["v"] == {"response": None}
    finally:
        server.shutdown()


def test_request_response_raises_target_closed_on_page_crash() -> None:
    server, _wire, _conn, _browser, _context, page = _make_page_world()
    try:
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-crash", "url": "http://127.0.0.1/crash", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        req = page._requests["R-crash"]
        caught: List[BaseException] = []

        def waiter() -> None:
            try:
                req.op_response({})
            except BaseException as exc:
                caught.append(exc)

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)
        page._on_juggler_event("Page.crashed", {})
        t.join(5)
        assert len(caught) == 1
        assert isinstance(caught[0], TargetClosedError)
        assert "Page crashed" in str(caught[0])
    finally:
        server.shutdown()


def test_response_op_body_waits_on_finished_event_without_sleep_poll(monkeypatch) -> None:
    server, _wire, _conn, _browser, _context, page = _make_page_world(body_b64="b2s=")
    try:
        page._on_juggler_event(
            "Network.requestWillBeSent",
            {"requestId": "R-body", "url": "http://127.0.0.1/body", "method": "GET", "frameId": page.main_frame_id, "headers": []},
        )
        page._on_juggler_event(
            "Network.responseReceived",
            {"requestId": "R-body", "status": 200, "statusText": "OK", "headers": []},
        )
        req = page._requests["R-body"]
        resp = req.response
        assert resp is not None

        def forbid_sleep(_seconds: float) -> None:
            raise AssertionError("op_body must wait on _finished_event, not time.sleep")

        monkeypatch.setattr("invisible_playwright._juggler.server.time.sleep", forbid_sleep)
        out: Dict[str, Any] = {}
        done = threading.Event()

        def reader() -> None:
            out["v"] = resp.op_body({})
            done.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        # Give reader a moment to block on _finished_event.wait().
        threading.Event().wait(0.08)
        assert not done.is_set(), "op_body returned before requestFinished"
        page._on_juggler_event("Network.requestFinished", {"requestId": "R-body"})
        assert done.wait(5), "op_body did not wake on requestFinished"
        assert out["v"] == {"binary": "b2s="}
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Item 3: FrameDispatcher.op_set_content()
# ---------------------------------------------------------------------------


def test_op_set_content_validates_wait_until_and_runs_async_iife(monkeypatch) -> None:
    server, wire, _conn, _browser, _context, page = _make_page_world()
    try:
        frame = page.frame
        with pytest.raises(ProtocolException):
            frame.op_set_content({"html": "<p>x</p>", "waitUntil": "bogus"})

        calls: List[str] = []
        scripts: List[str] = []
        orig_begin = page.lifecycle.begin_content
        orig_finish = page.lifecycle.finish_content

        def spy_begin(fid: str) -> None:
            calls.append("begin:" + fid)
            orig_begin(fid)

        def spy_finish(fid: str, reached) -> None:
            calls.append("finish:" + fid + ":" + ",".join(sorted(reached)))
            orig_finish(fid, reached)

        def fake_eval(fid: str, expr: str, *, by_value: bool = True, timeout: Any = 30.0, repeatable: bool = False):
            calls.append("eval:" + fid)
            scripts.append(expr)
            assert "load" not in page.lifecycle.frames[fid].states
            assert "domcontentloaded" not in page.lifecycle.frames[fid].states
            return {"dcl": True, "loaded": True}

        monkeypatch.setattr(page.lifecycle, "begin_content", spy_begin)
        monkeypatch.setattr(page.lifecycle, "finish_content", spy_finish)
        monkeypatch.setattr(page.injected, "evaluate_in_caller", fake_eval)

        wire.messages.clear()
        frame.op_set_content({"html": "<p>hi</p>", "waitUntil": "load", "timeout": 5000})

        assert calls[0] == "begin:" + frame.frame_id
        assert calls[1] == "eval:" + frame.frame_id
        assert calls[2].startswith("finish:" + frame.frame_id)
        script = scripts[0]
        assert script.startswith("(async () => {")
        assert "EventTarget.prototype.addEventListener" in script
        assert script.index("document.open()") < script.index("add.call(document, 'DOMContentLoaded'")
        assert script.index("add.call(document, 'DOMContentLoaded'") < script.index("document.write(")
        assert script.index("add.call(window, 'load'") < script.index("document.write(")
        assert script.index("document.write(") < script.index("document.close()")
        assert "document.readyState" in script

        ls_events = [m["params"] for m in wire.messages if m.get("method") == "loadstate" and m.get("guid") == frame.guid]
        assert {"remove": "load"} in ls_events
        assert {"add": "domcontentloaded"} in ls_events
        assert {"add": "load"} in ls_events
        assert {"commit", "domcontentloaded", "load"}.issubset(page.lifecycle.frames[frame.frame_id].states)
    finally:
        server.shutdown()


def test_op_set_content_translates_reply_timeout_to_timeout_error(monkeypatch) -> None:
    server, _wire, _conn, _browser, _context, page = _make_page_world()
    try:
        frame = page.frame

        def timeout_eval(*_args, **_kwargs):
            raise ReplyTimeout("Runtime.evaluate: no response in 0.5s")

        monkeypatch.setattr(page.injected, "evaluate_in_caller", timeout_eval)
        with pytest.raises(TimeoutError) as exc_info:
            frame.op_set_content({"html": "<img src=/slow>", "waitUntil": "load", "timeout": 500})
        assert _error_payload(exc_info.value)["name"] == "TimeoutError"
    finally:
        server.shutdown()
