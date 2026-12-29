"""Comprehensive unit tests for every P0 and P1 protocol, dispatcher, and CDP bridge fix."""
from __future__ import annotations

import asyncio
import sys
import threading
import types
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import Mock

import pytest

from _browser_census import closes_with_the_test
from invisible_core.juggler.connection import EventListeners
from invisible_core.juggler.keyboard import MODIFIER_MASK
from invisible_playwright._cdp import bridge as cdp_bridge
from invisible_playwright._cdp import cdp_names
from invisible_playwright._cdp.bridge import (
    CDPBridgeConnection,
    _ContextState,
    _PageSessionState,
)
from invisible_playwright._juggler.dispatcher import ProtocolException, Server
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher,
    BrowserDispatcher,
    ElementHandleDispatcher,
    FrameDispatcher,
    PageDispatcher,
    RequestDispatcher,
    TracingDispatcher,
    _engine_permissions,
)
from invisible_playwright._pw._impl import _protocol_check
from invisible_playwright._pw._impl import connect as pw_connect
from invisible_playwright._pw._impl import out_of_process as pw_oop
from invisible_playwright._pw._impl.channel_owner import ChannelOwner
from invisible_playwright._pw._impl.connection import Connection, _Callback
from invisible_playwright._pw._impl.errors import Error, TargetClosedError
from invisible_playwright._pw._impl.protocol.validator import (
    ValidationError,
    ValidatorContext,
    find_validator,
    scheme,
)
from invisible_playwright._pw._impl.waiter import Waiter

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Shared lightweight test doubles
# ---------------------------------------------------------------------------
class _WireRecorder:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    def emit_message(self, msg: Dict[str, Any]) -> None:
        self.messages.append(msg)


class _RecordingJuggler(EventListeners):
    def __init__(self) -> None:
        super().__init__()
        closes_with_the_test(self)
        self.sent: List[Tuple[str, Dict[str, Any]]] = []
        self._ctx_seq = 0

    def startup_send(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.send(method, params, timeout=None)

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        session: Optional[str] = None,
        timeout: Optional[float] = 30,
    ) -> Dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload))
        if method == "Browser.createBrowserContext":
            self._ctx_seq += 1
            return {"browserContextId": f"CTX-{self._ctx_seq}"}
        return {}


class _FakeRawCDP:
    def __init__(self, handler: Optional[Any] = None) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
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
    ) -> None:
        self.posted.append((method, dict(params or {}), session))


def _make_bridge(handler: Optional[Any] = None) -> Tuple[CDPBridgeConnection, _FakeRawCDP]:
    raw = _FakeRawCDP(handler)
    bridge = object.__new__(CDPBridgeConnection)
    EventListeners.__init__(bridge)
    closes_with_the_test(bridge)
    bridge._raw = raw
    bridge._lock = threading.RLock()
    bridge._ctx_cv = threading.Condition(bridge._lock)
    bridge._contexts = {None: _ContextState(context_id=None, cdp_context_id=None)}
    bridge._pages = {}
    bridge._child_to_page = {}
    bridge._worker_to_page = {}
    bridge._target_to_session = {}
    bridge._session_to_target = {}
    bridge._disposed_contexts = {}
    bridge._window_open_openers = {}
    bridge._pending_popups = {}
    bridge._pending_downloads = {}
    bridge._download_dir_by_ctx = {}
    bridge._page_targets_creating = set()
    bridge._closed = False
    bridge._intrinsics_bootstrap = ""
    bridge._default_ua = ""
    bridge._default_ua_metadata = None
    bridge._proxy_auth = None
    return bridge, raw


def _make_validator_context() -> ValidatorContext:
    return ValidatorContext(
        t_channel_impl=lambda _names, arg, _path, _ctx: arg,
        binary="base64",
        is_under_test=lambda: False,
    )


