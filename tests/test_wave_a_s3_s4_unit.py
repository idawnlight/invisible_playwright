"""Unit tests for Track 1 / Slices S3 + S4 (storage_state localStorage + IndexedDB refusal,
Request.sizes(), multi-value non-cookie response headers, SameSite=None cookies,
and route cross-protocol URL refusal).
"""
from __future__ import annotations

import base64
import threading
import types
from typing import Any, Dict, List, Optional, Tuple

import pytest

from _browser_census import closes_with_the_test
from invisible_core.juggler.connection import EventListeners
from invisible_playwright._cdp.bridge import (
    CDPBridgeConnection,
    _ContextState,
    _PageSessionState,
    _merge_extra_headers,
    _parse_raw_headers_text,
)
from invisible_playwright._juggler import variants
from invisible_playwright._juggler.dispatcher import ProtocolException, Server
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher,
    BrowserDispatcher,
    FrameDispatcher,
    PageDispatcher,
    RequestDispatcher,
    ResponseDispatcher,
    RouteDispatcher,
    _compute_request_headers_size,
    _origin_of,
    _prepare_cookies_for_engine,
    _validate_route_url,
)
from invisible_playwright._pw._impl.errors import Error as PlaywrightError
from invisible_playwright._pw._impl.network import Request as ClientRequest
from invisible_playwright._pw._impl.network import SerializedFallbackOverrides
from invisible_playwright._pw._impl.protocol.validator import (
    ValidatorContext,
    find_validator,
    scheme,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers & test doubles
# ---------------------------------------------------------------------------
def _make_validator_context() -> ValidatorContext:
    return ValidatorContext(
        t_channel_impl=lambda _names, arg, _path, _ctx: arg,
        binary="toBase64",
        is_under_test=lambda: False,
    )


class _WireRecorder:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    def emit_message(self, msg: Dict[str, Any]) -> None:
        self.messages.append(msg)


class _FakeRawCDP:
    def __init__(self) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        self.sent.append((method, dict(params or {}), session))
        return {}

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))


def _make_bridge() -> Tuple[CDPBridgeConnection, _FakeRawCDP]:
    raw = _FakeRawCDP()
    bridge = object.__new__(CDPBridgeConnection)
    EventListeners.__init__(bridge)
    closes_with_the_test(bridge)
    bridge._raw = raw
    bridge._lock = threading.Lock()
    bridge._ctx_cv = threading.Condition(bridge._lock)
    bridge._closed = False
    bridge._persistent = False
    bridge._launch_proxy_server = None
    bridge._launch_proxy_auth = None
    bridge._contexts = {None: _ContextState(context_id=None, cdp_context_id=None)}
    bridge._pages = {}
    bridge._cdp_to_page = {}
    bridge._target_to_session = {}
    bridge._child_to_page = {}
    bridge._worker_to_page = {}
    bridge._context_id_by_cdp = {}
    bridge._download_ctx_by_guid = {}
    bridge._event_errors = []
    bridge._initial_blank_targets = set()
    bridge._target_init_errors = {}
    return bridge, raw


