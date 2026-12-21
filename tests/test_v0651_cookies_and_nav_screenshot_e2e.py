"""Dual-engine E2E regression tests for v0.65.1:
1. Unspecified SameSite cookies & context.storage_state() + cross-context add_cookies isolation (Firefox + Chromium, sync + async).
2. Chromium concurrent page.screenshot() during repeated cross-origin form-submit navigations with foreground clicks and evaluations.
"""
from __future__ import annotations

import asyncio
import http.server
import socketserver
import threading
from typing import Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright._pw.async_api import expect as async_expect
from invisible_playwright.async_api import (
    InvisiblePlaywright as AsyncInvisiblePlaywright,
)

pytestmark = pytest.mark.e2e

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.fixture(scope="module")
def cookie_server() -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<!doctype html><title>Cookie Test</title><h1 id='ok'>cookie-ready</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if self.path == "/set-cookie":
                self.send_header("Set-Cookie", "plain=1; Path=/")
                self.send_header("Set-Cookie", "strict_c=2; Path=/; SameSite=Strict")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(scope="module")
def cross_origin_form_servers() -> Iterator[Tuple[str, str]]:
    """Two distinct origins (127.0.0.1 vs localhost) serving cross-origin POST forms."""
    origins: List[str] = ["", ""]

    def _make_handler(origin_idx: int, label: str):
        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve_step(self) -> None:
                parts = self.path.strip("/").split("/")
                step = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
                next_origin = origins[1 - origin_idx]
                next_step = step + 1
                html = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    f"<title>{label}-{step}</title></head>"
                    "<body style='margin:0;padding:24px;background:#f8fafc;'>"
                    f"<h1 id='banner'>{label}-step-{step}</h1>"
                    f"<form id='hop' method='POST' action='{next_origin}/step/{next_step}'>"
                    f"<input type='hidden' name='seq' value='{step}'>"
                    "<button id='go' type='submit' style='width:180px;height:48px;'>Go</button>"
                    "</form></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def do_GET(self) -> None:  # noqa: N802
                self._serve_step()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._serve_step()

            def log_message(self, fmt: str, *args: object) -> None:
                pass

        return Handler

    srv_a = _ThreadedHTTPServer(("127.0.0.1", 0), _make_handler(0, "origin-a"))
    srv_b = _ThreadedHTTPServer(("127.0.0.1", 0), _make_handler(1, "origin-b"))
    origins[0] = f"http://127.0.0.1:{srv_a.server_address[1]}"
    origins[1] = f"http://localhost:{srv_b.server_address[1]}"

    t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
    t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
    t_a.start()
    t_b.start()
    try:
        yield origins[0], origins[1]
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_cookies_and_storage_state_with_unspecified_samesite_and_context_isolation_sync(
    cookie_server: str, backend: str, firefox_binary
) -> None:
    expected_default_ss = "Lax" if backend == "chromium" else "None"
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=42,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx_a = browser.new_context()
        ctx_b = browser.new_context()
        try:
            page_a = ctx_a.new_page()
            page_a.goto(f"{cookie_server}/set-cookie", wait_until="load")

            cookies_a = {c["name"]: c for c in ctx_a.cookies()}
            assert cookies_a["plain"]["value"] == "1"
            assert cookies_a["plain"]["sameSite"] == expected_default_ss
            assert cookies_a["strict_c"]["value"] == "2"
            assert cookies_a["strict_c"]["sameSite"] == "Strict"

            state_a = ctx_a.storage_state()
            state_cookies = {c["name"]: c for c in state_a["cookies"]}
            assert state_cookies["plain"]["sameSite"] == expected_default_ss
            assert state_cookies["strict_c"]["sameSite"] == "Strict"

            # add_cookies on context B must stay isolated from context A.
            ctx_b.add_cookies(
                [
                    {
                        "name": "only_in_b",
                        "value": "secret-b",
                        "url": f"{cookie_server}/",
                    }
                ]
            )
            names_a = {c["name"] for c in ctx_a.cookies()}
            names_b = {c["name"] for c in ctx_b.cookies()}
            assert "only_in_b" in names_b
            assert "only_in_b" not in names_a
            assert "plain" not in names_b
        finally:
            ctx_b.close()
            ctx_a.close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_cookies_and_storage_state_with_unspecified_samesite_and_context_isolation_async(
    cookie_server: str, backend: str, firefox_binary
) -> None:
    expected_default_ss = "Lax" if backend == "chromium" else "None"
    binary_path = firefox_binary if backend == "firefox" else None

    async def _run() -> None:
        async with AsyncInvisiblePlaywright(
            seed=43,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            ctx_a = await browser.new_context()
            ctx_b = await browser.new_context()
            try:
                page_a = await ctx_a.new_page()
                await page_a.goto(f"{cookie_server}/set-cookie", wait_until="load")

                cookies_a = {c["name"]: c for c in await ctx_a.cookies()}
                assert cookies_a["plain"]["value"] == "1"
                assert cookies_a["plain"]["sameSite"] == expected_default_ss
                assert cookies_a["strict_c"]["sameSite"] == "Strict"

                state_a = await ctx_a.storage_state()
                state_cookies = {c["name"]: c for c in state_a["cookies"]}
                assert state_cookies["plain"]["sameSite"] == expected_default_ss
                assert state_cookies["strict_c"]["sameSite"] == "Strict"

                await ctx_b.add_cookies(
                    [
                        {
                            "name": "only_in_b_async",
                            "value": "secret-b-async",
                            "url": f"{cookie_server}/",
                        }
                    ]
                )
                names_a = {c["name"] for c in await ctx_a.cookies()}
                names_b = {c["name"] for c in await ctx_b.cookies()}
                assert "only_in_b_async" in names_b
                assert "only_in_b_async" not in names_a
                assert "plain" not in names_b
            finally:
                await ctx_b.close()
                await ctx_a.close()

    asyncio.run(_run())


def test_chromium_concurrent_screenshots_during_cross_origin_form_navigations(
    cross_origin_form_servers: Tuple[str, str],
) -> None:
    origin_a, _origin_b = cross_origin_form_servers
    hops = 12

    async def _run() -> None:
        async with AsyncInvisiblePlaywright(
            seed=44,
            backend="chromium",
            headless=True,
            humanize=False,
        ) as browser:
            context = await browser.new_context()
            try:
                page = await context.new_page()
                await page.goto(f"{origin_a}/step/0", wait_until="load")

                stop = asyncio.Event()
                screenshots: List[bytes] = []

                async def _screenshot_loop() -> None:
                    while not stop.is_set():
                        png = await page.screenshot()
                        assert png.startswith(PNG_MAGIC)
                        screenshots.append(png)
                        await asyncio.sleep(0)

                bg = asyncio.create_task(_screenshot_loop())
                try:
                    for step in range(hops):
                        next_step = step + 1
                        expected_label = "origin-b" if next_step % 2 == 1 else "origin-a"
                        expected_host = "localhost" if next_step % 2 == 1 else "127.0.0.1"
                        expected_text = f"{expected_label}-step-{next_step}"

                        await page.locator("#go").click()
                        await async_expect(page.locator("#banner")).to_have_text(
                            expected_text
                        )
                        host, text = await page.evaluate(
                            "() => [location.hostname, document.getElementById('banner').textContent]"
                        )
                        assert host == expected_host
                        assert text == expected_text
                        assert await page.locator("#banner").inner_text() == expected_text
                finally:
                    stop.set()
                    await bg

                assert len(screenshots) >= 1
            finally:
                await context.close()

    asyncio.run(_run())