# ---------------------------------------------------------------------------
# P0-0: Filter Puppeteer-only loadState "networkidle2" from Playwright wire
# ---------------------------------------------------------------------------
def test_p0_0_frame_initializer_and_loadstate_events_strip_networkidle2() -> None:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)

    class _FakeParent(ChannelOwner):
        pass

    ctx_disp = types.SimpleNamespace(guid="browser-context@1", disposed=False, server=server)
    server.register(ctx_disp)
    page_disp = object.__new__(PageDispatcher)
    page_disp.server = server
    page_disp.guid = "page@1"
    page_disp.context = ctx_disp
    page_disp.disposed = False
    server.register(page_disp)
    page_disp._announced = True
    page_disp._announce_lock = threading.Lock()
    page_disp._said_before_announcement = []
    page_disp._frames = {}
    page_disp._frames_lock = threading.Lock()
    page_disp._announced_closed = False
    page_disp._told_attached = set()
    page_disp.navigation_document = lambda _nav: None

    frame = FrameDispatcher(
        server,
        page_disp,
        "F1",
        url="http://example.test/",
        name="main",
        load_states=["commit", "domcontentloaded", "load", "networkidle", "networkidle2"],
    )
    assert frame.told_states == {"commit", "domcontentloaded", "load", "networkidle"}
    assert "networkidle2" not in frame.initializer["loadStates"]

    vctx = _make_validator_context()
    init_validator = find_validator("Frame", "", "Initializer")
    validated_init = init_validator(frame.initializer, "", vctx)
    assert validated_init["loadStates"] == ["commit", "domcontentloaded", "load", "networkidle"]

    # Emitting networkidle2 add/remove directly on FrameDispatcher must be skipped.
    wire.messages.clear()
    frame.emit("loadstate", {"add": "networkidle2"})
    frame.emit("loadstate", {"remove": "networkidle2"})
    assert wire.messages == []

    # Valid loadstate events still pass FrameLoadstateEvent validation.
    frame.emit("loadstate", {"remove": "networkidle"})
    frame.emit("loadstate", {"add": "networkidle"})
    assert len(wire.messages) == 2
    ev_validator = find_validator("Frame", "loadstate", "Event")
    for msg in wire.messages:
        ev_validator(msg["params"], "", vctx)

    # PageDispatcher._reconcile_frame ignores networkidle2 on lifecycle Frame.
    known = types.SimpleNamespace(
        url="http://example.test/",
        name="main",
        states={"commit", "domcontentloaded", "load", "networkidle", "networkidle2"},
        _commits=[],
    )
    wire.messages.clear()
    page_disp._reconcile_frame(frame, known)
    assert wire.messages == []

    # PageDispatcher.frame_for also strips networkidle2 from lifecycle states.
    child_known = types.SimpleNamespace(
        url="http://example.test/sub",
        name="sub",
        parent="F1",
        states={"commit", "load", "networkidle2"},
        _commits=[],
    )
    page_disp.frame = frame
    page_disp._frames["F1"] = frame
    page_disp.lifecycle = types.SimpleNamespace(frame=lambda fid: child_known if fid == "F2" else known)
    child = page_disp.frame_for("F2")
    assert "networkidle2" not in child.initializer["loadStates"]
    init_validator(child.initializer, "", vctx)


# ---------------------------------------------------------------------------
# P0-1: page.local_storage.* & page.session_storage.* kind mapping
# ---------------------------------------------------------------------------
def test_p0_1_web_storage_maps_short_and_full_kinds() -> None:
    seen: List[Tuple[str, str]] = []
    page = object.__new__(PageDispatcher)
    page.frame = types.SimpleNamespace(frame_id="F1")
    page.injected = types.SimpleNamespace(
        evaluate_in_caller=lambda fid, code: (seen.append((fid, code)), "ok")[1]
    )

    assert page.op_storage_get({"kind": "local", "name": "k"}) == {"value": "ok"}
    assert "window.localStorage.getItem" in seen[-1][1]

    assert page.op_storage_get({"kind": "session", "name": "k"}) == {"value": "ok"}
    assert "window.sessionStorage.getItem" in seen[-1][1]

    assert page.op_storage_get({"kind": "localStorage", "name": "k"}) == {"value": "ok"}
    assert "window.localStorage.getItem" in seen[-1][1]

    assert page.op_storage_get({"kind": "sessionStorage", "name": "k"}) == {"value": "ok"}
    assert "window.sessionStorage.getItem" in seen[-1][1]

    with pytest.raises(ProtocolException, match="unknown storage kind"):
        page.op_storage_get({"kind": "cookies", "name": "k"})


# ---------------------------------------------------------------------------
# P0-2: viewport.isDeclaredDefault preserved by validator.py & _protocol.py
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "scheme_name,method,extra",
    [
        ("BrowserNewContextParams", "newContext", {}),
        ("BrowserNewContextForReuseParams", "newContextForReuse", {}),
        ("BrowserTypeLaunchPersistentContextParams", "launchPersistentContext", {"userDataDir": "/tmp/p"}),
    ],
)
def test_p0_2_viewport_is_declared_default_passes_validator_and_protocol_check(
    scheme_name: str, method: str, extra: Dict[str, Any]
) -> None:
    vctx = _make_validator_context()
    params = {**extra, "viewport": {"width": 1280, "height": 720, "isDeclaredDefault": True}}
    validated = scheme[scheme_name](params, "", vctx)
    assert validated["viewport"]["isDeclaredDefault"] is True

    bad = {**extra, "viewport": {"width": 1280, "height": 720, "isDeclaredDefault": "yes"}}
    with pytest.raises(ValidationError, match="expected boolean"):
        scheme[scheme_name](bad, "", vctx)

    owner_type = "BrowserType" if method == "launchPersistentContext" else "Browser"
    _protocol_check.take_violations()
    _protocol_check.check_message(owner_type, method, validated, {}, lambda _g: None)
    assert _protocol_check.take_violations() == []


