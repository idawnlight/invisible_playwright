"""Dual-engine Wave 2 end-to-end verification across Firefox and Chromium.

Covers:
  1. page.close() aborts pending route() requests without hanging or breaking
     sibling pages in the same BrowserContext.
  2. page.request_gc() reclaims browser-level memory including BFCache while
     preserving cookies, localStorage, and session history URLs.
  3. response.body() handles exact binary payloads, 0-byte bodies, and >10 MiB
     oversized responses cleanly, and Firefox's disk-backed storage cleans up
     its temp files on page close and browser shutdown.
  4. Firefox on Linux lazily loads bundled lavapipe/libvulkan_lvp.so only on
     the first navigator.gpu.requestAdapter() call (never mapped at startup,
     and never a host libvulkan).
  5. Proxied HTTP connections are partitioned by top-level site (reused within
     the same site, isolated across distinct eTLD+1 sites) on both engines.
  6. Firefox AMD integrated GPU slot (seed=1234) reports Radeon R9 200 Series
     instead of Radeon HD 3200 Graphics.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright

pytestmark = pytest.mark.e2e


def _launch_kwargs(
    backend: str,
    firefox_binary: str,
    *,
    seed: int = 42,
    proxy: Dict[str, Any] | None = None,
    profile_dir: Path | None = None,
) -> Dict[str, Any]:
    kw: Dict[str, Any] = {
        "seed": seed,
        "backend": backend,
        "headless": True,
        "humanize": False,
        "locale": "en-US",
        "timezone": "UTC",
    }
    if backend == "firefox":
        kw["binary_path"] = firefox_binary
    if proxy is not None:
        kw["proxy"] = proxy
    if profile_dir is not None:
        kw["profile_dir"] = str(profile_dir)
    return kw


def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> Tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


# ── 1. page.close() aborts pending route() requests ──────────────────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_page_close_aborts_pending_routes_without_hanging(
    backend: str, firefox_binary: str
) -> None:
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"<!doctype html><body>route-close</body>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_server(_H)
    try:
        with InvisiblePlaywright(**_launch_kwargs(backend, firefox_binary)) as browser:
            ctx = browser.new_context()
            sibling = ctx.new_page()
            sibling.goto(f"http://127.0.0.1:{port}/sibling", wait_until="load")

            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/main", wait_until="load")

            held_routes: List[Any] = []

            def _hold(route):
                held_routes.append(route)
                # Intentionally leave route unanswered before page.close().

            page.route("**/hold*", _hold)
            with page.expect_request("**/hold?2"):
                page.evaluate(
                    "() => { fetch('/hold?1').catch(() => {}); fetch('/hold?2').catch(() => {}); }"
                )
            # Pump one round-trip so both route callbacks have been dispatched on the greenlet loop.
            assert page.evaluate("() => 1") == 1
            assert len(held_routes) == 2, f"expected 2 held routes, got {len(held_routes)}"

            page.close()

            # Sibling page in the same context remains healthy.
            assert sibling.evaluate("() => 21 + 21") == 42

            # Late route answer after page.close() must not break the session.
            for r in held_routes:
                try:
                    r.continue_()
                except Exception:
                    pass

            assert sibling.evaluate("() => document.body.textContent") == "route-close"
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()


# ── 2. page.request_gc() evicts BFCache and preserves storage/cookies ────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_request_gc_evicts_bfcache_while_preserving_storage_and_cookies(
    backend: str, firefox_binary: str
) -> None:
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = (
                f"<!doctype html><body>{self.path}"
                "<script>"
                "window.__persisted = null;"
                "window.addEventListener('pageshow', e => { window.__persisted = e.persisted; });"
                "</script></body>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "max-age=60")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_server(_H)
    try:
        with InvisiblePlaywright(**_launch_kwargs(backend, firefox_binary)) as browser:
            ctx = browser.new_context()
            page = ctx.new_page()

            # Baseline: verify BFCache restores when request_gc() is not called.
            page.goto(f"http://127.0.0.1:{port}/a", wait_until="load")
            page.evaluate(
                "() => { localStorage.setItem('w2_key', 'kept'); document.cookie = 'w2_c=yes; path=/'; }"
            )
            page.goto(f"http://127.0.0.1:{port}/b", wait_until="load")
            page.go_back(wait_until="load")
            assert page.evaluate("() => window.__persisted") is True

            # Navigate forward, reclaim memory with request_gc(), and go back.
            page.goto(f"http://127.0.0.1:{port}/c", wait_until="load")
            page.request_gc()
            page.go_back(wait_until="load")

            assert page.evaluate("() => window.__persisted") is False
            assert page.url.endswith("/a")
            assert page.evaluate("() => localStorage.getItem('w2_key')") == "kept"
            assert "w2_c=yes" in page.evaluate("() => document.cookie")
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()


# ── 3. response.body() binary roundtrip, >10 MiB bound, and disk cleanup ─────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_response_body_binary_roundtrip_and_oversized_bound(
    backend: str, firefox_binary: str, tmp_path: Path
) -> None:
    binary_payload = bytes(range(256)) * 1024  # 256 KiB with NUL & 0xFF
    oversized_len = 11 * 1024 * 1024  # 11 MiB > 10 MiB per-response cap
    chunk_1m = b"Z" * (1024 * 1024)

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/bin":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(binary_payload)))
                self.end_headers()
                self.wfile.write(binary_payload)
            elif self.path == "/empty":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/big":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(oversized_len))
                self.end_headers()
                for _ in range(11):
                    self.wfile.write(chunk_1m)
            else:
                body = b"<!doctype html><body>bodies</body>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    srv, port = _start_server(_H)
    profile_dir = tmp_path / f"prof-{backend}"
    try:
        with InvisiblePlaywright(
            **_launch_kwargs(backend, firefox_binary, profile_dir=profile_dir)
        ) as ctx_or_browser:
            ctx = ctx_or_browser
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")

            with page.expect_response("**/bin") as bin_info:
                assert (
                    page.evaluate(
                        "() => fetch('/bin').then(r => r.arrayBuffer()).then(b => b.byteLength)"
                    )
                    == len(binary_payload)
                )
            assert bin_info.value.body() == binary_payload

            with page.expect_response("**/empty") as empty_info:
                assert (
                    page.evaluate(
                        "() => fetch('/empty').then(r => r.arrayBuffer()).then(b => b.byteLength)"
                    )
                    == 0
                )
            assert empty_info.value.body() == b""

            with page.expect_response("**/big") as big_info:
                assert (
                    page.evaluate(
                        "() => fetch('/big').then(r => r.arrayBuffer()).then(b => b.byteLength)"
                    )
                    == oversized_len
                )
            with pytest.raises(Exception):
                big_info.value.body()

            if backend == "firefox":
                storage_root = profile_dir / "juggler-response-bodies"
                assert storage_root.is_dir()
                assert list(storage_root.rglob("*.bin")), "expected disk-backed .bin files on Firefox"

            # Open a keep-alive sibling before closing `page` (closing the last
            # tab of a persistent context may keep the browser alive).
            keep = ctx.new_page()
            keep.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            page.close()

            if backend == "firefox":
                # Closing the tab must remove its .bin files (the new tab only
                # holds its tiny main document).
                big_bins = [
                    p
                    for p in (profile_dir / "juggler-response-bodies").rglob("*.bin")
                    if p.stat().st_size >= len(binary_payload)
                ]
                assert not big_bins, f"closed tab left behind response body files: {big_bins}"

        if backend == "firefox":
            storage_root = profile_dir / "juggler-response-bodies"
            assert not storage_root.exists(), "profile-before-change must remove juggler-response-bodies"
    finally:
        srv.shutdown()
        srv.server_close()


# ── 4. Firefox Linux lavapipe Vulkan lazy-loading ────────────────────────────

def _proc_tree_pids(root_pid: int) -> List[int]:
    pids: List[int] = [root_pid]
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        parent = queue.pop()
        children_file = Path(f"/proc/{parent}/task/{parent}/children")
        if not children_file.exists():
            continue
        try:
            text = children_file.read_text(encoding="ascii")
        except OSError:
            continue
        for tok in text.split():
            if tok.isdigit():
                child = int(tok)
                if child not in seen:
                    seen.add(child)
                    pids.append(child)
                    queue.append(child)
    return pids


def _vulkan_maps_for_tree(root_pid: int) -> List[str]:
    hits: List[str] = []
    for pid in _proc_tree_pids(root_pid):
        try:
            lines = Path(f"/proc/{pid}/maps").read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            if "libvulkan" in line or "lavapipe" in line:
                hits.append(f"pid={pid} {line}")
    return hits


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc/<pid>/maps lavapipe test")
def test_firefox_lavapipe_vulkan_loads_lazily_on_first_webgpu_use(
    firefox_binary: str,
) -> None:
    if not (Path(firefox_binary).parent / "lavapipe" / "libvulkan_lvp.so").is_file():
        pytest.skip("bundled lavapipe/libvulkan_lvp.so not staged next to firefox binary")

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"<!doctype html><body>webgpu-lazy</body>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_server(_H)
    try:
        launcher = InvisiblePlaywright(**_launch_kwargs("firefox", firefox_binary))
        with launcher as browser:
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            assert page.evaluate("() => document.body.textContent") == "webgpu-lazy"

            # Find Firefox browser process PID via /proc scan matching this launcher's profile.
            ff_pids: List[int] = []
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore")
                except OSError:
                    continue
                if os.path.basename(firefox_binary) in cmdline and "-juggler-pipe" in cmdline:
                    ff_pids.append(int(entry.name))
            assert ff_pids, "could not locate running Firefox parent PID"

            before_maps: List[str] = []
            for pid in ff_pids:
                before_maps.extend(_vulkan_maps_for_tree(pid))
            assert not before_maps, f"lavapipe/libvulkan eagerly mapped before WebGPU use: {before_maps[:5]}"

            # Trigger first WebGPU adapter request -> bundled lavapipe must now map cleanly.
            adapter_info = page.evaluate(
                "async () => {"
                "  const a = await navigator.gpu.requestAdapter();"
                "  return a ? { hasAdapter: true, fallback: a.info.isFallbackAdapter } : { hasAdapter: false };"
                "}"
            )
            assert adapter_info["hasAdapter"] is True
            assert adapter_info["fallback"] is False

            after_maps: List[str] = []
            for pid in ff_pids:
                after_maps.extend(_vulkan_maps_for_tree(pid))
            assert after_maps, "expected bundled lavapipe/libvulkan_lvp.so to be mapped after requestAdapter()"
            assert all("/lavapipe/libvulkan_lvp.so" in m for m in after_maps), (
                f"unexpected non-bundled host libvulkan mapped: {after_maps}"
            )
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()


# ── 5. Proxied HTTP connections partitioned by top-level site ────────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_proxy_connections_partitioned_by_top_level_site(
    backend: str, firefox_binary: str
) -> None:
    class _Origin(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.close_connection = True
            if self.path == "/ping":
                body = b'{"ok":true}'
                ctype = "application/json"
            else:
                body = (
                    b"<!doctype html><body>site<script>"
                    b"window.__go = () => fetch('http://cdn.thirdparty.test/ping').then(r => r.text());"
                    b"</script></body>"
                )
                ctype = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    origin_srv, origin_port = _start_server(_Origin)
    ping_ports: List[int] = []
    ports_lock = threading.Lock()

    class _KeepAliveProxy:
        def __init__(self) -> None:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", 0))
            self.port = self.sock.getsockname()[1]
            self.sock.listen(64)
            self.stop = False
            threading.Thread(target=self._accept, daemon=True).start()

        def _accept(self) -> None:
            while not self.stop:
                try:
                    c, addr = self.sock.accept()
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(c, addr), daemon=True).start()

        def _handle(self, client: socket.socket, addr: Tuple[str, int]) -> None:
            client.settimeout(30.0)
            try:
                buf = b""
                while not self.stop:
                    while b"\r\n\r\n" not in buf:
                        chunk = client.recv(65536)
                        if not chunk:
                            return
                        buf += chunk
                    hdr, buf = buf.split(b"\r\n\r\n", 1)
                    first_line = hdr.decode("latin1").split("\r\n", 1)[0]
                    method, target, _ = first_line.split(" ", 2)
                    if method == "GET" and target.startswith("http://") and ".test" in target:
                        if "/ping" in target:
                            with ports_lock:
                                ping_ports.append(addr[1])
                        rest = target[len("http://"):]
                        hostport, _, path = rest.partition("/")
                        up = socket.create_connection(("127.0.0.1", origin_port), timeout=30.0)
                        try:
                            up.sendall(
                                f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nConnection: close\r\n\r\n".encode()
                            )
                            resp = b""
                            while True:
                                d = up.recv(65536)
                                if not d:
                                    break
                                resp += d
                        finally:
                            up.close()
                        client.sendall(resp.replace(b"Connection: close", b"Connection: keep-alive"))
                    else:
                        client.sendall(
                            b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                        )
                        return
            except OSError:
                pass
            finally:
                try:
                    client.close()
                except OSError:
                    pass

        def close(self) -> None:
            self.stop = True
            try:
                self.sock.close()
            except OSError:
                pass

    proxy = _KeepAliveProxy()
    try:
        with InvisiblePlaywright(
            **_launch_kwargs(
                backend,
                firefox_binary,
                proxy={"server": f"http://127.0.0.1:{proxy.port}"},
            )
        ) as browser:
            ctx = browser.new_context()
            p1 = ctx.new_page()
            p1.goto("http://site-a.test/", wait_until="load")
            assert p1.evaluate("() => window.__go()") == '{"ok":true}'
            assert p1.evaluate("() => window.__go()") == '{"ok":true}'

            p2 = ctx.new_page()
            p2.goto("http://site-b.test/", wait_until="load")
            assert p2.evaluate("() => window.__go()") == '{"ok":true}'
            ctx.close()

        assert len(ping_ports) == 3, f"expected 3 /ping fetches, got {ping_ports}"
        assert ping_ports[0] == ping_ports[1], f"same-site proxy keep-alive should reuse socket: {ping_ports}"
        assert ping_ports[2] not in ping_ports[:2], (
            f"cross-site proxied fetches leaked shared proxy TCP connection: {ping_ports}"
        )
    finally:
        proxy.close()
        origin_srv.shutdown()
        origin_srv.server_close()


# ── 6. AMD integrated GPU slot reports Radeon R9 200 Series ──────────────────

def test_firefox_amd_integrated_seed_reports_radeon_r9_200_series(
    firefox_binary: str,
) -> None:
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"<!doctype html><body><canvas id='c'></canvas></body>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_server(_H)
    try:
        with InvisiblePlaywright(
            **_launch_kwargs("firefox", firefox_binary, seed=1234)
        ) as browser:
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            renderer = page.evaluate(
                "() => {"
                "  const gl = document.getElementById('c').getContext('webgl');"
                "  const ext = gl.getExtension('WEBGL_debug_renderer_info');"
                "  return gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);"
                "}"
            )
            assert "Radeon R9 200 Series" in renderer, renderer
            assert "Radeon HD 3200" not in renderer, renderer
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()
