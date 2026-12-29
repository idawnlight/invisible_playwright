"""Unit tests for Track 1 / Slice S2:
1. browser.close() strict event order (page.close -> context.close -> browser.close) & re-entrancy;
2. context.close() download cleanup (temp files & dir deleted, unfinished canceled) & TargetClosedError;
3. #776 Sync/Async EventInfo._cancel(), EventContextManager.__enter__, PlaywrightContextManager.__exit__;
4. Page crash ("Page crashed") vs close ("Target closed") across Lifecycle, Dispatcher, Server, CDP bridge;
5. Cross-process OOPIF frame swap & top-level page session swap in CDPBridgeConnection.
"""
from __future__ import annotations

import asyncio
import collections
import gc
import os
import queue
import threading
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import greenlet
import pytest

from invisible_core.juggler import connection as juggler
from invisible_core.juggler.connection import EventListeners, TargetClosedError
from invisible_core.juggler.injected import CALLER_WORLD, UTILITY_WORLD
from invisible_core.juggler.lifecycle import Lifecycle
from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._juggler.dispatcher import Dispatcher, ProtocolException, Server
from invisible_playwright._juggler.server import (
    ArtifactDispatcher,
    BrowserContextDispatcher,
    BrowserDispatcher,
    ElementHandleDispatcher,
    JugglerServer,
    PageDispatcher,
)
from invisible_playwright._pw._impl._async_base import AsyncEventInfo
from invisible_playwright._pw._impl._errors import (
    Error as PlaywrightError,
    TargetClosedError as PlaywrightTargetClosedError,
)
from invisible_playwright._pw._impl._sync_base import EventContextManager, EventInfo
from invisible_playwright._pw.sync_api._context_manager import PlaywrightContextManager
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


# ── helpers ───────────────────────────────────────────────────────────────────


class _RecordingWire:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def emit_message(self, message: Dict[str, Any]) -> None:
        with self._lock:
            self.messages.append(message)


class _FakeJugglerConn(EventListeners):
    def __init__(self) -> None:
        super().__init__()
        closes_with_the_test(self)
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.closed = False
        self._ctx_seq = 0
        self._page_seq = 0

    def startup_send(self, method: str, params: Optional[Dict] = None) -> Any:
        return self.send(method, params, timeout=None)

    def post(
        self,
        method: str,
        params: Optional[Dict] = None,
        session: Optional[str] = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))

    def send(
        self,
        method: str,
        params: Optional[Dict] = None,
        session: Optional[str] = None,
        timeout: Any = 30,
    ) -> Any:
        p = dict(params or {})
        self.sent.append((method, p, session))
        if method == "Browser.createBrowserContext":
            self._ctx_seq += 1
            return {"browserContextId": "ctx-%d" % self._ctx_seq}
        if method == "Browser.newPage":
            self._page_seq += 1
            tid = "target-%d" % self._page_seq
            sid = "session-%d" % self._page_seq
            fid = "frame-%d" % self._page_seq
            ctx_id = p.get("browserContextId")
            self.dispatch_event(
                "Browser.attachedToTarget",
                {
                    "sessionId": sid,
                    "targetInfo": {
                        "type": "page",
                        "targetId": tid,
                        "browserContextId": ctx_id,
                    },
                },
                None,
            )
            self.dispatch_event("Page.frameAttached", {"frameId": fid}, sid)
            self.dispatch_event(
                "Page.navigationCommitted",
                {
                    "frameId": fid,
                    "navigationId": "nav-init-%d" % self._page_seq,
                    "url": "about:blank",
                    "name": "",
                },
                sid,
            )
            self.dispatch_event(
                "Page.eventFired", {"frameId": fid, "name": "DOMContentLoaded"}, sid
            )
            self.dispatch_event(
                "Page.eventFired", {"frameId": fid, "name": "load"}, sid
            )
            self.dispatch_event("Page.ready", {}, sid)
            return {"targetId": tid}
        if method == "Browser.removeBrowserContext":
            return {}
        if method == "Browser.cancelDownload":
            return {}
        return {}

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.announce_closed()


def _make_browser_world() -> Tuple[JugglerServer, _RecordingWire, _FakeJugglerConn, BrowserDispatcher]:
    server = JugglerServer()
    wire = _RecordingWire()
    server.attach(wire)
    conn = _FakeJugglerConn()
    browser = BrowserDispatcher(server, None, conn, "firefox/162")
    return server, wire, conn, browser