# ---------------------------------------------------------------------------
# P0-3: connection.py, waiter.py, connect.py, out_of_process.py hardening
# ---------------------------------------------------------------------------
def test_p0_3_connection_id_zero_and_error_with_result_and_sync_onmessage() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        conn = Connection(loop)

        # 1. id == 0 is treated as a reply (not an event).
        fut0: asyncio.Future[Any] = loop.create_future()
        conn._callbacks[0] = _Callback(fut0, None, "BrowserContext", "cookies")
        conn.dispatch({"id": 0, "result": {"cookies": []}})
        assert await fut0 == {"cookies": []}

        # 2. Reply carrying BOTH error and result is rejected as an error.
        fut1: asyncio.Future[Any] = loop.create_future()
        conn._callbacks[1] = _Callback(fut1, None, "BrowserContext", "cookies")
        conn.dispatch(
            {
                "id": 1,
                "result": {"cookies": []},
                "error": {"error": {"name": "Error", "message": "failed anyway"}},
            }
        )
        with pytest.raises(Error, match="failed anyway"):
            await fut1

        # 3. Callback registered BEFORE onmessage() so synchronous reply resolves.
        owner = ChannelOwner(conn._root_object, "BrowserContext", "ctx@1", {})

        def sync_reply(msg: Dict[str, Any]) -> None:
            conn.dispatch({"id": msg["id"], "result": {"cookies": []}})

        conn.onmessage = sync_reply
        fut_sync = conn.send_message_to_server(owner, "cookies", {"urls": []}, {})
        assert await fut_sync == {"cookies": []}
        assert conn._callbacks == {}

        # 4. If onmessage() raises synchronously, callback entry is rolled back.
        def exploding_send(_msg: Dict[str, Any]) -> None:
            raise RuntimeError("transport broken")

        conn.onmessage = exploding_send
        with pytest.raises(RuntimeError, match="transport broken"):
            conn.send_message_to_server(owner, "cookies", {"urls": []}, {})
        assert conn._callbacks == {}

    asyncio.run(_run())


def test_p0_3_connection_preserves_first_listener_error_across_internal_calls() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        conn = Connection(loop)
        sent: List[Dict[str, Any]] = []
        conn.onmessage = sent.append
        owner = ChannelOwner(conn._root_object, "BrowserContext", "ctx@1", {})

        first = ValueError("first root cause")
        second = RuntimeError("secondary cascade")
        conn._on_event_listener_error(first)
        conn._on_event_listener_error(second)
        assert conn._error is first

        # Internal call & __waitInfo__ must NOT consume self._error.
        conn.send_message_to_server(owner, "__waitInfo__", {"waitId": "w1", "phase": "before"}, {})
        assert conn._error is first
        fut_internal = conn.send_message_to_server(owner, "cookies", {"urls": []}, {"internal": True})
        assert conn._error is first
        conn.dispatch({"id": sent[-1]["id"], "result": {"cookies": []}})
        await fut_internal

        # Next user API call raises the preserved first error and clears it.
        with pytest.raises(ValueError, match="first root cause"):
            conn.send_message_to_server(owner, "cookies", {"urls": []}, {})
        assert conn._error is None

    asyncio.run(_run())


def test_p0_3_connection_protocol_error_closes_and_fails_active_waiters_while_listener_error_does_not() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        conn = Connection(loop)
        conn.onmessage = lambda _m: None
        owner = ChannelOwner(conn._root_object, "Page", "page@1", {})

        # A user event listener error must NOT close the connection.
        def bad_listener(_params: Any) -> None:
            raise ValueError("user callback boom")

        owner._channel.on("crash", bad_listener)
        with pytest.raises(ValueError, match="user callback boom"):
            conn.dispatch({"guid": "page@1", "method": "crash", "params": {}})
        assert conn._closed_error is None

        # Protocol/schema error during __create__ / Event validation MUST close
        # connection and reject both pending callbacks AND active Waiters immediately.
        pending_cb: asyncio.Future[Any] = loop.create_future()
        conn._callbacks[99] = _Callback(pending_cb, None, "Page", "close")
        waiter = Waiter.create_for_event(owner, "load")
        wait_fut = waiter.wait_for_event(owner, "load")

        with pytest.raises(ValidationError):
            conn.dispatch(
                {
                    "guid": "",
                    "method": "__create__",
                    "params": {
                        "type": "Frame",
                        "guid": "frame@bad",
                        "initializer": {"url": "http://x/", "name": "", "loadStates": ["invalid_state"]},
                    },
                }
            )
        assert isinstance(conn._closed_error, TargetClosedError)
        assert "Protocol error:" in conn._closed_error.message

        with pytest.raises(TargetClosedError, match="Protocol error:"):
            await asyncio.wait_for(pending_cb, timeout=1.0)
        with pytest.raises(TargetClosedError, match="Protocol error:"):
            await asyncio.wait_for(wait_fut, timeout=1.0)

    asyncio.run(_run())


def test_p0_3_connect_formats_local_error_name_and_closes_connection_before_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        parent = Connection(loop)
        parent._local_utils = object()  # type: ignore[assignment]
        events: List[str] = []
        captured_msg_cb: List[Any] = []

        class _FakeTransport:
            def __init__(self, _owner: Any) -> None:
                pass

            async def connect(self, _params: Any, _timeout: Any) -> List[Dict[str, str]]:
                return []

            def on_close(self, _cb: Any) -> None:
                pass

            def on_message(self, cb: Any) -> None:
                captured_msg_cb.append(cb)

            def close(self) -> Any:
                events.append("transport.close")

                async def _done() -> None:
                    pass

                return _done()

        monkeypatch.setattr(pw_connect, "JsonPipeTransport", _FakeTransport)
        conn = await pw_connect.connect_to_endpoint(parent, {"endpoint": "ws://x"}, 1000)
        orig_close = conn.close

        def spy_close(cause: Optional[str] = None) -> None:
            events.append(f"connection.close:{cause}")
            orig_close(cause)

        conn.close = spy_close  # type: ignore[method-assign]

        # Raise a locally constructed Error whose .name is None inside dispatch().
        def fake_dispatch(_msg: Any) -> None:
            raise Error("local failure")

        conn.dispatch = fake_dispatch  # type: ignore[method-assign]
        captured_msg_cb[0]({"guid": "x", "method": "y"})
        await asyncio.sleep(0)

        assert events[0] == "connection.close:Error: local failure"
        assert "None:" not in events[0]
        assert "transport.close" in events
        assert events.index(events[0]) < events.index("transport.close")

    asyncio.run(_run())