class _ScratchFakeJuggler(EventListeners):
    """Simulates a Juggler connection sufficient for `_with_scratch_page`."""

    def __init__(self) -> None:
        super().__init__()
        closes_with_the_test(self)
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self._page_seq = 0
        self._nav_seq = 0
        self._ctx_seq = 0
        self.eval_calls: List[Tuple[str, str]] = []
        self.eval_return: Any = []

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
        res = self.send(method, params, session=session, timeout=timeout)
        return res, self.delivered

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
            req_id = payload.get("requestId")
            nav_info = getattr(self, "_inflight_nav", None)
            if nav_info and nav_info["req_id"] == req_id:
                fid = nav_info["frame_id"]
                nav_id = nav_info["nav_id"]
                url = nav_info["url"]
                self.dispatch_event(
                    "Page.navigationCommitted",
                    {"frameId": fid, "navigationId": nav_id, "url": url, "name": ""},
                    session,
                )
                self._ctx_seq += 1
                self.dispatch_event(
                    "Runtime.executionContextCreated",
                    {
                        "executionContextId": f"caller-{self._ctx_seq}",
                        "auxData": {"frameId": fid, "name": "__ctx_caller__"},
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
        if method == "Browser.createBrowserContext":
            return {"browserContextId": "CTX-1"}
        if method == "Browser.newPage":
            self._page_seq += 1
            tid = f"T-SCRATCH-{self._page_seq}"
            sid = f"S-SCRATCH-{self._page_seq}"
            fid = f"F-SCRATCH-{self._page_seq}"
            cid = payload.get("browserContextId")
            # Emit Browser.attachedToTarget BEFORE returning, just like real Juggler/CDP.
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
            self.eval_calls.append((str(payload.get("executionContextId")), str(payload.get("expression"))))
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


# ---------------------------------------------------------------------------
# Slice S3: variants.py IndexedDB refusal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method",
    ["storageState", "setStorageState", "newContext", "launchPersistentContext"],
)
def test_s3_variants_refuses_indexed_db_and_allows_falsy_or_empty(method: str) -> None:
    # Truthy top-level indexedDB refuses.
    with pytest.raises(ProtocolException, match="IndexedDB"):
        variants.to_internal(method, {"indexedDB": True}, {})

    # Non-empty per-origin indexedDB refuses.
    with pytest.raises(ProtocolException, match="IndexedDB"):
        variants.to_internal(
            method,
            {
                "storageState": {
                    "cookies": [],
                    "origins": [
                        {
                            "origin": "https://a.test",
                            "localStorage": [{"name": "k", "value": "v"}],
                            "indexedDB": [{"name": "db1", "version": 1, "stores": []}],
                        }
                    ],
                }
            },
            {},
        )

    # Falsy / None / empty list pass cleanly.
    for falsy in (False, None):
        out = variants.to_internal(method, {"indexedDB": falsy}, {})
        assert out["indexedDB"] is falsy

    for empty_idb in (False, None, []):
        state = {
            "cookies": [],
            "origins": [
                {
                    "origin": "https://a.test",
                    "localStorage": [{"name": "k", "value": "v"}],
                    "indexedDB": empty_idb,
                }
            ],
        }
        out = variants.to_internal(method, {"storageState": state}, {})
        assert out["storageState"] == state


# ---------------------------------------------------------------------------
# Slice S3: _origin_of canonicalization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://127.0.0.1:8080/path?x=1#h", "http://127.0.0.1:8080"),
        ("HTTP://Example.TEST:80/a", "http://example.test"),
        ("HTTPS://Example.TEST:443/", "https://example.test"),
        ("https://Example.TEST:8443/sub", "https://example.test:8443"),
        ("http://user:pass@Foo.Test:8081/p", "http://foo.test:8081"),
        ("http://[::1]:80/a", "http://[::1]"),
        ("http://[::1]:8080/a", "http://[::1]:8080"),
        ("https://[::1]:443/a", "https://[::1]"),
        ("about:blank", None),
        ("data:text/html,<h1>hi</h1>", None),
        ("file:///tmp/index.html", None),
        ("http://", None),
        ("", None),
        (None, None),
        ("http://bad.test:99999/", None),
    ],
)
def test_s3_origin_of_canonicalizes_http_and_https(url: Optional[str], expected: Optional[str]) -> None:
    assert _origin_of(url) == expected


# ---------------------------------------------------------------------------
# Slice S3: _with_scratch_page hides target, fulfills offline, cleans up
# ---------------------------------------------------------------------------
def test_s3_with_scratch_page_is_hidden_fulfills_offline_and_cleans_up() -> None:
    server = Server()
    wire = _WireRecorder()
    server.attach(wire)
    conn = _ScratchFakeJuggler()
    conn.eval_return = [{"name": "token", "value": "xyz"}]
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)
    wire.messages.clear()

    def _job(lifecycle: Any, injected: Any, frame_id: str) -> Any:
        lifecycle.goto("https://offline-only.test/", frame_id=frame_id, until="domcontentloaded", timeout=10.0)
        return injected.evaluate_in_caller(frame_id, "window.localStorage", timeout=10.0)

    res = browser._with_scratch_page("CTX-1", _job)
    assert res == [{"name": "token", "value": "xyz"}]

    # Zero `page` events announced, zero adoptions, zero strays, zero client pages.
    assert not any(m.get("method") == "page" for m in wire.messages)
    assert ctx.pages == []
    assert browser._page_targets == {}
    assert browser._adoptions == {}
    assert browser._strays == 0
    assert browser._internal_targets == set()
    assert browser._pending_internal_contexts == {}

    # Interception enabled on scratch session and fulfilled offline with 200 OK empty HTML.
    assert any(m == "Network.setRequestInterception" and p == {"enabled": True} for m, p, _s in conn.sent)
    fulfilled = [p for m, p, _s in conn.posted if m == "Network.fulfillInterceptedRequest"]
    assert len(fulfilled) == 1
    assert fulfilled[0]["status"] == 200
    assert fulfilled[0]["base64body"] == ""
    assert any(m == "Page.close" for m, _p, _s in conn.sent)
    # Ran in CALLER_WORLD context.
    assert conn.eval_calls and conn.eval_calls[0][0].startswith("caller-")

    # Cleanup also runs when fn raises.
    conn.sent.clear()
    listeners_before = len(conn._listeners)
    with pytest.raises(RuntimeError, match="boom"):
        browser._with_scratch_page("CTX-1", lambda _l, _i, _f: (_ for _ in ()).throw(RuntimeError("boom")))
    assert any(m == "Page.close" for m, _p, _s in conn.sent)
    assert len(conn._listeners) == listeners_before
    assert browser._internal_targets == set()
    assert browser._pending_internal_contexts == {}
    assert browser._strays == 0
    server.shutdown()