class _FakeRawCDP:
    def __init__(self, responses: Optional[Dict[str, Any]] = None) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.sent_async: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.failed_batches: List[Tuple[set[str], str, bool]] = []
        self.responses = dict(responses or {})

    def fail_sessions_pending(
        self,
        sessions: set[str],
        reason: str,
        *,
        closed: bool = False,
        swapped: bool = False,
    ) -> None:
        self.failed_batches.append((set(sessions), reason, closed))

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
        resp = self.responses.get(method, {})
        if isinstance(resp, Exception):
            raise resp
        return dict(resp)

    def send_async(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        on_done: Any = None,
    ) -> Any:
        payload = dict(params or {})
        self.sent_async.append((method, payload, session))
        raise AssertionError("send_async should not reach raw pipe on crashed session")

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
    conn._target_init_errors = {}
    conn._event_errors = collections.deque(maxlen=32)
    conn._initial_blank_targets = set()
    conn._seen_downloads = set()
    conn._finished_downloads = set()
    conn._download_ctx_by_guid = {}
    conn._adopt_started = True
    conn._closed = False
    conn._proxy_auth = None
    conn._launch_proxy_server = None
    conn._persistent = False
    conn._intrinsics_bootstrap = "void 0"
    conn._intrinsics_ev = "__invpw_intr_test__"
    conn._ev_queue = queue.Queue()
    events: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
    conn.add_listener(lambda m, p, s: events.append((m, dict(p), s)))
    return conn, events


# ── Item 1: browser.close() strict event order ────────────────────────────────


def test_browser_close_emits_pages_then_contexts_then_browser_close_in_order() -> None:
    server, wire, _conn, browser = _make_browser_world()
    try:
        ctx1_guid = browser.op_new_context({})["context"]["guid"]
        ctx2_guid = browser.op_new_context({})["context"]["guid"]
        ctx1: BrowserContextDispatcher = server._objects[ctx1_guid]  # type: ignore[assignment]
        ctx2: BrowserContextDispatcher = server._objects[ctx2_guid]  # type: ignore[assignment]

        p1a_guid = ctx1.op_new_page({"pageNumber": 0})["page"]["guid"]
        p1b_guid = ctx1.op_new_page({"pageNumber": 1})["page"]["guid"]
        p2a_guid = ctx2.op_new_page({"pageNumber": 2})["page"]["guid"]
        p2b_guid = ctx2.op_new_page({"pageNumber": 3})["page"]["guid"]

        wire.messages.clear()
        browser.op_close({})
        # Re-entrant / duplicate call must be a safe no-op.
        browser.op_close({})

        closes = [
            m["guid"]
            for m in wire.messages
            if m.get("method") == "close"
        ]
        # Every page, context, and browser must emit "close" exactly once.
        expected = {p1a_guid, p1b_guid, p2a_guid, p2b_guid, ctx1_guid, ctx2_guid, browser.guid}
        assert set(closes) == expected
        assert len(closes) == len(expected)

        # Each context's pages close before that context closes.
        assert closes.index(p1a_guid) < closes.index(ctx1_guid)
        assert closes.index(p1b_guid) < closes.index(ctx1_guid)
        assert closes.index(p2a_guid) < closes.index(ctx2_guid)
        assert closes.index(p2b_guid) < closes.index(ctx2_guid)

        # Every context closes before browser closes.
        assert closes.index(ctx1_guid) < closes.index(browser.guid)
        assert closes.index(ctx2_guid) < closes.index(browser.guid)

        assert ctx1._closed_event.is_set()
        assert ctx2._closed_event.is_set()
        assert browser.disposed and ctx1.disposed and ctx2.disposed
        assert hasattr(browser, "_close_lock")
    finally:
        server.shutdown()


def test_persistent_context_close_reentrant_with_browser_close() -> None:
    server, wire, _conn, browser = _make_browser_world()
    try:
        ctx = BrowserContextDispatcher(server, browser, {}, context_id=None)
        browser.contexts.append(ctx)
        page_guid = ctx.op_new_page({"pageNumber": 0})["page"]["guid"]

        wire.messages.clear()
        ctx.op_close({})

        closes = [m["guid"] for m in wire.messages if m.get("method") == "close"]
        assert closes == [page_guid, ctx.guid, browser.guid]
        assert browser.disposed and ctx.disposed
    finally:
        server.shutdown()