def test_p0_3_out_of_process_start_stops_client_on_init_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        stopped: List[bool] = []

        class _FailingClient:
            def __init__(self) -> None:
                fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                fut.set_exception(RuntimeError("init boom"))
                self._playwright = fut

            async def stop(self) -> None:
                stopped.append(True)

        monkeypatch.setattr(pw_oop, "PlaywrightClient", _FailingClient)
        with pytest.raises(RuntimeError, match="init boom"):
            await pw_oop.start()
        assert stopped == [True]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# P0-4: locator.all_inner_texts() coerces None from SVG/MathML/XML to ""
# ---------------------------------------------------------------------------
def test_p0_4_op_read_all_coerces_none_values_to_empty_strings() -> None:
    frame = object.__new__(FrameDispatcher)
    frame.page = types.SimpleNamespace(
        injected=types.SimpleNamespace(read_all=lambda _fid, _sel, _what: [None, "text", 123])
    )
    frame.enter_frames = lambda sel: ("F1", sel)  # type: ignore[method-assign]

    res = frame.op_read_all({"selector": "svg", "what": "innerText"})
    assert res == {"value": ["", "text", "123"]}

    vctx = _make_validator_context()
    assert find_validator("Frame", "readAll", "Result")(res, "", vctx) == res


# ---------------------------------------------------------------------------
# P0-5: browser.new_context(storage_state=...) honors cookies & origins, refuses indexedDB
# ---------------------------------------------------------------------------
def test_p0_5_new_context_applies_storage_state_cookies_and_refuses_origins() -> None:
    server = Server()
    conn = _RecordingJuggler()
    browser = BrowserDispatcher(server, None, conn, "151.0")
    conn.sent.clear()

    cookies = [{"name": "sid", "value": "abc", "domain": "example.test", "path": "/"}]
    browser._apply_context_options("CTX-1", {"storageState": {"cookies": cookies, "origins": []}})
    set_cookies = [p for m, p in conn.sent if m == "Browser.setCookies"]
    assert set_cookies == [{"browserContextId": "CTX-1", "cookies": cookies}]

    # Non-empty localStorage origins now succeed, restore via _restore_storage_state_origins,
    # and seed context._origins for immediate storage_state() round-trips.
    restored: List[Tuple[Optional[str], Any]] = []
    browser._restore_storage_state_origins = (  # type: ignore[method-assign]
        lambda cid, items: restored.append((cid, items))
    )
    conn.sent.clear()
    res = browser.op_new_context(
        {
            "storageState": {
                "cookies": cookies,
                "origins": [{"origin": "https://example.test:443", "localStorage": [{"name": "a", "value": "1"}]}],
            }
        }
    )
    ctx = server._objects[res["context"]["guid"]]
    assert restored == [("CTX-1", [("https://example.test", [("a", "1")])])]
    assert "https://example.test" in ctx._origins
    assert any(m == "Browser.setCookies" for m, _ in conn.sent)
    assert not any(m == "Browser.removeBrowserContext" for m, _ in conn.sent)

    # Non-empty indexedDB in origins must refuse AND op_new_context must clean up the context.
    conn.sent.clear()
    with pytest.raises(ProtocolException, match="IndexedDB"):
        browser.op_new_context(
            {
                "storageState": {
                    "cookies": cookies,
                    "origins": [
                        {
                            "origin": "https://example.test",
                            "localStorage": [],
                            "indexedDB": [{"name": "db1", "version": 1, "stores": []}],
                        }
                    ],
                }
            }
        )
    assert any(m == "Browser.removeBrowserContext" for m, _ in conn.sent)
    assert not any(m == "Browser.setCookies" for m, _ in conn.sent)


# ---------------------------------------------------------------------------
# P1-1: ElementHandle.get_property & get_properties preserve primitive RemoteObjects
# ---------------------------------------------------------------------------
def test_p1_1_element_handle_get_property_and_list_preserve_primitives() -> None:
    server = Server()
    raw_calls: List[Tuple[str, str, List[Dict[str, Any]], bool]] = []

    def fake_call_raw(ctx_id: str, decl: str, args: List[Dict[str, Any]], *, by_value: bool = False) -> Dict[str, Any]:
        raw_calls.append((ctx_id, decl, args, by_value))
        if "Object.keys" in decl:
            return {"type": "object", "value": ["value", "tagName", "child"]}
        prop = args[1]["value"]
        if prop == "value":
            return {"type": "string", "value": "hello"}
        if prop == "tagName":
            return {"type": "string", "value": "INPUT"}
        if prop == "child":
            return {"type": "object", "subtype": "node", "objectId": "oid-child"}
        return {"type": "undefined"}

    injected = types.SimpleNamespace(
        context_id=lambda _fid: "util-ctx-1",
        call_raw=fake_call_raw,
        contexts={("F1", "utility"): "util-ctx-1"},
    )
    page = types.SimpleNamespace(injected=injected)
    frame = types.SimpleNamespace(
        guid="frame@1",
        frame_id="F1",
        page=page,
        disposed=False,
        server=server,
    )
    server.register(frame)
    el = ElementHandleDispatcher(server, frame, "oid-input", world="utility")

    # Single primitive property -> valid handle whose op_json_value returns "hello".
    prop_res = el.op_get_property({"name": "value"})
    val_handle = server._objects[prop_res["handle"]["guid"]]
    assert val_handle.object_id == ""
    assert val_handle.remote == {"type": "string", "value": "hello"}
    assert val_handle.op_json_value({}) == {"value": {"s": "hello"}}

    # Property list handles both primitives and node handles cleanly.
    list_res = el.op_get_property_list({})
    props = {item["name"]: server._objects[item["value"]["guid"]] for item in list_res["properties"]}
    assert props["value"].op_json_value({}) == {"value": {"s": "hello"}}
    assert props["tagName"].op_json_value({}) == {"value": {"s": "INPUT"}}
    assert props["child"].object_id == "oid-child"
    assert props["child"].node is True