# ---------------------------------------------------------------------------
# Slice S3: op_storage_state & op_set_storage_state live + scratch + schema
# ---------------------------------------------------------------------------
def test_s3_storage_state_collects_live_and_closed_origins_and_omits_empty() -> None:
    server = Server()
    conn = _ScratchFakeJuggler()
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    # Seed visited origins: origin_a (live), origin_b (closed tab -> scratch), origin_c (live but empty).
    ctx._record_origin("http://origin-a.test:80/page")
    ctx._record_origin("https://origin-b.test:443/old")
    ctx._record_origin("http://origin-c.test:8080/")

    eval_log: List[str] = []

    def fake_eval_in_caller(fid: str, _expr: str, *, timeout: float = 10.0) -> Any:
        eval_log.append(fid)
        if fid == "F-A":
            return [{"name": "a1", "value": "va1"}]
        if fid == "F-C":
            return []  # Empty localStorage must be omitted per Playwright spec.
        return None

    live_page = types.SimpleNamespace(
        disposed=False,
        _announced_closed=False,
        _crashed=False,
        frame=types.SimpleNamespace(frame_id="F-A", url="http://origin-a.test/home", disposed=False, detached=False),
        _frames={"F-C": types.SimpleNamespace(frame_id="F-C", url="http://origin-c.test:8080/embed", disposed=False, detached=False)},
        _frames_lock=threading.RLock(),
        lifecycle=types.SimpleNamespace(frame=lambda _fid: None),
        injected=types.SimpleNamespace(evaluate_in_caller=fake_eval_in_caller),
    )
    crashed_page = types.SimpleNamespace(
        disposed=False,
        _announced_closed=False,
        _crashed=True,
        frame=types.SimpleNamespace(frame_id="F-CRASH", url="https://origin-b.test/", disposed=False, detached=False),
        _frames={},
        _frames_lock=threading.RLock(),
        lifecycle=types.SimpleNamespace(frame=lambda _fid: None),
        injected=types.SimpleNamespace(evaluate_in_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must skip crashed"))),
    )
    ctx.pages.extend([live_page, crashed_page])  # type: ignore[arg-type]

    ctx._browser_send = lambda _cmd, _p: {  # type: ignore[method-assign]
        "cookies": [
            {
                "name": "sid",
                "value": "s1",
                "domain": "origin-a.test",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
                "sameSite": "None",
            }
        ]
    }
    conn.eval_return = [{"name": "b1", "value": "vb1"}]

    state = ctx.op_storage_state({})
    assert eval_log == ["F-A", "F-C"]
    assert state["origins"] == [
        {"origin": "http://origin-a.test", "localStorage": [{"name": "a1", "value": "va1"}]},
        {"origin": "https://origin-b.test", "localStorage": [{"name": "b1", "value": "vb1"}]},
    ]
    # Validate result against Playwright protocol schema.
    vctx = _make_validator_context()
    assert find_validator("BrowserContext", "storageState", "Result")(state, "", vctx) == state
    server.shutdown()


def test_s3_set_storage_state_writes_live_and_batches_unopen_and_seeds_origins() -> None:
    server = Server()
    conn = _ScratchFakeJuggler()
    browser = BrowserDispatcher(server, None, conn, "162.0")
    ctx = BrowserContextDispatcher(server, browser, {}, "CTX-1")
    browser.contexts.append(ctx)

    live_writes: List[Tuple[str, str]] = []
    live_page = types.SimpleNamespace(
        disposed=False,
        _announced_closed=False,
        _crashed=False,
        frame=types.SimpleNamespace(frame_id="F-LIVE", url="http://live.test/p", disposed=False, detached=False),
        _frames={},
        _frames_lock=threading.RLock(),
        lifecycle=types.SimpleNamespace(frame=lambda _fid: None),
        injected=types.SimpleNamespace(
            evaluate_in_caller=lambda fid, js, **_kw: (live_writes.append((fid, js)), True)[1]
        ),
    )
    ctx.pages.append(live_page)  # type: ignore[arg-type]

    sent_cookies: List[Dict[str, Any]] = []
    ctx._browser_send = lambda cmd, p: sent_cookies.append({"cmd": cmd, **p})  # type: ignore[method-assign]

    scratch_batches: List[Tuple[Optional[str], List[Tuple[str, List[Tuple[str, str]]]]]] = []
    browser._restore_storage_state_origins = (  # type: ignore[method-assign]
        lambda cid, items: scratch_batches.append((cid, items))
    )

    ctx.op_set_storage_state(
        {
            "storageState": {
                "cookies": [
                    {
                        "name": "insecure_none",
                        "value": "1",
                        "domain": "live.test",
                        "path": "/",
                        "secure": False,
                        "sameSite": "None",
                    }
                ],
                "origins": [
                    {"origin": "http://live.test:80", "localStorage": [{"name": "k", "value": "v"}]},
                    {"origin": "https://unopen1.test:443", "localStorage": [{"name": "u1", "value": "1"}]},
                    {"origin": "https://unopen2.test", "localStorage": [{"name": "u2", "value": "2"}]},
                ],
            }
        }
    )

    # Cookie had insecure SameSite=None stripped via _prepare_cookies_for_engine.
    assert len(sent_cookies) == 1
    assert sent_cookies[0]["cmd"] == "Browser.setCookies"
    assert "sameSite" not in sent_cookies[0]["cookies"][0]

    # Live origin written in-place; both unopen origins batched into ONE scratch call.
    assert len(live_writes) == 1 and live_writes[0][0] == "F-LIVE"
    assert "localStorage.clear()" in live_writes[0][1]
    assert scratch_batches == [
        (
            "CTX-1",
            [
                ("https://unopen1.test", [("u1", "1")]),
                ("https://unopen2.test", [("u2", "2")]),
            ],
        )
    ]
    # All three origins seeded into ctx._origins.
    assert ctx._origins == {"http://live.test", "https://unopen1.test", "https://unopen2.test"}

    # answers_later returns True for newContext/newPage with storageState origins.
    assert browser.answers_later("newContext", {"storageState": {"origins": [{"origin": "http://a.test", "localStorage": []}]}}) is True
    assert browser.answers_later("newContext", {"storageState": {"cookies": [], "origins": []}}) is False


# ---------------------------------------------------------------------------
# Slice S4: Request.sizes() — server.py + _cdp/bridge.py
# ---------------------------------------------------------------------------
def test_s4_request_and_response_sizes_firefox_and_chromium_and_route_override() -> None:
    server = Server()
    ctx = types.SimpleNamespace(
        guid="context@1",
        disposed=False,
        parent=None,
        emit=lambda *_a, **_kw: None,
    )
    frame = types.SimpleNamespace(
        guid="frame@1", frame_id="F1", channel={"guid": "frame@1"}, disposed=False, parent=None
    )
    page = types.SimpleNamespace(
        guid="page@1",
        disposed=False,
        _announced_closed=False,
        _crashed=False,
        parent=ctx,
        context=ctx,
        frame=frame,
        frame_for=lambda _fid: frame,
        lifecycle=types.SimpleNamespace(_gone=False, went_to=lambda *_a, **_kw: None),
        send=lambda *_a, **_kw: {},
    )
    server.register(ctx)
    server.register(page)
    server.register(frame)

    post_bytes = b'{"hello":"world","n":123}'
    req = RequestDispatcher(
        server,
        page,
        {
            "requestId": "R1",
            "url": "http://127.0.0.1:8080/api/submit?q=1",
            "method": "POST",
            "headers": [
                {"name": "Host", "value": "127.0.0.1:8080"},
                {"name": "Content-Type", "value": "application/json"},
            ],
            "postData": base64.b64encode(post_bytes).decode("ascii"),
            "frameId": "F1",
        },
    )
    # `announced()` strips postData from initializer, yet _post_data_size stays intact.
    assert "postData" not in req.initializer
    assert req._post_data_size == len(post_bytes)
    expected_hdr_size = _compute_request_headers_size(
        "POST",
        "http://127.0.0.1:8080/api/submit?q=1",
        [
            {"name": "Host", "value": "127.0.0.1:8080"},
            {"name": "Content-Type", "value": "application/json"},
        ],
    )
    assert req.request_headers_size() == expected_hdr_size
    assert expected_hdr_size > 40

    # Route override updates _post_data_size.
    route = RouteDispatcher(server, req)
    new_post = b"override-payload-bytes"
    route.op_continue({"postData": base64.b64encode(new_post).decode("ascii")})
    assert req._post_data_size == len(new_post)

    # Firefox path: transferSize and encodedBodySize arrive on requestFinished while op_sizes waits.
    resp_ff = ResponseDispatcher(
        server,
        req,
        {"status": 200, "statusText": "OK", "headers": [{"name": "Content-Type", "value": "text/plain"}]},
    )
    req.mark_response(resp_ff)

    started = threading.Event()
    box: List[Dict[str, Any]] = []

    def _caller() -> None:
        started.set()
        box.append(resp_ff.op_sizes({}))

    t = threading.Thread(target=_caller)
    t.start()
    assert started.wait(timeout=5.0)
    resp_ff._transfer_size = 512
    resp_ff._encoded_body_size = 380
    req.mark_ended()
    t.join(timeout=5.0)
    assert not t.is_alive()

    sizes_ff = box[0]["sizes"]
    assert sizes_ff == {
        "requestBodySize": len(new_post),
        "requestHeadersSize": expected_hdr_size,
        "responseBodySize": 380,
        "responseHeadersSize": 132,
    }
    vctx = _make_validator_context()
    assert scheme["RequestSizes"](sizes_ff, "", vctx) == sizes_ff

    # Chromium path: explicit responseHeadersSize on responseReceived + encodedBodySize on requestFinished.
    req2 = RequestDispatcher(
        server,
        page,
        {"requestId": "R2", "url": "http://127.0.0.1:8080/get", "method": "GET", "headers": [], "frameId": "F1"},
    )
    resp_cr = ResponseDispatcher(
        server,
        req2,
        {"status": 200, "statusText": "OK", "headers": [], "responseHeadersSize": 281},
    )
    resp_cr._transfer_size = 551
    resp_cr._encoded_body_size = 270
    req2.mark_ended()
    sizes_cr = resp_cr.op_sizes({})["sizes"]
    assert sizes_cr["requestBodySize"] == 0
    assert sizes_cr["requestHeadersSize"] > 0
    assert sizes_cr["responseHeadersSize"] == 281
    assert sizes_cr["responseBodySize"] == 270


# ---------------------------------------------------------------------------
# Slice S4: _cdp/bridge.py headersText parsing, multi-value non-cookie headers, sizes
# ---------------------------------------------------------------------------
def test_s4_cdp_headers_text_parser_and_merge() -> None:
    raw_text = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Date: Mon, 28 Dec 2026 06:30:00 GMT\r\n"
        "X-Custom: alpha\r\n"
        "X-Custom: beta\r\n"
        "Link: </a.css>; rel=preload\r\n"
        "Link: </b.js>; rel=preload\r\n"
        "X-Empty:\r\n"
        "Set-Cookie: c1=1; Path=/\r\n"
        "Set-Cookie: c2=2; Path=/\r\n"
        "\r\n"
    )
    parsed = _parse_raw_headers_text(raw_text)
    assert parsed == [
        {"name": "Content-Type", "value": "text/html; charset=utf-8"},
        {"name": "Date", "value": "Mon, 28 Dec 2026 06:30:00 GMT"},
        {"name": "X-Custom", "value": "alpha"},
        {"name": "X-Custom", "value": "beta"},
        {"name": "Link", "value": "</a.css>; rel=preload"},
        {"name": "Link", "value": "</b.js>; rel=preload"},
        {"name": "X-Empty", "value": ""},
        {"name": "Set-Cookie", "value": "c1=1; Path=/"},
        {"name": "Set-Cookie", "value": "c2=2; Path=/"},
    ]

    # Prefer extra_headers over flattened response.headers, supplementing base-only headers.
    base = [
        {"name": "Content-Type", "value": "text/html; charset=utf-8"},
        {"name": "X-Custom", "value": "alpha, beta"},
        {"name": "X-Base-Only", "value": "kept"},
    ]
    merged = _merge_extra_headers(parsed, base)
    assert [h["value"] for h in merged if h["name"].lower() == "x-custom"] == ["alpha", "beta"]
    assert [h["value"] for h in merged if h["name"].lower() == "x-base-only"] == ["kept"]