# ── Item 2: context.close() download cleanup & TargetClosedError ──────────────


def test_context_close_cancels_unfinished_and_deletes_download_files_and_dir(
    tmp_path: Path,
) -> None:
    server, _wire, conn, browser = _make_browser_world()
    try:
        browser._downloads_root = str(tmp_path)
        ctx1_guid = browser.op_new_context({"acceptDownloads": True})["context"]["guid"]
        ctx2_guid = browser.op_new_context({"acceptDownloads": True})["context"]["guid"]
        ctx1: BrowserContextDispatcher = server._objects[ctx1_guid]  # type: ignore[assignment]
        ctx2: BrowserContextDispatcher = server._objects[ctx2_guid]  # type: ignore[assignment]

        dl_dir1 = Path(browser._downloads_dir(ctx1.context_id))
        dl_dir2 = Path(browser._downloads_dir(ctx2.context_id))

        finished_path = dl_dir1 / "dl-done"
        finished_path.write_bytes(b"done-bytes")
        art_done = ArtifactDispatcher(server, ctx1, "dl-done", str(finished_path))
        art_done.report_finished(None)
        browser._artifacts["dl-done"] = art_done

        pending_path = dl_dir1 / "dl-pending"
        pending_cr = Path(str(pending_path) + ".crdownload")
        pending_cr.write_bytes(b"partial-bytes")
        art_pending = ArtifactDispatcher(server, ctx1, "dl-pending", str(pending_path))
        browser._artifacts["dl-pending"] = art_pending

        other_path = dl_dir2 / "dl-other"
        other_path.write_bytes(b"keep-me")
        art_other = ArtifactDispatcher(server, ctx2, "dl-other", str(other_path))
        art_other.report_finished(None)
        browser._artifacts["dl-other"] = art_other

        conn.sent.clear()
        ctx1.op_close({})

        methods = [m for m, _p, _s in conn.sent]
        assert "Browser.cancelDownload" in methods
        assert "Browser.removeBrowserContext" in methods
        assert methods.index("Browser.cancelDownload") < methods.index(
            "Browser.removeBrowserContext"
        )
        cancel_uuids = [p["uuid"] for m, p, _s in conn.sent if m == "Browser.cancelDownload"]
        assert cancel_uuids == ["dl-pending"]

        assert not finished_path.exists()
        assert not pending_path.exists()
        assert not pending_cr.exists()
        assert not dl_dir1.exists()
        assert "dl-done" not in browser._artifacts
        assert "dl-pending" not in browser._artifacts

        # Sibling context downloads remain untouched.
        assert other_path.exists()
        assert "dl-other" in browser._artifacts
    finally:
        server.shutdown()


def test_artifact_ops_raise_target_closed_error_on_disposed_and_mid_wait(
    tmp_path: Path,
) -> None:
    server, _wire, _conn, browser = _make_browser_world()
    try:
        browser._downloads_root = str(tmp_path)
        ctx_guid = browser.op_new_context({"acceptDownloads": True})["context"]["guid"]
        ctx: BrowserContextDispatcher = server._objects[ctx_guid]  # type: ignore[assignment]
        dl_dir = Path(browser._downloads_dir(ctx.context_id))

        art_wait = ArtifactDispatcher(server, ctx, "dl-wait", str(dl_dir / "dl-wait"))
        browser._artifacts["dl-wait"] = art_wait

        art_fail = ArtifactDispatcher(server, ctx, "dl-fail", str(dl_dir / "dl-fail"))
        browser._artifacts["dl-fail"] = art_fail

        caught_wait: List[BaseException] = []
        caught_fail: List[BaseException] = []
        fail_results: List[Any] = []
        started_wait = threading.Event()
        started_fail = threading.Event()

        def run_wait() -> None:
            started_wait.set()
            try:
                art_wait.op_path_after_finished({})
            except BaseException as exc:  # noqa: BLE001
                caught_wait.append(exc)

        def run_fail() -> None:
            started_fail.set()
            try:
                fail_results.append(art_fail.op_failure({}))
            except BaseException as exc:  # noqa: BLE001
                caught_fail.append(exc)

        t1 = threading.Thread(target=run_wait)
        t2 = threading.Thread(target=run_fail)
        t1.start()
        t2.start()
        assert started_wait.wait(5) and started_fail.wait(5)

        ctx.op_close({})
        t1.join(5)
        t2.join(5)
        assert not t1.is_alive() and not t2.is_alive()
        assert len(caught_wait) == 1 and isinstance(caught_wait[0], TargetClosedError)
        assert fail_results == [{"error": "canceled"}] or (
            len(caught_fail) == 1 and isinstance(caught_fail[0], TargetClosedError)
        )

        # Direct post-close calls also raise TargetClosedError (not ProtocolException).
        for op in (
            lambda: art_wait._wait(),
            lambda: art_wait.op_failure({}),
            lambda: art_wait.op_cancel({}),
            lambda: art_wait.op_delete({}),
        ):
            with pytest.raises(TargetClosedError):
                op()

        # Wire-level Server.handle calls on a disposed Artifact must ALSO raise
        # TargetClosedError (never a perimeter.refusal ProtocolException).
        for method in ("pathAfterFinished", "saveAs", "failure", "cancel", "delete"):
            with pytest.raises(TargetClosedError):
                server.handle({"guid": art_wait.guid, "method": method, "params": {}})
    finally:
        server.shutdown()


