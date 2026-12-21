"""Unit tests for Dispatcher/Server wire invariants, atomic disposal, and 1.66.1 prep."""
from __future__ import annotations

import asyncio
import queue
import random
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from invisible_core.juggler.connection import EventListeners
from invisible_playwright._juggler import remote
from invisible_playwright._juggler.dispatcher import (
    Deferred,
    Dispatcher,
    ProtocolException,
    Server,
    TargetClosedError,
    _iter_channel_guids,
)
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher,
    BrowserDispatcher,
    JugglerServer,
    LocalUtilsDispatcher,
    PageDispatcher,
    _engine_http_credentials,
    _normalize_http_credentials,
)
from invisible_playwright._juggler.transport import InProcessTransport
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


class _RecordingTransport:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    def emit_message(self, message: Dict[str, Any]) -> None:
        self.messages.append(message)


class _Node(Dispatcher):
    TYPE = "Node"
    METHODS = {"echo": "op_echo", "slow": "op_slow"}

    def __init__(
        self,
        server: Server,
        parent: Optional[Dispatcher],
        initializer: Optional[Dict[str, Any]] = None,
        *,
        optional_channels: tuple = (),
        on_release: Optional[Any] = None,
    ) -> None:
        self._on_release = on_release
        super().__init__(
            server,
            parent,
            initializer or {},
            optional_channels=optional_channels,
        )

    def released(self) -> None:
        if self._on_release is not None:
            self._on_release(self)

    def op_echo(self, params: Dict[str, Any]) -> Any:
        return params.get("value")

    def op_slow(self, params: Dict[str, Any]) -> Any:
        fn = params["fn"]
        return self.server.later(fn)


class _FakeContext(Dispatcher):
    TYPE = "BrowserContext"
    METHODS = {"close": "op_close"}

    def __init__(self, server: Server, parent: Optional[Dispatcher], on_release=None) -> None:
        self._on_release = on_release
        super().__init__(server, parent, {})

    def released(self) -> None:
        if self._on_release is not None:
            self._on_release(self)

    def op_close(self, params: Dict[str, Any]) -> Any:
        self.emit_and_dispose("close")
        return None


def _validate_wire_stream(messages: List[Dict[str, Any]]) -> None:
    """Strict client-side Playwright wire invariant simulator."""
    live_parent: Dict[str, Optional[str]] = {"": None}

    def drop_subtree(root_guid: str) -> None:
        to_drop = {root_guid}
        changed = True
        while changed:
            changed = False
            for g, p in list(live_parent.items()):
                if g not in to_drop and p in to_drop:
                    to_drop.add(g)
                    changed = True
        for g in to_drop:
            live_parent.pop(g, None)

    for idx, msg in enumerate(messages):
        if "id" in msg:
            if "result" in msg and msg["result"] is not None:
                for ref in _iter_channel_guids(msg["result"]):
                    assert ref in live_parent, f"msg #{idx} reply references dead guid {ref!r}: {msg}"
            continue
        method = msg.get("method")
        guid = msg.get("guid")
        params = msg.get("params") or {}
        if method == "__create__":
            assert guid in live_parent, f"msg #{idx} __create__ under dead parent {guid!r}: {msg}"
            new_guid = params["guid"]
            assert new_guid not in live_parent, f"msg #{idx} duplicate __create__ {new_guid!r}"
            init = params.get("initializer") or {}
            for ref in _iter_channel_guids(init):
                assert ref in live_parent, f"msg #{idx} __create__ initializer names dead guid {ref!r}: {msg}"
            live_parent[new_guid] = guid
        elif method == "__adopt__":
            child_guid = params["guid"]
            assert guid in live_parent, f"msg #{idx} __adopt__ dead parent {guid!r}"
            assert child_guid in live_parent, f"msg #{idx} __adopt__ dead child {child_guid!r}"
            live_parent[child_guid] = guid
        elif method == "__dispose__":
            assert guid in live_parent, f"msg #{idx} __dispose__ unknown/already-disposed {guid!r}"
            drop_subtree(guid)
        else:
            assert guid in live_parent, f"msg #{idx} event {method!r} on dead sender {guid!r}: {msg}"
            for ref in _iter_channel_guids(params):
                assert ref in live_parent, f"msg #{idx} event {method!r} names dead guid {ref!r}: {msg}"


