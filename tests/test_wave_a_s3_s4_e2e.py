"""Dual-engine E2E tests for Track 1 / Slices S3 + S4 (Firefox + Chromium).

Verifies all five S3 + S4 capabilities on both engines under PW_CHECK_PROTOCOL=1
with zero clock sleeps and zero sub-30s positive timeouts:
1. storage_state() captures localStorage across multiple origins (including a closed
   tab's origin!), omits empty-localStorage origins, and restores via both
   new_context(storage_state=...) (with immediate round-trip before opening any page)
   and set_storage_state(...) (including live tabs + offline HTTPS origins), with zero
   spurious `page` events, while IndexedDB is refused cleanly;
2. request.sizes() returns positive realistic requestHeadersSize, requestBodySize
   (for POST), responseHeadersSize, and responseBodySize on both Firefox & Chromium;
3. Repeated non-cookie response headers (X-Custom, Link) preserved as separate entries
   in response.headers_array() / response.header_values() on Chromium, and repeated
   Set-Cookie headers preserved on both Firefox & Chromium;
4. SameSite=None + secure=False cookie round-trips cleanly via cookies() ->
   new_context(storage_state=...) -> add_cookies() -> set_storage_state() on both
   Firefox & Chromium, while SameSite=None + secure=True stays intact;
5. route.continue_(url="https://...") and route.fallback(url="https://...") on an
   http:// request refuse cleanly on both Firefox & Chromium, while same-protocol
   route overrides continue to succeed.
"""
from __future__ import annotations

import http.server
import socketserver
import threading
from typing import Dict, Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright._pw.sync_api import Error as PlaywrightError

pytestmark = pytest.mark.e2e

_GET_BODY = b"S4-GET-PAYLOAD-0123456789abcdef" * 32  # 992 bytes
_POST_REPLY_BODY = b"S4-POST-REPLY-0123456789abcdef!!" * 16  # 512 bytes


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _S3S4TestServers:
    """Three distinct local HTTP origins (`127.0.0.1` ports 1 & 2, plus `localhost`)."""

    def __init__(self) -> None:
        self.received_cookies: List[Tuple[str, str]] = []
        self._lock = threading.Lock()
        self._s1 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler("origin-a"))
        self._s2 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler("origin-b"))
        self._s3 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler("origin-c"))
        self.origin_a = f"http://127.0.0.1:{self._s1.server_address[1]}"
        self.origin_b = f"http://localhost:{self._s2.server_address[1]}"
        self.origin_c = f"http://127.0.0.1:{self._s3.server_address[1]}"
        for srv in (self._s1, self._s2, self._s3):
            threading.Thread(target=srv.serve_forever, daemon=True).start()

    def _make_handler(self, label: str) -> type[http.server.BaseHTTPRequestHandler]:
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def _send(
                self,
                body: bytes,
                content_type: str = "text/html; charset=utf-8",
                extra: List[Tuple[str, str]] = (),  # type: ignore[assignment]
            ) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                for k, v in extra:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                cookie_hdr = self.headers.get("Cookie") or ""
                with parent._lock:
                    parent.received_cookies.append((path, cookie_hdr))

                if path == "/sizes-get":
                    self._send(_GET_BODY, content_type="text/plain; charset=utf-8")
                    return

                if path == "/multi-headers":
                    body = b"<!doctype html><title>multi</title><div id='m'>ok</div>"
                    self._send(
                        body,
                        extra=[
                            ("X-Custom", "alpha"),
                            ("X-Custom", "beta"),
                            ("Link", "</one.css>; rel=preload"),
                            ("Link", "</two.js>; rel=preload"),
                            ("Set-Cookie", "sc1=v1; Path=/"),
                            ("Set-Cookie", "sc2=v2; Path=/"),
                        ],
                    )
                    return

                if path == "/set-http-cookie":
                    body = b"<!doctype html><title>ck</title><p id='ck'>set</p>"
                    self._send(
                        body,
                        extra=[
                            ("Set-Cookie", "plain_http=hello; Path=/"),
                            ("Set-Cookie", "lax_http=world; Path=/; SameSite=Lax"),
                        ],
                    )
                    return

                if path == "/echo-cookie":
                    body = (
                        f"<!doctype html><title>echo</title><div id='ck'>{cookie_hdr}</div>"
                    ).encode("utf-8")
                    self._send(body)
                    return

                if path == "/route-ok":
                    self._send(b"<!doctype html><title>route-ok</title><div id='r'>redirected</div>")
                    return

                html = (
                    f"<!doctype html><html><head><meta charset='utf-8'><title>{label}</title></head>"
                    f"<body><h1 id='lbl'>{label}</h1></body></html>"
                ).encode("utf-8")
                self._send(html)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._send(_POST_REPLY_BODY, content_type="text/plain; charset=utf-8")

        return _Handler

    def close(self) -> None:
        for srv in (self._s1, self._s2, self._s3):
            srv.shutdown()
            srv.server_close()