def test_s4_cdp_bridge_extra_info_before_and_after_response_received_and_sizes() -> None:
    bridge, _raw = _make_bridge()
    st = _PageSessionState(session_id="S1", target_id="T1", context_id=None, main_frame_id="F1")
    bridge._pages["S1"] = st
    events: List[Tuple[str, Dict[str, Any]]] = []
    bridge.add_listener(lambda m, p, _s: events.append((m, p)))

    headers_text = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/plain\r\n"
        "X-Custom: alpha\r\n"
        "X-Custom: beta\r\n"
        "Link: </a.css>; rel=preload\r\n"
        "Link: </b.js>; rel=preload\r\n"
        "Set-Cookie: a=1; Path=/\r\n"
        "Set-Cookie: b=2; Path=/\r\n"
        "\r\n"
    )
    expected_hdr_bytes = len(headers_text.encode("latin-1"))

    # Case 1: ExtraInfo arrives BEFORE responseReceived.
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceivedExtraInfo",
        {
            "requestId": "R-BEFORE",
            "headers": {"X-Custom": "alpha, beta"},
            "headersText": headers_text,
        },
    )
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceived",
        {
            "requestId": "R-BEFORE",
            "response": {
                "status": 200,
                "statusText": "OK",
                "encodedDataLength": expected_hdr_bytes,
                "headers": {
                    "Content-Type": "text/plain",
                    "X-Custom": "alpha, beta",
                    "X-Only-In-Response": "yes",
                },
            },
        },
    )
    bridge._handle_cdp_event(
        "S1",
        "Network.loadingFinished",
        {"requestId": "R-BEFORE", "timestamp": 1.0, "encodedDataLength": expected_hdr_bytes + 300},
    )

    resp1 = next(p for m, p in events if m == "Network.responseReceived" and p["requestId"] == "R-BEFORE")
    fin1 = next(p for m, p in events if m == "Network.requestFinished" and p["requestId"] == "R-BEFORE")
    assert [h["value"] for h in resp1["headers"] if h["name"] == "X-Custom"] == ["alpha", "beta"]
    assert [h["value"] for h in resp1["headers"] if h["name"] == "Link"] == [
        "</a.css>; rel=preload",
        "</b.js>; rel=preload",
    ]
    assert [h["value"] for h in resp1["headers"] if h["name"] == "X-Only-In-Response"] == ["yes"]
    assert resp1["responseHeadersSize"] == expected_hdr_bytes
    assert fin1["transferSize"] == expected_hdr_bytes + 300
    assert fin1["encodedBodySize"] == 300

    # Case 2: ExtraInfo arrives AFTER responseReceived and BEFORE loadingFinished.
    events.clear()
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceived",
        {
            "requestId": "R-AFTER",
            "response": {
                "status": 200,
                "statusText": "OK",
                "encodedDataLength": 100,
                "headers": {
                    "Content-Type": "text/plain",
                    "X-Custom": "alpha, beta",
                    "X-Base-Only": "keep-me",
                },
            },
        },
    )
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceivedExtraInfo",
        {
            "requestId": "R-AFTER",
            "headers": {"X-Custom": "alpha, beta"},
            "headersText": headers_text,
        },
    )
    # Mid-flight op_raw_response_headers() peeks authoritative merged headers immediately.
    peeked = bridge.peek_response_extra_headers("S1", "R-AFTER")
    assert peeked is not None
    assert [h["value"] for h in peeked if h["name"] == "X-Custom"] == ["alpha", "beta"]
    assert [h["value"] for h in peeked if h["name"] == "X-Base-Only"] == ["keep-me"]

    bridge._handle_cdp_event(
        "S1",
        "Network.loadingFinished",
        {"requestId": "R-AFTER", "timestamp": 2.0, "encodedDataLength": expected_hdr_bytes + 450},
    )
    fin2 = next(p for m, p in events if m == "Network.requestFinished" and p["requestId"] == "R-AFTER")
    assert [h["value"] for h in fin2["rawHeaders"] if h["name"] == "X-Custom"] == ["alpha", "beta"]
    assert [h["value"] for h in fin2["rawHeaders"] if h["name"] == "X-Base-Only"] == ["keep-me"]
    assert fin2["responseHeadersSize"] == expected_hdr_bytes
    assert fin2["transferSize"] == expected_hdr_bytes + 450
    assert fin2["encodedBodySize"] == 450

    # Case 3: HTTP/2 fallback (no headersText, pseudo-headers stripped, \n-split values).
    events.clear()
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceivedExtraInfo",
        {
            "requestId": "R-H2",
            "headers": {
                ":status": "200",
                "x-custom": "one\ntwo",
                "set-cookie": "k1=1\nk2=2",
            },
        },
    )
    bridge._handle_cdp_event(
        "S1",
        "Network.responseReceived",
        {
            "requestId": "R-H2",
            "response": {
                "status": 200,
                "statusText": "",
                "encodedDataLength": 64,
                "headers": {"x-custom": "one, two"},
            },
        },
    )
    resp3 = next(p for m, p in events if m == "Network.responseReceived" and p["requestId"] == "R-H2")
    assert not any(h["name"].startswith(":") for h in resp3["headers"])
    assert [h["value"] for h in resp3["headers"] if h["name"] == "x-custom"] == ["one", "two"]
    assert resp3["responseHeadersSize"] == 64