def test_cdp_bridge_remove_browser_context_prunes_download_ctx_by_guid() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-ctx-1"}})
    conn, _events = _make_cdp_bridge(raw)

    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)[
        "browserContextId"
    ]
    conn._download_ctx_by_guid["dl-1"] = cid
    conn._download_ctx_by_guid["dl-2"] = cid
    conn._download_ctx_by_guid["dl-default"] = None

    conn._send_browser_command(
        "Browser.removeBrowserContext", {"browserContextId": cid}, timeout=5.0
    )

    assert "dl-1" not in conn._download_ctx_by_guid
    assert "dl-2" not in conn._download_ctx_by_guid
    assert conn._download_ctx_by_guid == {"dl-default": None}


# ── Item 3: #776 Sync/Async EventInfo & PlaywrightContextManager teardown ─────


def test_sync_event_info_cancel_retrieves_done_exception_and_steps_pending_waiter() -> None:
    loop = asyncio.new_event_loop()
    loop_errors: List[Dict[str, Any]] = []
    loop.set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))

    g_parent = greenlet.getcurrent()
    stop_ev: Optional[asyncio.Event] = None
    cleaned_up = False

    async def driver_main() -> None:
        nonlocal stop_ev
        stop_ev = asyncio.Event()
        g_parent.switch()
        await stop_ev.wait()

    fiber = greenlet.greenlet(lambda: loop.run_until_complete(driver_main()))
    fiber.switch()

    class _FakeSyncBase:
        def __init__(self) -> None:
            self._loop = loop
            self._dispatcher_fiber = fiber

    sb = _FakeSyncBase()
    try:
        # 1. Done future with exception: _cancel() must retrieve it so no warning fires.
        failed_fut: asyncio.Future[Any] = loop.create_future()
        failed_fut.set_exception(RuntimeError("already failed"))
        info_done = EventInfo(sb, failed_fut)  # type: ignore[arg-type]
        info_done._cancel()
        del failed_fut, info_done
        gc.collect()
        assert not loop_errors, loop_errors

        # 2. Pending task: _cancel() cancels AND steps once so finally runs immediately.
        async def waiter_coro() -> None:
            nonlocal cleaned_up
            try:
                await asyncio.Future()
            finally:
                cleaned_up = True

        task = loop.create_task(waiter_coro())
        cm = EventContextManager(sb, task)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="user boom"):
            with cm:
                raise ValueError("user boom")
        assert cleaned_up is True, "Waiter finally block did not run during __exit__/_cancel"
        assert task.done() and task.cancelled()
    finally:
        assert stop_ev is not None
        stop_ev.set()
        while not fiber.dead:
            fiber.switch()
        if asyncio._get_running_loop() is loop:
            asyncio._set_running_loop(None)
        loop.close()


def test_sync_event_context_manager_enter_guards_closed_loop_and_dead_fiber() -> None:
    loop = asyncio.new_event_loop()
    dead_fiber = greenlet.greenlet(lambda: None)
    dead_fiber.switch()
    assert dead_fiber.dead

    class _FakeSyncBase:
        def __init__(self, lp: asyncio.AbstractEventLoop, fb: greenlet.greenlet) -> None:
            self._loop = lp
            self._dispatcher_fiber = fb

    fut1: asyncio.Future[Any] = loop.create_future()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(PlaywrightTargetClosedError):
            with EventContextManager(_FakeSyncBase(loop, dead_fiber), fut1):  # type: ignore[arg-type]
                pass
        loop.close()
        with pytest.raises(PlaywrightError, match="Event loop is closed"):
            with EventContextManager(_FakeSyncBase(loop, dead_fiber), fut1):  # type: ignore[arg-type]
                pass
        gc.collect()
    unawaited = [w for w in caught if "was never awaited" in str(w.message)]
    assert not unawaited, [str(w.message) for w in unawaited]