@pytest.fixture(scope="module")
def s3_s4_servers() -> Iterator[_S3S4TestServers]:
    servers = _S3S4TestServers()
    try:
        yield servers
    finally:
        servers.close()


# ---------------------------------------------------------------------------
# 1. Slice S3: storage_state() full localStorage + closed tab + offline HTTPS + IndexedDB refusal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s3_storage_state_local_storage_round_trip_and_indexed_db_refusal(
    s3_s4_servers: _S3S4TestServers, backend: str, firefox_binary
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=301,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx1 = browser.new_context()
        page_events_ctx1: List[object] = []
        ctx1.on("page", lambda p: page_events_ctx1.append(p))
        try:
            # Origin A stays open.
            page_a = ctx1.new_page()
            page_a.goto(f"{s3_s4_servers.origin_a}/set-http-cookie", wait_until="load")
            page_a.evaluate(
                "() => { localStorage.setItem('a_key', 'a_val'); localStorage.setItem('shared', 'from-a'); }"
            )

            # Origin B is visited and then its tab is CLOSED before storage_state().
            page_b = ctx1.new_page()
            page_b.goto(f"{s3_s4_servers.origin_b}/", wait_until="load")
            page_b.evaluate("() => { localStorage.setItem('b_key', 'b_closed_val'); }")
            page_b.close()

            # Origin C is visited with EMPTY localStorage (must be omitted from origins!).
            page_c = ctx1.new_page()
            page_c.goto(f"{s3_s4_servers.origin_c}/", wait_until="load")
            page_c.evaluate("() => localStorage.clear()")

            pages_seen_before = len(page_events_ctx1)
            state = ctx1.storage_state()
            # Internal scratch page for closed origin_b must emit ZERO `page` events.
            assert len(page_events_ctx1) == pages_seen_before

            origins_map: Dict[str, Dict[str, str]] = {
                o["origin"]: {kv["name"]: kv["value"] for kv in o["localStorage"]}
                for o in state["origins"]
            }
            assert origins_map[s3_s4_servers.origin_a] == {"a_key": "a_val", "shared": "from-a"}
            assert origins_map[s3_s4_servers.origin_b] == {"b_key": "b_closed_val"}
            assert s3_s4_servers.origin_c not in origins_map
            assert any(c["name"] == "plain_http" and c["value"] == "hello" for c in state["cookies"])

            # IndexedDB export request must refuse cleanly.
            with pytest.raises(PlaywrightError, match="IndexedDB"):
                ctx1.storage_state(indexed_db=True)
        finally:
            ctx1.close()

        # Restore into ctx2 via new_context(storage_state=...) and immediately round-trip
        # BEFORE opening any page!
        ctx2 = browser.new_context(storage_state=state)
        page_events_ctx2: List[object] = []
        ctx2.on("page", lambda p: page_events_ctx2.append(p))
        try:
            assert ctx2.pages == []
            immediate = ctx2.storage_state()
            assert ctx2.pages == []
            assert page_events_ctx2 == []

            imm_map = {
                o["origin"]: {kv["name"]: kv["value"] for kv in o["localStorage"]}
                for o in immediate["origins"]
            }
            assert imm_map[s3_s4_servers.origin_a] == {"a_key": "a_val", "shared": "from-a"}
            assert imm_map[s3_s4_servers.origin_b] == {"b_key": "b_closed_val"}

            # Now open real pages on ctx2 and verify localStorage is live in the browser!
            p2a = ctx2.new_page()
            p2a.goto(f"{s3_s4_servers.origin_a}/", wait_until="load")
            assert p2a.evaluate("() => [localStorage.getItem('a_key'), localStorage.getItem('shared')]") == [
                "a_val",
                "from-a",
            ]
            p2b = ctx2.new_page()
            p2b.goto(f"{s3_s4_servers.origin_b}/", wait_until="load")
            assert p2b.evaluate("() => localStorage.getItem('b_key')") == "b_closed_val"
        finally:
            ctx2.close()

        # Restore into ctx3 via set_storage_state(): updates an already-open live tab,
        # restores an unopen http:// origin, AND restores an offline https:// origin!
        ctx3 = browser.new_context()
        page_events_ctx3: List[object] = []
        ctx3.on("page", lambda p: page_events_ctx3.append(p))
        try:
            p3a = ctx3.new_page()
            p3a.goto(f"{s3_s4_servers.origin_a}/", wait_until="load")
            p3a.evaluate("() => localStorage.setItem('stale', 'old')")

            seen_before_set = len(page_events_ctx3)
            ctx3.set_storage_state(
                {
                    "cookies": state["cookies"],
                    "origins": [
                        {
                            "origin": s3_s4_servers.origin_a,
                            "localStorage": [{"name": "fresh", "value": "updated"}],
                        },
                        {
                            "origin": s3_s4_servers.origin_b,
                            "localStorage": [{"name": "b_restored", "value": "ok"}],
                        },
                        {
                            "origin": "https://offline-s3.test",
                            "localStorage": [{"name": "offline_https", "value": "yes"}],
                        },
                    ],
                }
            )
            assert len(page_events_ctx3) == seen_before_set
            assert p3a.evaluate("() => [localStorage.getItem('stale'), localStorage.getItem('fresh')]") == [
                None,
                "updated",
            ]

            round3 = ctx3.storage_state()
            assert len(page_events_ctx3) == seen_before_set
            r3_map = {
                o["origin"]: {kv["name"]: kv["value"] for kv in o["localStorage"]}
                for o in round3["origins"]
            }
            assert r3_map[s3_s4_servers.origin_a] == {"fresh": "updated"}
            assert r3_map[s3_s4_servers.origin_b] == {"b_restored": "ok"}
            assert r3_map["https://offline-s3.test"] == {"offline_https": "yes"}

            # IndexedDB import via set_storage_state refuses cleanly.
            with pytest.raises(PlaywrightError, match="IndexedDB"):
                ctx3.set_storage_state(
                    {
                        "cookies": [],
                        "origins": [
                            {
                                "origin": s3_s4_servers.origin_a,
                                "localStorage": [],
                                "indexedDB": [{"name": "db1", "version": 1, "stores": []}],
                            }
                        ],
                    }
                )
        finally:
            ctx3.close()

        # IndexedDB import via new_context refuses cleanly without leaking context.
        with pytest.raises(PlaywrightError, match="IndexedDB"):
            browser.new_context(
                storage_state={
                    "cookies": [],
                    "origins": [
                        {
                            "origin": s3_s4_servers.origin_a,
                            "localStorage": [],
                            "indexedDB": [{"name": "db1", "version": 1, "stores": []}],
                        }
                    ],
                }
            )