# ---------------------------------------------------------------------------
# P1-2: context.clear_cookies refuses regex filters
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "params",
    [
        {"name": "a"},
        {"nameRegexSource": "^a"},
        {"domain": "example.test"},
        {"domainRegexSource": "example\\.test$"},
        {"path": "/admin"},
        {"pathRegexSource": "^/admin"},
    ],
)
def test_p1_2_clear_cookies_refuses_string_and_regex_filters(params: Dict[str, Any]) -> None:
    """Filtered clear_cookies fetches existing cookies and expires ONLY matching
    ones via past-expiry Browser.setCookies, never calling Browser.clearCookies."""
    sent: List[Any] = []
    ctx = object.__new__(BrowserContextDispatcher)
    sample = [
        {"name": "a", "value": "1", "domain": "example.test", "path": "/admin", "httpOnly": False, "secure": False},
        {"name": "keep", "value": "2", "domain": "other.test", "path": "/public", "httpOnly": False, "secure": False},
    ]

    def _fake_send(m: str, p: Dict[str, Any]) -> Any:
        sent.append((m, p))
        if m == "Browser.getCookies":
            return {"cookies": sample}
        return {}

    ctx._browser_send = _fake_send  # type: ignore[method-assign]
    ctx.op_clear_cookies(params)
    assert [m for m, _ in sent] == ["Browser.getCookies", "Browser.setCookies"]
    expired = sent[1][1]["cookies"]
    assert [c["name"] for c in expired] == ["a"]
    assert expired[0]["expires"] == 0

    # Unfiltered call still clears cookies.
    sent.clear()
    ctx.op_clear_cookies({})
    assert sent == [("Browser.clearCookies", {})]


# ---------------------------------------------------------------------------
# P1-3: page.goto forwards referer to lifecycle.goto
# ---------------------------------------------------------------------------
def test_p1_3_frame_op_goto_passes_referer() -> None:
    calls: List[Dict[str, Any]] = []
    frame = object.__new__(FrameDispatcher)
    frame.frame_id = "F1"
    frame.parent_frame = None
    frame.page = types.SimpleNamespace(
        _crashed=True,
        context=types.SimpleNamespace(options={}),
        navigation_response=lambda nav_id: {"guid": f"resp@{nav_id}"},
        lifecycle=types.SimpleNamespace(
            goto=lambda url, **kw: (calls.append({"url": url, **kw}), {"navigationId": "N1"})[1]
        ),
    )
    frame._timeout = lambda _p: 30.0  # type: ignore[method-assign]

    res = frame.op_goto({"url": "http://example.test/dest", "referer": "http://ref.test/origin"})
    assert res == {"response": {"guid": "resp@N1"}}
    assert calls[0]["referer"] == "http://ref.test/origin"


# ---------------------------------------------------------------------------
# P1-4: Chromium permissions allowlist & CDP mapping
# ---------------------------------------------------------------------------
def test_p1_4_permissions_allowlist_is_browser_aware_and_maps_to_cdp() -> None:
    # Firefox remains strict.
    with pytest.raises(ProtocolException, match="Unknown permission: clipboard-read"):
        _engine_permissions(["clipboard-read"], browser_name="firefox")

    # Chromium accepts full standard Playwright/CDP permission names.
    wanted = [
        "clipboard-read",
        "clipboard-write",
        "camera",
        "microphone",
        "midi",
        "midi-sysex",
        "background-sync",
        "ambient-light-sensor",
        "accelerometer",
        "gyroscope",
        "magnetometer",
        "accessibility-events",
        "payment-handler",
        "storage-access",
        "local-fonts",
        "geolocation",
        "notifications",
        "push",
        "screen-wake-lock",
    ]
    assert _engine_permissions(wanted, browser_name="chromium") == wanted
    with pytest.raises(ProtocolException, match="Unknown permission: bogus-perm"):
        _engine_permissions(["bogus-perm"], browser_name="chromium")

    # Bridge translates every accepted permission cleanly to CDP Browser.PermissionType.
    bridge, raw = _make_bridge()
    bridge._contexts["c1"] = _ContextState(context_id="c1", cdp_context_id="cdp-c1")
    bridge.send(
        "Browser.grantPermissions",
        {"browserContextId": "c1", "origin": "https://example.test", "permissions": wanted},
    )
    assert raw.sent[-1][0] == "Browser.grantPermissions"
    cdp_perms = raw.sent[-1][1]["permissions"]
    assert "clipboardReadWrite" in cdp_perms
    assert "clipboardSanitizedWrite" in cdp_perms
    assert "videoCapture" in cdp_perms
    assert "audioCapture" in cdp_perms
    assert "midiSysex" in cdp_perms
    assert "sensors" in cdp_perms
    assert "localFonts" in cdp_perms


