"""Dual-engine E2E tests for Track 1 / Slice S5 (Firefox + Chromium).

Verifies all seven Slice S5 capabilities on both engines under PW_CHECK_PROTOCOL=1
with zero clock sleeps, zero sub-30s positive timeouts, and zero absolute timing
bounds:
1. Clicking a button whose `onclick="window.close()"` raises `TargetClosedError`
   promptly without a 5 s input-handled timeout;
2. `humanize=True` clicking an offscreen button (`y=2400px`) scrolls it into view
   first, emits intermediate pointer moves, and lands off geometric centre;
3. Clicking a button clipped inside an `overflow: auto` scroll panel (`height: 100px`,
   button at `margin-top: 300px`, window coords still inside the main viewport)
   scrolls the panel and clicks cleanly (both `humanize=False` and `humanize=True`);
4. `position={"x": 5, "y": 5}` on an element with `border: 20px solid; padding: 15px`
   lands at `(borderBox.left + 25, borderBox.top + 25)` while `bounding_box()` stays
   the border box (both `humanize=False` and `humanize=True`);
5. `drag_and_drop` with `source_position`/`target_position`, inside a child `<iframe>`,
   and with `humanize=True` on a fresh page;
6. `mouse.wheel` with `humanize=True` emits whole notches `>= 1` summing exactly to
   the requested deltas (`(0, 120)`, `(0, 480)`, `(3, 300)`);
7. Launching the browser with a read-only `$HOME` (`chmod 0o555`) succeeds cleanly.
"""
from __future__ import annotations

import http.server
import os
import pathlib
import socketserver
import sys
import threading
import time
from typing import Iterator

import pytest

from invisible_playwright import InvisiblePlaywright
from invisible_playwright._cdp.engine import resolve_chromium_executable
from invisible_playwright._pw._impl._errors import TargetClosedError