# ---------------------------------------------------------------------------
# 2. Slice S4: Request.sizes() on GET and POST (both engines)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s4_request_sizes_get_and_post(
    s3_s4_servers: _S3S4TestServers, backend: str, firefox_binary
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=302,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()

            # GET document response
            resp_get = page.goto(f"{s3_s4_servers.origin_a}/sizes-get", wait_until="load")
            assert resp_get is not None
            get_sizes = resp_get.request.sizes()
            assert get_sizes["requestBodySize"] == 0
            assert get_sizes["requestHeadersSize"] > 0
            assert get_sizes["responseHeadersSize"] > 0
            assert get_sizes["responseBodySize"] == len(_GET_BODY)

            # Navigate to HTML page then perform fetch POST with known payload.
            page.goto(f"{s3_s4_servers.origin_a}/", wait_until="load")
            post_payload = "post-body-bytes-" * 16  # 256 ASCII bytes
            with page.expect_response(lambda r: r.url.endswith("/sizes-post")) as resp_info:
                status = page.evaluate(
                    "async (body) => { const r = await fetch('/sizes-post', {method: 'POST', body}); await r.text(); return r.status; }",
                    post_payload,
                )
            assert status == 200
            post_sizes = resp_info.value.request.sizes()
            assert post_sizes["requestBodySize"] == len(post_payload.encode("utf-8"))
            assert post_sizes["requestHeadersSize"] > 0
            assert post_sizes["responseHeadersSize"] > 0
            assert post_sizes["responseBodySize"] == len(_POST_REPLY_BODY)
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
# 3. Slice S4: Multi-value non-cookie response headers (Chromium) + Set-Cookie (both)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s4_multi_value_non_cookie_and_set_cookie_headers(
    s3_s4_servers: _S3S4TestServers, backend: str, firefox_binary
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=303,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()

            # Navigation response
            resp = page.goto(f"{s3_s4_servers.origin_a}/multi-headers", wait_until="load")
            assert resp is not None
            sc_values = resp.header_values("set-cookie")
            assert any("sc1=v1" in v for v in sc_values), sc_values
            assert any("sc2=v2" in v for v in sc_values), sc_values
            assert len(sc_values) >= 2

            if backend == "chromium":
                assert resp.header_values("x-custom") == ["alpha", "beta"]
                assert resp.header_values("link") == [
                    "</one.css>; rel=preload",
                    "</two.js>; rel=preload",
                ]
                raw_x = [
                    h["value"]
                    for h in resp.headers_array()
                    if h["name"].lower() == "x-custom"
                ]
                raw_link = [
                    h["value"]
                    for h in resp.headers_array()
                    if h["name"].lower() == "link"
                ]
                assert raw_x == ["alpha", "beta"]
                assert raw_link == ["</one.css>; rel=preload", "</two.js>; rel=preload"]

                # Subresource fetch (tests ExtraInfo-before-responseReceived path too).
                with page.expect_response(lambda r: r.url.endswith("/multi-headers?sub=1")) as sub_info:
                    page.evaluate("() => fetch('/multi-headers?sub=1').then(r => r.text())")
                sub_resp = sub_info.value
                assert sub_resp.header_values("x-custom") == ["alpha", "beta"]
                assert sub_resp.header_values("link") == [
                    "</one.css>; rel=preload",
                    "</two.js>; rel=preload",
                ]
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
# 4. Slice S4: SameSite=None + secure=False cookie round-trip (both engines)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s4_samesite_none_insecure_cookie_round_trip(
    s3_s4_servers: _S3S4TestServers, backend: str, firefox_binary
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=304,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx1 = browser.new_context()
        try:
            page1 = ctx1.new_page()
            page1.goto(f"{s3_s4_servers.origin_a}/set-http-cookie", wait_until="load")
            cookies1 = ctx1.cookies()
            state1 = ctx1.storage_state()
            assert any(c["name"] == "plain_http" for c in cookies1)
        finally:
            ctx1.close()

        explicit_insecure_none = {
            "name": "explicit_none",
            "value": "insec99",
            "domain": "127.0.0.1",
            "path": "/",
            "secure": False,
            "sameSite": "None",
        }
        explicit_secure_none = {
            "name": "secure_none",
            "value": "sec42",
            "domain": "127.0.0.1",
            "path": "/",
            "secure": True,
            "sameSite": "None",
        }

        # Path A: new_context(storage_state=...) + add_cookies(...)
        ctx2 = browser.new_context(storage_state=state1)
        try:
            ctx2.add_cookies([explicit_insecure_none, explicit_secure_none])
            by_name = {c["name"]: c for c in ctx2.cookies()}
            assert by_name["plain_http"]["value"] == "hello"
            assert by_name["explicit_none"]["value"] == "insec99"
            assert by_name["explicit_none"]["secure"] is False
            assert by_name["secure_none"]["value"] == "sec42"
            assert by_name["secure_none"]["secure"] is True
            assert by_name["secure_none"]["sameSite"] == "None"

            page2 = ctx2.new_page()
            page2.goto(f"{s3_s4_servers.origin_a}/echo-cookie", wait_until="load")
            echoed = page2.locator("#ck").inner_text()
            assert "plain_http=hello" in echoed
            assert "explicit_none=insec99" in echoed
        finally:
            ctx2.close()

        # Path B: set_storage_state(...) with insecure SameSite=None cookie
        ctx3 = browser.new_context()
        try:
            ctx3.set_storage_state(
                {
                    "cookies": list(cookies1) + [explicit_insecure_none, explicit_secure_none],
                    "origins": [],
                }
            )
            by_name3 = {c["name"]: c for c in ctx3.cookies()}
            assert by_name3["plain_http"]["value"] == "hello"
            assert by_name3["explicit_none"]["value"] == "insec99"
            assert by_name3["secure_none"]["sameSite"] == "None"
            assert by_name3["secure_none"]["secure"] is True
        finally:
            ctx3.close()