def test_iter_channel_guids_walks_arbitrary_nesting_and_ignores_non_channels() -> None:
    payload = {
        "a": {"guid": "g1"},
        "not_a_channel": {"guid": "g-extra", "extra": 1},
        "non_str": {"guid": 42},
        "deep": [[[[({"guid": "g2"}, [{"inner": {"guid": "g3"}}])]]]],
    }
    assert list(_iter_channel_guids(payload)) == ["g1", "g2", "g3"]


def test_create_object_rejects_disposed_parent_and_runs_released_outside_lock() -> None:
    server = Server()
    wire = _RecordingTransport()
    server.attach(wire)

    parent = _Node(server, None)
    parent.dispose()
    wire.messages.clear()

    release_log: List[tuple[str, bool]] = []

    def on_release(obj: Dispatcher) -> None:
        # Verify Server._lock is NOT held when released() runs by acquiring from another thread.
        acquired_other = []

        def probe() -> None:
            got = server._lock.acquire(blocking=False)
            if got:
                server._lock.release()
            acquired_other.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(5)
        release_log.append((obj.guid, bool(acquired_other and acquired_other[0])))

    child = _Node(server, parent, on_release=on_release)
    assert child.disposed is True
    assert child.guid not in server._objects
    assert child.guid in server._disposed
    assert wire.messages == []
    assert release_log == [(child.guid, True)]


def test_create_object_strips_dead_optional_channels_and_rejects_dead_required_channels() -> None:
    server = Server()
    wire = _RecordingTransport()
    server.attach(wire)

    root = _Node(server, None)
    live_ref = _Node(server, root)
    dead_ref = _Node(server, root)
    dead_ref.dispose()

    # Optional channel dead -> stripped, creation succeeds.
    kept = _Node(
        server,
        root,
        {"opener": dead_ref.channel, "main": live_ref.channel},
        optional_channels=("opener",),
    )
    assert not kept.disposed
    assert "opener" not in kept.initializer
    assert kept.initializer["main"] == live_ref.channel

    # Required channel dead -> dropped cleanly with released() invoked.
    released = []
    dropped = _Node(
        server,
        root,
        {"main": dead_ref.channel},
        on_release=lambda o: released.append(o.guid),
    )
    assert dropped.disposed
    assert dropped.guid not in server._objects
    assert dropped.guid in server._disposed
    assert released == [dropped.guid]
    _validate_wire_stream(wire.messages)


def test_adopt_and_emit_event_enforce_liveness() -> None:
    server = Server()
    wire = _RecordingTransport()
    server.attach(wire)

    p1 = _Node(server, None)
    p2 = _Node(server, None)
    child = _Node(server, p1)
    peer = _Node(server, p1)

    assert p2.adopt(child) is True
    assert child.parent is p2
    assert server.emit_event(child, "ping", {"peer": peer.channel}) is True

    peer.dispose()
    wire.messages.clear()
    assert server.emit_event(child, "ping", {"peer": peer.channel}) is False
    assert p1.adopt(peer) is False
    assert wire.messages == []

    p2.dispose()
    assert child.disposed is True
    assert server.emit_event(child, "ping", {}) is False


def test_dispose_object_emits_before_dispose_and_releases_bottom_up_outside_lock() -> None:
    server = Server()
    wire = _RecordingTransport()
    server.attach(wire)

    order: List[str] = []
    lock_free: List[bool] = []

    def record(tag: str):
        def _cb(_obj: Dispatcher) -> None:
            got_other = []

            def probe() -> None:
                got = server._lock.acquire(blocking=False)
                if got:
                    server._lock.release()
                got_other.append(got)

            t = threading.Thread(target=probe)
            t.start()
            t.join(5)
            lock_free.append(bool(got_other and got_other[0]))
            order.append(tag)

        return _cb

    ctx = _FakeContext(server, None, on_release=record("ctx"))
    page = _Node(server, ctx, on_release=record("page"))
    stream = _Node(server, page, on_release=record("stream"))
    wire.messages.clear()

    ctx.emit_and_dispose("close")

    assert [m["method"] for m in wire.messages] == ["close", "__dispose__"]
    assert all(m["guid"] == ctx.guid for m in wire.messages)
    assert order == ["stream", "page", "ctx"]
    assert lock_free == [True, True, True]
    assert ctx.disposed and page.disposed and stream.disposed
    assert not server._objects