# ---------------------------------------------------------------------------
# P1-5 & P1-6: Chromium response.security_details() & multi-value headers
# ---------------------------------------------------------------------------
def test_p1_5_and_p1_6_cdp_response_security_details_and_multiline_headers() -> None:
    bridge, _raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st
    events: List[Tuple[str, Dict[str, Any]]] = []
    bridge.add_listener(lambda m, p, _s: events.append((m, p)))

    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceived",
        {
            "requestId": "R1",
            "response": {
                "status": 200,
                "statusText": "OK",
                "headers": {
                    "Set-Cookie": "a=1; Path=/\nb=2; Path=/",
                    "X-Single": "ok",
                },
                "securityDetails": {
                    "issuer": "Test CA",
                    "protocol": "TLS 1.3",
                    "subjectName": "example.test",
                    "validFrom": 1700000000,
                    "validTo": 1800000000,
                    "cipher": "AES_256_GCM",
                    "sanList": ["example.test"],
                },
            },
        },
    )

    resp_ev = next(p for m, p in events if m == "Network.responseReceived")
    assert resp_ev["headers"] == [
        {"name": "Set-Cookie", "value": "a=1; Path=/"},
        {"name": "Set-Cookie", "value": "b=2; Path=/"},
        {"name": "X-Single", "value": "ok"},
    ]
    sec = resp_ev["securityDetails"]
    assert sec == {
        "issuer": "Test CA",
        "protocol": "TLS 1.3",
        "subjectName": "example.test",
        "validFrom": 1700000000.0,
        "validTo": 1800000000.0,
    }
    assert isinstance(sec["validFrom"], float) and isinstance(sec["validTo"], float)
    vctx = _make_validator_context()
    assert scheme["SecurityDetails"](sec, "", vctx) == sec


# ---------------------------------------------------------------------------
# P1-7: Chromium Browser.setCookies session cookie round-trip
# ---------------------------------------------------------------------------
def test_p1_7_cdp_set_cookies_drops_session_expires_sentinel() -> None:
    bridge, raw = _make_bridge()
    bridge._contexts["c1"] = _ContextState(context_id="c1", cdp_context_id="cdp-c1")
    bridge.send(
        "Browser.setCookies",
        {
            "browserContextId": "c1",
            "cookies": [
                {"name": "sess1", "value": "v1", "domain": "example.test", "path": "/", "expires": -1},
                {"name": "sess2", "value": "v2", "domain": "example.test", "path": "/", "expires": None},
                {"name": "persist", "value": "v3", "domain": "example.test", "path": "/", "expires": 1999999999},
            ],
        },
    )
    sent_cookies = raw.sent[-1][1]["cookies"]
    assert "expires" not in sent_cookies[0]
    assert "expires" not in sent_cookies[1]
    assert sent_cookies[2]["expires"] == 1999999999


# ---------------------------------------------------------------------------
# P1-8: Chromium context.set_geolocation(None) & explicit accuracy=None
# ---------------------------------------------------------------------------
def test_p1_8_cdp_geolocation_clear_and_accuracy_none() -> None:
    assert "Emulation.clearGeolocationOverride" in cdp_names.COMMANDS
    bridge, raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st

    # Explicit accuracy=None must default to 100.
    bridge.send(
        "Browser.setGeolocationOverride",
        {"geolocation": {"latitude": 37.77, "longitude": -122.42, "accuracy": None}},
    )
    geo_set = [p for m, p, _s in raw.sent if m == "Emulation.setGeolocationOverride"]
    assert geo_set == [{"latitude": 37.77, "longitude": -122.42, "accuracy": 100}]

    # Clearing geolocation emits Emulation.clearGeolocationOverride once.
    raw.sent.clear()
    bridge.send("Browser.setGeolocationOverride", {"geolocation": None})
    assert [(m, p) for m, p, _s in raw.sent if "Geolocation" in m] == [
        ("Emulation.clearGeolocationOverride", {})
    ]

    # A second clear is a no-op (tracked per session).
    raw.sent.clear()
    bridge.send("Browser.setGeolocationOverride", {"geolocation": None})
    assert [m for m, _p, _s in raw.sent if "Geolocation" in m] == []


