"""Dual-engine E2E tests for Track 1 / Slice S1 (Firefox + Chromium).

Verifies all three Slice S1 fixes on both engines under PW_CHECK_PROTOCOL=1:
1. 6 concurrent routed page.goto() calls (continue_() and fulfill()) without deadlock;
2. request.response() awaited immediately from page.on("request") against a delayed
   local HTTP server response (status 200 + body) and against an aborted request (None);
3. page.set_content() waiting for a delayed <img> on wait_until="load", returning before
   the slow image completes on wait_until="domcontentloaded", and supporting "commit".
"""
from __future__ import annotations

import asyncio
import http.server
import socketserver
import threading
import time
from typing import Dict, Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright.async_api import InvisiblePlaywright as AsyncInvisiblePlaywright

pytestmark = pytest.mark.e2e

# Valid 1x1 transparent PNG image.
_PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _S1TestServer:
    """Local HTTP server with configurable delayed and gated endpoints."""

    def __init__(self) -> None:
        self.gates: Dict[str, Tuple[threading.Event, threading.Event]] = {}
        self.gates_lock = threading.Lock()
        owner = self

        class SlowHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/slow-api":
                    time.sleep(0.30)
                    body = b"delayed-ok"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path == "/slow-img.png":
                    time.sleep(0.35)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(_PNG_1X1)))
                    self.end_headers()
                    self.wfile.write(_PNG_1X1)
                    return

                if path.startswith("/gated-img/"):
                    key = path.rsplit("/", 1)[1]
                    with owner.gates_lock:
                        gate = owner.gates.get(key)
                    if gate is not None:
                        requested, release = gate
                        requested.set()
                        release.wait(30)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(_PNG_1X1)))
                    self.end_headers()
                    self.wfile.write(_PNG_1X1)
                    return

                if path == "/response-host":
                    body = b"<!doctype html><html><head><title>resp-host</title></head><body>ok</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                body = (
                    "<!doctype html><html><head><title>page:%s</title></head>"
                    "<body><div id='path'>%s</div></body></html>"
                % (path, path)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                pass

        self._httpd = _ThreadedHTTPServer(("127.0.0.1", 0), SlowHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def register_gate(self, key: str) -> Tuple[threading.Event, threading.Event]:
        requested = threading.Event()
        release = threading.Event()
        with self.gates_lock:
            self.gates[key] = (requested, release)
        return requested, release

    def release_all(self) -> None:
        with self.gates_lock:
            gates = list(self.gates.values())
        for _req, rel in gates:
            rel.set()

    def close(self) -> None:
        self.release_all()
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(scope="module")
def s1_server() -> Iterator[_S1TestServer]:
    srv = _S1TestServer()
    try:
        yield srv
    finally:
        srv.close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s1_six_concurrent_routed_navigations_continue_and_fulfill(
    s1_server: _S1TestServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """6 concurrent routed page.goto() calls must complete cleanly under both
    route.continue_() and route.fulfill() without deadlocking the worker pool."""
    binary_path = firefox_binary if backend == "firefox" else None

    async def run() -> None:
        async with AsyncInvisiblePlaywright(
            seed=4201,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            # Part A: 6 concurrent routed navigations using route.continue_()
            ctx_cont = await browser.new_context()
            try:
                continued: List[str] = []

                async def on_continue(route) -> None:
                    continued.append(route.request.url)
                    await route.continue_()

                await ctx_cont.route("**/*", on_continue)
                pages = [await ctx_cont.new_page() for _ in range(6)]
                responses = await asyncio.gather(
                    *(
                        p.goto(f"{s1_server.base_url}/cont-{i}", wait_until="load", timeout=30_000)
                        for i, p in enumerate(pages)
                    )
                )
                assert [r.status if r else None for r in responses] == [200] * 6
                titles = await asyncio.gather(*(p.title() for p in pages))
                assert titles == [f"page:/cont-{i}" for i in range(6)]
                assert len(continued) >= 6
            finally:
                await ctx_cont.close()

            # Part B: 6 concurrent routed navigations using route.fulfill()
            ctx_ful = await browser.new_context()
            try:
                fulfilled: List[str] = []

                async def on_fulfill(route) -> None:
                    url = route.request.url
                    fulfilled.append(url)
                    idx = url.rsplit("-", 1)[1]
                    await route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=f"<!doctype html><html><head><title>fulfilled-{idx}</title></head><body>f-{idx}</body></html>",
                    )

                await ctx_ful.route("**/ful-*", on_fulfill)
                pages = [await ctx_ful.new_page() for _ in range(6)]
                responses = await asyncio.gather(
                    *(
                        p.goto(f"{s1_server.base_url}/ful-{i}", wait_until="load", timeout=30_000)
                        for i, p in enumerate(pages)
                    )
                )
                assert [r.status if r else None for r in responses] == [200] * 6
                titles = await asyncio.gather(*(p.title() for p in pages))
                assert titles == [f"fulfilled-{i}" for i in range(6)]
                assert len(fulfilled) == 6
            finally:
                await ctx_ful.close()

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s1_request_response_awaits_delayed_and_returns_none_when_aborted(
    s1_server: _S1TestServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """Calling request.response() immediately inside page.on('request') awaits
    a 300ms delayed HTTP response (returning status 200 and readable body) and
    resolves to None when the request is aborted by a route."""
    binary_path = firefox_binary if backend == "firefox" else None

    async def run() -> None:
        async with AsyncInvisiblePlaywright(
            seed=4202,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            ctx = await browser.new_context()
            try:
                page = await ctx.new_page()
                await page.goto(f"{s1_server.base_url}/response-host", wait_until="load", timeout=30_000)

                delayed_task: List[asyncio.Task] = []
                aborted_task: List[asyncio.Task] = []

                def on_request(req) -> None:
                    if req.url.endswith("/slow-api"):
                        delayed_task.append(asyncio.create_task(req.response()))
                    elif req.url.endswith("/aborted-api"):
                        aborted_task.append(asyncio.create_task(req.response()))

                page.on("request", on_request)

                # 1. Delayed 300ms response: request.response() called immediately on 'request'.
                fetch_status = await page.evaluate(
                    "async () => { const r = await fetch('/slow-api'); await r.text(); return r.status; }"
                )
                assert fetch_status == 200
                assert len(delayed_task) == 1
                resp = await asyncio.wait_for(delayed_task[0], 30)
                assert resp is not None, "request.response() returned None for a delayed 200 response"
                assert resp.status == 200
                assert await resp.text() == "delayed-ok"

                # 2. Aborted request: request.response() called immediately on 'request' -> None.
                await page.route("**/aborted-api", lambda route: route.abort())
                aborted_outcome = await page.evaluate(
                    "async () => { try { await fetch('/aborted-api'); return 'ok'; } catch (e) { return 'failed'; } }"
                )
                assert aborted_outcome == "failed"
                assert len(aborted_task) == 1
                aborted_resp = await asyncio.wait_for(aborted_task[0], 30)
                assert aborted_resp is None
            finally:
                await ctx.close()

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s1_set_content_waits_for_load_and_honours_domcontentloaded_and_commit(
    s1_server: _S1TestServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """page.set_content() waits for delayed <img> under wait_until='load',
    returns before a gated image completes under wait_until='domcontentloaded',
    and returns immediately under wait_until='commit'."""
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=4203,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        dcl_gate = s1_server.register_gate(f"dcl-{backend}")
        commit_gate = s1_server.register_gate(f"commit-{backend}")
        try:
            page = ctx.new_page()
            # Start on the local origin so images load without mixed-origin issues.
            page.goto(f"{s1_server.base_url}/response-host", wait_until="load", timeout=30_000)

            # 1. Default wait_until="load" MUST wait for the 350ms delayed image.
            page.set_content(
                f'<!doctype html><html><body><img id="slow" src="{s1_server.base_url}/slow-img.png?b={backend}"></body></html>',
                wait_until="load",
                timeout=30_000,
            )
            img_state = page.evaluate(
                "() => { const i = document.getElementById('slow'); return {complete: i.complete, w: i.naturalWidth, h: i.naturalHeight}; }"
            )
            assert img_state == {"complete": True, "w": 1, "h": 1}, img_state

            # 2. wait_until="domcontentloaded" MUST return BEFORE the gated image finishes.
            _dcl_req, dcl_rel = dcl_gate
            page.set_content(
                f'<!doctype html><html><body><p id="dcl-mark">parsed</p><img id="gated-dcl" src="{s1_server.base_url}/gated-img/dcl-{backend}"></body></html>',
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            assert page.text_content("#dcl-mark") == "parsed"
            gated_width = page.evaluate("() => document.getElementById('gated-dcl').naturalWidth")
            assert gated_width == 0, "domcontentloaded waited for gated image to finish"
            dcl_rel.set()

            # 3. wait_until="commit" MUST return before the gated image finishes.
            _commit_req, commit_rel = commit_gate
            page.set_content(
                f'<!doctype html><html><body><p id="commit-mark">written</p><img id="gated-commit" src="{s1_server.base_url}/gated-img/commit-{backend}"></body></html>',
                wait_until="commit",
                timeout=30_000,
            )
            assert page.text_content("#commit-mark") == "written"
            commit_rel.set()

            # 4. wait_until="networkidle" waits for the delayed image AND quiet network.
            page.set_content(
                f'<!doctype html><html><body><img id="idle-img" src="{s1_server.base_url}/slow-img.png?idle={backend}"></body></html>',
                wait_until="networkidle",
                timeout=30_000,
            )
            idle_state = page.evaluate(
                "() => { const i = document.getElementById('idle-img'); return {complete: i.complete, w: i.naturalWidth, h: i.naturalHeight}; }"
            )
            assert idle_state == {"complete": True, "w": 1, "h": 1}, idle_state
        finally:
            dcl_gate[1].set()
            commit_gate[1].set()
            ctx.close()