# ---------------------------------------------------------------------------
# Slice S4: _prepare_cookies_for_engine (SameSite=None + secure=False)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("browser_name", ["firefox", "chromium"])
def test_s4_prepare_cookies_for_engine_handles_samesite_none_secure_flag(browser_name: str) -> None:
    raw = [
        {"name": "insec_explicit", "value": "1", "domain": "a.test", "path": "/", "secure": False, "sameSite": "None"},
        {"name": "insec_http_url", "value": "2", "url": "http://a.test/", "sameSite": "None"},
        {"name": "insec_no_url", "value": "3", "domain": "a.test", "path": "/", "sameSite": "None"},
        {"name": "sec_explicit", "value": "4", "domain": "a.test", "path": "/", "secure": True, "sameSite": "None"},
        {"name": "sec_https_url", "value": "5", "url": "HTTPS://a.test/", "sameSite": "None"},
        {"name": "insec_lax", "value": "6", "domain": "a.test", "path": "/", "secure": False, "sameSite": "Lax"},
        {"name": "insec_strict", "value": "7", "domain": "a.test", "path": "/", "secure": False, "sameSite": "Strict"},
    ]
    originals = [dict(c) for c in raw]
    prepared = _prepare_cookies_for_engine(raw, browser_name=browser_name)

    # Input dicts must never be mutated.
    assert raw == originals

    by_name = {c["name"]: c for c in prepared}
    assert "sameSite" not in by_name["insec_explicit"]
    assert "sameSite" not in by_name["insec_http_url"]
    assert "sameSite" not in by_name["insec_no_url"]
    assert by_name["sec_explicit"]["sameSite"] == "None"
    assert by_name["sec_https_url"]["sameSite"] == "None"
    assert by_name["insec_lax"]["sameSite"] == "Lax"
    assert by_name["insec_strict"]["sameSite"] == "Strict"


