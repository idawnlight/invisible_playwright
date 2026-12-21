"""Unit tests for context close, newPage, popup adoption, and cascade disposal races."""
from __future__ import annotations

import itertools
import threading
import time
import warnings
from typing import Any, Dict, List, Optional

import pytest

from invisible_core.juggler.connection import EventListeners, TargetClosedError
from invisible_playwright._juggler.dispatcher import ProtocolException, _iter_channel_guids
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher,
    BrowserDispatcher,
    JugglerServer,
    PageDispatcher,
    RequestDispatcher,
    ResponseDispatcher,
    WritableStreamDispatcher,
)
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


class _RecordingWire:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def emit_message(self, message: Dict[str, Any]) -> None:
        with self._lock:
            self.messages.append(message)


class _ScriptedEngine(EventListeners):
    """Programmable Juggler engine for deterministic context/page/popup races."""

    def __init__(self, *, auto_attach: bool = True, auto_ready: bool = True) -> None:
        super().__init__()
        closes_with_the_test(self)
        self.auto_attach = auto_attach
        self.auto_ready = auto_ready
        self._ctx_seq = itertools.count(1)
        self._target_seq = itertools.count(1)
        self.sessions: Dict[str, str] = {}
        self.removed_contexts: List[str] = []
        self.remove_gate: Optional[threading.Event] = None
        self.remove_entered = threading.Event()
        self.on_new_page: Optional[Any] = None

    def startup_send(self, method: str, params: Optional[Dict] = None) -> Dict:
        return {}

    def post(self, method: str, params: Optional[Dict] = None, session: Optional[str] = None) -> None:
        pass

    def emit_page_birth(
        self,
        target: str,
        session: str,
        context_id: Optional[str],
        *,
        opener_id: Optional[str] = None,
        emit_frame: bool = True,
        emit_ready: bool = True,
    ) -> None:
        self.sessions[target] = session
        info: Dict[str, Any] = {
            "targetId": target,
            "type": "page",
            "browserContextId": context_id,
        }
        if opener_id:
            info["openerId"] = opener_id
        self.dispatch_event(
            "Browser.attachedToTarget",
            {"sessionId": session, "targetInfo": info},
            None,
        )
        if emit_frame:
            self.dispatch_event(
                "Page.frameAttached",
                {"frameId": "f-" + target, "parentFrameId": None},
                session,
            )
            for world in ("", "utility"):
                self.dispatch_event(
                    "Runtime.executionContextCreated",
                    {
                        "executionContextId": f"e-{target}-{world}",
                        "auxData": {"frameId": "f-" + target, "name": world},
                    },
                    session,
                )
        if emit_ready:
            self.dispatch_event("Page.ready", {}, session)

    def send(
        self,
        method: str,
        params: Optional[Dict] = None,
        session: Optional[str] = None,
        timeout: Optional[float] = 30.0,
    ) -> Dict:
        params = params or {}
        if method == "Browser.createBrowserContext":
            return {"browserContextId": f"c{next(self._ctx_seq)}"}
        if method == "Browser.removeBrowserContext":
            cid = params.get("browserContextId")
            self.removed_contexts.append(str(cid))
            self.remove_entered.set()
            if self.remove_gate is not None:
                self.remove_gate.wait(5.0)
            return {}
        if method == "Browser.newPage":
            if self.on_new_page is not None:
                return self.on_new_page(params)
            n = next(self._target_seq)
            target, sid = f"t{n}", f"s{n}"
            if self.auto_attach:
                self.emit_page_birth(
                    target,
                    sid,
                    params.get("browserContextId"),
                    emit_ready=self.auto_ready,
                )
            return {"targetId": target}
        if method == "Page.close":
            target = next((t for t, s in self.sessions.items() if s == session), None)
            if target:
                self.dispatch_event(
                    "Browser.detachedFromTarget",
                    {"targetId": target, "sessionId": session},
                    None,
                )
            return {}
        return {}


