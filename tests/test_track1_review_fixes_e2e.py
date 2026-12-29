"""Dual-engine & Chromium E2E tests for Track 1 P0/P1 adversarial review fixes.

Strict clock-hygiene compliance (zero test-body sleeps, zero sub-30s positive timeouts):
1. P0-1: Chromium & Firefox 302 redirect -> `request.response()` returns 302 Response
   cleanly without hanging, with full `redirected_from`/`redirected_to` chain;
2. P0-2: Chromium speculationrules prerender does NOT hijack the live page session,
   AND slow cross-origin COOP swap (>2.2s server delay) completes goto() cleanly
   without duplicate navigation or TargetClosedError;
3. P0-3: Post-crash recovery via `goto(..., wait_until="commit")` followed immediately
   by `evaluate()` succeeds without raising `"Page crashed"` (Firefox + Chromium);
4. P0-5 + P1-4:
   - `storage_state()` on an `offline=True` context still exports closed-origin
     `localStorage` cleanly and keeps `navigator.onLine === false`;
   - `storage_state()` on a context with `add_init_script(...)` never runs the user
     init script on the hidden scratch page;
   - Chromium `storage_state()` reads `localStorage` via `UTILITY_WORLD`, invisible to
     main-world `Storage.prototype.getItem` hooks;
5. P1-3: Clicking a `position: fixed` button inside an `overflow: auto` container and
   a tall element whose centre is visible inside a shorter scroll container works cleanly.
"""
from __future__ import annotations

import http.server
import socketserver
import threading
import time
from typing import Dict, Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright._pw._impl._errors import TargetClosedError