def test_s4_op_add_cookies_uses_prepare_cookies_for_engine() -> None:
    sent: List[Tuple[str, Dict[str, Any]]] = []
    ctx = object.__new__(BrowserContextDispatcher)
    ctx.browser = types.SimpleNamespace(browser_name="firefox")
    ctx._browser_send = lambda m, p: sent.append((m, p))  # type: ignore[method-assign]

    ctx.op_add_cookies(
        {
            "cookies": [
                {"name": "a", "value": "1", "domain": "a.test", "path": "/", "secure": False, "sameSite": "None"},
                {"name": "b", "value": "2", "domain": "a.test", "path": "/", "secure": True, "sameSite": "None"},
            ]
        }
    )
    assert len(sent) == 1
    assert sent[0][0] == "Browser.setCookies"
    cookies_out = sent[0][1]["cookies"]
    assert "sameSite" not in cookies_out[0]
    assert cookies_out[1]["sameSite"] == "None"


# ---------------------------------------------------------------------------
# Slice S4: route.continue_() / route.fallback() cross-protocol URL refusal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "orig_url, bad_url",
    [
        ("http://a.test/1", "https://a.test/2"),
        ("https://a.test/1", "http://a.test/2"),
        ("http://a.test/1", "file:///etc/passwd"),
        ("http://a.test/1", "javascript:alert(1)"),
        ("http://a.test/1", "/relative/path"),
        ("http://a.test/1", "no-scheme.test/path"),
    ],
)
def test_s4_validate_route_url_refuses_cross_protocol_and_missing_scheme(
    orig_url: str, bad_url: str
) -> None:
    with pytest.raises(ProtocolException, match="New URL must have same protocol as overridden URL"):
        _validate_route_url(orig_url, bad_url)


