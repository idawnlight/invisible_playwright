"""Dual-engine E2E tests for context/page/popup close races and 1.66.1 protocol prep."""
from __future__ import annotations

import asyncio
import base64
import http.server
import os
import threading
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from _servers import LocalServer
from invisible_playwright.async_api import InvisiblePlaywright
from invisible_playwright._pw._impl._errors import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

pytestmark = pytest.mark.e2e

_INDEX_HTML = b"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>race-index</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <button id="open-popup" onclick="window.open('/popup', '_blank')">Open Popup</button>
  <button id="boom" onclick="nonExistentBoomCall()">Boom</button>
  <script src="/app.js"></script>
</body>
</html>
"""

_POPUP_HTML = b"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>race-popup</title></head>
<body><div id="popup-ready">popup-ok</div></body>
</html>
"""

_APP_JS = b"""
console.log('race-log', 123);
fetch('/data.json').catch(() => {});
"""

_STYLE_CSS = b"body { background: #fff; color: #111; }\n"
_DATA_JSON = b'{"ok": true}'
_AUTH_EXPECTED = "Basic " + base64.b64encode(b"alice:wonderland").decode("ascii")


def _make_handler() -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/" or self.path.startswith("/?"):
                self._send(200, _INDEX_HTML, "text/html; charset=utf-8")
            elif self.path.startswith("/popup"):
                self._send(200, _POPUP_HTML, "text/html; charset=utf-8")
            elif self.path == "/app.js":
                self._send(200, _APP_JS, "application/javascript; charset=utf-8")
            elif self.path == "/style.css":
                self._send(200, _STYLE_CSS, "text/css; charset=utf-8")
            elif self.path == "/data.json":
                self._send(200, _DATA_JSON, "application/json")
            elif self.path == "/slow":
                self._send(200, b"slow-ok", "text/plain")
            elif self.path == "/auth":
                if self.headers.get("Authorization") == _AUTH_EXPECTED:
                    self._send(200, b"auth-granted", "text/plain")
                else:
                    self._send(401, b"auth-required", "text/plain", {"WWW-Authenticate": 'Basic realm="test"'})
            else:
                self._send(404, b"not-found", "text/plain")

    return _Handler