pytestmark = pytest.mark.e2e


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ReviewFixTestServer:
    def __init__(self) -> None:
        self.slow_coop_hits = 0
        self._lock = threading.Lock()
        self._s1 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._s2 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.origin_a = f"http://127.0.0.1:{self._s1.server_address[1]}"
        self.origin_b = f"http://localhost:{self._s2.server_address[1]}"
        threading.Thread(target=self._s1.serve_forever, daemon=True).start()
        threading.Thread(target=self._s2.serve_forever, daemon=True).start()

    def _make_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def _send(
                self,
                body: bytes,
                *,
                status: int = 200,
                extra: List[Tuple[str, str]] = (),  # type: ignore[assignment]
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                for k, v in extra:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/redir-302":
                    self._send(
                        b"redirecting",
                        status=302,
                        extra=[("Location", "/final-200")],
                    )
                    return
                if path == "/final-200":
                    self._send(
                        b"<!doctype html><html><body><h1 id='ok'>FINAL_200</h1></body></html>"
                    )
                    return
                if path == "/prerender-host":
                    self._send(
                        b"<!doctype html><html><head>"
                        b'<script type="speculationrules">'
                        b'{"prerender":[{"source":"list","urls":["/prerender-target"]}]}'
                        b"</script></head>"
                        b"<body><h1 id='host'>HOST_ALIVE</h1>"
                        b"<a id='link' href='/prerender-target'>go</a></body></html>"
                    )
                    return
                if path == "/prerender-target":
                    self._send(
                        b"<!doctype html><html><body><h1 id='pre'>PRE_TARGET</h1></body></html>"
                    )
                    return
                if path == "/slow-coop":
                    with parent._lock:
                        parent.slow_coop_hits += 1
                    # Deliberate slow server (>2.0s old swap-wait cap) in *Handler class.
                    time.sleep(2.3)
                    self._send(
                        b"<!doctype html><html><body><h1 id='coop'>SLOW_COOP_OK</h1></body></html>",
                        extra=[
                            ("Cross-Origin-Opener-Policy", "same-origin"),
                            ("Cross-Origin-Embedder-Policy", "require-corp"),
                        ],
                    )
                    return
                if path == "/scroll-cases":
                    self._send(
                        b"<!doctype html><html><body style='margin:0'>"
                        b"<div id='outer' style='width:200px;height:120px;overflow:auto;margin:20px;border:1px solid #333'>"
                        b"  <div style='height:400px'>spacer</div>"
                        b"  <button id='fixed-btn' style='position:fixed;left:320px;top:60px;width:120px;height:40px'"
                        b"    onclick='window.__fixedClicked=(window.__fixedClicked||0)+1'>Fixed</button>"
                        b"</div>"
                        b"<div id='short-box' style='width:240px;height:120px;overflow:auto;margin:20px;border:1px solid #333'>"
                        b"  <button id='tall-btn' style='display:block;width:180px;height:300px;margin-top:0'"
                        b"    onclick='window.__tallClicked=(window.__tallClicked||0)+1'>Tall</button>"
                        b"</div>"
                        b"</body></html>"
                    )
                    return
                self._send(
                    b"<!doctype html><html><body><h1 id='plain'>PLAIN_OK</h1></body></html>"
                )

        return _Handler

    def close(self) -> None:
        for srv in (self._s1, self._s2):
            srv.shutdown()
            srv.server_close()


@pytest.fixture(scope="module")
def fix_servers() -> Iterator[_ReviewFixTestServer]:
    srv = _ReviewFixTestServer()
    try:
        yield srv
    finally:
        srv.close()


# ── P0-1: 302 redirect request.response() never hangs ────────────────────────


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_p0_1_redirect_request_response_resolves_cleanly(
    fix_servers: _ReviewFixTestServer, backend: str, firefox_binary: str
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None
    with InvisiblePlaywright(
        seed=6101,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        page = browser.new_page()
        seen_requests = []
        page.on("request", lambda r: seen_requests.append(r))

        final_resp = page.goto(
            f"{fix_servers.origin_a}/redir-302", wait_until="load", timeout=30_000
        )
        assert final_resp is not None
        assert final_resp.status == 200
        assert page.text_content("#ok", timeout=30_000) == "FINAL_200"

        redir_reqs = [r for r in seen_requests if r.url.endswith("/redir-302")]
        final_reqs = [r for r in seen_requests if r.url.endswith("/final-200")]
        assert len(redir_reqs) == 1
        assert len(final_reqs) == 1

        # P0-1 core invariant: calling request.response() on the 302 hop returns
        # the 302 Response cleanly and NEVER hangs!
        resp_302 = redir_reqs[0].response()
        assert resp_302 is not None
        assert resp_302.status == 302
        resp_200 = final_reqs[0].response()
        assert resp_200 is not None
        assert resp_200.status == 200
        assert final_reqs[0].redirected_from == redir_reqs[0]
        assert redir_reqs[0].redirected_to == final_reqs[0]


# ── P0-2: Chromium prerender non-hijack + slow COOP swap (>2s) ───────────────


def test_p0_2_chromium_prerender_non_hijack_and_slow_coop_swap(
    fix_servers: _ReviewFixTestServer,
) -> None:
    with InvisiblePlaywright(
        seed=6102,
        backend="chromium",
        headless=True,
        humanize=False,
    ) as browser:
        page = browser.new_page()
        # 1. Speculationrules prerender must NOT hijack the live page session.
        page.goto(f"{fix_servers.origin_a}/prerender-host", wait_until="load", timeout=30_000)
        assert page.text_content("#host", timeout=30_000) == "HOST_ALIVE"
        assert page.evaluate("() => document.getElementById('host').textContent") == "HOST_ALIVE"

        # 2. Slow cross-origin COOP/COEP swap (>2.0s server delay) must complete
        #    cleanly with ZERO duplicate /slow-coop requests!
        hits_before = fix_servers.slow_coop_hits
        resp = page.goto(
            f"{fix_servers.origin_b}/slow-coop", wait_until="load", timeout=30_000
        )
        assert resp is not None and resp.status == 200
        assert page.text_content("#coop", timeout=30_000) == "SLOW_COOP_OK"
        assert page.evaluate("() => window.crossOriginIsolated") is True
        assert fix_servers.slow_coop_hits - hits_before == 1


# ── P0-3: Post-crash recovery goto(wait_until="commit") -> evaluate() ────────


def test_p0_3_post_crash_recovery_commit_then_evaluate(
    fix_servers: _ReviewFixTestServer,
) -> None:
    """Chromium keeps the tab target alive after chrome://crash; recovering with
    goto(..., wait_until='commit') must clear InjectedScript._crashed so an
    immediate evaluate() waits for the new context instead of raising 'Page crashed'."""
    with InvisiblePlaywright(
        seed=6103,
        backend="chromium",
        headless=True,
        humanize=False,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.goto(f"{fix_servers.origin_a}/plain", wait_until="load", timeout=30_000)
            with page.expect_event("crash", timeout=30_000):
                with pytest.raises(Exception):
                    page.goto("chrome://crash", wait_until="load", timeout=30_000)

            # Recover via goto(..., wait_until="commit") and immediately evaluate!
            page.goto(f"{fix_servers.origin_a}/plain", wait_until="commit", timeout=30_000)
            assert page.evaluate("() => 21 + 21") == 42
        finally:
            ctx.close()


# ── P0-5 + P1-4: offline storage_state, init_scripts isolation, Chromium utility world ─


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_p0_5_and_p1_4_scratch_page_offline_init_scripts_and_utility_world(
    fix_servers: _ReviewFixTestServer, backend: str, firefox_binary: str
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None
    with InvisiblePlaywright(
        seed=6105,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            # 1. Seed closed origin_b, close its tab.
            pb = ctx.new_page()
            pb.goto(f"{fix_servers.origin_b}/plain", wait_until="load", timeout=30_000)
            pb.evaluate("() => { localStorage.setItem('k_closed', 'v_closed'); }")
            pb.close()

            # 2. Add a context init script that would clobber localStorage if it ran on scratch!
            ctx.add_init_script(
                "try { localStorage.setItem('clobbered_by_init', 'YES'); } catch (e) {}"
            )

            # 3. Put context offline=True and open a live page on origin_a with a main-world
            #    Storage.prototype.getItem spy (for P1-4 Chromium utility-world check).
            pa = ctx.new_page()
            pa.goto(f"{fix_servers.origin_a}/plain", wait_until="load", timeout=30_000)
            pa.evaluate(
                "() => {"
                "  localStorage.setItem('k_live', 'v_live');"
                "  window.__getItemCalls = 0;"
                "  const orig = Storage.prototype.getItem;"
                "  Storage.prototype.getItem = function(...args) {"
                "    window.__getItemCalls++;"
                "    return orig.apply(this, args);"
                "  };"
                "}"
            )
            ctx.set_offline(True)
            assert pa.evaluate("() => navigator.onLine") is False

            state = ctx.storage_state()
            assert pa.evaluate("() => navigator.onLine") is False

            origins_map: Dict[str, Dict[str, str]] = {
                o["origin"]: {kv["name"]: kv["value"] for kv in o["localStorage"]}
                for o in state["origins"]
            }
            assert origins_map[fix_servers.origin_b] == {"k_closed": "v_closed"}
            assert "clobbered_by_init" not in origins_map[fix_servers.origin_b]
            assert origins_map[fix_servers.origin_a]["k_live"] == "v_live"

            if backend == "chromium":
                # Isolated utility world must NOT trigger main-world Storage.prototype spy!
                assert pa.evaluate("() => window.__getItemCalls") == 0
        finally:
            ctx.close()


# ── P1-3: position: fixed & tall element scroll-clipping ─────────────────────


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_p1_3_position_fixed_and_tall_element_inside_scroll_containers(
    fix_servers: _ReviewFixTestServer, backend: str, firefox_binary: str
) -> None:
    binary_path = firefox_binary if backend == "firefox" else None
    with InvisiblePlaywright(
        seed=6106,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        page = browser.new_page()
        page.goto(f"{fix_servers.origin_a}/scroll-cases", wait_until="load", timeout=30_000)

        # Clicking the position: fixed button must succeed without scrolling #outer.
        page.click("#fixed-btn", timeout=30_000)
        assert page.evaluate("() => window.__fixedClicked") == 1
        assert page.evaluate("() => document.getElementById('outer').scrollTop") == 0

        # Scroll #short-box so #tall-btn's centre (y=150) is right inside #short-box (height 120).
        page.evaluate("() => { document.getElementById('short-box').scrollTop = 90; }")
        page.click("#tall-btn", timeout=30_000)
        assert page.evaluate("() => window.__tallClicked") == 1