# ---------------------------------------------------------------------------
# P1-9: emulate_media contrast & reset on both server and CDP bridge
# ---------------------------------------------------------------------------
def test_p1_9_emulate_media_contrast_and_reset() -> None:
    # BrowserDispatcher sends Browser.setContrast and skips no-override.
    jconn = _RecordingJuggler()
    browser = BrowserDispatcher(Server(), None, jconn, "151.0")
    jconn.sent.clear()
    browser._apply_context_options("CTX-1", {"contrast": "more"})
    assert ("Browser.setContrast", {"browserContextId": "CTX-1", "contrast": "more"}) in jconn.sent
    jconn.sent.clear()
    browser._apply_context_options("CTX-1", {"contrast": "no-override"})
    assert not any(m == "Browser.setContrast" for m, _ in jconn.sent)

    # CDP bridge: context-level contrast + page-level contrast & reset ("features": []).
    bridge, raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st

    bridge.send("Browser.setContrast", {"contrast": "more"})
    media_cmds = [p for m, p, _s in raw.sent if m == "Emulation.setEmulatedMedia"]
    assert media_cmds[-1] == {"features": [{"name": "prefers-contrast", "value": "more"}]}

    raw.sent.clear()
    bridge.send("Page.setEmulatedMedia", {"contrast": "more", "colorScheme": "dark"}, session="S1")
    assert raw.sent[-1][1] == {
        "features": [
            {"name": "prefers-color-scheme", "value": "dark"},
            {"name": "prefers-contrast", "value": "more"},
        ]
    }

    # Resetting (server sends {} on colorScheme="no-override") MUST still pass "features": [].
    raw.sent.clear()
    bridge.send("Page.setEmulatedMedia", {}, session="S1")
    assert raw.sent[-1][1] == {"features": []}

    # Explicit "no-override" values convert to "".
    raw.sent.clear()
    bridge.send("Page.setEmulatedMedia", {"type": "no-override", "colorScheme": "no-override"}, session="S1")
    assert raw.sent[-1][1] == {
        "media": "",
        "features": [{"name": "prefers-color-scheme", "value": ""}],
    }


# ---------------------------------------------------------------------------
# P1-10: Chromium Page.frameNavigated & frame tree include #urlFragment
# ---------------------------------------------------------------------------
def test_p1_10_cdp_frame_navigated_and_tree_preserve_url_fragment() -> None:
    bridge, _raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st
    navs: List[str] = []
    bridge.add_listener(
        lambda m, p, _s: navs.append(p["url"]) if m == "Page.navigationCommitted" else None
    )

    bridge._announce_frame_tree(
        st,
        {"frame": {"id": "F1", "url": "http://example.test/doc", "urlFragment": "#top", "name": ""}},
        parent_id=None,
    )
    bridge._handle_cdp_event(
        "S1",
        "Page.frameNavigated",
        {
            "frame": {
                "id": "F1",
                "loaderId": "L2",
                "url": "http://example.test/page",
                "urlFragment": "#section-2",
                "name": "",
            }
        },
    )
    assert navs == ["http://example.test/doc#top", "http://example.test/page#section-2"]


# ---------------------------------------------------------------------------
# P1-11: Chromium route.fulfill(status=404) uses HTTPStatus phrase
# ---------------------------------------------------------------------------
def test_p1_11_cdp_fulfill_maps_status_code_to_http_phrase() -> None:
    bridge, raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st

    bridge.send("Network.fulfillInterceptedRequest", {"requestId": "r1", "status": 404}, session="S1")
    assert raw.sent[-1][1]["responsePhrase"] == "Not Found"

    bridge.send("Network.fulfillInterceptedRequest", {"requestId": "r2", "status": 500}, session="S1")
    assert raw.sent[-1][1]["responsePhrase"] == "Internal Server Error"

    bridge.send("Network.fulfillInterceptedRequest", {"requestId": "r3", "status": 599}, session="S1")
    assert raw.sent[-1][1]["responsePhrase"] == "OK"

    bridge.send(
        "Network.fulfillInterceptedRequest",
        {"requestId": "r4", "status": 404, "statusText": "Custom Missing"},
        session="S1",
    )
    assert raw.sent[-1][1]["responsePhrase"] == "Custom Missing"


# ---------------------------------------------------------------------------
# P1-12: Remaining hardening checks
# ---------------------------------------------------------------------------
def test_p1_12_control_or_meta_and_first_strict_and_chromium_expando_expect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = object.__new__(FrameDispatcher)

    monkeypatch.setattr(sys, "platform", "linux")
    assert frame._pointer({"modifiers": ["ControlOrMeta"]})["modifiers"] == MODIFIER_MASK["Control"]
    monkeypatch.setattr(sys, "platform", "darwin")
    assert frame._pointer({"modifiers": ["ControlOrMeta"]})["modifiers"] == MODIFIER_MASK["Meta"]

    # _first forwards strict=True to injected.query_selector.
    qs_mock = Mock(return_value="oid-1")
    frame.page = types.SimpleNamespace(injected=types.SimpleNamespace(query_selector=qs_mock))
    assert frame._first("F1", "div", strict=True) == "oid-1"
    qs_mock.assert_called_once_with("F1", "div", strict=True)

    # Chromium to.have.property resolves in utility world, adopts to caller world, and cleans up.
    released: List[Tuple[str, str]] = []
    disposed: List[Tuple[str, str]] = []

    def fake_call(fid: str, decl: str, *args: Any, by_value: bool = True) -> Any:
        if by_value is False:
            return "util-oid-1"
        return "  locator resolved to <div id='x'>"

    def fake_call_raw(ctx_id: str, decl: str, args: List[Dict[str, Any]], *, by_value: bool = True) -> Dict[str, Any]:
        assert ctx_id == "caller:F1"
        assert args[0] == {"objectId": "caller-oid-1"}
        assert args[1]["value"]["expressionArg"] == "myExpando"
        assert args[1]["value"]["expectedValue"] == "secret"
        return {"value": {"matches": True, "missingReceived": False, "received": "secret"}}

    frame.frame_id = "F1"
    frame.enter_frames = lambda sel: ("F1", sel)  # type: ignore[method-assign]
    frame.page = types.SimpleNamespace(
        context=types.SimpleNamespace(browser=types.SimpleNamespace(browser_name="chromium")),
        injected=types.SimpleNamespace(
            call=fake_call,
            call_raw=fake_call_raw,
            caller_context=lambda _fid: "caller:F1",
            node_to_caller=lambda _fid, oid: "caller-oid-1" if oid == "util-oid-1" else None,
            release=lambda ctx, oid: released.append((ctx, oid)),
            dispose=lambda fid, oid: disposed.append((fid, oid)),
        ),
    )
    res = frame._expect_probe(
        "to.have.property",
        "#x",
        {
            "expression": "to.have.property",
            "expressionArg": "myExpando",
            "expectedValue": {"value": {"s": "secret"}, "handles": []},
            "isNot": False,
        },
    )
    assert res["matches"] is True
    assert res["received"] == "secret"
    assert released == [("caller:F1", "caller-oid-1")]
    assert disposed == [("F1", "util-oid-1")]


