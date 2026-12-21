"""Unit tests for Chromium CDP bridge context-close races and httpCredentials prep."""
from __future__ import annotations

import collections
import threading
from typing import Any, Dict, List, Optional, Tuple

import pytest

from invisible_core.juggler import connection as juggler_conn
from invisible_playwright._cdp import bridge as cdp_bridge

pytestmark = pytest.mark.unit


class _FakeRawCDP:
    def __init__(self, responses: Optional[Dict[str, Any]] = None) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.responses = dict(responses or {})
        self.on_send: Optional[Any] = None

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
        if self.on_send is not None:
            return self.on_send(method, payload, session)
        resp = self.responses.get(method, {})
        if isinstance(resp, Exception):
            raise resp
        return dict(resp)

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        on_result: Any = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))


def _make_bridge(raw: _FakeRawCDP) -> Tuple[cdp_bridge.CDPBridgeConnection, List[Tuple[str, Dict[str, Any], Optional[str]]]]:
    conn = object.__new__(cdp_bridge.CDPBridgeConnection)
    juggler_conn.EventListeners.__init__(conn)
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
    conn._ev_queue = __import__("queue").Queue()
    events: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
    conn.add_listener(lambda m, p, s: events.append((m, dict(p), s)))
    return conn, events


def test_remove_browser_context_marks_disposed_aborts_paused_fetches_and_forbids_resurrection() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-ctx-1"}})
    conn, _events = _make_bridge(raw)

    res = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)
    cid = res["browserContextId"]
    assert cid == "cdp-ctx-1"

    st_a = cdp_bridge._PageSessionState(session_id="p-a", target_id="t-a", context_id=cid)
    st_a.paused_requests["net-1"] = "fetch-1"
    st_b = cdp_bridge._PageSessionState(session_id="p-b", target_id="t-b", context_id=None)
    st_b.paused_requests["net-2"] = "fetch-2"
    conn._pages["p-a"] = st_a
    conn._pages["p-b"] = st_b

    conn._send_browser_command(
        "Browser.removeBrowserContext", {"browserContextId": cid}, timeout=5.0
    )

    assert cid not in conn._contexts
    assert cid not in conn._cdp_to_juggler_cid
    assert cid in conn._disposed_cids
    assert cid in conn._disposed_cdp_cids
    # Paused fetch on context A's page aborted, context B's page untouched.
    assert ("Fetch.failRequest", {"requestId": "fetch-1", "errorReason": "Aborted"}, "p-a") in raw.posted
    assert not st_a.paused_requests
    assert st_b.paused_requests == {"net-2": "fetch-2"}
    assert ("Target.disposeBrowserContext", {"browserContextId": cid}, None) in raw.sent

    # _lookup_ctx returns None and NEVER resurrects; _get_ctx / _cdp_cid raise TargetClosedError.
    assert conn._lookup_ctx(cid) is None
    assert cid not in conn._contexts
    with pytest.raises(juggler_conn.TargetClosedError):
        conn._get_ctx(cid)
    with pytest.raises(juggler_conn.TargetClosedError):
        conn._cdp_cid(cid)
    assert cid not in conn._contexts


def test_juggler_cid_returns_disposed_sentinel_and_never_falls_back_to_default_context() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-ctx-old"}})
    conn, _events = _make_bridge(raw)

    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]
    # Replace CDP context via Browser.setContextProxy -> old_cdp_cid recorded as disposed.
    raw.responses["Target.createBrowserContext"] = {"browserContextId": "cdp-ctx-proxy"}
    conn._send_browser_command(
        "Browser.setContextProxy",
        {"browserContextId": cid, "type": "http", "host": "127.0.0.1", "port": 8080},
        timeout=5.0,
    )
    assert conn._juggler_cid("cdp-ctx-old") is cdp_bridge._DISPOSED_CONTEXT
    assert conn._juggler_cid("cdp-ctx-proxy") == cid
    # Unknown non-disposed default-context UUID still maps to None.
    assert conn._juggler_cid("chromium-default-uuid") is None

    # After removal, the proxy CDP context id ALSO returns _DISPOSED_CONTEXT.
    conn._send_browser_command("Browser.removeBrowserContext", {"browserContextId": cid}, timeout=5.0)
    assert conn._juggler_cid("cdp-ctx-proxy") is cdp_bridge._DISPOSED_CONTEXT


def test_init_attached_page_drops_disposed_context_targets_without_emitting_juggler_events() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-dead"}})
    conn, events = _make_bridge(raw)
    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]
    conn._send_browser_command("Browser.removeBrowserContext", {"browserContextId": cid}, timeout=5.0)
    raw.posted.clear()
    events.clear()

    conn._handle_cdp_event(
        None,
        "Target.attachedToTarget",
        {
            "sessionId": "sid-late",
            "waitingForDebugger": True,
            "targetInfo": {
                "targetId": "tid-late",
                "type": "page",
                "browserContextId": "cdp-dead",
                "url": "about:blank",
            },
        },
    )

    assert events == []
    assert "sid-late" not in conn._pages
    assert ("Runtime.runIfWaitingForDebugger", {}, "sid-late") in raw.posted
    assert ("Target.closeTarget", {"targetId": "tid-late"}, None) in raw.posted