def test_dispose_many_is_cycle_safe_bottom_up_and_runs_after_context_hook_outside_lock() -> None:
    class _HookServer(Server):
        def __init__(self) -> None:
            super().__init__()
            self.hook_calls: List[bool] = []

        def _after_context_disposed(self) -> None:
            got_other = []

            def probe() -> None:
                got = self._lock.acquire(blocking=False)
                if got:
                    self._lock.release()
                got_other.append(got)

            t = threading.Thread(target=probe)
            t.start()
            t.join(5)
            self.hook_calls.append(bool(got_other and got_other[0]))

    server = _HookServer()
    wire = _RecordingTransport()
    server.attach(wire)

    released: List[str] = []
    ctx = _FakeContext(server, None, on_release=lambda _: released.append("ctx"))
    child = _Node(server, ctx, on_release=lambda _: released.append("child"))
    grandchild = _Node(server, child, on_release=lambda _: released.append("grandchild"))

    # Also test cycle safety on separate nodes.
    cyc_a = _Node(server, None, on_release=lambda _: released.append("cyc_a"))
    cyc_b = _Node(server, cyc_a, on_release=lambda _: released.append("cyc_b"))
    cyc_a.parent = cyc_b  # corrupt parent cycle must never infinite-loop

    wire.messages.clear()
    server.dispose_many([grandchild, ctx, child, cyc_a, cyc_b], "gc")

    disposed_guids = [m["guid"] for m in wire.messages if m["method"] == "__dispose__"]
    assert ctx.guid in disposed_guids
    assert child.guid not in disposed_guids
    assert grandchild.guid not in disposed_guids
    assert released.index("grandchild") < released.index("child") < released.index("ctx")
    assert server.hook_calls == [True]
    assert not server._objects


def test_shared_server_emit_and_dispose_routes_to_owning_client() -> None:
    server = remote._SharedServer()
    bt = remote.SharedBrowserType(server)
    LocalUtilsDispatcher(server)
    conn = EventListeners()
    closes_with_the_test(conn)
    conn.startup_send = lambda *a, **k: {}
    conn.send = lambda *a, **k: {}
    conn.post = lambda *a, **k: None
    browser = remote.SharedBrowserDispatcher(server, bt, conn, "firefox/1")
    endpoint = remote.RemoteEndpoint(server, bt, browser)

    class _Loop:
        def call_soon_threadsafe(self, fn, *args):
            fn(*args)

    c1 = remote.RemoteClient(endpoint, None, _Loop(), {})
    c2 = remote.RemoteClient(endpoint, None, _Loop(), {})
    c1.initialized = True
    c2.initialized = True
    endpoint.clients.extend([c1, c2])

    c1_msgs: List[Dict[str, Any]] = []
    c2_msgs: List[Dict[str, Any]] = []
    c1.post_message = c1_msgs.append  # type: ignore[assignment]
    c2.post_message = c2_msgs.append  # type: ignore[assignment]

    tok = remote.CURRENT_CLIENT.set(c1)
    try:
        ctx = _FakeContext(server, browser)
    finally:
        remote.CURRENT_CLIENT.reset(tok)

    c1_msgs.clear()
    c2_msgs.clear()
    ctx.emit_and_dispose("close")

    assert [m["method"] for m in c1_msgs] == ["close", "__dispose__"]
    assert c2_msgs == []
    server.shutdown()