def test_async_event_info_cancel_retrieves_done_exception() -> None:
    async def _run() -> List[Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        errors: List[Dict[str, Any]] = []
        loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
        fut: asyncio.Future[Any] = loop.create_future()
        fut.set_exception(RuntimeError("async already failed"))
        info = AsyncEventInfo(fut)
        info._cancel()
        del fut, info
        gc.collect()
        return errors

    assert asyncio.run(_run()) == []


def test_playwright_context_manager_exit_clears_running_loop_and_drains_tasks() -> None:
    """Reproduces #776: fiber yields before dying while asyncio._get_running_loop() is set,
    and a pending task remains on self._loop. __exit__ must drive fiber to death, clear the
    running loop, drain pending tasks, close self._loop, and allow asyncio.run() afterward."""
    cm = PlaywrightContextManager()
    loop = asyncio.new_event_loop()
    cm._loop = loop
    cm._own_loop = True
    g_parent = greenlet.getcurrent()
    stop_called = False
    drained_task_cancelled = False

    class _FakeTransport:
        def request_stop(self) -> None:
            nonlocal stop_called
            stop_called = True
            if not close_promise.done():
                close_promise.set_result(None)

    close_promise: asyncio.Future[None] = loop.create_future()

    class _FakeClient:
        _close_promise = close_promise
        _transport = _FakeTransport()

    cm._client = _FakeClient()  # type: ignore[assignment]

    async def leaky_waiter() -> None:
        nonlocal drained_task_cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            drained_task_cancelled = True
            raise

    async def fake_main() -> None:
        loop.create_task(leaky_waiter())
        await asyncio.sleep(0)
        # Switch back to parent once (simulating initial start).
        g_parent.switch()
        await close_promise
        # Switch back to parent ONCE BEFORE fiber dies (simulating a queued callback
        # resuming g_self while loop is finishing).
        g_parent.switch()

    fiber = greenlet.greenlet(lambda: loop.run_until_complete(fake_main()))
    cm._dispatcher_fiber = fiber  # type: ignore[assignment]
    fiber.switch()
    # Simulate wait_for_future leaving asyncio._set_running_loop(loop) set.
    asyncio._set_running_loop(loop)
    assert asyncio._get_running_loop() is loop

    cm.__exit__(None, None, None)

    assert stop_called is True
    assert fiber.dead is True
    assert loop.is_closed() is True
    assert drained_task_cancelled is True
    assert asyncio._get_running_loop() is None
    # Subsequent asyncio.run() on the same thread must succeed!
    assert asyncio.run(asyncio.sleep(0, result="ok")) == "ok"


# ── Item 4: Page crash ("Page crashed") vs close ("Target closed") ────────────


def test_lifecycle_on_crashed_wakes_active_waits_with_page_crashed() -> None:
    conn = _FakeJugglerConn()
    lc = Lifecycle(conn, "S1")
    conn.dispatch_event("Page.frameAttached", {"frameId": "F1"}, "S1")
    conn.dispatch_event(
        "Page.navigationCommitted",
        {"frameId": "F1", "navigationId": "nav-1", "url": "http://x/", "name": ""},
        "S1",
    )
    conn.dispatch_event("Page.eventFired", {"frameId": "F1", "name": "DOMContentLoaded"}, "S1")
    conn.dispatch_event("Page.eventFired", {"frameId": "F1", "name": "load"}, "S1")
    conn.dispatch_event("Page.linkClicked", {"phase": "before"}, "S1")
    mark = lc.mark("F1")

    errors: Dict[str, BaseException] = {}
    started = [threading.Event() for _ in range(3)]

    def wait_state() -> None:
        started[0].set()
        try:
            lc.wait_for_state("F1", "load", navigation="nav-pending", timeout=30.0)
        except BaseException as exc:  # noqa: BLE001
            errors["state"] = exc

    def wait_nav() -> None:
        started[1].set()
        try:
            lc.wait_for_new_navigation("F1", mark, "load", timeout=30.0)
        except BaseException as exc:  # noqa: BLE001
            errors["nav"] = exc

    def wait_sig() -> None:
        started[2].set()
        try:
            lc.wait_for_action_signals("F1", mark, timeout=30.0)
        except BaseException as exc:  # noqa: BLE001
            errors["sig"] = exc

    threads = [
        threading.Thread(target=wait_state),
        threading.Thread(target=wait_nav),
        threading.Thread(target=wait_sig),
    ]
    for t in threads:
        t.start()
    for ev in started:
        assert ev.wait(5)

    lc.on_crashed()
    # Even if detach() arrives right after (Firefox sequence), "Page crashed" wins!
    lc.detach()

    for t in threads:
        t.join(5)
        assert not t.is_alive()

    for name in ("state", "nav", "sig"):
        assert isinstance(errors[name], TargetClosedError), (name, errors.get(name))
        assert "Page crashed" in str(errors[name]), (name, errors.get(name))


def test_dispatcher_close_reason_propagates_to_descendants() -> None:
    class _Node(Dispatcher):
        TYPE = "Node"
        METHODS = {"ping": "op_ping"}

        def __init__(self, server: Server, parent: Optional[Dispatcher]) -> None:
            super().__init__(server, parent, {})

        def op_ping(self, _params: Dict) -> Any:
            return {"ok": True}

    server = Server()
    wire = _RecordingWire()
    server.attach(wire)

    root_crash = _Node(server, None)
    child_crash = _Node(server, root_crash)
    grandchild_crash = _Node(server, child_crash)
    server.dispose_object(root_crash, close_reason="Page crashed")

    for obj in (root_crash, child_crash, grandchild_crash):
        with pytest.raises(TargetClosedError, match="Page crashed"):
            server.handle({"guid": obj.guid, "method": "ping", "params": {}})

    root_close = _Node(server, None)
    child_close = _Node(server, root_close)
    server.dispose_object(root_close)
    for obj in (root_close, child_close):
        with pytest.raises(TargetClosedError, match="Target page, context or browser has been closed"):
            server.handle({"guid": obj.guid, "method": "ping", "params": {}})


def test_page_crash_calls_and_post_announce_closed_report_page_crashed() -> None:
    server, wire, _conn, browser = _make_browser_world()
    try:
        ctx_guid = browser.op_new_context({})["context"]["guid"]
        ctx: BrowserContextDispatcher = server._objects[ctx_guid]  # type: ignore[assignment]
        page_guid = ctx.op_new_page({"pageNumber": 0})["page"]["guid"]
        page: PageDispatcher = server._objects[page_guid]  # type: ignore[assignment]
        frame = page.frame
        handle = ElementHandleDispatcher(server, frame, "obj-1", preview="<div>")

        wire.messages.clear()
        page._on_juggler_event("Page.crashed", {})

        assert page._crashed is True
        assert page.lifecycle._crashed is True
        assert any(
            m.get("guid") == page.guid and m.get("method") == "crash"
            for m in wire.messages
        )

        # PageDispatcher.call, FrameDispatcher.call, ElementHandleDispatcher.call, op_screenshot
        # all raise TargetClosedError("Page crashed") — NOT ProtocolException!
        with pytest.raises(TargetClosedError, match="Page crashed"):
            page.call("mouseMove", {"x": 1, "y": 2})
        with pytest.raises(TargetClosedError, match="Page crashed"):
            page.op_screenshot({})
        with pytest.raises(TargetClosedError, match="Page crashed"):
            frame.call("evaluateExpression", {"expression": "1+1"})
        with pytest.raises(TargetClosedError, match="Page crashed"):
            handle.call("textContent", {})

        # Now Firefox detaches the target -> announce_closed() disposes with close_reason="Page crashed".
        page.announce_closed()
        for target_guid, method in (
            (page.guid, "mouseMove"),
            (frame.guid, "evaluateExpression"),
            (handle.guid, "textContent"),
        ):
            with pytest.raises(TargetClosedError, match="Page crashed"):
                server.handle({"guid": target_guid, "method": method, "params": {}})
    finally:
        server.shutdown()


def test_cdp_bridge_target_crashed_raises_target_closed_page_crashed() -> None:
    raw = _FakeRawCDP()
    conn, events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(
        session_id="page-1", target_id="target-1", context_id=None
    )
    st.main_frame_id = "target-1"
    st.nav_loaders["target-1"] = "nav-1"
    conn._pages["page-1"] = st
    conn._cdp_to_page["page-1"] = st

    conn._handle_cdp_event("page-1", "Inspector.targetCrashed", {})

    assert raw.failed_batches == [({"page-1"}, "Page crashed", True)]
    assert ("Page.crashed", {}, "page-1") in events

    with pytest.raises(TargetClosedError, match="Page crashed"):
        conn.send("Page.screenshot", {"clip": {"x": 0, "y": 0, "width": 10, "height": 10}}, session="page-1")
    with pytest.raises(TargetClosedError, match="Page crashed"):
        conn.send_async("Page.dispatchKeyEvent", {"type": "keydown", "key": "a"}, session="page-1")


# ── Item 5: Cross-process frame/page swap in _cdp/bridge.py ───────────────────


def test_cdp_bridge_frame_swap_cleans_contexts_without_detaching_frame() -> None:
    raw = _FakeRawCDP()
    conn, events = _make_cdp_bridge(raw)
    st = cdp_bridge._PageSessionState(
        session_id="page-1", target_id="main-f", context_id=None
    )
    st.main_frame_id = "main-f"
    st.frame_sessions["main-f"] = "page-1"
    st.frame_sessions["sub-f"] = "page-1"
    conn._pages["page-1"] = st
    conn._cdp_to_page["page-1"] = st

    # Seed utility & caller worlds on page-1 for sub-f.
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {"context": {"id": 10, "name": "", "auxData": {"frameId": "sub-f", "isDefault": True}}},
    )
    conn._handle_cdp_event(
        "page-1",
        "Runtime.executionContextCreated",
        {"context": {"id": 11, "name": UTILITY_WORLD, "auxData": {"frameId": "sub-f", "isDefault": False}}},
    )
    old_caller = st.caller_contexts["sub-f"]
    old_util = st.utility_contexts["sub-f"]
    events.clear()

    # 1. Page.frameDetached(reason="swap") on page-1 must clean up page-1's worlds and emit
    #    Runtime.executionContextDestroyed, without emitting Page.frameDetached.
    conn._handle_cdp_event(
        "page-1", "Page.frameDetached", {"frameId": "sub-f", "reason": "swap"}
    )
    assert "sub-f" not in st.caller_contexts
    assert "sub-f" not in st.utility_contexts
    destroyed = {
        p["executionContextId"]
        for m, p, s in events
        if m == "Runtime.executionContextDestroyed" and s == "page-1"
    }
    assert destroyed == {old_caller, old_util}
    assert not any(m == "Page.frameDetached" for m, _p, _s in events)

    # 2. Attach OOPIF child session for sub-f, create worlds on it, then detach child_sid.
    conn._handle_cdp_event(
        "page-1",
        "Target.attachedToTarget",
        {
            "sessionId": "oopif-1",
            "targetInfo": {"type": "iframe", "targetId": "sub-f"},
            "waitingForDebugger": True,
        },
    )
    conn._handle_cdp_event(
        "oopif-1",
        "Runtime.executionContextCreated",
        {"context": {"id": 20, "name": "", "auxData": {"frameId": "sub-f", "isDefault": True}}},
    )
    conn._handle_cdp_event(
        "oopif-1",
        "Runtime.executionContextCreated",
        {"context": {"id": 21, "name": UTILITY_WORLD, "auxData": {"frameId": "sub-f", "isDefault": False}}},
    )
    oopif_caller = st.caller_contexts["sub-f"]
    oopif_util = st.utility_contexts["sub-f"]
    events.clear()

    conn._handle_cdp_event(
        "page-1", "Target.detachedFromTarget", {"sessionId": "oopif-1"}
    )
    assert "sub-f" not in st.caller_contexts
    assert "sub-f" not in st.utility_contexts
    assert st.frame_sessions["sub-f"] == "page-1"
    destroyed_oopif = {
        p["executionContextId"]
        for m, p, s in events
        if m == "Runtime.executionContextDestroyed" and s == "page-1"
    }
    assert destroyed_oopif == {oopif_caller, oopif_util}
    assert not any(m == "Page.frameDetached" for m, _p, _s in events)