def test_init_attached_page_emits_detached_if_error_occurs_after_attached_event() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-live"}})
    conn, events = _make_bridge(raw)
    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]

    def failing_post(method: str, params=None, *, session=None, on_result=None) -> None:
        raw.posted.append((method, dict(params or {}), session))
        if method == "Runtime.runIfWaitingForDebugger" and len(events) > 0:
            raise RuntimeError("pipe hiccup after attach")

    raw.post = failing_post  # type: ignore[method-assign]

    conn._init_attached_page(
        "sid-err",
        {"targetId": "tid-err", "type": "page", "browserContextId": cid, "url": "about:blank"},
        waiting_for_debugger=True,
    )

    emitted_methods = [m for m, _, _ in events]
    assert "Browser.attachedToTarget" in emitted_methods
    assert "Browser.detachedFromTarget" in emitted_methods
    assert emitted_methods.index("Browser.attachedToTarget") < emitted_methods.index("Browser.detachedFromTarget")
    assert "sid-err" not in conn._pages
    assert "tid-err" not in conn._target_to_session


def test_event_handlers_never_resurrect_disposed_context() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-gone"}})
    conn, events = _make_bridge(raw)
    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]
    st = cdp_bridge._PageSessionState(session_id="p1", target_id="t1", context_id=cid, main_frame_id="t1")
    conn._pages["p1"] = st
    conn._send_browser_command("Browser.removeBrowserContext", {"browserContextId": cid}, timeout=5.0)
    raw.posted.clear()
    events.clear()

    # OOPIF and worker session init on disposed context unpause debugger and return cleanly.
    conn._init_oopif_session("p1", "oopif-1", {"targetId": "f-oopif"})
    conn._init_worker_session("p1", "worker-1", {"targetId": "w-1"})
    assert ("Runtime.runIfWaitingForDebugger", {}, "oopif-1") in raw.posted
    assert ("Runtime.runIfWaitingForDebugger", {}, "worker-1") in raw.posted

    # Fetch.authRequired cancels auth; Fetch.requestPaused aborts request.
    conn._handle_cdp_event("p1", "Fetch.authRequired", {"requestId": "auth-1", "authChallenge": {"source": "Server"}})
    conn._handle_cdp_event("p1", "Fetch.requestPaused", {"requestId": "pause-1", "request": {"url": "http://x"}})
    assert (
        "Fetch.continueWithAuth",
        {"requestId": "auth-1", "authChallengeResponse": {"response": "CancelAuth"}},
        "p1",
    ) in raw.posted
    assert (
        "Fetch.failRequest",
        {"requestId": "pause-1", "errorReason": "Aborted"},
        "p1",
    ) in raw.posted

    # Network.* and Runtime.bindingCalled drop cleanly with zero Juggler events and no resurrection.
    conn._handle_cdp_event("p1", "Network.requestWillBeSent", {"requestId": "r1", "request": {"url": "http://x"}})
    conn._handle_cdp_event("p1", "Network.responseReceived", {"requestId": "r1", "response": {"status": 200}})
    conn._handle_cdp_event("p1", "Network.loadingFinished", {"requestId": "r1"})
    conn._handle_cdp_event("p1", "Network.loadingFailed", {"requestId": "r2"})
    conn._handle_cdp_event("p1", "Runtime.bindingCalled", {"name": "fn", "payload": "1", "executionContextId": 1})

    assert cid not in conn._contexts
    assert events == []


def test_raw_pending_translates_missing_browser_context_errors_to_target_closed() -> None:
    for msg in (
        "Failed to find browser context with id ABC",
        "Browser context with given id not found",
    ):
        done = threading.Event()
        box = [("error", {"message": msg})]
        done.set()
        pending = cdp_bridge._RawPending(None, 1, "Target.createTarget", done, box)
        with pytest.raises(juggler_conn.TargetClosedError):
            pending.wait(timeout=1.0)


def test_find_page_for_frame_never_misattributes_unknown_session_or_frame_to_surviving_page() -> None:
    raw = _FakeRawCDP()
    conn, _events = _make_bridge(raw)
    survivor = cdp_bridge._PageSessionState(
        session_id="p-live", target_id="t-live", context_id=None, main_frame_id="f-live"
    )
    conn._pages["p-live"] = survivor

    assert conn._find_page_for_frame("p-closed", None) is None
    assert conn._find_page_for_frame(None, "f-closed") is None
    assert conn._find_page_for_frame("p-closed", "f-closed") is None
    # Fallback only applies when BOTH session_id and frame_id are empty.
    assert conn._find_page_for_frame(None, None) is survivor