def test_p1_12_clean_stripped_keys_and_single_tracing_adopt() -> None:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)

    # TracingDispatcher.stop_noop returns {}.
    conn = _RecordingJuggler()
    browser = BrowserDispatcher(server, None, conn, "151.0")
    tracing = TracingDispatcher(server, browser)
    assert tracing.stop_noop({}) == {}

    # BrowserContextDispatcher adopts tracing ONCE (no double-adopt).
    wire.messages.clear()
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    adopts = [
        m for m in wire.messages if m.get("method") == "__adopt__"
    ]
    adopted_guids = [m["params"]["guid"] for m in adopts]
    assert len(adopted_guids) == len(set(adopted_guids)), f"Duplicate __adopt__ emitted: {adopts}"

    # op_console_messages drops "page" while BrowserContext.console keeps it.
    page = object.__new__(PageDispatcher)
    page.server = server
    page.guid = "page@clean"
    page.parent = ctx
    page.context = ctx
    page.disposed = False
    page.intercepting = True
    page._console_log = []
    page._error_log = []
    server.register(page)

    wire.messages.clear()
    page._on_juggler_event(
        "Runtime.console",
        {"type": "log", "args": [{"value": "hi"}], "location": {"url": "http://x"}},
    )
    console_ev = next(m for m in wire.messages if m.get("method") == "console")
    assert "page" in console_ev["params"]
    msgs = page.op_console_messages({})["messages"]
    assert len(msgs) == 1 and "page" not in msgs[0]

    # _offer_route drops "page".
    req = object.__new__(RequestDispatcher)
    req.server = server
    req.guid = "request@clean"
    req.parent = page
    req.page = page
    req.request_id = "req-1"
    req.disposed = False
    server.register(req)

    wire.messages.clear()
    page._offer_route(req)
    route_ev = next(m for m in wire.messages if m.get("method") == "route")
    assert set(route_ev["params"].keys()) == {"route"}

    # op_resolve_selector returns ONLY {"resolvedSelector": ...}.
    frame = object.__new__(FrameDispatcher)
    frame.enter_frames = lambda _s: ("F1", "#btn")  # type: ignore[method-assign]
    assert frame.op_resolve_selector({"selector": "#btn"}) == {"resolvedSelector": "#btn"}


def test_p1_12_cdp_bypass_csp_false_and_describe_node_document_check() -> None:
    def handler(method: str, params: Dict[str, Any], _sid: Optional[str]) -> Dict[str, Any]:
        if method == "DOM.describeNode":
            oid = params["objectId"]
            if oid == "doc-node":
                return {"node": {"nodeType": 9, "frameId": "MAIN-FRAME"}}
            if oid == "iframe-local":
                return {"node": {"nodeType": 1, "contentDocument": {"frameId": "CHILD-LOCAL"}}}
            if oid == "iframe-oopif":
                return {"node": {"nodeType": 1, "frameId": "CHILD-OOPIF"}}
        return {}

    bridge, raw = _make_bridge(handler)
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st

    # BypassCSP toggling True -> False emits Page.setBypassCSP(False).
    bridge.send("Browser.setBypassCSP", {"bypassCSP": True})
    bridge.send("Browser.setBypassCSP", {"bypassCSP": False})
    csp_cmds = [p for m, p, _s in raw.sent if m == "Page.setBypassCSP"]
    assert csp_cmds == [{"enabled": True}, {"enabled": False}]

    # Page.describeNode ignores frameId on Document nodes (nodeType == 9) but keeps iframe frames.
    assert bridge.send("Page.describeNode", {"objectId": "doc-node"}, session="S1") == {}
    assert bridge.send("Page.describeNode", {"objectId": "iframe-local"}, session="S1") == {
        "contentFrameId": "CHILD-LOCAL"
    }
    assert bridge.send("Page.describeNode", {"objectId": "iframe-oopif"}, session="S1") == {
        "contentFrameId": "CHILD-OOPIF"
    }