# ---------------------------------------------------------------------------
# 5. Slice S4: route.continue_() & route.fallback() cross-protocol URL refusal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s4_route_cross_protocol_url_refusal(
    s3_s4_servers: _S3S4TestServers, backend: str, firefox_binary
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=305,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            errors_seen: Dict[str, str] = {}

            def handle_continue(route) -> None:
                try:
                    route.continue_(url="https://127.0.0.1/forbidden-scheme")
                except PlaywrightError as exc:
                    errors_seen["continue"] = str(exc)
                    # After refusal, same-protocol override still succeeds cleanly!
                    route.continue_(url=f"{s3_s4_servers.origin_a}/route-ok")
                    return
                errors_seen["continue"] = "UNEXPECTED_SUCCESS"

            page.route("**/try-continue", handle_continue)
            page.goto(f"{s3_s4_servers.origin_a}/try-continue", wait_until="load")
            assert "New URL must have same protocol as overridden URL" in errors_seen.get("continue", "")
            assert page.locator("#r").inner_text() == "redirected"

            def handle_fallback(route) -> None:
                try:
                    route.fallback(url="https://127.0.0.1/forbidden-scheme")
                except PlaywrightError as exc:
                    errors_seen["fallback"] = str(exc)
                    route.fallback(url=f"{s3_s4_servers.origin_a}/route-ok")
                    return
                errors_seen["fallback"] = "UNEXPECTED_SUCCESS"

            page.route("**/try-fallback", handle_fallback)
            page.goto(f"{s3_s4_servers.origin_a}/try-fallback", wait_until="load")
            assert "New URL must have same protocol as overridden URL" in errors_seen.get("fallback", "")
            assert page.locator("#r").inner_text() == "redirected"
        finally:
            ctx.close()