def test_s4_validate_route_url_allows_same_protocol() -> None:
    _validate_route_url("http://a.test/1", "http://b.test/2")
    _validate_route_url("http://a.test/1", "HTTP://b.test/2")
    _validate_route_url("https://a.test/1", "https://b.test/2")


def test_s4_route_dispatcher_op_continue_and_op_redirect_refuse_before_side_effects() -> None:
    server = Server()
    sent: List[Tuple[str, Dict[str, Any]]] = []
    went_to_calls: List[Tuple[str, str]] = []
    frame = types.SimpleNamespace(
        guid="frame@1", frame_id="F1", channel={"guid": "frame@1"}, disposed=False, parent=None
    )
    page = types.SimpleNamespace(
        guid="page@1",
        disposed=False,
        parent=None,
        frame=frame,
        frame_for=lambda _fid: frame,
        lifecycle=types.SimpleNamespace(went_to=lambda nid, u: went_to_calls.append((nid, u))),
        send=lambda cmd, p: sent.append((cmd, p)),
    )
    server.register(page)
    server.register(frame)

    req = RequestDispatcher(
        server,
        page,
        {
            "requestId": "R-ROUTE",
            "url": "http://127.0.0.1:8080/start",
            "method": "GET",
            "headers": [],
            "navigationId": "N-1",
            "frameId": "F1",
        },
    )
    route = RouteDispatcher(server, req)

    with pytest.raises(ProtocolException, match="New URL must have same protocol as overridden URL"):
        route.op_continue({"url": "https://127.0.0.1:8080/other"})
    assert route.answered is False
    assert req.url == "http://127.0.0.1:8080/start"
    assert went_to_calls == []
    assert sent == []

    with pytest.raises(ProtocolException, match="New URL must have same protocol as overridden URL"):
        route.op_redirect({"url": "https://127.0.0.1:8080/other"})
    assert route.answered is False
    assert req.url == "http://127.0.0.1:8080/start"
    assert went_to_calls == []
    assert sent == []

    # Valid same-protocol continue still works cleanly after a refused attempt.
    route.op_continue({"url": "http://127.0.0.1:8080/ok"})
    assert route.answered is True
    assert req.url == "http://127.0.0.1:8080/ok"
    assert went_to_calls == [("N-1", "http://127.0.0.1:8080/ok")]
    assert len(sent) == 1 and sent[0][0] == "Network.resumeInterceptedRequest"


def test_s4_client_request_apply_fallback_overrides_refuses_cross_protocol() -> None:
    req = object.__new__(ClientRequest)
    req._initializer = {"url": "http://127.0.0.1:8080/api", "method": "GET"}  # type: ignore[assignment]
    req._fallback_overrides = SerializedFallbackOverrides()

    with pytest.raises(PlaywrightError, match="New URL must have same protocol as overridden URL"):
        req._apply_fallback_overrides(url="https://127.0.0.1:8080/api", method=None, headers=None, post_data=None)
    assert req._fallback_overrides.url is None

    with pytest.raises(PlaywrightError, match="New URL must have same protocol as overridden URL"):
        req._apply_fallback_overrides(url="/relative", method=None, headers=None, post_data=None)
    assert req._fallback_overrides.url is None

    req._apply_fallback_overrides(url="http://127.0.0.1:8080/ok", method=None, headers=None, post_data=None)
    assert req._fallback_overrides.url == "http://127.0.0.1:8080/ok"