def test_cdp_bridge_top_level_page_swap_rebinds_and_suppresses_duplicate_attach_and_old_detach() -> None:
    raw = _FakeRawCDP({"Page.navigate": {"loaderId": "loader-after-swap"}})
    conn, events = _make_cdp_bridge(raw)

    # Initial page attach (S1, T1)
    conn._handle_cdp_event(
        None,
        "Target.attachedToTarget",
        {
            "sessionId": "S1",
            "targetInfo": {"type": "page", "targetId": "T1", "url": "http://a.test/"},
            "waitingForDebugger": True,
        },
    )
    assert "S1" in conn._pages
    state = conn._pages["S1"]
    state.page_init_scripts = [{"script": "window.__init = 1;"}]
    events.clear()
    raw.posted.clear()

    # Case A: Top-level COOP/COEP swap attaches S2 as a child page under S1!
    conn._handle_cdp_event(
        "S1",
        "Target.attachedToTarget",
        {
            "sessionId": "S2",
            "targetInfo": {"type": "page", "targetId": "T1", "url": "http://b.test/coop"},
            "waitingForDebugger": True,
        },
    )

    # Must NOT emit duplicate Browser.attachedToTarget; MUST emit Runtime.executionContextsCleared on S1.
    assert not any(m == "Browser.attachedToTarget" for m, _p, _s in events)
    assert ("Runtime.executionContextsCleared", {}, "S1") in events
    # Existing state rebound onto S2 while keeping Juggler session_id == S1.
    assert list(conn._pages.keys()) == ["S1"]
    assert state.session_id == "S1"
    assert state.cdp_session_id == "S2"
    assert state.frame_sessions["T1"] == "S2"

    # CDP domains, init scripts, and runIfWaitingForDebugger posted onto S2!
    s2_methods = [m for m, _p, s in raw.posted if s == "S2"]
    assert "Page.enable" in s2_methods
    assert "Runtime.enable" in s2_methods
    assert "Page.addScriptToEvaluateOnNewDocument" in s2_methods
    assert "Runtime.runIfWaitingForDebugger" in s2_methods

    # Old swapped-out session S1 detaches -> must NOT emit Browser.detachedFromTarget or remove page!
    events.clear()
    conn._handle_cdp_event(None, "Target.detachedFromTarget", {"sessionId": "S1"})
    assert not any(m == "Browser.detachedFromTarget" for m, _p, _s in events)
    assert "S1" in conn._pages

    # Events arriving on S2 must translate onto Juggler session S1!
    conn._handle_cdp_event(
        "S2",
        "Page.frameNavigated",
        {"frame": {"id": "T1", "loaderId": "nav-coop", "url": "http://b.test/coop", "name": ""}},
    )
    assert any(
        m == "Page.navigationCommitted" and s == "S1" and p["url"] == "http://b.test/coop"
        for m, p, s in events
    )

    # Commands sent by PageDispatcher on Juggler session S1 must route onto raw CDP session S2!
    raw.sent.clear()
    conn.send("Page.navigate", {"frameId": "T1", "url": "http://c.test/"}, session="S1")
    assert ("Page.navigate", {"url": "http://c.test/", "frameId": "T1"}, "S2") in raw.sent

    # Case B: Second swap via browser-level Target.attachedToTarget with same targetId in _target_to_session!
    events.clear()
    raw.posted.clear()
    conn._handle_cdp_event(
        None,
        "Target.attachedToTarget",
        {
            "sessionId": "S3",
            "targetInfo": {"type": "page", "targetId": "T1", "url": "http://c.test/"},
            "waitingForDebugger": True,
        },
    )
    assert not any(m == "Browser.attachedToTarget" for m, _p, _s in events)
    assert ("Runtime.executionContextsCleared", {}, "S1") in events
    assert state.cdp_session_id == "S3"
    assert any(m == "Runtime.runIfWaitingForDebugger" and s == "S3" for m, _p, s in raw.posted)

    # Detaching S2 (old swapped session) does NOT close the page.
    events.clear()
    conn._handle_cdp_event(None, "Target.detachedFromTarget", {"sessionId": "S2"})
    assert not any(m == "Browser.detachedFromTarget" for m, _p, _s in events)
    assert "S1" in conn._pages

    # Finally, detaching active session S3 genuinely closes the page and emits Browser.detachedFromTarget(S1, T1)!
    events.clear()
    conn._handle_cdp_event(None, "Target.detachedFromTarget", {"sessionId": "S3"})
    assert ("Browser.detachedFromTarget", {"sessionId": "S1", "targetId": "T1"}, None) in events
    assert "S1" not in conn._pages
