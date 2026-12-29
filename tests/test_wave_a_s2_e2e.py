"""Dual-engine E2E tests for Track 1 / Slice S2 (Firefox + Chromium).

Verifies all five Slice S2 fixes on both engines under PW_CHECK_PROTOCOL=1:
1. browser.close() strict event order (page.close -> context.close -> browser.disconnected,
   page.is_closed() == True) across 2 contexts x 2 pages;
2. context.close() deletes downloaded temp files immediately and subsequent download
   path()/save_as()/failure()/delete() calls raise TargetClosedError;
3. #776 Sync API raising inside `with page.expect_event(...)` / `expect_response(...)`
   leaves asyncio._get_running_loop() is None and allows subsequent sync_playwright()
   and asyncio.run(...) on the same thread;
4. Real page crash (about:crashcontent / chrome://crash) reports TargetClosedError("Page crashed")
   on in-flight and follow-up page/frame/element calls (never generic "Target closed");
5. Cross-origin COOP/COEP top-level swap and round-trip cross-origin OOPIF iframe swap
   complete goto() and post-swap evaluate()/locator() cleanly on both Firefox and Chromium.
"""
from __future__ import annotations

import asyncio
import http.server
import socketserver
import threading
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright.async_api import (
    Error as PlaywrightError,
    InvisiblePlaywright as AsyncInvisiblePlaywright,
    TargetClosedError,
)

pytestmark = pytest.mark.e2e

_DOWNLOAD_BODY = b"slice-s2-download-payload\n" * 128


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _S2DualOriginServer:
    """Two local HTTP origins (127.0.0.1 and localhost) for S2 E2E tests."""

    def __init__(self) -> None:
        self._s1 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._s2 = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.origin_a = "http://127.0.0.1:%d" % self._s1.server_address[1]
        self.origin_b = "http://localhost:%d" % self._s2.server_address[1]
        threading.Thread(target=self._s1.serve_forever, daemon=True).start()
        threading.Thread(target=self._s2.serve_forever, daemon=True).start()

    @staticmethod
    def _make_handler() -> type[http.server.BaseHTTPRequestHandler]:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def _send(
                self,
                body: bytes,
                content_type: str = "text/html; charset=utf-8",
                extra: List[Tuple[str, str]] = [],
            ) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/plain":
                    self._send(
                        b"<!doctype html><html><head><title>plain</title></head>"
                        b"<body><h1 id='h'>plain-ok</h1></body></html>"
                    )
                elif path == "/coop":
                    self._send(
                        b"<!doctype html><html><head><title>coop</title></head>"
                        b"<body><h1 id='h'>coop-ok</h1></body></html>",
                        extra=[
                            ("Cross-Origin-Opener-Policy", "same-origin"),
                            ("Cross-Origin-Embedder-Policy", "require-corp"),
                        ],
                    )
                elif path == "/host":
                    self._send(
                        b"<!doctype html><html><head><title>host</title></head>"
                        b"<body><h1 id='h'>host-ok</h1>"
                        b"<iframe id='fr' src='/frame-a'></iframe></body></html>"
                    )
                elif path == "/frame-a":
                    self._send(
                        b"<!doctype html><html><body><div id='f'>frame-a</div></body></html>"
                    )
                elif path == "/frame-b":
                    self._send(
                        b"<!doctype html><html><body><div id='f'>frame-b</div></body></html>"
                    )
                elif path == "/download-page":
                    self._send(
                        b"<!doctype html><html><body>"
                        b"<a id='dl' href='/download-file'>Download</a>"
                        b"</body></html>"
                    )
                elif path == "/download-file":
                    self._send(
                        _DOWNLOAD_BODY,
                        content_type="application/octet-stream",
                        extra=[
                            ("Content-Disposition", 'attachment; filename="s2-report.bin"')
                        ],
                    )
                elif path == "/crash-host":
                    self._send(
                        b"<!doctype html><html><body><h1 id='alive'>alive-ok</h1></body></html>"
                    )
                else:
                    self._send(b"<!doctype html><html><body>ok</body></html>")

        return _Handler

    def close(self) -> None:
        for srv in (self._s1, self._s2):
            srv.shutdown()
            srv.server_close()


