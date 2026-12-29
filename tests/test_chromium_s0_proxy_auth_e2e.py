"""End-to-end tests for Chromium native proxy auth isolation and non-looping failure."""
from __future__ import annotations

import base64
import os
import socketserver
import threading
from typing import List, Optional, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_auth_proxy(
    expected: Optional[Tuple[str, str]] = None,
    *,
    echo_user: bool = False,
):
    expect_hdr = (
        "Basic " + base64.b64encode(f"{expected[0]}:{expected[1]}".encode()).decode()
        if expected is not None
        else None
    )
    records: List[Tuple[str, str]] = []

    class _Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            try:
                first = self.rfile.readline(8192).decode("latin1").strip()
                if not first:
                    return
                headers = {}
                while True:
                    line = self.rfile.readline(8192).decode("latin1")
                    if not line or line in ("\r\n", "\n"):
                        break
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                auth = headers.get("proxy-authorization", "")
                records.append((first, auth))
                if echo_user:
                    if not auth.startswith("Basic "):
                        self.wfile.write(
                            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            b'Proxy-Authenticate: Basic realm="rot"\r\n'
                            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                        )
                        self.wfile.flush()
                        return
                    user_pass = base64.b64decode(auth.split(" ", 1)[1]).decode()
                    body = f"<html><body>USER={user_pass}</body></html>".encode()
                elif expect_hdr is not None and auth != expect_hdr:
                    self.wfile.write(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                        b'Proxy-Authenticate: Basic realm="auth"\r\n'
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    self.wfile.flush()
                    return
                else:
                    body = b"<html><body>PROXY_OK</body></html>"
                method = first.split(" ", 1)[0].upper()
                if method == "CONNECT":
                    self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    self.wfile.flush()
                    return
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                self.wfile.flush()
            except Exception:
                pass

    srv = _ThreadedTCPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1], records


@pytest.mark.e2e
def test_chromium_proxy_auth_per_context_isolation_and_no_cmdline_leak():
    p_launch, port_launch, _ = _start_auth_proxy(("alice", "s3cr3t"))
    p_rot, port_rot, _ = _start_auth_proxy(None, echo_user=True)
    p_open, port_open, log_open = _start_auth_proxy(None)
    try:
        with InvisiblePlaywright(
            backend="chromium",
            headless=True,
            proxy={
                "server": f"http://127.0.0.1:{port_launch}",
                "username": "alice",
                "password": "s3cr3t",
            },
            timezone="America/New_York",
            locale="en-US",
        ) as browser:
            # Verify /proc/<pid>/cmdline never contains proxy credentials.
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    cmd = open(f"/proc/{pid}/cmdline", "rb").read()
                except OSError:
                    continue
                if cmd.split(b"\x00", 1)[0].endswith(b"/chrome"):
                    assert b"alice" not in cmd and b"s3cr3t" not in cmd

            ctx_a = browser.new_context(
                proxy={
                    "server": f"http://127.0.0.1:{port_rot}",
                    "username": "sessA",
                    "password": "pwA",
                }
            )
            pa = ctx_a.new_page()
            pa.goto("http://rot-a.example/")
            assert pa.inner_text("body") == "USER=sessA:pwA"

            # Verify NO Chromium child process (renderer/utility/GPU/zygote)
            # inherited INVISIBLE_CHROMIUM_PROXY_AUTH in /proc/<pid>/environ.
            inspected_types = set()
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    exe = os.readlink(f"/proc/{pid}/exe")
                    if not exe.endswith("/chrome"):
                        continue
                    cmd = open(f"/proc/{pid}/cmdline", "rb").read()
                    env_bytes = open(f"/proc/{pid}/environ", "rb").read()
                except OSError:
                    continue
                for part in cmd.replace(b"\x00", b" ").split():
                    if part.startswith(b"--type="):
                        proc_type = part.split(b"=", 1)[1].decode("ascii", errors="ignore")
                        inspected_types.add(proc_type)
                        assert b"INVISIBLE_CHROMIUM_PROXY_AUTH" not in env_bytes, (
                            f"proxy auth env leaked into {proc_type} pid={pid}"
                        )
                        assert b"s3cr3t" not in env_bytes, (
                            f"proxy password leaked into {proc_type} pid={pid}"
                        )
                        break
            assert "renderer" in inspected_types, inspected_types
            assert "utility" in inspected_types, inspected_types
            assert "gpu-process" in inspected_types, inspected_types

            ctx_b = browser.new_context(
                proxy={
                    "server": f"http://127.0.0.1:{port_rot}",
                    "username": "sessB",
                    "password": "pwB",
                }
            )
            pb = ctx_b.new_page()
            pb.goto("http://rot-b.example/")
            assert pb.inner_text("body") == "USER=sessB:pwB"

            ctx_open = browser.new_context(
                proxy={"server": f"http://127.0.0.1:{port_open}"}
            )
            po = ctx_open.new_page()
            po.goto("http://open-ctx.example/")
            assert po.inner_text("body") == "PROXY_OK"
            assert not [a for (_, a) in log_open if a]

            ctx_a.close()
            ctx_b.close()
            ctx_open.close()
    finally:
        p_launch.shutdown()
        p_rot.shutdown()
        p_open.shutdown()


@pytest.mark.e2e
def test_chromium_bad_proxy_credentials_fail_without_retry_loop():
    p_bad, port_bad, log_bad = _start_auth_proxy(("realuser", "realpass"))
    try:
        with InvisiblePlaywright(
            backend="chromium",
            headless=True,
            proxy={
                "server": f"http://127.0.0.1:{port_bad}",
                "username": "wrong",
                "password": "bad",
            },
            timezone="America/New_York",
            locale="en-US",
        ) as browser:
            ctx = browser.new_context()
            page = ctx.new_page()
            with pytest.raises(Exception):
                page.goto("http://bad-creds.example/")
            attempts = [r for (r, _) in log_bad if "bad-creds.example" in r]
            assert 1 <= len(attempts) <= 4
            ctx.close()
    finally:
        p_bad.shutdown()