pytestmark = pytest.mark.e2e


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _S5Server:
    """Local test server hosting all Slice S5 fixture pages."""

    def __init__(self) -> None:
        self._srv = _ThreadedHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.origin = f"http://127.0.0.1:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    @staticmethod
    def _make_handler() -> type[http.server.BaseHTTPRequestHandler]:
        routes = {
            "/opener": (
                "<!doctype html><html><body style='margin:0'>"
                "<button id='open' style='width:140px;height:50px'>Open</button>"
                "<script>"
                "document.getElementById('open').onclick = () => window.open('/popup');"
                "</script></body></html>"
            ),
            "/popup": (
                "<!doctype html><html><body style='margin:20px'>"
                "<button id='ping' style='width:120px;height:40px' "
                "onclick='window.__pings=(window.__pings||0)+1'>Ping</button>"
                "<button id='close' style='width:120px;height:40px;margin-left:16px' "
                "onclick='window.close()'>Close</button>"
                "</body></html>"
            ),
            "/offscreen": (
                "<!doctype html><html><body style='margin:0;height:3400px;position:relative'>"
                "<button id='far' style='position:absolute;left:120px;top:2400px;"
                "width:180px;height:60px'>Far Button</button>"
                "<script>"
                "window.__moves = [];"
                "window.__coalesced = 0;"
                "window.__click = null;"
                "document.addEventListener('mousemove', e => {"
                "  window.__moves.push([e.clientX, e.clientY]);"
                "});"
                "document.addEventListener('pointermove', e => {"
                "  const list = typeof e.getCoalescedEvents === 'function' ? e.getCoalescedEvents() : [];"
                "  window.__coalesced += (list && list.length) ? list.length : 1;"
                "});"
                "document.getElementById('far').addEventListener('click', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__click = {x: e.clientX, y: e.clientY, left: r.left, top: r.top, width: r.width, height: r.height};"
                "});"
                "</script></body></html>"
            ),
            "/scroll-panel": (
                "<!doctype html><html><body style='margin:20px'>"
                "<div id='panel' style='width:320px;height:100px;overflow:auto;border:2px solid #222'>"
                "  <div style='height:300px'>Spacer</div>"
                "  <button id='hidden-btn' style='width:150px;height:40px;margin-bottom:80px'>Panel Button</button>"
                "</div>"
                "<script>"
                "window.__clicked = false;"
                "document.getElementById('hidden-btn').addEventListener('click', () => { window.__clicked = true; });"
                "</script></body></html>"
            ),
            "/padding-box": (
                "<!doctype html><html><body style='margin:0'>"
                "<div id='target' style='margin:40px;width:100px;height:60px;"
                "border:20px solid #111;padding:15px;box-sizing:content-box;background:#ddd'>Box</div>"
                "<script>"
                "window.__clicks = [];"
                "document.getElementById('target').addEventListener('click', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__clicks.push({x: e.clientX, y: e.clientY, left: r.left, top: r.top, width: r.width, height: r.height});"
                "});"
                "</script></body></html>"
            ),
            "/drag": (
                "<!doctype html><html><body style='margin:0'>"
                "<div id='src' style='position:absolute;left:60px;top:60px;width:100px;height:60px;"
                "border:15px solid #222;padding:10px;box-sizing:content-box;background:#aaf'>SRC</div>"
                "<div id='dst' style='position:absolute;left:420px;top:240px;width:100px;height:60px;"
                "border:15px solid #222;padding:10px;box-sizing:content-box;background:#afa'>DST</div>"
                "<iframe id='child' src='/drag-child' "
                "style='position:absolute;left:60px;top:380px;width:540px;height:220px;border:4px solid #444'></iframe>"
                "<script>"
                "window.__events = [];"
                "document.addEventListener('mousemove', e => window.__events.push(['move', e.clientX, e.clientY, e.buttons]));"
                "document.getElementById('src').addEventListener('mousedown', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__events.push(['down', e.clientX, e.clientY, r.left, r.top, r.width, r.height]);"
                "});"
                "document.getElementById('dst').addEventListener('mouseup', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__events.push(['up', e.clientX, e.clientY, r.left, r.top, r.width, r.height]);"
                "});"
                "</script></body></html>"
            ),
            "/drag-child": (
                "<!doctype html><html><body style='margin:0'>"
                "<div id='csrc' style='position:absolute;left:20px;top:20px;width:100px;height:50px;"
                "border:10px solid #333;padding:8px;box-sizing:content-box;background:#fca'>CSRC</div>"
                "<div id='cdst' style='position:absolute;left:280px;top:80px;width:100px;height:50px;"
                "border:10px solid #333;padding:8px;box-sizing:content-box;background:#acf'>CDST</div>"
                "<script>"
                "window.__events = [];"
                "document.addEventListener('mousemove', e => window.__events.push(['move', e.clientX, e.clientY, e.buttons]));"
                "document.getElementById('csrc').addEventListener('mousedown', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__events.push(['down', e.clientX, e.clientY, r.left, r.top, r.width, r.height]);"
                "});"
                "document.getElementById('cdst').addEventListener('mouseup', e => {"
                "  const r = e.currentTarget.getBoundingClientRect();"
                "  window.__events.push(['up', e.clientX, e.clientY, r.left, r.top, r.width, r.height]);"
                "});"
                "</script></body></html>"
            ),
            "/wheel": (
                "<!doctype html><html><body style='margin:0;width:4000px;height:4000px'>"
                "<div id='area' style='width:4000px;height:4000px'>scroll</div>"
                "<script>"
                "window.__wheels = [];"
                "window.addEventListener('wheel', e => {"
                "  window.__wheels.push([e.deltaX, e.deltaY]);"
                "}, {passive: false});"
                "</script></body></html>"
            ),
            "/simple": (
                "<!doctype html><html><body>"
                "<button id='ok' onclick='window.__ok=true'>OK</button>"
                "</body></html>"
            ),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                text = routes.get(path)
                if text is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return _Handler

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture(scope="module")
def s5_server() -> Iterator[_S5Server]:
    srv = _S5Server()
    try:
        yield srv
    finally:
        srv.close()


def _binary_for(backend: str, firefox_binary: str) -> str:
    if backend == "firefox":
        return firefox_binary
    return str(resolve_chromium_executable(None))


# ── 1. Click running window.close() fails immediately with TargetClosedError ──

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s5_click_running_window_close_raises_target_closed_promptly(
    s5_server: _S5Server, backend: str, firefox_binary: str,
) -> None:
    with InvisiblePlaywright(
        seed=501,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.goto(f"{s5_server.origin}/opener", wait_until="load")

            t_control = time.monotonic()
            with ctx.expect_page() as info:
                page.click("#open")
            popup = info.value
            popup.wait_for_load_state("load")
            popup.click("#ping")
            control_s = max(time.monotonic() - t_control, 0.05)
            assert popup.evaluate("() => window.__pings") == 1

            t_close = time.monotonic()
            with pytest.raises(TargetClosedError) as exc_info:
                popup.click("#close")
            close_s = time.monotonic() - t_close

            msg = str(exc_info.value)
            assert "did not handle mouse event" not in msg, msg
            assert "within 5 s" not in msg, msg
            assert popup.is_closed()
            # Relative bound scales with runner load while still catching any 5 s stall.
            assert close_s <= control_s * 6.0, (close_s, control_s)
        finally:
            ctx.close()


# ── 2. humanize=True offscreen click scrolls first, moves, lands off-centre ───

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s5_humanize_offscreen_click_scrolls_first_and_lands_off_centre(
    s5_server: _S5Server, backend: str, firefox_binary: str,
) -> None:
    with InvisiblePlaywright(
        seed=502,
        backend=backend,
        headless=True,
        humanize=True,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/offscreen", wait_until="load")
        assert page.evaluate("() => window.scrollY") == 0

        # Place the pointer in the far corner first so the humanized approach
        # always crosses a wide span of the viewport after scrolling #far in.
        vp = page.evaluate("() => [window.innerWidth, window.innerHeight]")
        page.mouse.move(max(20, vp[0] - 40), max(20, vp[1] - 40))
        page.evaluate("() => { window.__moves = []; window.__coalesced = 0; }")

        page.click("#far")
        scroll_y = page.evaluate("() => window.scrollY")
        moves = page.evaluate("() => window.__moves")
        coalesced = page.evaluate("() => window.__coalesced")
        click = page.evaluate("() => window.__click")

        assert scroll_y > 1500, f"expected page scrolled to far button, got scrollY={scroll_y}"
        assert len(moves) >= 2, f"expected multiple mousemove frames, got {len(moves)}"
        assert max(len(moves), coalesced) > 3, (
            f"expected intermediate humanized pointer moves, got mousemoves={len(moves)} coalesced={coalesced}"
        )
        assert click is not None
        assert click["left"] <= click["x"] <= click["left"] + click["width"]
        assert click["top"] <= click["y"] <= click["top"] + click["height"]
        centre_x = click["left"] + click["width"] / 2.0
        centre_y = click["top"] + click["height"] / 2.0
        assert (abs(click["x"] - centre_x) > 0.5) or (abs(click["y"] - centre_y) > 0.5), (
            f"humanized offscreen click landed on exact geometric centre: {click}"
        )


# ── 3. Clicking a button inside an overflow: auto scroll panel ───────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
@pytest.mark.parametrize("humanize", [False, True])
def test_s5_click_button_inside_overflow_scroll_panel(
    s5_server: _S5Server, backend: str, humanize: bool, firefox_binary: str,
) -> None:
    with InvisiblePlaywright(
        seed=503,
        backend=backend,
        headless=True,
        humanize=humanize,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/scroll-panel", wait_until="load")
        # Confirm preconditions: button's window Y is inside the viewport, yet clipped by #panel.
        pre = page.evaluate(
            "() => {"
            "  const p = document.getElementById('panel');"
            "  const b = document.getElementById('hidden-btn').getBoundingClientRect();"
            "  return {scrollTop: p.scrollTop, btnTop: b.top, vh: window.innerHeight};"
            "}"
        )
        assert pre["scrollTop"] == 0
        assert 0 < pre["btnTop"] < pre["vh"], pre

        page.click("#hidden-btn")
        post = page.evaluate(
            "() => ({clicked: window.__clicked, scrollTop: document.getElementById('panel').scrollTop})"
        )
        assert post["clicked"] is True
        assert post["scrollTop"] > 100, post


# ── 4. Padding-box position on bordered element ──────────────────────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
@pytest.mark.parametrize("humanize", [False, True])
def test_s5_padding_box_position_on_bordered_element(
    s5_server: _S5Server, backend: str, humanize: bool, firefox_binary: str,
) -> None:
    with InvisiblePlaywright(
        seed=504,
        backend=backend,
        headless=True,
        humanize=humanize,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/padding-box", wait_until="load")

        # bounding_box() must stay the border box (100 + 2*15 + 2*20 = 170 x 130).
        bb = page.locator("#target").bounding_box()
        assert bb is not None
        assert bb["width"] == pytest.approx(170.0, abs=1.0)
        assert bb["height"] == pytest.approx(130.0, abs=1.0)

        page.click("#target", position={"x": 5, "y": 5})
        clicks = page.evaluate("() => window.__clicks")
        assert len(clicks) == 1
        c = clicks[0]
        # border=20px + position=5px => borderBox.left + 25, borderBox.top + 25.
        assert c["x"] == pytest.approx(c["left"] + 25.0, abs=1.0), c
        assert c["y"] == pytest.approx(c["top"] + 25.0, abs=1.0), c


# ── 5. drag_and_drop positions, child iframe, and humanize=True ──────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s5_drag_and_drop_positions_child_frame_and_humanize(
    s5_server: _S5Server, backend: str, firefox_binary: str,
) -> None:
    # (a) Explicit source_position / target_position on main frame + child iframe drag.
    with InvisiblePlaywright(
        seed=505,
        backend=backend,
        headless=True,
        humanize=False,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/drag", wait_until="load")

        page.drag_and_drop(
            "#src", "#dst",
            source_position={"x": 5, "y": 5},
            target_position={"x": 7, "y": 8},
        )
        events = page.evaluate("() => window.__events")
        downs = [e for e in events if e[0] == "down"]
        ups = [e for e in events if e[0] == "up"]
        assert len(downs) == 1 and len(ups) == 1, events
        # border=15px + position=(5,5) -> (left+20, top+20); target (7,8) -> (left+22, top+23).
        assert downs[0][1] == pytest.approx(downs[0][3] + 20.0, abs=1.0), downs
        assert downs[0][2] == pytest.approx(downs[0][4] + 20.0, abs=1.0), downs
        assert ups[0][1] == pytest.approx(ups[0][3] + 22.0, abs=1.0), ups
        assert ups[0][2] == pytest.approx(ups[0][4] + 23.0, abs=1.0), ups

        # Child iframe drag_to with explicit padding-box positions (border=10px).
        fl = page.frame_locator("#child")
        fl.locator("#csrc").drag_to(
            fl.locator("#cdst"),
            source_position={"x": 4, "y": 6},
            target_position={"x": 9, "y": 5},
        )
        child_frame = page.frame(url=f"{s5_server.origin}/drag-child")
        assert child_frame is not None
        cev = child_frame.evaluate("() => window.__events")
        cdowns = [e for e in cev if e[0] == "down"]
        cups = [e for e in cev if e[0] == "up"]
        assert len(cdowns) == 1 and len(cups) == 1, cev
        assert cdowns[0][1] == pytest.approx(cdowns[0][3] + 14.0, abs=1.0), cdowns
        assert cdowns[0][2] == pytest.approx(cdowns[0][4] + 16.0, abs=1.0), cdowns
        assert cups[0][1] == pytest.approx(cups[0][3] + 19.0, abs=1.0), cups
        assert cups[0][2] == pytest.approx(cups[0][4] + 15.0, abs=1.0), cups

    # (b) humanize=True drag_and_drop on a fresh page: non-(0,0) start + off-centre landings.
    with InvisiblePlaywright(
        seed=515,
        backend=backend,
        headless=True,
        humanize=True,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/drag", wait_until="load")
        page.drag_and_drop("#src", "#dst")
        events = page.evaluate("() => window.__events")
        moves = [e for e in events if e[0] == "move"]
        downs = [e for e in events if e[0] == "down"]
        ups = [e for e in events if e[0] == "up"]
        assert len(moves) > 5, events
        assert (moves[0][1], moves[0][2]) != (0, 0), moves[0]
        assert len(downs) == 1 and len(ups) == 1
        src_cx = downs[0][3] + downs[0][5] / 2.0
        src_cy = downs[0][4] + downs[0][6] / 2.0
        dst_cx = ups[0][3] + ups[0][5] / 2.0
        dst_cy = ups[0][4] + ups[0][6] / 2.0
        assert (abs(downs[0][1] - src_cx) > 0.5) or (abs(downs[0][2] - src_cy) > 0.5), downs
        assert (abs(ups[0][1] - dst_cx) > 0.5) or (abs(ups[0][2] - dst_cy) > 0.5), ups


# ── 6. mouse.wheel with humanize=True emits whole notches >= 1 ───────────────

@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s5_humanize_mouse_wheel_emits_whole_notches_ge_1(
    s5_server: _S5Server, backend: str, firefox_binary: str,
) -> None:
    with InvisiblePlaywright(
        seed=506,
        backend=backend,
        headless=True,
        humanize=True,
        binary_path=_binary_for(backend, firefox_binary),
    ) as browser:
        page = browser.new_page()
        page.goto(f"{s5_server.origin}/wheel", wait_until="load")
        page.mouse.move(300, 300)

        for req_dx, req_dy, expect_multi in [(0, 120, False), (0, 480, True), (3, 300, True)]:
            page.evaluate("() => { window.__wheels = []; }")
            page.mouse.wheel(req_dx, req_dy)
            wheels = page.evaluate("() => window.__wheels")
            assert len(wheels) >= (2 if expect_multi else 1), (req_dx, req_dy, wheels)
            for dx, dy in wheels:
                assert dx == int(dx) and dy == int(dy), f"fractional wheel notch: {(dx, dy)}"
                if dx != 0:
                    assert abs(dx) >= 1, f"sub-1 dx notch: {dx}"
                if dy != 0:
                    assert abs(dy) >= 1, f"sub-1 dy notch: {dy}"
            assert sum(w[0] for w in wheels) == req_dx, (req_dx, wheels)
            assert sum(w[1] for w in wheels) == req_dy, (req_dy, wheels)


# ── 7. Launching browser with read-only $HOME (chmod 0o555) succeeds cleanly ─

@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="requires non-root POSIX permissions")
@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_s5_launch_succeeds_with_read_only_home(
    s5_server: _S5Server,
    backend: str,
    firefox_binary: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary_path = _binary_for(backend, firefox_binary)
    ro_home = tmp_path / f"ro_home_{backend}"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    try:
        monkeypatch.setenv("HOME", str(ro_home))
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.delenv("INVISIBLE_PLAYWRIGHT_CACHE_DIR", raising=False)
        monkeypatch.delenv("INVISIBLE_CHROMIUM_CACHE_DIR", raising=False)

        with InvisiblePlaywright(
            seed=507,
            backend=backend,
            headless=True,
            humanize=False,
            binary_path=binary_path,
        ) as browser:
            page = browser.new_page()
            page.goto(f"{s5_server.origin}/simple", wait_until="load")
            page.click("#ok")
            assert page.evaluate("() => window.__ok") is True
    finally:
        ro_home.chmod(0o755)
