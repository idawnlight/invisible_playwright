"""Dual-engine E2E regression tests for all P0 and P1 protocol, dispatcher, and CDP bridge fixes.

Covers both Firefox and Chromium under PW_CHECK_PROTOCOL=1 with zero clock sleeps
and zero sub-30s positive timeouts.
"""
from __future__ import annotations

import http.server
import re
import socketserver
import threading
from typing import Dict, Iterator, List, Tuple

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright._pw.sync_api import Error, expect

pytestmark = pytest.mark.e2e


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.fixture(scope="module")
def audit_server() -> Iterator[Tuple[str, Dict[str, List[Dict[str, str]]]]]:
    recorded: Dict[str, List[Dict[str, str]]] = {"requests": []}
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            with lock:
                recorded["requests"].append(
                    {
                        "path": self.path,
                        "referer": self.headers.get("Referer") or "",
                        "cookie": self.headers.get("Cookie") or "",
                    }
                )
            if self.path == "/multi-cookie":
                body = b"<!doctype html><title>MultiCookie</title><p id='mc'>ok</p>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "mc_one=alpha; Path=/; SameSite=Lax")
                self.send_header("Set-Cookie", "mc_two=beta; Path=/; SameSite=Lax")
                self.send_header("X-Multi", "v1")
                self.send_header("X-Multi", "v2")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/echo-headers":
                ref = self.headers.get("Referer") or ""
                ck = self.headers.get("Cookie") or ""
                body = (
                    "<!doctype html><title>Echo</title>"
                    f"<div id='ref'>{ref}</div><div id='ck'>{ck}</div>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Audit</title></head>"
                "<body>"
                "<svg xmlns='http://www.w3.org/2000/svg' id='vec' width='40' height='20'>"
                "<text x='0' y='15'>svg-label</text></svg>"
                "<input id='inp' type='text' value='initial-val' />"
                "<div id='box'>box-text</div>"
                "<a id='frag-link' href='/frag#section-42'>frag</a>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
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
        yield f"http://127.0.0.1:{port}", recorded
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_p0_p1_dual_engine_core_fixes(
    audit_server: Tuple[str, Dict[str, List[Dict[str, str]]]],
    backend: str,
    firefox_binary,
) -> None:
    base_url, recorded = audit_server
    binary_path = firefox_binary if backend == "firefox" else None

    with InvisiblePlaywright(
        seed=42,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=binary_path,
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.goto(f"{base_url}/main", wait_until="load")

            # P0-1: page.local_storage.* & page.session_storage.*
            page.local_storage.clear()
            page.local_storage.set_item("k_local", "v_local")
            assert page.local_storage.get_item("k_local") == "v_local"
            assert page.local_storage.get_item("missing_key") is None
            assert {"name": "k_local", "value": "v_local"} in page.local_storage.items()
            page.local_storage.remove_item("k_local")
            assert page.local_storage.get_item("k_local") is None

            page.session_storage.clear()
            page.session_storage.set_item("k_sess", "v_sess")
            assert page.session_storage.get_item("k_sess") == "v_sess"
            assert {"name": "k_sess", "value": "v_sess"} in page.session_storage.items()
            page.session_storage.clear()
            assert page.session_storage.items() == []

            # P0-4: locator.all_inner_texts() on <svg> does not fail ValidationError
            svg_texts = page.locator("svg#vec").all_inner_texts()
            assert svg_texts == [""]

            # P1-1: ElementHandle.get_property("value") / get_property("tagName") / json_value()
            inp = page.locator("#inp").element_handle()
            assert inp is not None
            try:
                assert inp.get_property("value").json_value() == "initial-val"
                assert inp.get_property("tagName").json_value() == "INPUT"
                props = inp.get_properties()
                assert isinstance(props, dict)
            finally:
                inp.dispose()

            # P1-12: expect(loc).to_have_js_property on an expando property (Firefox + Chromium)
            page.evaluate(
                "() => { const b = document.querySelector('#box');"
                " b.myExpando = 'hello-expando';"
                " b.nestedInfo = { count: 42 }; }"
            )
            expect(page.locator("#box")).to_have_js_property("myExpando", "hello-expando")
            expect(page.locator("#box")).to_have_js_property("nestedInfo.count", 42)
            expect(page.locator("#box")).not_to_have_js_property("myExpando", "wrong")

            # P1-3: page.goto(url, referer=...) delivers exact Referer header to server
            expected_ref = f"{base_url}/origin-page"
            page.goto(f"{base_url}/echo-headers", referer=expected_ref, wait_until="load")
            assert page.locator("#ref").inner_text() == expected_ref
            assert any(
                r["path"] == "/echo-headers" and r["referer"] == expected_ref
                for r in recorded["requests"]
            )

            # P1-6: Multi-value Set-Cookie headers stay split into separate entries
            resp_mc = page.goto(f"{base_url}/multi-cookie", wait_until="load")
            assert resp_mc is not None
            set_cookie_values = [
                h["value"]
                for h in resp_mc.headers_array()
                if h["name"].lower() == "set-cookie"
            ]
            assert any("mc_one=alpha" in v for v in set_cookie_values), set_cookie_values
            assert any("mc_two=beta" in v for v in set_cookie_values), set_cookie_values
            assert len(set_cookie_values) >= 2, set_cookie_values
            x_multi_values = [
                h["value"]
                for h in resp_mc.headers_array()
                if h["name"].lower() == "x-multi"
            ]
            if backend == "chromium":
                assert x_multi_values == ["v1", "v2"], x_multi_values
            else:
                assert x_multi_values in (["v1", "v2"], ["v1, v2"]), x_multi_values

            # P1-2: context.clear_cookies(name=re.compile(...)) selectively deletes ONLY matching cookies
            cookies_before = {c["name"]: c for c in ctx.cookies()}
            assert "mc_one" in cookies_before and "mc_two" in cookies_before
            ctx.clear_cookies(name=re.compile(r"^mc_two$"))
            cookies_after = {c["name"]: c for c in ctx.cookies()}
            assert "mc_one" in cookies_after and "mc_two" not in cookies_after
            ctx.add_cookies([cookies_before["mc_two"]])
            cookies_restored = {c["name"]: c for c in ctx.cookies()}
            assert "mc_one" in cookies_restored and "mc_two" in cookies_restored

            # P0-5 & P1-7: new_context(storage_state=...) + cookies() -> add_cookies() session cookie round-trip
            state = ctx.storage_state()
            assert any(c["name"] == "mc_one" and c["expires"] == -1 for c in state["cookies"])

            ctx_from_state = browser.new_context(
                storage_state={"cookies": state["cookies"], "origins": []}
            )
            try:
                page_s = ctx_from_state.new_page()
                page_s.goto(f"{base_url}/echo-headers", wait_until="load")
                echoed_ck = page_s.locator("#ck").inner_text()
                assert "mc_one=alpha" in echoed_ck
                assert "mc_two=beta" in echoed_ck
            finally:
                ctx_from_state.close()

            ctx_roundtrip = browser.new_context()
            try:
                ctx_roundtrip.add_cookies(ctx.cookies())
                rt_names = {c["name"]: c["value"] for c in ctx_roundtrip.cookies()}
                assert rt_names.get("mc_one") == "alpha"
                assert rt_names.get("mc_two") == "beta"
            finally:
                ctx_roundtrip.close()

            # P1-10: Page.frameNavigated preserves #fragment
            page.goto(f"{base_url}/frag#section-42", wait_until="load")
            assert page.url == f"{base_url}/frag#section-42"

            # P1-11: route.fulfill(status=404) produces status_text == "Not Found"
            page.route(
                "**/missing-item",
                lambda route: route.fulfill(status=404, body="nope", content_type="text/plain"),
            )
            resp_404 = page.goto(f"{base_url}/missing-item", wait_until="load")
            assert resp_404 is not None
            assert resp_404.status == 404
            assert resp_404.status_text == "Not Found"
            page.unroute("**/missing-item")

            # P1-9: emulate_media(color_scheme="dark") -> emulate_media(color_scheme="null") reset + contrast
            page.goto(f"{base_url}/main", wait_until="load")
            page.emulate_media(color_scheme="dark")
            assert page.evaluate("() => matchMedia('(prefers-color-scheme: dark)').matches") is True
            page.emulate_media(color_scheme="light")
            assert page.evaluate("() => matchMedia('(prefers-color-scheme: light)').matches") is True
            page.emulate_media(color_scheme="dark")
            assert page.evaluate("() => matchMedia('(prefers-color-scheme: dark)').matches") is True
            page.emulate_media(color_scheme="null")
            assert page.evaluate("() => matchMedia('(prefers-color-scheme: dark)').matches") is False

            if backend == "chromium":
                page.emulate_media(contrast="more")
                assert page.evaluate("() => matchMedia('(prefers-contrast: more)').matches") is True
                page.emulate_media(contrast="null")
                assert page.evaluate("() => matchMedia('(prefers-contrast: more)').matches") is False
        finally:
            ctx.close()


def test_p1_chromium_permissions_and_geolocation_clear(
    audit_server: Tuple[str, Dict[str, List[Dict[str, str]]]],
) -> None:
    base_url, _recorded = audit_server

    with InvisiblePlaywright(
        seed=42,
        backend="chromium",
        headless=True,
        humanize=False,
    ) as browser:
        ctx = browser.new_context()
        try:
            # P1-4: Chromium accepts standard Playwright/CDP permissions such as clipboard-read.
            ctx.grant_permissions(["clipboard-read", "geolocation"], origin=base_url)
            page = ctx.new_page()
            page.goto(f"{base_url}/main", wait_until="load")
            perm_state = page.evaluate(
                "async () => (await navigator.permissions.query({name: 'clipboard-read'})).state"
            )
            assert perm_state == "granted"

            # P1-8: set_geolocation with explicit accuracy=None works, and set_geolocation(None) clears override.
            ctx.set_geolocation({"latitude": 37.7749, "longitude": -122.4194, "accuracy": None})
            pos1 = page.evaluate(
                "() => new Promise((resolve, reject) => "
                "navigator.geolocation.getCurrentPosition("
                "p => resolve({lat: p.coords.latitude, lon: p.coords.longitude}), "
                "e => reject(new Error(e.message)), {maximumAge: 0}))"
            )
            assert abs(pos1["lat"] - 37.7749) < 0.001
            assert abs(pos1["lon"] - (-122.4194)) < 0.001

            ctx.set_geolocation(None)
            after_clear = page.evaluate(
                "() => new Promise(resolve => "
                "navigator.geolocation.getCurrentPosition("
                "p => resolve({ok: true, lat: p.coords.latitude, lon: p.coords.longitude}), "
                "e => resolve({ok: false, code: e.code}), {maximumAge: 0, timeout: 1000}))"
            )
            assert after_clear["ok"] is False, (
                f"geolocation override was not cleared after set_geolocation(None): {after_clear}"
            )
        finally:
            ctx.close()