def _make_world(*, auto_attach: bool = True, auto_ready: bool = True):
    server = JugglerServer()
    wire = _RecordingWire()
    server.attach(wire)
    conn = _ScriptedEngine(auto_attach=auto_attach, auto_ready=auto_ready)
    browser = BrowserDispatcher(server, None, conn, "firefox/1")
    ctx_guid = browser.op_new_context({})["context"]["guid"]
    context = server.object(ctx_guid)
    return server, wire, conn, browser, context


def _validate_wire(messages: List[Dict[str, Any]]) -> None:
    live_parent: Dict[str, Optional[str]] = {"": None}

    def drop(root: str) -> None:
        dead = {root}
        changed = True
        while changed:
            changed = False
            for g, p in list(live_parent.items()):
                if g not in dead and p in dead:
                    dead.add(g)
                    changed = True
        for g in dead:
            live_parent.pop(g, None)

    for idx, msg in enumerate(messages):
        method = msg.get("method")
        guid = msg.get("guid")
        params = msg.get("params") or {}
        if method == "__create__":
            assert guid in live_parent, f"#{idx} create under dead parent {guid}: {msg}"
            for ref in _iter_channel_guids(params.get("initializer") or {}):
                assert ref in live_parent, f"#{idx} create names dead ref {ref}: {msg}"
            live_parent[params["guid"]] = guid
        elif method == "__adopt__":
            assert guid in live_parent and params["guid"] in live_parent, f"#{idx} bad adopt: {msg}"
            live_parent[params["guid"]] = guid
        elif method == "__dispose__":
            assert guid in live_parent, f"#{idx} double/unknown dispose {guid}"
            drop(guid)
        else:
            assert guid in live_parent, f"#{idx} event on dead {guid}: {msg}"
            for ref in _iter_channel_guids(params):
                assert ref in live_parent, f"#{idx} event names dead ref {ref}: {msg}"


def test_context_op_close_is_idempotent_under_concurrent_callers() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        conn.remove_gate = threading.Event()
        barrier = threading.Barrier(4)
        finished = [False] * 4
        errors: List[BaseException] = []

        def closer(idx: int) -> None:
            try:
                barrier.wait(5)
                context.op_close({})
                finished[idx] = True
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=closer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()

        assert conn.remove_entered.wait(5)
        assert context.is_closing_or_closed is True
        # Non-winning threads must wait until the winning close finishes.
        time.sleep(0.05)
        assert not any(finished)

        conn.remove_gate.set()
        for t in threads:
            t.join(5)
        assert not errors
        assert all(finished)
        assert len(conn.removed_contexts) == 1
        closes = [m for m in wire.messages if m.get("guid") == context.guid and m.get("method") == "close"]
        disposes = [m for m in wire.messages if m.get("guid") == context.guid and m.get("method") == "__dispose__"]
        assert len(closes) == 1
        assert len(disposes) == 1
        _validate_wire(wire.messages)
    finally:
        server.shutdown()


def test_new_page_wakes_immediately_with_target_closed_error_when_context_closes() -> None:
    server, wire, conn, browser, context = _make_world(auto_attach=False)
    try:
        entered_wait = threading.Event()
        orig_wait = browser._wait_for_page

        def wrapped_wait(target_id, timeout, context=None):
            entered_wait.set()
            return orig_wait(target_id, timeout, context=context)

        browser._wait_for_page = wrapped_wait  # type: ignore[method-assign]
        caught: List[BaseException] = []

        def run_new_page() -> None:
            try:
                context.op_new_page({"pageNumber": 0})
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)

        t = threading.Thread(target=run_new_page)
        t.start()
        assert entered_wait.wait(5)

        t0 = time.monotonic()
        context.op_close({})
        t.join(5)
        elapsed = time.monotonic() - t0
        assert not t.is_alive()
        assert elapsed < 3.0, f"op_new_page hung {elapsed:.2f}s instead of waking immediately"
        assert len(caught) == 1 and isinstance(caught[0], TargetClosedError), caught
    finally:
        server.shutdown()