def test_commit_reply_turns_disposed_result_guid_into_target_closed_error_for_direct_and_deferred() -> None:
    server = Server()
    loop = asyncio.new_event_loop()
    try:
        transport = InProcessTransport(loop, server)
        sent: List[Dict[str, Any]] = []
        transport.emit_message = sent.append  # type: ignore[assignment]

        live = _Node(server, None)
        dead = _Node(server, None)
        dead.dispose()
        sent.clear()

        # Direct reply: live guid succeeds, dead guid turns into TargetClosedError.
        transport._commit_reply(1, {"node": live.channel})
        transport._commit_reply(2, {"node": dead.channel})
        assert sent[0] == {"id": 1, "result": {"node": live.channel}}
        assert sent[1]["id"] == 2
        assert sent[1]["error"]["error"]["name"] == "TargetClosedError"

        # Deferred reply: target disposed before Deferred resolves -> TargetClosedError.
        done_ev = threading.Event()
        target = _Node(server, None)

        def work() -> Dict[str, Any]:
            target.dispose()
            return {"node": target.channel}

        deferred = Deferred(server, work)

        def on_msg(msg: Dict[str, Any]) -> None:
            sent.append(msg)
            if msg.get("id") == 3:
                done_ev.set()

        transport.emit_message = on_msg  # type: ignore[assignment]
        deferred.begin(transport._reply_later(3))
        assert done_ev.wait(5)
        reply3 = next(m for m in sent if m.get("id") == 3)
        assert reply3["error"]["error"]["name"] == "TargetClosedError"
    finally:
        server.shutdown()
        loop.close()


def test_remote_endpoint_commit_reply_handles_initialize_direct_and_deferred() -> None:
    server = remote._SharedServer()
    bt = remote.SharedBrowserType(server)
    LocalUtilsDispatcher(server)
    conn = EventListeners()
    closes_with_the_test(conn)
    conn.startup_send = lambda *a, **k: {}
    conn.send = lambda *a, **k: {}
    conn.post = lambda *a, **k: None
    browser = remote.SharedBrowserDispatcher(server, bt, conn, "firefox/1")
    endpoint = remote.RemoteEndpoint(server, bt, browser)

    class _Loop:
        def call_soon_threadsafe(self, fn, *args):
            fn(*args)

    client = remote.RemoteClient(endpoint, None, _Loop(), {})
    posted: List[Dict[str, Any]] = []
    client.post_message = posted.append  # type: ignore[assignment]

    try:
        # initialize returns {"playwright": {"guid": "Playwright"}} via allow_unregistered_guids.
        endpoint._answer(client, {"id": 1, "guid": "", "method": "initialize", "params": {}})
        reply1 = next(m for m in posted if m.get("id") == 1)
        assert reply1 == {"id": 1, "result": {"playwright": {"guid": "Playwright"}}}

        tok = remote.CURRENT_CLIENT.set(client)
        try:
            node = _Node(server, browser)
            dead = _Node(server, browser)
            dead.dispose()
            posted.clear()

            # Direct reply with dead guid -> TargetClosedError.
            endpoint._answer(client, {"id": 2, "guid": node.guid, "method": "echo", "params": {"value": {"x": dead.channel}}})
            reply2 = next(m for m in posted if m.get("id") == 2)
            assert reply2["error"]["error"]["name"] == "TargetClosedError"

            # Deferred reply whose target dies before resolution -> TargetClosedError.
            doomed = _Node(server, browser)
            done_ev = threading.Event()
            orig_post = client.post_message

            def watch(msg: Dict[str, Any]) -> None:
                orig_post(msg)
                if msg.get("id") == 3:
                    done_ev.set()

            client.post_message = watch  # type: ignore[assignment]

            def slow_work() -> Dict[str, Any]:
                doomed.dispose()
                return {"x": doomed.channel}

            endpoint._answer(client, {"id": 3, "guid": node.guid, "method": "slow", "params": {"fn": slow_work}})
            assert done_ev.wait(5)
            reply3 = next(m for m in posted if m.get("id") == 3)
            assert reply3["error"]["error"]["name"] == "TargetClosedError"
        finally:
            remote.CURRENT_CLIENT.reset(tok)
    finally:
        server.shutdown()


