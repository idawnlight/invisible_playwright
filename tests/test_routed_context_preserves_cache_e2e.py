"""A routed context keeps normal browser HTTP caching on both backends.

Clean-room regression test: attaching ``context.route()`` must not disable the
HTTP cache or cause requests to carry ``Pragma: no-cache`` /
``Cache-Control: no-cache`` headers.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from invisible_playwright import InvisiblePlaywright


def _start_header_recorder():
    recorded = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers = {k.lower(): v for k, v in self.headers.items()}
            recorded.append((self.path, headers))
            if self.path == "/asset.js":
                body = b"window.__assetLoaded = true;"
                ctype = "application/javascript"
            else:
                body = b"<!doctype html><html><body><script src='/asset.js'></script></body></html>"
                ctype = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorded


@pytest.mark.e2e
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_context_route_does_not_inject_no_cache_headers(backend, firefox_binary):
    server, recorded = _start_header_recorder()
    port = server.server_address[1]
    binary_path = firefox_binary if backend == "firefox" else None
    try:
        with InvisiblePlaywright(
            backend=backend, seed=42, headless=True, binary_path=binary_path
        ) as browser:
            context = browser.new_context()
            page = context.new_page()
            page.goto(f"http://127.0.0.1:{port}/")
            recorded.clear()

            context.route("**/asset.js", lambda route: route.continue_())
            page.goto(f"http://127.0.0.1:{port}/?after-route=1")
            assert page.evaluate("() => window.__assetLoaded === true")

            doc_requests = [hdrs for path, hdrs in recorded if path.startswith("/?after-route=1")]
            assert doc_requests, f"expected document request on {backend}, saw {recorded!r}"
            for hdrs in doc_requests:
                assert "no-cache" not in hdrs.get("pragma", "").lower(), (
                    f"{backend} sent Pragma: {hdrs.get('pragma')!r} on routed context")
                assert "no-cache" not in hdrs.get("cache-control", "").lower(), (
                    f"{backend} sent Cache-Control: {hdrs.get('cache-control')!r} on routed context")
            context.close()
    finally:
        server.shutdown()
        server.server_close()