def test_requested_page_gone_during_wait_until_ready_never_returns_dead_channel() -> None:
    server, wire, conn, browser, context = _make_world(auto_attach=True, auto_ready=False)
    try:
        caught: List[BaseException] = []

        def run_new_page() -> None:
            try:
                context.op_new_page({"pageNumber": 0})
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)

        t = threading.Thread(target=run_new_page)
        t.start()

        # Wait until the requested target enters waiting state, then detach it before Page.ready.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with browser._targets_lock:
                ad = browser._adoptions.get("t1")
                if ad is not None and ad.state == "waiting":
                    break
            time.sleep(0.005)
        else:
            pytest.fail("adoption never reached waiting state")

        conn.dispatch_event(
            "Browser.detachedFromTarget",
            {"targetId": "t1", "sessionId": "s1"},
            None,
        )
        t.join(5)
        assert not t.is_alive()
        assert len(caught) == 1 and isinstance(caught[0], TargetClosedError), caught
        _validate_wire(wire.messages)
    finally:
        server.shutdown()


def test_number_of_requested_distinguishes_requested_page_from_concurrent_stray_popup() -> None:
    server, wire, conn, browser, context = _make_world(auto_attach=False)
    try:
        stray_result: List[Any] = []
        req_result: List[Any] = []

        with browser._asking(context.context_id) as answered:
            t_stray = threading.Thread(
                target=lambda: stray_result.append(
                    browser._number_of_requested("t-stray", context.context_id, timeout=5.0)
                )
            )
            t_req = threading.Thread(
                target=lambda: req_result.append(
                    browser._number_of_requested("t-req", context.context_id, timeout=5.0)
                )
            )
            t_stray.start()
            t_req.start()
            time.sleep(0.02)
            answered("t-req", 7)

        t_stray.join(5)
        t_req.join(5)
        assert req_result == [(7, True)]
        assert len(stray_result) == 1 and stray_result[0][1] is False
    finally:
        server.shutdown()


def test_spontaneous_popup_to_closing_or_closed_context_drops_silently_and_prevents_buffer_leak() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        cid = context.context_id
        context.op_close({})
        assert browser._context_for_popup(cid) is None

        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            conn.emit_page_birth("t-late", "s-late", cid, emit_ready=True)
            # Late events on the forgotten session must not re-populate _buffered.
            conn.dispatch_event("Page.eventFired", {"name": "load", "frameId": "f-t-late"}, "s-late")

        assert caught_warnings == [], [str(w.message) for w in caught_warnings]
        assert conn.handler_errors == []
        assert "t-late" not in browser._sessions
        assert "s-late" not in browser._buffered
        assert "s-late" in browser._forgotten_sessions
        _validate_wire(wire.messages)
    finally:
        server.shutdown()


def test_opener_closed_before_popup_build_strips_opener_channel_and_keeps_is_popup() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        opener_guid = context.op_new_page({"pageNumber": 0})["page"]["guid"]
        opener = server.object(opener_guid)
        opener_target = opener.target_id

        # Pause the popup adoption right after _spawn_adoption captured `opener`,
        # close `opener`, and let PageDispatcher._build run with a disposed opener.
        entered_building = threading.Event()
        resume_building = threading.Event()
        orig_enter = browser._enter_building

        def hooked_enter(adoption, requested):
            orig_enter(adoption, requested)
            if adoption.target_id == "t-pop":
                entered_building.set()
                resume_building.wait(5.0)

        browser._enter_building = hooked_enter  # type: ignore[method-assign]

        conn.emit_page_birth("t-pop", "s-pop", context.context_id, opener_id=opener_target, emit_ready=True)
        assert entered_building.wait(5.0)
        opener.announce_closed()
        assert opener.disposed is True
        resume_building.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with browser._targets_lock:
                popup = browser._page_targets.get("t-pop")
            if popup is not None:
                break
            time.sleep(0.005)
        else:
            pytest.fail("popup was never adopted")

        assert "opener" not in popup.initializer
        assert popup._is_popup is True
        _validate_wire(wire.messages)
    finally:
        server.shutdown()