def test_concurrent_wire_stress_preserves_all_protocol_invariants() -> None:
    server = Server()
    wire = _RecordingTransport()
    server.attach(wire)

    roots = [_Node(server, None) for _ in range(4)]
    nodes: List[_Node] = list(roots)
    nodes_lock = threading.Lock()
    stop = threading.Event()
    reply_id = 0

    def creator(seed: int) -> None:
        rng = random.Random(seed)
        for _ in range(80):
            if stop.is_set():
                return
            with nodes_lock:
                parent = rng.choice(nodes)
                ref = rng.choice(nodes)
            n = _Node(
                server,
                parent,
                {"ref": ref.channel} if rng.random() < 0.5 else {},
                optional_channels=("ref",) if rng.random() < 0.5 else (),
            )
            with nodes_lock:
                nodes.append(n)

    def emitter(seed: int) -> None:
        rng = random.Random(seed)
        nonlocal reply_id
        for _ in range(120):
            if stop.is_set():
                return
            with nodes_lock:
                sender = rng.choice(nodes)
                ref = rng.choice(nodes)
            sender.emit("ping", {"ref": ref.channel})
            with nodes_lock:
                reply_id += 1
                rid = reply_id
            server.commit_reply(
                {"ref": ref.channel},
                lambda r, i=rid: wire.emit_message({"id": i, "result": r}),
                lambda e, i=rid: wire.emit_message(
                    {"id": i, "error": {"error": {"name": type(e).__name__, "message": str(e), "stack": ""}}}
                ),
            )

    def disposer(seed: int) -> None:
        rng = random.Random(seed)
        for _ in range(40):
            with nodes_lock:
                victim = rng.choice(nodes)
            if rng.random() < 0.5:
                victim.emit_and_dispose("close")
            else:
                victim.dispose()

    threads = [
        threading.Thread(target=creator, args=(1,)),
        threading.Thread(target=creator, args=(2,)),
        threading.Thread(target=emitter, args=(3,)),
        threading.Thread(target=emitter, args=(4,)),
        threading.Thread(target=disposer, args=(5,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    stop.set()
    assert not any(t.is_alive() for t in threads)
    _validate_wire_stream(wire.messages)


def test_part_b_protocol_166_backwards_compatible_prep() -> None:
    server = JugglerServer()
    wire = _RecordingTransport()
    server.attach(wire)

    # 1. __abort__ and __waitInfo__ accepted globally on root, live, and disposed objects.
    assert server.handle({"guid": "", "method": "__abort__", "params": {}}) == {}
    node = _Node(server, None)
    assert server.handle({"guid": node.guid, "method": "__abort__", "params": {}}) == {}
    assert server.handle({"guid": node.guid, "method": "__waitInfo__", "params": {"info": {}}}) == {}
    node.dispose()
    assert server.handle({"guid": node.guid, "method": "__abort__", "params": {}}) == {}
    assert server.handle({"guid": node.guid, "method": "__waitInfo__", "params": {"info": {}}}) == {}

    # 2. BrowserContext.console + Page.op_console_messages carry float ms timestamp,
    #    Page.screencastFrame carries monotonic frameId, and op_page_errors returns SerializedError.
    ctx = _FakeContext(server, None)
    page = object.__new__(PageDispatcher)
    page.server = server
    page.guid = "page@prep"
    page.parent = ctx
    page.disposed = False
    page.session = "s-prep"
    page._console_log = []
    page._error_log = []
    page._screencast_lock = threading.Lock()
    page._screencast_id = "cast-prep"
    page._screencast_starting = False
    page._screencast_early = None
    page._screencast_seq = 0
    posted: List[Any] = []
    page.context = ctx
    ctx.browser = SimpleNamespace(conn=SimpleNamespace(post=lambda *a, **k: posted.append(a)))
    server.register(page)

    wire.messages.clear()
    page._on_juggler_event("Runtime.console", {"type": "log", "args": [{"value": "hello"}], "location": {"url": "http://x"}})
    console_ev = next(m for m in wire.messages if m.get("method") == "console")
    assert isinstance(console_ev["params"]["timestamp"], float)
    assert console_ev["params"]["timestamp"] > 0
    logged = page.op_console_messages({})["messages"]
    assert len(logged) == 1 and logged[0]["timestamp"] == console_ev["params"]["timestamp"]

    page._on_juggler_event("Page.uncaughtError", {"message": "boom", "stack": "trace", "location": {"url": "http://x"}})
    errs = page.op_page_errors({})["errors"]
    assert errs == [{"error": {"name": "Error", "message": "boom", "stack": "trace"}}]

    page._on_juggler_event("Page.screencastFrame", {"data": "abc", "deviceWidth": 100, "deviceHeight": 80, "timestamp": 1.0})
    page._on_juggler_event("Page.screencastFrame", {"data": "def", "deviceWidth": 100, "deviceHeight": 80, "timestamp": 2.0})
    frames = [m["params"] for m in wire.messages if m.get("method") == "screencastFrame"]
    assert [f["frameId"] for f in frames] == [1, 2]

    # 3. httpCredentials normalization and BrowserContext.setHTTPCredentials method.
    assert "setHTTPCredentials" in BrowserContextDispatcher.METHODS
    assert _normalize_http_credentials({"username": "u", "password": "p", "send": "always"}) == [
        {"username": "u", "password": "p"}
    ]
    assert _normalize_http_credentials([
        {"username": "u1", "password": "p1", "origin": "https://a.test"},
        {"username": "u2", "password": "p2"},
    ]) == [
        {"username": "u1", "password": "p1", "origin": "https://a.test"},
        {"username": "u2", "password": "p2"},
    ]
    assert _normalize_http_credentials([]) is None
    assert _normalize_http_credentials(None) is None
    assert _engine_http_credentials(
        [{"username": "u1", "password": "p1", "origin": "https://a.test"}],
        browser_name="firefox",
    ) == {"username": "u1", "password": "p1", "origin": "https://a.test"}
    assert _engine_http_credentials(
        {"username": "u1", "password": "p1"},
        browser_name="chromium",
    ) == [{"username": "u1", "password": "p1"}]

    sent_cmds: List[Any] = []
    fake_ctx = object.__new__(BrowserContextDispatcher)
    fake_ctx.context_id = "ctx-1"
    fake_ctx.browser = SimpleNamespace(
        browser_name="firefox",
        conn=SimpleNamespace(send=lambda m, p, timeout=None: sent_cmds.append((m, p))),
    )
    fake_ctx.op_set_http_credentials({"httpCredentials": [{"username": "alice", "password": "secret"}]})
    assert sent_cmds[-1] == (
        "Browser.setHTTPCredentials",
        {"browserContextId": "ctx-1", "credentials": {"username": "alice", "password": "secret"}},
    )
    fake_ctx.op_set_http_credentials({"httpCredentials": None})
    assert sent_cmds[-1] == (
        "Browser.setHTTPCredentials",
        {"browserContextId": "ctx-1", "credentials": None},
    )


def test_protocol_166_schema_and_fork_extensions_validate() -> None:
    """Validate server initializers/events and fork extensions against 1.66.1 validator.py."""
    from invisible_playwright._juggler import variants
    from invisible_playwright._pw._impl.protocol.validator import (
        ValidatorContext,
        find_validator,
    )

    server = JugglerServer()
    wire = _RecordingTransport()
    server.attach(wire)

    # 1. op_initialize emits all required PlaywrightInitializer channels (firefox, chromium, webkit, android, electron, utils).
    server.handle({"id": "c@1", "guid": "", "method": "initialize", "params": {"sdkLanguage": "python"}})
    created = {
        m["params"]["guid"]: m["params"]
        for m in wire.messages
        if m.get("method") == "__create__"
    }
    assert "Playwright" in created

    def _resolve_channel(names, arg, path, context):
        assert isinstance(arg, dict) and isinstance(arg.get("guid"), str), path
        entry = created[arg["guid"]]
        if names != "*":
            assert entry["type"] in names, f"{path}: {entry['type']} not in {names}"
        return arg

    ctx_from_wire = ValidatorContext(
        t_channel_impl=_resolve_channel,
        binary="base64",
        is_under_test=lambda: False,
    )
    pw_init = find_validator("Playwright", "", "Initializer")(
        created["Playwright"]["initializer"], "", ctx_from_wire
    )
    assert set(pw_init) >= {"chromium", "firefox", "webkit", "android", "electron", "utils"}

    # 2. BrowserContextPageErrorEvent validates `{url, line, column}` while console validates `{url, lineNumber, columnNumber}`.
    ctx = _FakeContext(server, None)
    page = object.__new__(PageDispatcher)
    page.server = server
    page.guid = "page@err"
    page.parent = ctx
    page.disposed = False
    page._console_log = []
    page._error_log = []
    page.context = ctx
    server.register(page)
    created[page.guid] = {"type": "Page", "guid": page.guid, "initializer": {}}

    wire.messages.clear()
    page._on_juggler_event(
        "Page.uncaughtError",
        {"message": "boom", "stack": "trace", "location": {"url": "http://x", "lineNumber": 7, "columnNumber": 3}},
    )
    err_ev = next(m for m in wire.messages if m.get("method") == "pageError")
    validated_err = find_validator("BrowserContext", "pageError", "Event")(
        err_ev["params"], "", ctx_from_wire
    )
    assert validated_err["location"] == {"url": "http://x", "line": 7, "column": 3}

    # 3. Fork wire extensions survive strict `t_object` validation without being stripped.
    assert find_validator("BrowserContext", "newPage", "Params")(
        {"pageNumber": 4}, "", ctx_from_wire
    ) == {"pageNumber": 4}
    assert find_validator("Frame", "evaluateExpression", "Params")(
        {"expression": "1+1", "arg": {"value": {"v": "undefined"}, "handles": []}, "isolated": True, "repeatable": True},
        "",
        ctx_from_wire,
    )["isolated"] is True
    assert find_validator("Frame", "readAll", "Params")(
        {"selector": "p", "what": "innerText"}, "", ctx_from_wire
    ) == {"selector": "p", "what": "innerText"}
    assert find_validator("Frame", "readAll", "Result")(
        {"value": ["a", "b"]}, "", ctx_from_wire
    ) == {"value": ["a", "b"]}
    assert find_validator("Page", "mouseMove", "Params")(
        {"x": 10.0, "y": 20.0, "humanise": True}, "", ctx_from_wire
    )["humanise"] is True

    # 4. 1.66 unsupported optional flags refuse cleanly when requested, pass when absent/false.
    with pytest.raises(ProtocolException, match="include_shadow"):
        variants.to_internal("content", {"includeShadow": True}, {})
    assert variants.to_internal("content", {"includeShadow": False}, {}) == {"includeShadow": False}
    with pytest.raises(ProtocolException, match="OPFS"):
        variants.to_internal("storageState", {"opfs": True}, {})
    with pytest.raises(ProtocolException, match="OPFS"):
        variants.to_internal("newContext", {"storageState": {"origins": [{"origin": "https://a", "opfs": [{"name": "f"}]}]}}, {})
    assert variants.to_internal("storageState", {"opfs": False}, {}) == {"opfs": False}

    # 5. Fire-and-forget `__waitInfo__` (carries an `id` in 1.66+) receives NO reply from InProcessTransport or RemoteEndpoint.
    from invisible_playwright._juggler.remote import RemoteEndpoint
    from invisible_playwright._juggler.transport import InProcessTransport

    emitted: List[Dict[str, Any]] = []
    transport = object.__new__(InProcessTransport)
    transport._server = server
    transport._queue = __import__("queue").Queue()
    transport.reply = lambda mid, res: emitted.append({"id": mid, "result": res})
    transport.reply_error = lambda mid, err: emitted.append({"id": mid, "error": err})
    transport._queue.put({"id": "call@99", "guid": "page@err", "method": "__waitInfo__", "params": {"info": {}}})
    transport._queue.put({"id": "call@100", "guid": "page@err", "method": "__abort__", "params": {"id": "call@1"}})
    transport._queue.put(None)
    transport._work()
    assert emitted == [], f"fire-and-forget notifications must never emit a reply: {emitted}"

    remote_ep = object.__new__(RemoteEndpoint)
    remote_sent: List[Any] = []
    remote_ep._reply = lambda c, mid, res: remote_sent.append(("ok", mid, res))
    remote_ep._reply_error = lambda c, mid, err: remote_sent.append(("err", mid, err))
    remote_ep._answer(SimpleNamespace(), {"id": "call@99", "guid": "page@err", "method": "__waitInfo__", "params": {"info": {}}})
    remote_ep._answer(SimpleNamespace(), {"id": "call@100", "guid": "page@err", "method": "__abort__", "params": {}})
    assert remote_sent == [], f"RemoteEndpoint must never reply to __waitInfo__/__abort__: {remote_sent}"