@pytest.fixture(scope="module")
def race_server() -> str:
    srv = LocalServer(("127.0.0.1", 0), _make_handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _resolve_backend_binary(backend: str, request: pytest.FixtureRequest) -> Optional[str]:
    if backend == "firefox":
        return request.getfixturevalue("firefox_binary")
    env_chrome = os.environ.get("INVPW_CHROMIUM_BINARY_PATH") or os.environ.get("INVISIBLE_CHROMIUM_BINARY")
    if env_chrome:
        if Path(env_chrome).exists():
            return env_chrome
        pytest.skip(f"Chromium binary {env_chrome!r} does not exist")
    try:
        from invisible_playwright._cdp.engine import resolve_chromium_executable
        exe = resolve_chromium_executable(None)
        if Path(exe).exists():
            return str(exe)
    except Exception:
        pass
    pytest.skip("Chromium binary not cached and INVPW_CHROMIUM_BINARY_PATH unset")
    return None


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_rapid_new_page_goto_and_close_races(
    race_server: str, backend: str, request: pytest.FixtureRequest
) -> None:
    binary = _resolve_backend_binary(backend, request)

    async def _run() -> None:
        async with InvisiblePlaywright(
            seed=42,
            backend=backend,
            binary_path=binary,
            headless=True,
            humanize=False,
        ) as browser:
            for idx in range(12):
                ctx = await browser.new_context()
                p1, p2 = await asyncio.gather(ctx.new_page(), ctx.new_page())
                nav1 = asyncio.create_task(p1.goto(f"{race_server}/?r={idx}&a=1"))
                nav2 = asyncio.create_task(p2.goto(f"{race_server}/?r={idx}&a=2"))
                await asyncio.sleep(0)
                if idx % 2 == 0:
                    await asyncio.gather(
                        p1.close(),
                        ctx.close(),
                        nav1,
                        nav2,
                        return_exceptions=True,
                    )
                else:
                    await nav1
                    await asyncio.gather(
                        ctx.close(),
                        nav2,
                        return_exceptions=True,
                    )

            # Browser must remain healthy after rapid close races.
            survivor_ctx = await browser.new_context()
            survivor = await survivor_ctx.new_page()
            await survivor.goto(f"{race_server}/")
            assert await survivor.title() == "race-index"
            await survivor_ctx.close()

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_context_close_racing_new_page_and_spontaneous_popups(
    race_server: str, backend: str, request: pytest.FixtureRequest
) -> None:
    binary = _resolve_backend_binary(backend, request)

    async def _run() -> None:
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            async with InvisiblePlaywright(
                seed=43,
                backend=backend,
                binary_path=binary,
                headless=True,
                humanize=False,
            ) as browser:
                survivor_ctx = await browser.new_context()
                survivor = await survivor_ctx.new_page()
                await survivor.goto(f"{race_server}/")

                for idx in range(8):
                    ctx = await browser.new_context()
                    opener = await ctx.new_page()
                    await opener.goto(f"{race_server}/?pop={idx}")

                    results = await asyncio.gather(
                        opener.click("#open-popup"),
                        ctx.new_page(),
                        ctx.close(),
                        return_exceptions=True,
                    )
                    for item in results:
                        if isinstance(item, BaseException):
                            assert not isinstance(item, PlaywrightTimeoutError), f"unexpected timeout: {item!r}"
                            assert isinstance(item, PlaywrightError), f"unexpected error type: {item!r}"
                            text = str(item)
                            assert "has no attribute" not in text, text
                            assert "Cannot find object" not in text, text
                            assert "was never created" not in text, text

                # Survivor context must remain completely unaffected.
                assert await survivor.evaluate("() => document.title") == "race-index"
                await survivor_ctx.close()

            adoption_warnings = [
                str(w.message)
                for w in caught_warnings
                if "adoption of target" in str(w.message)
            ]
            assert adoption_warnings == [], adoption_warnings

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_context_close_with_paused_route_and_protocol_166_prep(
    race_server: str, backend: str, request: pytest.FixtureRequest
) -> None:
    binary = _resolve_backend_binary(backend, request)

    async def _run() -> None:
        async with InvisiblePlaywright(
            seed=44,
            backend=backend,
            binary_path=binary,
            headless=True,
            humanize=False,
        ) as browser:
            # 1. Context close while a route handler holds a paused fetch must never hang.
            paused = asyncio.Event()
            release = asyncio.Event()
            ctx_route = await browser.new_context()

            async def hold_slow(route: Any) -> None:
                paused.set()
                await release.wait()
                try:
                    await route.continue_()
                except PlaywrightError:
                    pass

            await ctx_route.route("**/slow", hold_slow)
            page_route = await ctx_route.new_page()
            await page_route.goto(f"{race_server}/")
            fetch_task = asyncio.create_task(
                page_route.evaluate("() => fetch('/slow').then(r => r.text())")
            )
            async with asyncio.timeout(30):
                await paused.wait()
            await ctx_route.close()
            release.set()
            await asyncio.gather(fetch_task, return_exceptions=True)

            # 2. Verify console timestamps, page_errors(), and http_credentials on a clean context.
            ctx_auth = await browser.new_context(
                http_credentials={"username": "alice", "password": "wonderland"}
            )
            page = await ctx_auth.new_page()
            console_seen: List[Any] = []
            console_ready = asyncio.Event()

            def _on_console(msg: Any) -> None:
                console_seen.append(msg)
                if "race-log" in msg.text:
                    console_ready.set()

            page.on("console", _on_console)
            await page.goto(f"{race_server}/")
            async with asyncio.timeout(30):
                await console_ready.wait()
            assert any(
                isinstance(m.timestamp, (int, float)) and m.timestamp > 0
                for m in console_seen
            )
            stored_console = await page.console_messages()
            assert any(
                isinstance(m.timestamp, (int, float)) and m.timestamp > 0
                for m in stored_console
            )

            # Trigger uncaught error and verify page.page_errors() parses cleanly.
            err_seen = asyncio.Event()
            page.on("pageerror", lambda _err: err_seen.set())
            await page.click("#boom")
            async with asyncio.timeout(30):
                await err_seen.wait()
            stored_errors = await page.page_errors()
            assert stored_errors and any("nonExistentBoomCall" in str(e) for e in stored_errors)

            # Verify HTTP basic auth succeeds via normalized http_credentials.
            resp = await page.goto(f"{race_server}/auth")
            assert resp is not None and resp.status == 200
            assert (await page.inner_text("body")).strip() == "auth-granted"
            await ctx_auth.close()

    asyncio.run(_run())