def test_enter_announced_racing_context_close_never_emits_page_after_context_close() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        at_announce = threading.Event()
        release_announce = threading.Event()
        orig_enter = browser._enter_announced

        def hooked_announce(adoption, page, ctx):
            if adoption.target_id == "t-race":
                at_announce.set()
                release_announce.wait(5.0)
            return orig_enter(adoption, page, ctx)

        browser._enter_announced = hooked_announce  # type: ignore[method-assign]
        conn.emit_page_birth("t-race", "s-race", context.context_id, emit_ready=True)
        assert at_announce.wait(5.0)

        closer = threading.Thread(target=context.op_close, args=({},))
        closer.start()
        # Release adoption concurrently with context close.
        release_announce.set()
        closer.join(5.0)
        assert not closer.is_alive()

        # Wait for the adoption thread to finish.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with browser._targets_lock:
                if "t-race" not in browser._adoptions:
                    break
            time.sleep(0.005)

        # Every emitted wire message must satisfy strict client liveness invariants.
        _validate_wire(wire.messages)
        assert not context.pages
    finally:
        server.shutdown()


def test_ancestor_cascade_disposal_releases_page_listeners_and_browser_registries() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        page_guid = context.op_new_page({"pageNumber": 0})["page"]["guid"]
        page = server.object(page_guid)
        assert page._route_juggler_event in conn._listeners
        assert page.target_id in browser._page_targets

        # Dispose browser directly (ancestor cascade, bypassing PageDispatcher.announce_closed).
        browser.dispose()

        assert page.disposed is True
        assert page._announced_closed is True
        assert page._route_juggler_event not in conn._listeners
        assert page.target_id not in browser._page_targets
        assert page.session in browser._forgotten_sessions
        _validate_wire(wire.messages)
    finally:
        server.shutdown()


def test_disposed_response_and_request_are_filtered_out_of_accessors_and_events() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        page_guid = context.op_new_page({"pageNumber": 0})["page"]["guid"]
        page = server.object(page_guid)

        page._on_juggler_event(
            "Network.requestWillBeSent",
            {
                "requestId": "R1",
                "url": "http://127.0.0.1/",
                "method": "GET",
                "frameId": page.main_frame_id,
                "navigationId": "N1",
                "isIntercepted": False,
                "headers": [],
            },
        )
        page._on_juggler_event(
            "Network.responseReceived",
            {"requestId": "R1", "status": 200, "statusText": "OK", "headers": []},
        )
        req = page._requests["R1"]
        resp = req.response
        assert resp is not None

        # Simulate GC disposing the Response before Request finishes.
        resp.dispose()
        assert req.response is None
        assert req.op_response({}) == {"response": None}
        assert page.navigation_response("N1") is None

        wire.messages.clear()
        page._on_juggler_event("Network.requestFinished", {"requestId": "R1"})
        finished_ev = next(m for m in wire.messages if m.get("method") == "requestFinished")
        assert finished_ev["params"]["response"] is None

        # Now dispose the Request itself and confirm op_requests & navigation_document filter it out.
        req.dispose()
        assert page.op_requests({}) == {"requests": []}
        assert page.navigation_document("N1") == {}
        assert page.navigation_response("N1") is None

        # JugglerServer.object raises TargetClosedError for disposed guids and ProtocolException for unknown.
        with pytest.raises(TargetClosedError):
            server.object(req.guid)
        with pytest.raises(ProtocolException):
            server.object("request@never")
    finally:
        server.shutdown()


def test_context_close_releases_writable_streams_before_removing_upload_folders() -> None:
    server, wire, conn, browser, context = _make_world()
    try:
        res = context.op_create_temp_files({"items": [{"name": "a.txt", "lastModifiedMs": 0}]})
        stream_guid = res["writableStreams"][0]["guid"]
        stream = server.object(stream_guid)
        assert isinstance(stream, WritableStreamDispatcher)

        release_order: List[str] = []
        orig_stream_rel = stream.released
        orig_ctx_rel = context.released

        def track_stream() -> None:
            release_order.append("stream")
            orig_stream_rel()

        def track_ctx() -> None:
            assert stream._file.closed, "WritableStream FD must be closed before BrowserContext.released()"
            release_order.append("context")
            orig_ctx_rel()

        stream.released = track_stream  # type: ignore[method-assign]
        context.released = track_ctx  # type: ignore[method-assign]

        context.op_close({})
        assert release_order == ["stream", "context"]
        _validate_wire(wire.messages)
    finally:
        server.shutdown()
