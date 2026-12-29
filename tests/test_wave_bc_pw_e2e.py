"""Dual-engine E2E tests for Slices S8d, S11, S12, and S13 in invisible_playwright.

All waits use explicit conditions with >= 30s deadlines (zero sleeps, zero
short timeouts, zero external network requests).
"""
from __future__ import annotations

import json
import contextlib
import http.server
import threading
from pathlib import Path
from typing import Any, Dict

import pytest

from invisible_core import (
    PERSONA_FILENAME,
    SessionGeo,
    SessionLocale,
    write_persona_file,
)
from invisible_playwright import InvisiblePlaywright, _session
from invisible_playwright._pw._impl._errors import Error as PlaywrightError

from _servers import LocalServer

pytestmark = pytest.mark.e2e


class _WaveBCHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/drift":
            body = b"<!doctype html><p>drift</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/popup-opener":
            body = (
                b"<!doctype html>"
                b"<a id='dl' target='_blank' href='/attachment'>download</a>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/attachment":
            body = b"attachment payload\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="wavebc.bin"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


@contextlib.contextmanager
def _local_site():
    srv = LocalServer(("127.0.0.1", 0), _WaveBCHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=30.0)


NYC = _session.EgressGeo(
    country="US", timezone="America/New_York", latitude=40.7128, longitude=-74.0060
)
LONDON = _session.EgressGeo(
    country="GB", timezone="Europe/London", latitude=51.5074, longitude=-0.1278
)


def _engine_kwargs(backend: str, firefox_binary: str) -> Dict[str, Any]:
    if backend == "firefox":
        return {"backend": "firefox", "binary_path": firefox_binary}
    from invisible_playwright._cdp.engine import resolve_chromium_executable

    try:
        chrome = resolve_chromium_executable(None)
    except Exception as exc:
        pytest.skip(f"cached Chromium binary unavailable: {exc}")
    return {"backend": "chromium", "binary_path": str(chrome)}


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_e2e_launch_viewport_and_validations_and_importmap_refusal(
    backend: str, firefox_binary: str
) -> None:
    """Verify S12 launch viewport, post-launch validations, selectors.register refusal, and S11 importmap refusal."""
    kw = _engine_kwargs(backend, firefox_binary)
    session = InvisiblePlaywright(
        seed=42,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
        viewport={"width": 1024, "height": 700},
        **kw,
    )
    with session as browser:
        ctx = browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(30_000)
        page.set_content("<!doctype html><p id='p'>hello</p>")

        # 1. Explicit launch viewport= is honoured on both engines.
        dims = page.evaluate("({w: window.innerWidth, h: window.innerHeight})")
        assert dims == {"w": 1024, "h": 700}

        # 2. Non-Windows timezone refused on both engines.
        with pytest.raises(PlaywrightError):
            browser.new_context(timezone_id="Etc/GMT+5")

        # 3. selectors.register() refused in-process on both engines.
        assert session._pw is not None
        with pytest.raises(PlaywrightError, match="selectors.register"):
            session._pw.selectors.register("tag", "({query() {}, queryAll() {}})")

        # 4. S11 add_script_tag(type="importmap") refused on both engines; normal tags work.
        with pytest.raises(PlaywrightError, match="importmap"):
            page.add_script_tag(type="importmap", content='{"imports":{}}')
        with pytest.raises(PlaywrightError, match="importmap"):
            page.add_script_tag(type="ImportMap", url="data:application/json,%7B%7D")

        handle = page.add_script_tag(content="window.__waveBC = 123;")
        assert handle.evaluate("el => el.tagName") == "SCRIPT"
        assert page.evaluate("window.__waveBC") == 123

        page.add_style_tag(content="#p { color: rgb(10, 20, 30); }")
        assert (
            page.eval_on_selector("#p", "el => getComputedStyle(el).color")
            == "rgb(10, 20, 30)"
        )

        # 5. Firefox persona screen & viewport constraints enforced post-launch.
        if backend == "firefox":
            usable_w, usable_h = session._profile.screen.viewport
            assert usable_w >= 1024 and usable_h >= 700
            with pytest.raises(PlaywrightError, match="exceeds the usable viewport"):
                browser.new_context(viewport={"width": usable_w + 1, "height": 600})
            with pytest.raises(PlaywrightError, match="exceeds the usable viewport"):
                page.set_viewport_size({"width": 800, "height": usable_h + 1})
            with pytest.raises(PlaywrightError, match="does not match"):
                browser.new_context(screen={"width": 800, "height": 600})
            with pytest.raises(PlaywrightError, match="does not match"):
                browser.new_context(
                    no_viewport=True, screen={"width": 800, "height": 600}
                )
        ctx.close()


def test_e2e_zero_touch_refuses_has_touch_and_tap_while_touch_pin_allows(
    firefox_binary: str,
) -> None:
    """Verify S12 0-touch refusal for has_touch=True and all tap() entry points, plus touchscreen pin parity."""
    html = (
        "<!doctype html><button id='btn' type='button'>tap me</button>"
        "<script>"
        "window.clicks = 0; window.taps = 0;"
        "const b = document.getElementById('btn');"
        "b.addEventListener('click', () => { window.clicks++; });"
        "b.addEventListener('touchstart', () => { window.taps++; });"
        "</script>"
    )
    # 1. Default 0-touch persona (seed=42 has max_touch_points == 0).
    with InvisiblePlaywright(
        seed=42,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        with pytest.raises(PlaywrightError, match="max_touch_points == 0"):
            browser.new_context(has_touch=True)

        ctx = browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(30_000)
        page.set_content(html)

        with pytest.raises(PlaywrightError, match=r"max_touch_points == 0.*click\(\)"):
            page.tap("#btn")
        btn = page.query_selector("#btn")
        assert btn is not None
        with pytest.raises(PlaywrightError, match=r"max_touch_points == 0.*click\(\)"):
            btn.tap()
        with pytest.raises(PlaywrightError, match=r"max_touch_points == 0.*click\(\)"):
            page.touchscreen.tap(10, 10)

        page.click("#btn")
        assert page.evaluate("window.clicks") == 1
        assert page.evaluate("window.taps") == 0
        ctx.close()

    # 2. Touchscreen-pinned persona allows has_touch=True and tap().
    with InvisiblePlaywright(
        seed=42,
        pin={"hardware.max_touch_points": 10},
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context(has_touch=True)
        page = ctx.new_page()
        page.set_default_timeout(30_000)
        page.set_content(html)
        assert page.evaluate("navigator.maxTouchPoints") == 10
        try:
            page.tap("#btn")
            assert page.evaluate("window.taps") >= 1
        except PlaywrightError as exc:
            # S12 gate must NOT block touch-pinned personas; older Gecko 162 build lacks windowUtils.sendTouchEvent.
            assert "max_touch_points == 0" not in str(exc)
            assert "sendTouchEvent" in str(exc)
        ctx.close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_e2e_smooth_egress_drift_follow_live_and_new_contexts(
    backend: str, firefox_binary: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify S8d smooth drift-following pushes TZ + geo to live inheriting contexts and future contexts."""
    kw = _engine_kwargs(backend, firefox_binary)
    geo_map = {"198.51.100.1": NYC, "198.51.100.2": LONDON}
    probe_state: Dict[str, Any] = {"ip": "198.51.100.1", "fail": False}

    def fake_prepare_geo(*_args, **_kwargs) -> SessionGeo:
        return SessionGeo(
            timezone="America/New_York",
            egress_ip="198.51.100.1",
            latitude=40.7128,
            longitude=-74.0060,
            locale=SessionLocale.of("en-US"),
            accuracy=2500.0,
        )

    def fake_discover(*_args, **_kwargs) -> str:
        if probe_state["fail"]:
            raise RuntimeError("transient probe failure")
        return probe_state["ip"]

    from invisible_core import _geo as core_geo
    import invisible_playwright.launcher as launcher_mod

    monkeypatch.setattr(launcher_mod, "prepare_session_geo", fake_prepare_geo)
    monkeypatch.setattr(core_geo, "discover_egress_ip", fake_discover)
    monkeypatch.setattr(_session, "lookup_egress_geo", lambda ip: geo_map.get(ip))

    # Local server so pages load over loopback (bypassing proxy cleanly).
    with _local_site() as port:
        drift_url = f"http://127.0.0.1:{port}/drift"
        proxy = {
            "server": f"http://127.0.0.1:{port}",
            "bypass": "127.0.0.1,localhost",
        }
        session = InvisiblePlaywright(
            seed=42,
            headless=True,
            humanize=False,
            proxy=proxy,
            egress_drift="follow",
            locale="en-US",
            **kw,
        )
        with session as browser:
            ctx_inherit = browser.new_context(permissions=["geolocation"])
            page_inherit = ctx_inherit.new_page()
            page_inherit.set_default_timeout(30_000)
            page_inherit.goto(drift_url, timeout=30_000)
            assert (
                page_inherit.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
                == "America/New_York"
            )

            ctx_explicit = browser.new_context(timezone_id="Asia/Tokyo")
            page_explicit = ctx_explicit.new_page()
            page_explicit.set_default_timeout(30_000)
            page_explicit.goto(drift_url, timeout=30_000)
            assert (
                page_explicit.evaluate(
                    "Intl.DateTimeFormat().resolvedOptions().timeZone"
                )
                == "Asia/Tokyo"
            )

            # Shift proxy egress to London -> smooth follow updates live inheriting context!
            probe_state["ip"] = "198.51.100.2"
            session._ultimo_controllo_uscita = float("-inf")
            session._assert_uscita_invariata()

            assert session._timezone == "Europe/London"
            assert session._geolocation is not None
            # Live geolocation override applies immediately on the open page (both engines!).
            live_coords = page_inherit.evaluate(
                "() => new Promise((res, rej) => navigator.geolocation.getCurrentPosition("
                "p => res({lat: p.coords.latitude, lon: p.coords.longitude}), e => rej(e.message)))"
            )
            assert abs(live_coords["lat"] - LONDON.latitude) < 0.2
            assert abs(live_coords["lon"] - LONDON.longitude) < 0.2

            # Live timezone override applies immediately on Chromium, and on next realm/reload/new tab in Firefox!
            if backend == "chromium":
                assert (
                    page_inherit.evaluate(
                        "Intl.DateTimeFormat().resolvedOptions().timeZone"
                    )
                    == "Europe/London"
                )
            page_inherit.reload(timeout=30_000)
            assert (
                page_inherit.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
                == "Europe/London"
            )
            page_inherit_2 = ctx_inherit.new_page()
            page_inherit_2.set_default_timeout(30_000)
            page_inherit_2.goto(drift_url, timeout=30_000)
            assert (
                page_inherit_2.evaluate(
                    "Intl.DateTimeFormat().resolvedOptions().timeZone"
                )
                == "Europe/London"
            )
            page_inherit_2.close()
            # Explicit-timezone context keeps its override untouched.
            page_explicit.reload(timeout=30_000)
            assert (
                page_explicit.evaluate(
                    "Intl.DateTimeFormat().resolvedOptions().timeZone"
                )
                == "Asia/Tokyo"
            )

            # Subsequent new_context() dynamically inherits the new London timezone!
            ctx_after = browser.new_context()
            page_after = ctx_after.new_page()
            page_after.set_default_timeout(30_000)
            page_after.goto(drift_url, timeout=30_000)
            assert (
                page_after.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
                == "Europe/London"
            )

            # 3+ consecutive unmeasurable probes under "follow" do NOT terminate session.
            probe_state["fail"] = True
            for _ in range(4):
                session._ultimo_controllo_uscita = float("-inf")
                session._assert_uscita_invariata()
            assert session._timezone == "Europe/London"
            assert (
                page_after.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
                == "Europe/London"
            )

            ctx_after.close()
            ctx_explicit.close()
            ctx_inherit.close()


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_e2e_persistent_profile_persona_file_hot_reload_and_clean_shutdown(
    backend: str, firefox_binary: str, tmp_path: Path
) -> None:
    """Verify S13 persona file creation, live keyboard_layout hot-reload, and zero leaked watcher threads."""
    kw = _engine_kwargs(backend, firefox_binary)
    profile_dir = tmp_path / f"persona-{backend}"

    session = InvisiblePlaywright(
        seed=42,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
        profile_dir=profile_dir,
        **kw,
    )
    reloaded = threading.Event()
    with session as context:
        persona_path = profile_dir / PERSONA_FILENAME
        assert persona_path.exists()
        initial = json.loads(persona_path.read_text(encoding="utf-8"))
        assert initial["timezone"] == "America/New_York"
        assert initial["seed"] == 42

        page = context.new_page()
        page.set_default_timeout(30_000)
        page.set_content("<!doctype html><input id='in'>")

        dispatcher = session._live_browser_dispatcher()
        assert dispatcher is not None
        prev_cb = dispatcher._persona_on_change

        def _notify(patch: Any) -> None:
            if prev_cb is not None:
                prev_cb(patch)
            reloaded.set()

        dispatcher.set_on_persona_change(_notify)

        # Hot-reload keyboard_layout to German QWERTZ AND timezone to Europe/Berlin on BOTH engines!
        updated = dict(initial)
        updated["keyboard_layout"] = "0407:00000407"
        updated["timezone"] = "Europe/Berlin"
        write_persona_file(profile_dir, updated)

        assert reloaded.wait(timeout=30.0), "persona watcher did not reload update"
        assert dispatcher.layout == "0407:00000407"
        assert (
            page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
            == "Europe/Berlin"
        )

    leftover = [
        t
        for t in threading.enumerate()
        if t.name == "invpw-persona-watch" and t.is_alive()
    ]
    assert leftover == [], f"leaked persona watcher threads after close: {leftover}"


def test_e2e_popup_detached_before_ready_reports_empty_url(firefox_binary: str) -> None:
    """Verify S12 popup detached before Page.ready with no commit reports popup.url == ''."""
    with _local_site() as port:
        with InvisiblePlaywright(
            seed=42,
            binary_path=firefox_binary,
            headless=True,
            humanize=False,
            timezone="America/New_York",
            locale="en-US",
        ) as browser:
            ctx = browser.new_context(accept_downloads=True)
            page = ctx.new_page()
            page.set_default_timeout(30_000)
            page.goto(f"http://127.0.0.1:{port}/popup-opener", timeout=30_000)
            with page.expect_popup(timeout=30_000) as popup_info:
                page.click("#dl")
            popup = popup_info.value
            assert popup.url == ""
            ctx.close()