def test_resolve_chooser_and_binding_end_drop_when_page_or_context_closed_mid_flight() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-c1"}})
    conn, events = _make_bridge(raw)
    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]
    st = cdp_bridge._PageSessionState(session_id="p1", target_id="t1", context_id=cid, main_frame_id="f1")
    st.utility_contexts["f1"] = "10"
    st.caller_contexts["f1"] = "caller:f1:1"
    st.main_world_to_frame[("p1", 7)] = "f1"
    st.page_bindings["myFn"] = ("void 0", "ev-1")
    conn._pages["p1"] = st

    entered = threading.Event()
    proceed = threading.Event()

    def slow_send(method: str, payload: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
        entered.set()
        proceed.wait(5.0)
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "obj-chooser"}}
        if method == "Runtime.evaluate":
            return {"result": {"objectId": "obj-bind"}}
        return {}

    raw.on_send = slow_send

    # 1. File chooser resolves AFTER page is removed from _pages -> ZERO events dispatched.
    conn._handle_cdp_event("p1", "Page.fileChooserOpened", {"frameId": "f1", "backendNodeId": 99})
    assert entered.wait(5.0)
    conn._pages.pop("p1")
    proceed.set()
    for t in list(threading.enumerate()):
        if t.name == "invpw-cdp-filechooser":
            t.join(5.0)
    assert events == []

    # 2. Binding end resolves AFTER context is disposed -> ZERO events dispatched.
    entered.clear()
    proceed.clear()
    conn._pages["p1"] = st
    conn._handle_cdp_event(
        "p1",
        "Runtime.bindingCalled",
        {"name": "myFn", "payload": cdp_bridge._BIND_END_SENTINEL, "executionContextId": 7},
    )
    assert entered.wait(5.0)
    with conn._lock:
        conn._mark_cid_disposed_locked(cid)
    proceed.set()
    for t in list(threading.enumerate()):
        if t.name == "invpw-cdp-binding":
            t.join(5.0)
    assert events == []


def test_cdp_http_credentials_accepts_dict_and_list_with_origin_matching() -> None:
    raw = _FakeRawCDP({"Target.createBrowserContext": {"browserContextId": "cdp-auth"}})
    conn, _events = _make_bridge(raw)
    cid = conn._send_browser_command("Browser.createBrowserContext", {}, timeout=5.0)["browserContextId"]
    st = cdp_bridge._PageSessionState(session_id="p-auth", target_id="t-auth", context_id=cid, main_frame_id="f-auth")
    conn._pages["p-auth"] = st

    # 1.66+ list form with origin-specific + wildcard fallback.
    conn._send_browser_command(
        "Browser.setHTTPCredentials",
        {
            "browserContextId": cid,
            "credentials": [
                {"username": "u-specific", "password": "p-specific", "origin": "https://api.example.test"},
                {"username": "u-default", "password": "p-default"},
            ],
        },
        timeout=5.0,
    )
    raw.posted.clear()
    conn._handle_cdp_event(
        "p-auth",
        "Fetch.authRequired",
        {
            "requestId": "req-1",
            "networkId": "net-1",
            "authChallenge": {"source": "Server", "origin": "https://api.example.test"},
        },
    )
    assert raw.posted[-1] == (
        "Fetch.continueWithAuth",
        {
            "requestId": "req-1",
            "authChallengeResponse": {
                "response": "ProvideCredentials",
                "username": "u-specific",
                "password": "p-specific",
            },
        },
        "p-auth",
    )

    conn._handle_cdp_event(
        "p-auth",
        "Fetch.authRequired",
        {
            "requestId": "req-2",
            "networkId": "net-2",
            "authChallenge": {"source": "Server", "origin": "https://other.example.test"},
        },
    )
    assert raw.posted[-1] == (
        "Fetch.continueWithAuth",
        {
            "requestId": "req-2",
            "authChallengeResponse": {
                "response": "ProvideCredentials",
                "username": "u-default",
                "password": "p-default",
            },
        },
        "p-auth",
    )

    # 1.61 single dict form + clear with None.
    conn._send_browser_command(
        "Browser.setHTTPCredentials",
        {"browserContextId": cid, "credentials": {"username": "u-single", "password": "p-single"}},
        timeout=5.0,
    )
    conn._handle_cdp_event(
        "p-auth",
        "Fetch.authRequired",
        {"requestId": "req-3", "networkId": "net-3", "authChallenge": {"source": "Server", "origin": "http://any"}},
    )
    assert raw.posted[-1][1]["authChallengeResponse"]["username"] == "u-single"

    conn._send_browser_command(
        "Browser.setHTTPCredentials",
        {"browserContextId": cid, "credentials": None},
        timeout=5.0,
    )
    conn._handle_cdp_event(
        "p-auth",
        "Fetch.authRequired",
        {"requestId": "req-4", "networkId": "net-4", "authChallenge": {"source": "Server", "origin": "http://any"}},
    )
    assert raw.posted[-1][1]["authChallengeResponse"] == {"response": "Default"}