@pytest.fixture(scope="module")
def s2_servers() -> Iterator[_S2DualOriginServer]:
    srv = _S2DualOriginServer()
    try:
        yield srv
    finally:
        srv.close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s2_browser_close_event_order(
    s2_servers: _S2DualOriginServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """browser.close() must emit page.close -> context.close -> browser.disconnected
    strictly in order across 2 contexts x 2 pages, with page.is_closed() == True."""
    binary_path = firefox_binary if backend == "firefox" else None

    async def run() -> None:
        events: List[str] = []
        pages = []
        async with AsyncInvisiblePlaywright(
            seed=4301,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            browser.on("disconnected", lambda _b: events.append("browser:disconnected"))
            for ci in range(2):
                ctx = await browser.new_context()
                ctx.on("close", lambda _c, idx=ci: events.append(f"ctx{idx}:close"))
                for pi in range(2):
                    page = await ctx.new_page()
                    await page.goto(
                        f"{s2_servers.origin_a}/plain?c={ci}&p={pi}",
                        wait_until="load",
                        timeout=30_000,
                    )
                    page.on(
                        "close",
                        lambda _p, cidx=ci, pidx=pi: events.append(
                            f"page{cidx}_{pidx}:close"
                        ),
                    )
                    pages.append(page)

            await browser.close()

            assert browser.is_connected() is False
            assert all(p.is_closed() for p in pages)
            assert set(events) == {
                "page0_0:close",
                "page0_1:close",
                "ctx0:close",
                "page1_0:close",
                "page1_1:close",
                "ctx1:close",
                "browser:disconnected",
            }, events
            assert events.index("page0_0:close") < events.index("ctx0:close")
            assert events.index("page0_1:close") < events.index("ctx0:close")
            assert events.index("page1_0:close") < events.index("ctx1:close")
            assert events.index("page1_1:close") < events.index("ctx1:close")
            assert events.index("ctx0:close") < events.index("browser:disconnected")
            assert events.index("ctx1:close") < events.index("browser:disconnected")

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s2_context_close_deletes_downloads_and_raises_target_closed(
    s2_servers: _S2DualOriginServer,
    backend: str,
    firefox_binary: str,
    tmp_path: Path,
) -> None:
    """Download temp file exists before context.close(), is deleted immediately on
    context.close(), and subsequent path()/save_as()/failure()/delete() raise TargetClosedError."""
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=4302,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context(accept_downloads=True)
        page = ctx.new_page()
        page.goto(f"{s2_servers.origin_a}/download-page", wait_until="load", timeout=30_000)

        with page.expect_download(timeout=30_000) as dl_info:
            page.click("#dl", timeout=30_000)
        download = dl_info.value
        assert download.suggested_filename == "s2-report.bin"

        dl_path = download.path()
        assert dl_path is not None and dl_path.exists()
        assert dl_path.read_bytes() == _DOWNLOAD_BODY
        assert download.failure() is None

        ctx.close()

        assert not dl_path.exists(), f"temp download file survived context.close(): {dl_path}"
        with pytest.raises(TargetClosedError):
            download.path()
        with pytest.raises(TargetClosedError):
            download.save_as(tmp_path / "after-close.bin")
        with pytest.raises(TargetClosedError):
            download.failure()
        with pytest.raises(TargetClosedError):
            download.delete()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s2_sync_expect_exception_teardown_clean_loop_and_reentry(
    s2_servers: _S2DualOriginServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """#776: raising inside sync `with page.expect_event(...)` / `expect_response(...)`
    must leave asyncio._get_running_loop() is None and allow subsequent asyncio.run()
    and sync_playwright() sessions on the same thread."""
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=4303,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.goto(f"{s2_servers.origin_a}/plain", wait_until="load", timeout=30_000)

            with pytest.raises(RuntimeError, match="abort-expect-event"):
                with page.expect_event("download", timeout=30_000):
                    raise RuntimeError("abort-expect-event")

            with pytest.raises(ValueError, match="abort-expect-response"):
                with page.expect_response(
                    lambda resp: "/never-requested" in resp.url, timeout=30_000
                ):
                    raise ValueError("abort-expect-response")

            # Page still works immediately after aborted expect_* blocks.
            assert page.evaluate("() => 6 * 7") == 42
        finally:
            ctx.close()

    assert asyncio._get_running_loop() is None
    assert asyncio.run(asyncio.sleep(0, result="loop-clean")) == "loop-clean"

    # Second Sync API session on the exact same thread must succeed cleanly.
    with InvisiblePlaywright(
        seed=4304,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser2:
        ctx2 = browser2.new_context()
        try:
            page2 = ctx2.new_page()
            page2.goto(f"{s2_servers.origin_a}/plain", wait_until="load", timeout=30_000)
            assert page2.text_content("#h", timeout=30_000) == "plain-ok"
        finally:
            ctx2.close()

    assert asyncio._get_running_loop() is None


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s2_page_crash_reports_page_crashed_on_inflight_and_followup_calls(
    s2_servers: _S2DualOriginServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """Real page crash reports TargetClosedError('Page crashed') on in-flight and
    follow-up calls instead of generic 'Target page, context or browser has been closed'."""
    binary_path = firefox_binary if backend == "firefox" else None
    crash_url = "about:crashcontent" if backend == "firefox" else "chrome://crash"

    async def run() -> None:
        async with AsyncInvisiblePlaywright(
            seed=4305,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            ctx = await browser.new_context()
            try:
                page = await ctx.new_page()
                await page.goto(
                    f"{s2_servers.origin_a}/crash-host",
                    wait_until="load",
                    timeout=30_000,
                )
                handle = await page.query_selector("#alive")
                assert handle is not None

                entered = asyncio.Event()
                crashed = asyncio.Event()
                await page.expose_binding("__entered", lambda _src: entered.set())
                page.on("crash", lambda _p: crashed.set())

                inflight_sel = asyncio.create_task(
                    page.wait_for_selector("#never-exists", timeout=30_000)
                )
                inflight_eval = asyncio.create_task(
                    page.evaluate(
                        "() => window.__entered().then(() => new Promise(() => {}))"
                    )
                )
                async with asyncio.timeout(30):
                    await entered.wait()

                if backend == "firefox":
                    with pytest.raises(TargetClosedError, match="Page crashed"):
                        await page.goto(crash_url, timeout=30_000)
                else:
                    with pytest.raises(PlaywrightError):
                        await page.goto(crash_url, timeout=30_000)

                async with asyncio.timeout(30):
                    await crashed.wait()

                with pytest.raises(TargetClosedError, match="Page crashed") as exc_sel:
                    await inflight_sel
                assert "Target page, context or browser has been closed" not in str(
                    exc_sel.value
                )

                if backend == "chromium":
                    with pytest.raises(TargetClosedError, match="Page crashed") as exc_inf:
                        await inflight_eval
                    assert "Target page, context or browser has been closed" not in str(
                        exc_inf.value
                    )
                else:
                    # On Firefox, about:crashcontent starts a navigation before crashing,
                    # which may reject the old document's evaluate with ContextDestroyed
                    # or TargetClosedError("Page crashed").
                    with pytest.raises(PlaywrightError):
                        await inflight_eval

                for op in (
                    lambda: page.evaluate("() => 1 + 1"),
                    lambda: page.screenshot(timeout=30_000),
                    lambda: handle.text_content(),
                ):
                    with pytest.raises(TargetClosedError, match="Page crashed") as exc_follow:
                        await op()
                    assert "Target page, context or browser has been closed" not in str(
                        exc_follow.value
                    )
            finally:
                await ctx.close()

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s2_cross_origin_coop_coep_top_level_and_oopif_iframe_swap(
    s2_servers: _S2DualOriginServer,
    backend: str,
    firefox_binary: str,
) -> None:
    """COOP/COEP cross-origin top-level swap and round-trip cross-origin OOPIF iframe
    swap complete goto() and post-swap evaluate()/locator() cleanly on both engines."""
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=4306,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()

            # Part A: Top-level plain -> COOP/COEP cross-origin -> plain swap.
            page.goto(f"{s2_servers.origin_a}/plain", wait_until="load", timeout=30_000)
            assert page.evaluate("() => document.getElementById('h').textContent") == "plain-ok"

            page.goto(f"{s2_servers.origin_b}/coop", wait_until="load", timeout=30_000)
            assert page.evaluate(
                "() => [window.crossOriginIsolated, document.getElementById('h').textContent]"
            ) == [True, "coop-ok"]
            assert page.locator("#h").inner_text(timeout=30_000) == "coop-ok"

            page.goto(f"{s2_servers.origin_a}/plain", wait_until="load", timeout=30_000)
            assert page.evaluate("() => document.getElementById('h').textContent") == "plain-ok"
            assert page.locator("#h").inner_text(timeout=30_000) == "plain-ok"

            # Part B: Cross-origin OOPIF iframe swap (same-origin -> cross-origin -> same-origin).
            page.goto(f"{s2_servers.origin_a}/host", wait_until="load", timeout=30_000)
            subframes = [f for f in page.frames if f is not page.main_frame]
            assert len(subframes) == 1
            fr = subframes[0]
            assert fr.evaluate("() => document.getElementById('f').textContent") == "frame-a"

            fr.goto(f"{s2_servers.origin_b}/frame-b", wait_until="load", timeout=30_000)
            assert fr.evaluate("() => document.getElementById('f').textContent") == "frame-b"
            assert fr.locator("#f").inner_text(timeout=30_000) == "frame-b"

            fr.goto(f"{s2_servers.origin_a}/frame-a", wait_until="load", timeout=30_000)
            assert fr.evaluate("() => document.getElementById('f').textContent") == "frame-a"
            assert fr.locator("#f").inner_text(timeout=30_000) == "frame-a"
        finally:
            ctx.close()
