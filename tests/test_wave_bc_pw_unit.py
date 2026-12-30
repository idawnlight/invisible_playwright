"""Comprehensive unit tests for Slices S8d, S11, S12, and S13 in invisible_playwright.

Covers (strictly offline, no real browser):
  - S8d: smooth egress drift-following (`egress_drift="follow"`), `compute_drift_update`,
    dynamic `_default_context_kwargs()`, live context push (inheriting vs explicit),
    `RemoteEndpoint.context_defaults` sync, 3x `USCITA_NON_MISURABILE` tolerance, and
    `ProxyEndpoint` `connectByName` / `port80Connect` pass-through.
  - S12: launch `viewport=` validation & profile constraint, `profile_dir` validation
    (incl. 209-char path & Windows reserved names), post-launch viewport/screen/touch/tap
    refusals, Windows timezone validation, `selectors.register()` in-process & remote
    `selectorEngines` refusal, stale composed prefs refusal, declared viewport fallback
    (no hardcoded 1280x720 when screen is declared), and popup-never-ready `""` URL.
  - S13 + S11: `Keyboard.set_layout`, `<profile_dir>/invisible-persona.json` atomic write,
    `BrowserDispatcher` watcher hot-reload (valid + invalid rollback + zero leftover
    threads), Chromium `CDPBridgeConnection` `Browser.applyLivePersona`, and native
    `Page.addScriptTag` / `Page.addStyleTag` + fallback + `type="importmap"` refusal.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
import time
import types
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest

from invisible_core import (
    COMPOSER_STAMP_PREF,
    CURRENT_COMPOSER_STAMP,
    PERSONA_FILENAME,
    ProxyEndpoint,
    SessionLocale,
    generate_profile,
    initial_persona_snapshot,
    write_persona_file,
)
from invisible_core.juggler import PageActs
from invisible_core.juggler.connection import EventListeners, ProtocolError
from invisible_core.juggler.keyboard import Keyboard
from invisible_core.juggler.lifecycle import Lifecycle

from invisible_playwright import InvisiblePlaywright, _session, launch_server
from invisible_playwright._cdp.bridge import CDPBridgeConnection, _ContextState, _PageSessionState
from invisible_playwright._cdp.dispatcher import ChromiumBrowserTypeDispatcher
from invisible_playwright._juggler import remote as remote_mod
from invisible_playwright._juggler import server as server_mod
from invisible_playwright._juggler.dispatcher import Dispatcher, ProtocolException
from invisible_playwright._juggler.server import (
    COMPOSED_PREF,
    PERSONA_FILE_PREF,
    PERSONA_SNAPSHOT_PREF,
    BrowserContextDispatcher,
    BrowserDispatcher,
    BrowserTypeDispatcher,
    ElementHandleDispatcher,
    FrameDispatcher,
    JugglerServer,
    PageDispatcher,
    _extract_declared_persona_geometry,
    session_for_launch,
    session_persona_config,
    take_session_motion,
)
from invisible_playwright._pw._impl.errors import Error as PlaywrightError
from invisible_playwright._pw._impl.selectors import Selectors
from invisible_playwright.async_api import InvisiblePlaywright as AsyncInvisiblePlaywright

from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit


NYC = _session.EgressGeo(country="US", timezone="America/New_York", latitude=40.7128, longitude=-74.0060)
LONDON = _session.EgressGeo(country="GB", timezone="Europe/London", latitude=51.5074, longitude=-0.1278)
TOKYO = _session.EgressGeo(country="JP", timezone="Asia/Tokyo", latitude=35.6895, longitude=139.6917)
NON_WIN_TZ_GEO = _session.EgressGeo(country="AQ", timezone="Antarctica/Troll", latitude=-72.0114, longitude=2.535)


class _StubConn(EventListeners):
    """In-memory Juggler connection recording every sent command."""

    def __init__(self, *, fail_commands: Optional[Dict[str, Exception]] = None) -> None:
        EventListeners.__init__(self)
        closes_with_the_test(self)
        self.sent: List[tuple[str, Dict[str, Any]]] = []
        self.fail_commands = dict(fail_commands or {})
        self.closed = False
        self._ctx_seq = 0

    def send(self, method: str, params: Optional[Dict[str, Any]] = None, session: Any = None, timeout: Any = 30.0) -> Dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload))
        if method in self.fail_commands:
            raise self.fail_commands[method]
        if method == "Browser.createBrowserContext":
            self._ctx_seq += 1
            return {"browserContextId": f"ctx-{self._ctx_seq}"}
        return {}

    def startup_send(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.send(method, params, timeout=None)

    def close(self, timeout: float = 5.0) -> None:
        self.closed = True


def _make_browser_dispatcher(
    conn: Optional[_StubConn] = None,
    *,
    declared_screen=(1920, 1080),
    declared_usable_viewport=(1920, 947),
    declared_max_touch_points: Optional[int] = 0,
    persona_file: Optional[Path] = None,
    persona_snapshot: Optional[Dict[str, Any]] = None,
    on_persona_change=None,
    browser_name: str = "firefox",
):
    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    c = conn or _StubConn()
    btype = BrowserTypeDispatcher(server)
    browser = BrowserDispatcher(
        server,
        btype,
        c,
        "162.0",
        declared_screen=declared_screen,
        declared_usable_viewport=declared_usable_viewport,
        declared_max_touch_points=declared_max_touch_points,
        persona_file=persona_file,
        persona_snapshot=persona_snapshot,
        on_persona_change=on_persona_change,
        browser_name=browser_name,
    )
    return server, c, browser


# ═══════════════════════════════════════════════════════════════════════════
# 1. S8d — Smooth proxy egress drift-following + proxy capability flags
# ═══════════════════════════════════════════════════════════════════════════

def test_s8d_follow_policy_registered_and_default_stays_city(monkeypatch):
    monkeypatch.delenv(_session.EGRESS_DRIFT_ENV, raising=False)
    assert _session.EGRESS_DRIFT_FOLLOW == "follow"
    assert "follow" in _session.EGRESS_DRIFT_POLICIES
    assert _session.DEFAULT_EGRESS_DRIFT == "city"
    assert _session.resolve_egress_drift("follow") == "follow"
    monkeypatch.setenv(_session.EGRESS_DRIFT_ENV, "follow")
    assert _session.resolve_egress_drift(None) == "follow"
    assert InvisiblePlaywright(seed=1, egress_drift="follow")._egress_drift == "follow"
    assert AsyncInvisiblePlaywright(seed=1, egress_drift="follow")._egress_drift == "follow"


def test_s8d_compute_drift_update_timezone_and_geo_and_explicit_lock(monkeypatch):
    monkeypatch.setattr(
        _session,
        "lookup_egress_geo",
        lambda ip: {
            "198.51.100.2": LONDON,
            "198.51.100.3": NON_WIN_TZ_GEO,
            "198.51.100.4": _session.EgressGeo("IN", "Asia/Calcutta", 22.5726, 88.3639),
        }.get(ip),
    )

    upd = _session.compute_drift_update(
        "198.51.100.2", 42, timezone_explicit=False, locale_explicit=False
    )
    assert upd is not None
    assert upd.ip == "198.51.100.2"
    assert upd.timezone == "Europe/London"
    assert upd.geolocation is not None
    assert abs(upd.geolocation["latitude"] - LONDON.latitude) < 0.2
    assert abs(upd.geolocation["longitude"] - LONDON.longitude) < 0.2
    assert 1000.0 <= upd.geolocation["accuracy"] <= 10000.0

    # Explicit timezone stays locked (timezone=None), geolocation still updates.
    upd_exp = _session.compute_drift_update(
        "198.51.100.2", 42, timezone_explicit=True, locale_explicit=True
    )
    assert upd_exp is not None
    assert upd_exp.timezone is None
    assert upd_exp.geolocation == upd.geolocation

    # Legacy city link canonicalizes to modern Windows-supported IANA name.
    upd_link = _session.compute_drift_update(
        "198.51.100.4", 42, timezone_explicit=False, locale_explicit=False
    )
    assert upd_link is not None
    assert upd_link.timezone == "Asia/Kolkata"

    # Non-Windows zone from GeoIP is dropped safely without crashing.
    upd_non_win = _session.compute_drift_update(
        "198.51.100.3", 42, timezone_explicit=False, locale_explicit=False
    )
    assert upd_non_win is not None
    assert upd_non_win.timezone is None
    assert upd_non_win.geolocation is not None

    # Unresolvable IP returns None.
    assert (
        _session.compute_drift_update(
            "203.0.113.99", 42, timezone_explicit=False, locale_explicit=False
        )
        is None
    )


@pytest.mark.parametrize("is_async", [False, True])
def test_s8d_follow_updates_session_live_contexts_and_remote_defaults(monkeypatch, is_async):
    monkeypatch.setattr(
        _session,
        "lookup_egress_geo",
        lambda ip: {"198.51.100.1": NYC, "198.51.100.2": LONDON}.get(ip),
    )
    from invisible_core import _geo
    monkeypatch.setattr(_geo, "discover_egress_ip", lambda *a, **k: "198.51.100.2")

    server, conn, browser = _make_browser_dispatcher()
    try:
        # Two live contexts: ctx1 inherits session defaults; ctx2 pins its own TZ + geo.
        ctx1_guid = browser.op_new_context({"timezoneId": "America/New_York"})["context"]["guid"]
        ctx2_guid = browser.op_new_context({
            "timezoneId": "Asia/Tokyo",
            "geolocation": {"latitude": 35.68, "longitude": 139.69, "accuracy": 1500.0},
        })["context"]["guid"]
        ctx1 = server.object(ctx1_guid)
        ctx2 = server.object(ctx2_guid)
        ctx1._inherits_session_timezone = True
        ctx1._inherits_session_geolocation = True
        ctx2._inherits_session_timezone = False
        ctx2._inherits_session_geolocation = False

        endpoint = remote_mod.RemoteEndpoint.__new__(remote_mod.RemoteEndpoint)
        endpoint._lock = threading.Lock()
        endpoint.context_defaults = {"timezoneId": "America/New_York", "locale": "en-US"}

        cls = AsyncInvisiblePlaywright if is_async else InvisiblePlaywright
        session = cls(seed=42, proxy={"server": "http://p:8080"}, egress_drift="follow")
        session._timezone = "America/New_York"
        session._locale = SessionLocale.of("en-US")
        session._webrtc_egress_ip = "198.51.100.1"
        session._egress_baseline_geo = NYC
        session._geolocation = {"latitude": 40.71, "longitude": -74.00, "accuracy": 2000.0}
        session._browser_dispatcher = browser
        session._remote_endpoint = endpoint

        conn.sent.clear()
        session._ultimo_controllo_uscita = float("-inf")
        if is_async:
            asyncio.run(session._assert_uscita_invariata())
        else:
            session._assert_uscita_invariata()

        # Session state updated; language stayed stable!
        assert session._webrtc_egress_ip == "198.51.100.2"
        assert session._egress_baseline_geo == LONDON
        assert session._timezone == "Europe/London"
        assert session._locale.primary == "en-US"
        assert session._geolocation is not None
        assert abs(session._geolocation["latitude"] - LONDON.latitude) < 0.2

        # Dynamic context defaults reflect updated timezone & geolocation immediately!
        dyn_defaults = session._default_context_kwargs()
        assert dyn_defaults["timezone_id"] == "Europe/London"
        assert dyn_defaults["geolocation"] == session._geolocation

        # RemoteEndpoint.context_defaults updated too!
        assert endpoint.context_defaults["timezoneId"] == "Europe/London"
        assert endpoint.context_defaults["geolocation"] == session._geolocation
        assert endpoint.context_defaults["locale"] == "en-US"

        # Only ctx1 received Browser.setTimezoneOverride + Browser.setGeolocationOverride!
        tz_cmds = [p for m, p in conn.sent if m == "Browser.setTimezoneOverride"]
        geo_cmds = [p for m, p in conn.sent if m == "Browser.setGeolocationOverride"]
        assert tz_cmds == [{"browserContextId": ctx1.context_id, "timezoneId": "Europe/London"}]
        assert len(geo_cmds) == 1
        assert geo_cmds[0]["browserContextId"] == ctx1.context_id
        assert ctx2.options["timezoneId"] == "Asia/Tokyo"
    finally:
        server.shutdown()


@pytest.mark.parametrize("is_async", [False, True])
def test_s8d_follow_survives_3_consecutive_unmeasurable_probes(monkeypatch, is_async):
    from invisible_core import _geo

    def fail_probe(*_a, **_k):
        raise RuntimeError("proxy unreachable")

    monkeypatch.setattr(_geo, "discover_egress_ip", fail_probe)
    cls = AsyncInvisiblePlaywright if is_async else InvisiblePlaywright
    session = cls(seed=42, proxy={"server": "http://p:8080"}, egress_drift="follow")
    session._timezone = "America/New_York"
    session._geolocation = {"latitude": 40.71, "longitude": -74.00, "accuracy": 2000.0}
    session._webrtc_egress_ip = "198.51.100.1"

    for _ in range(5):
        session._ultimo_controllo_uscita = float("-inf")
        if is_async:
            asyncio.run(session._assert_uscita_invariata())
        else:
            session._assert_uscita_invariata()

    assert session._timezone == "America/New_York"
    assert session._geolocation == {"latitude": 40.71, "longitude": -74.00, "accuracy": 2000.0}
    assert session._uscite_non_misurabili == 5


@pytest.mark.parametrize("is_async", [False, True])
def test_s8d_patch_new_context_defaults_reads_updated_defaults_dynamically(is_async):
    cls = AsyncInvisiblePlaywright if is_async else InvisiblePlaywright
    session = cls(seed=42, egress_drift="follow")
    session._timezone = "America/New_York"
    session._locale = SessionLocale.of("en-US")
    session._geolocation = {"latitude": 40.71, "longitude": -74.0, "accuracy": 2000.0}

    seen_ctx_kwargs: List[Dict[str, Any]] = []
    seen_page_kwargs: List[Dict[str, Any]] = []

    if is_async:
        class _FakeCtx:
            async def new_page(self, **kw):
                return types.SimpleNamespace(context=self)

        class _FakeBrowser:
            _impl_obj = types.SimpleNamespace(_reserve_page_number=lambda: 0)

            async def new_context(self, **kw):
                seen_ctx_kwargs.append(dict(kw))
                return _FakeCtx()

            async def new_page(self, **kw):
                seen_page_kwargs.append(dict(kw))
                return types.SimpleNamespace(context=_FakeCtx())
    else:
        class _FakeCtx:
            def new_page(self, **kw):
                return types.SimpleNamespace(context=self)

        class _FakeBrowser:
            def new_context(self, **kw):
                seen_ctx_kwargs.append(dict(kw))
                return _FakeCtx()

            def new_page(self, **kw):
                seen_page_kwargs.append(dict(kw))
                return types.SimpleNamespace(context=_FakeCtx())

    browser = _FakeBrowser()
    session._patch_new_context_defaults(browser)  # type: ignore[arg-type]

    if is_async:
        asyncio.run(browser.new_context())
        asyncio.run(browser.new_page())
    else:
        browser.new_context()
        browser.new_page()

    assert seen_ctx_kwargs[-1]["timezone_id"] == "America/New_York"
    assert seen_page_kwargs[-1]["timezone_id"] == "America/New_York"

    # Simulate drift update without re-patching browser
    session._timezone = "Europe/London"
    session._geolocation = {"latitude": 51.5, "longitude": -0.12, "accuracy": 3000.0}

    if is_async:
        asyncio.run(browser.new_context())
        asyncio.run(browser.new_page())
    else:
        browser.new_context()
        browser.new_page()

    assert seen_ctx_kwargs[-1]["timezone_id"] == "Europe/London"
    assert seen_ctx_kwargs[-1]["geolocation"]["latitude"] == 51.5
    assert seen_page_kwargs[-1]["timezone_id"] == "Europe/London"
    assert seen_page_kwargs[-1]["geolocation"]["latitude"] == 51.5


def test_s8d_proxy_endpoint_connect_by_name_and_port80_connect_passthrough(monkeypatch):
    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    seen_launch: Dict[str, Any] = {}
    conn = _StubConn()

    def fake_launch(executable, profile_dir, **kwargs):
        seen_launch.update(kwargs)
        return conn

    monkeypatch.setattr(server_mod.juggler, "launch", fake_launch)
    socks_ep = ProxyEndpoint(
        type="socks",
        host="127.0.0.1",
        port=1080,
        username="u",
        password="p",
        bypass=(),
        udp="coherent",
        connect_by_name=True,
    )
    http_ep = ProxyEndpoint(
        type="http",
        host="127.0.0.1",
        port=8080,
        username="",
        password="",
        bypass=(),
        port80_connect=True,
    )
    try:
        ch = BrowserTypeDispatcher(server).op_launch({
            "executablePath": "x",
            "firefoxUserPrefs": {},
            "proxy": socks_ep,
        })
        assert seen_launch["proxy"]["connectByName"] is True
        assert seen_launch["proxy"]["udp"] == "coherent"

        browser = server.object(ch["browser"]["guid"])
        conn.sent.clear()
        browser.op_new_context({"proxy": http_ep, "ignoreHTTPSErrors": True})
        proxy_cmds = [p for m, p in conn.sent if m == "Browser.setContextProxy"]
        assert len(proxy_cmds) == 1
        assert proxy_cmds[0]["port80Connect"] is True
        methods = [m for m, _ in conn.sent]
        assert methods.index("Browser.setIgnoreHTTPSErrors") < methods.index("Browser.setContextProxy")
    finally:
        server.shutdown()


# ═══════════════════════════════════════════════════════════════════════════
# 2. S12 — Launch viewport + strict validations + popup "" URL + stale prefs
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("cls", [InvisiblePlaywright, AsyncInvisiblePlaywright])
def test_s12_launch_viewport_validation_and_profile_constraint(cls):
    assert "viewport" in inspect.signature(launch_server).parameters

    session = cls(seed=42, timezone="America/New_York", viewport={"width": 1600, "height": 900})
    vp_w, vp_h = session._profile.screen.viewport
    assert vp_w >= 1600 and vp_h >= 900
    defaults = session._default_context_kwargs()
    assert defaults["viewport"] == {"width": 1600, "height": 900}
    assert "isDeclaredDefault" not in defaults["viewport"]

    # Without explicit viewport=, declared default mark is preserved.
    plain = cls(seed=42, timezone="America/New_York")
    assert plain._default_context_kwargs()["viewport"].get("isDeclaredDefault") is True

    # Chromium backend also honours launch viewport=.
    chr_session = cls(
        seed=42, backend="chromium", timezone="America/New_York", viewport={"width": 1200, "height": 800}
    )
    assert chr_session._default_context_kwargs()["viewport"] == {"width": 1200, "height": 800}

    for bad in (
        {"width": 0, "height": 600},
        {"width": -100, "height": 600},
        {"width": True, "height": 600},
        {"width": 800},
        "1280x720",
        {"width": 99999, "height": 99999},
    ):
        with pytest.raises(ValueError):
            cls(seed=42, viewport=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("cls", [InvisiblePlaywright, AsyncInvisiblePlaywright])
def test_s12_profile_dir_validation_refuses_bad_and_209_char_paths(cls, tmp_path, monkeypatch):
    import sys
    from invisible_core import _paths

    for bad in ("", "   ", "bad" + chr(0) + "path", "bad\npath"):  # explicit NUL test vector
        with pytest.raises(ValueError):
            cls(seed=1, profile_dir=bad)

    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        cls(seed=1, profile_dir=regular_file)

    # P1-3: POSIX paths with colons or >208 chars succeed on non-Windows platforms.
    base = str(tmp_path.resolve())
    pad = 209 - len(base) - 1
    assert pad > 0
    long_path = tmp_path / ("a" * pad)
    assert len(str(long_path.resolve())) == 209
    if sys.platform != "win32":
        posix_colon = tmp_path / "session:2026-12-28"
        assert cls(seed=1, profile_dir=posix_colon)._profile_dir == posix_colon
        assert cls(seed=1, profile_dir=long_path)._profile_dir == long_path

    # On Windows (win32), Windows-forbidden chars, reserved names, and 209-char paths are refused.
    monkeypatch.setattr(_paths.sys, "platform", "win32")
    for bad in ("bad<name>", "CON", "NUL.txt", "trail."):
        with pytest.raises(ValueError):
            cls(seed=1, profile_dir=bad)
    with pytest.raises(ValueError, match="208"):
        cls(seed=1, profile_dir=long_path)

    # Dispatcher launchPersistentContext also validates userDataDir on BOTH engines.
    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    for btype in (BrowserTypeDispatcher(server), ChromiumBrowserTypeDispatcher(server)):
        with pytest.raises(ProtocolException, match="208"):
            btype.op_launch_persistent({"userDataDir": str(long_path), "executablePath": "x"})
        with pytest.raises(ProtocolException, match="reserved"):
            btype.op_launch_persistent({"userDataDir": str(tmp_path / "CON"), "executablePath": "x"})


def test_s12_post_launch_viewport_and_screen_and_tz_and_touch_validations():
    server, conn, browser = _make_browser_dispatcher(
        declared_screen=(1920, 1080),
        declared_usable_viewport=(1920, 947),
        declared_max_touch_points=0,
    )
    try:
        # Declared viewport fallback replaces hardcoded 1280x720.
        assert browser.default_viewport_fallback() == {"width": 1920, "height": 947}

        # Oversized context viewport refused.
        with pytest.raises(ProtocolException, match="1920x947"):
            browser.op_new_context({"viewport": {"width": 1920, "height": 948}})
        with pytest.raises(ProtocolException, match="1920x947"):
            browser.op_new_context({"viewport": {"width": 1921, "height": 800}})

        # Valid context viewport accepted.
        ctx_guid = browser.op_new_context({
            "viewport": {"width": 1280, "height": 800},
            "screen": {"width": 1920, "height": 1080},
            "timezoneId": "UTC",
        })["context"]["guid"]
        ctx = server.object(ctx_guid)

        # Mismatched screen refused BOTH with viewport AND with noDefaultViewport=True!
        with pytest.raises(ProtocolException, match=r"800x600.*1920x1080"):
            browser.op_new_context({
                "viewport": {"width": 800, "height": 600},
                "screen": {"width": 800, "height": 600},
            })
        with pytest.raises(ProtocolException, match=r"800x600.*1920x1080"):
            browser.op_new_context({
                "noDefaultViewport": True,
                "screen": {"width": 800, "height": 600},
            })

        # Non-Windows timezones refused; UTC, Etc/UTC, and safe links accepted.
        for bad_tz in ("Etc/GMT+5", "CET", "EST5EDT", "Factory", "Antarctica/Troll", "Mars/Phobos", "auto"):
            with pytest.raises(ProtocolException):
                browser.op_new_context({"timezoneId": bad_tz})
        conn.sent.clear()
        browser.op_new_context({"timezoneId": "Asia/Calcutta"})
        tz_sent = [p["timezoneId"] for m, p in conn.sent if m == "Browser.setTimezoneOverride"]
        assert tz_sent == ["Asia/Kolkata"]
        browser.op_new_context({"timezoneId": "Etc/UTC"})

        # hasTouch=True refused on 0-touch persona.
        with pytest.raises(ProtocolException, match="max_touch_points == 0"):
            browser.op_new_context({"hasTouch": True})

        # PageDispatcher.op_set_viewport_size also enforces _validate_viewport!
        page = object.__new__(PageDispatcher)
        page.context = ctx
        page.viewport_size = {"width": 1280, "height": 800}
        page.viewport_unpinned = False
        page.send = Mock(return_value={})
        with pytest.raises(ProtocolException, match="1920x947"):
            page.op_set_viewport_size({"viewportSize": {"width": 2000, "height": 800}})
        page.send.assert_not_called()
        page.op_set_viewport_size({"viewportSize": {"width": 1000, "height": 700}})
        page.send.assert_called_once()
    finally:
        server.shutdown()


def test_s12_tap_refused_on_zero_touch_persona_and_allowed_on_touch_persona():
    for touch_points in (0, 10):
        server, _conn, browser = _make_browser_dispatcher(declared_max_touch_points=touch_points)
        try:
            ctx_opts = {"hasTouch": True} if touch_points > 0 else {}
            ctx = server.object(browser.op_new_context(ctx_opts)["context"]["guid"])
            page = object.__new__(PageDispatcher)
            page.context = ctx
            page.lifecycle = Lifecycle(EventListeners(), "sess")
            page.injected = Mock()
            page.actions = Mock()
            page.actions.keyboard = Mock(modifier_mask=Mock(return_value=0))
            page.send = Mock(return_value={})
            page.pointer = None
            page._frames = {}
            page._told_attached = set()
            page._frames_lock = threading.RLock()
            page._announce_lock = threading.RLock()
            page._announced = True
            page._said_before_announcement = []
            page._navigation_requests = {}
            page._announced_closed = False
            Dispatcher.__init__(page, server, ctx)
            page.frame = FrameDispatcher(server, page, "main")
            handle = ElementHandleDispatcher(server, page.frame, "el-1")
            handle._by_hand = lambda _p, fn: fn(None, 30.0)
            handle._act_args = lambda _p: {}
            page.frame.enter_frames = lambda sel: ("main", sel)
            page.frame._by_hand = lambda _p, _f, _s, fn: fn(None, 30.0)
            page.frame._act_opts = lambda _p: {}

            if touch_points == 0:
                with pytest.raises(ProtocolException, match=r"hasTouch.*max_touch_points == 0.*click\(\)"):
                    page.frame.op_tap({"selector": "#go"})
                with pytest.raises(ProtocolException, match=r"hasTouch.*max_touch_points == 0.*click\(\)"):
                    handle.op_tap({})
                with pytest.raises(ProtocolException, match=r"hasTouch.*max_touch_points == 0.*click\(\)"):
                    page.op_touchscreen_tap({"x": 10, "y": 20})
            else:
                page.frame.op_tap({"selector": "#go"})
                handle.op_tap({})
                page.op_touchscreen_tap({"x": 10, "y": 20})
                assert page.actions.tap.call_count == 2
                page.send.assert_called_once()
        finally:
            server.shutdown()


def test_s12_selectors_register_refused_in_process_and_remote():
    # 1. In-process Selectors.register fails immediately even with ZERO contexts.
    fake_pw = types.SimpleNamespace(_loop=None, _dispatcher_fiber=None)
    selectors = Selectors(fake_pw)  # type: ignore[arg-type]
    with pytest.raises(PlaywrightError, match="selectors.register"):
        asyncio.run(selectors.register("tag", "({query() {}, queryAll() {}})", None, None))

    # 2. Server BrowserContextDispatcher.op_register_selector_engine refuses.
    # 3. Server BrowserDispatcher._apply_context_options refuses non-empty selectorEngines.
    server, _conn, browser = _make_browser_dispatcher()
    try:
        with pytest.raises(ProtocolException, match="selectorEngines"):
            browser.op_new_context({
                "selectorEngines": [{"name": "custom", "source": "({query() {}, queryAll() {}})"}]
            })
        # Empty list is allowed (Playwright client sends [] when none registered).
        ctx_guid = browser.op_new_context({"selectorEngines": []})["context"]["guid"]
        ctx = server.object(ctx_guid)
        with pytest.raises(ProtocolException, match="registerSelectorEngine"):
            ctx.call("registerSelectorEngine", {"selectorEngine": {"name": "c", "source": "{}"}})
    finally:
        server.shutdown()


def test_s12_stale_composed_prefs_refused_while_plain_overrides_work():
    # Properly composed prefs carry the current stamp and pass.
    valid = _session.build_prefs(
        profile=generate_profile(seed=42),
        locale=SessionLocale.of("en-US"),
        timezone="America/New_York",
        extra_prefs=None,
        virtual_display=False,
        cursor_engine=_session.ENGINE_PYTHON,
        humanize=False,
        session_seed=42,
    )
    assert valid[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    composed_out, env_out = session_for_launch(valid, "firefox")
    assert composed_out[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    assert env_out == {}

    # take_session_motion strips COMPOSER_STAMP_PREF + persona carrier prefs.
    valid[PERSONA_FILE_PREF] = "/tmp/p.json"
    valid[PERSONA_SNAPSHOT_PREF] = "{}"
    cleaned, _, _ = take_session_motion(valid)
    assert COMPOSER_STAMP_PREF not in cleaned
    assert PERSONA_FILE_PREF not in cleaned
    assert PERSONA_SNAPSHOT_PREF not in cleaned

    # Stale / missing stamp on COMPOSED_PREF is refused.
    for bad in (
        {COMPOSED_PREF: True},
        {COMPOSED_PREF: True, COMPOSER_STAMP_PREF: 0},
        {COMPOSED_PREF: True, COMPOSER_STAMP_PREF: CURRENT_COMPOSER_STAMP + 1},
        {COMPOSED_PREF: True, COMPOSER_STAMP_PREF: "1"},
        {"zoom.stealth.screen.width": 1920, COMPOSER_STAMP_PREF: 0},
    ):
        with pytest.raises(ProtocolException, match="composer_stamp"):
            session_for_launch(bad, "firefox")

    # P1-3: Bare caller overrides (including zoom.stealth.*) AND translate_profile_to_prefs() work cleanly!
    bare_stealth, _ = session_for_launch({"zoom.stealth.hw_concurrency": 4}, "firefox")
    assert bare_stealth["zoom.stealth.hw_concurrency"] == 4
    assert bare_stealth[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP

    from invisible_core import translate_profile_to_prefs

    translated = translate_profile_to_prefs(
        generate_profile(seed=42), timezone="America/New_York", locale="en-US"
    )
    assert translated[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    merged_t, _ = session_for_launch(translated, "firefox")
    assert merged_t[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP

    # Ordinary caller overrides still compose cleanly via default_session().
    merged, s_env = session_for_launch({"media.autoplay.default": 0}, "firefox")
    assert merged["media.autoplay.default"] == 0
    assert merged[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    assert isinstance(s_env, dict)


def test_s12_popup_never_ready_and_frame_default_url_is_empty_string():
    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    ctx = Dispatcher(server, None)
    page = object.__new__(PageDispatcher)
    page.context = ctx
    Dispatcher.__init__(page, server, ctx)
    frame = FrameDispatcher(server, page, "popup-main")
    assert frame.url == ""
    assert frame.committed_url == ""
    assert frame.initializer["url"] == ""


def test_s12_extract_declared_persona_geometry_from_composed_prefs():
    profile = generate_profile(seed=42)
    prefs = _session.build_prefs(
        profile=profile,
        locale=SessionLocale.of("en-US"),
        timezone="America/New_York",
        extra_prefs=None,
        virtual_display=False,
        cursor_engine=_session.ENGINE_PYTHON,
        humanize=False,
        session_seed=42,
    )
    screen, usable, touch = _extract_declared_persona_geometry(prefs)
    assert screen == (profile.screen.css_width, profile.screen.css_height)
    assert usable == profile.screen.viewport
    assert touch == profile.hardware.max_touch_points


# ═══════════════════════════════════════════════════════════════════════════
# 3. S13 + S11 — Live persona hot-reload, Keyboard.set_layout, addScriptTag
# ═══════════════════════════════════════════════════════════════════════════

def test_s13_keyboard_set_layout_is_atomic():
    kb = Keyboard(_StubConn(), "sess", acts=PageActs(0), layout="us")
    assert kb.describe("y")["code"] == "KeyY"
    assert kb.describe("z")["code"] == "KeyZ"

    # Switch to German QWERTZ (00000407): Y and Z swap physical keys!
    kb.set_layout("0407:00000407")
    assert kb.layout == "00000407"
    assert kb.describe("y")["code"] == "KeyZ"
    assert kb.describe("z")["code"] == "KeyY"

    # Invalid layout raises and leaves previous German layout untouched.
    with pytest.raises(KeyError):
        kb.set_layout("DEADBEEF")
    assert kb.layout == "00000407"
    assert kb.describe("y")["code"] == "KeyZ"


def test_s13_persona_watcher_applies_valid_update_rejects_invalid_and_leaves_no_thread(tmp_path):
    profile = generate_profile(seed=42)
    snap = initial_persona_snapshot(
        profile,
        timezone="America/New_York",
        locale="en-US",
        geolocation={"latitude": 40.71, "longitude": -74.00, "accuracy": 2000.0},
    )
    persona_path = write_persona_file(tmp_path, snap)
    assert persona_path == tmp_path / PERSONA_FILENAME

    # session_persona_config round-trips carrier prefs cleanly.
    p_file, p_snap = session_persona_config({
        PERSONA_FILE_PREF: str(persona_path),
        PERSONA_SNAPSHOT_PREF: json.dumps(snap),
    })
    assert p_file == str(persona_path)
    assert p_snap["timezone"] == "America/New_York"

    received_patches: List[Any] = []
    server, conn, browser = _make_browser_dispatcher(
        persona_file=persona_path,
        persona_snapshot=snap,
        on_persona_change=received_patches.append,
    )
    try:
        # Attach a live context & page with a real Keyboard so layout hot-reload is verified.
        ctx = server.object(browser.op_new_context({"timezoneId": "America/New_York"})["context"]["guid"])
        kb = Keyboard(conn, "sess-1", acts=PageActs(0), layout="us")
        fake_page = types.SimpleNamespace(keyboard=kb)
        ctx.pages.append(fake_page)

        # Wire a CommonLaunch + RemoteEndpoint callback to verify full propagation.
        endpoint = remote_mod.RemoteEndpoint.__new__(remote_mod.RemoteEndpoint)
        endpoint._lock = threading.Lock()
        endpoint.context_defaults = {"timezoneId": "America/New_York", "locale": "en-US"}
        session = InvisiblePlaywright(seed=42, timezone="America/New_York")
        session._locale = SessionLocale.of("en-US")
        session._remote_endpoint = endpoint

        def _both(patch):
            received_patches.append(patch)
            session._on_live_persona_change(patch)

        browser.set_on_persona_change(_both)
        conn.sent.clear()

        # 1. Invalid updates (malformed JSON, unknown field, startup-only field, impossible value):
        #    must warn, record _persona_last_error, send ZERO engine commands, and keep state intact!
        invalid_payloads = [
            "{not valid json",
            json.dumps({"not_a_real_field": 123}),
            json.dumps({**snap, "seed": 999}),
            json.dumps({**snap, "processors": 999}),
            json.dumps({**snap, "timezone": "Etc/GMT+5"}),
        ]
        for bad_text in invalid_payloads:
            persona_path.write_text(bad_text, encoding="utf-8")
            with pytest.warns(RuntimeWarning, match="invalid live persona"):
                assert browser._reload_persona_file() is None
            assert browser._persona_last_error is not None
            assert not any(m == "Browser.applyLivePersona" for m, _ in conn.sent)
            assert browser._persona_snapshot["timezone"] == "America/New_York"
            assert kb.layout == "us"

        # 2. Valid atomic update: change timezone, languages, keyboard_layout, processors!
        updated = dict(snap)
        updated["timezone"] = "Europe/Berlin"
        updated["languages"] = "de-DE, de, en-US, en"
        updated["keyboard_layout"] = "0407:00000407"
        updated["processors"] = 12
        updated["geolocation"] = {"latitude": 52.52, "longitude": 13.405, "accuracy": 2500.0}
        write_persona_file(tmp_path, updated)

        # Wait for the background watcher thread `invpw-persona-watch` to pick it up!
        deadline = time.monotonic() + 5.0
        while not received_patches and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(received_patches) == 1
        assert browser._persona_last_error is None
        apply_cmds = [p for m, p in conn.sent if m == "Browser.applyLivePersona"]
        assert len(apply_cmds) == 1
        assert apply_cmds[0]["timezoneId"] == "Europe/Berlin"
        assert apply_cmds[0]["locale"] == "de-DE, de, en-US, en"
        assert apply_cmds[0]["hardwareConcurrency"] == 12
        assert apply_cmds[0]["geolocation"] == {"latitude": 52.52, "longitude": 13.405, "accuracy": 2500.0}
        assert browser.layout == "0407:00000407"
        assert kb.layout == "00000407"
        assert kb.describe("y")["code"] == "KeyZ"
        assert session._timezone == "Europe/Berlin"
        assert session._locale.primary == "de-DE"
        assert endpoint.context_defaults["timezoneId"] == "Europe/Berlin"
        assert endpoint.context_defaults["locale"] == "de-DE"
        assert endpoint.context_defaults["geolocation"]["latitude"] == 52.52
    finally:
        browser.op_close({})
        server.shutdown()

    # Zero leftover watcher threads!
    leftover = [t for t in threading.enumerate() if t.name == "invpw-persona-watch" and t.is_alive()]
    assert leftover == [], f"leaked persona watcher threads: {leftover}"


def test_s13_chromium_bridge_handles_browser_apply_live_persona():
    bridge = object.__new__(CDPBridgeConnection)
    bridge._lock = threading.RLock()
    ctx = _ContextState(context_id="c1", cdp_context_id="cdp-c1")
    st = _PageSessionState(session_id="s1", target_id="t1", context_id="c1", cdp_session_id="s1")
    bridge._contexts = {"c1": ctx}
    bridge._pages = {"s1": st}
    applied: List[tuple[Any, Any]] = []
    bridge._apply_ctx_to_page = lambda page_st, ctx_st: applied.append((page_st, ctx_st))  # type: ignore[assignment]

    res = bridge._send_browser_command(
        "Browser.applyLivePersona",
        {
            "timezoneId": "Europe/Paris",
            "locale": "fr-FR, fr, en-US, en",
            "geolocation": {"latitude": 48.8566, "longitude": 2.3522, "accuracy": 2000.0},
            "prefersReducedMotion": True,
            "hardwareConcurrency": 16,  # ignored gracefully on Chromium
        },
        timeout=5.0,
    )
    assert res == {}
    assert ctx.timezone_id == "Europe/Paris"
    assert ctx.locale == "fr-FR"
    assert ctx.accept_languages == "fr-FR, fr, en-US, en"
    assert ctx.geolocation["latitude"] == 48.8566
    assert ctx.reduced_motion == "reduce"
    assert applied == [(st, ctx)]


def test_s11_add_script_tag_native_fallback_and_importmap_refusal():
    for browser_name in ("firefox", "chromium"):
        server, _conn, browser = _make_browser_dispatcher(browser_name=browser_name)
        try:
            ctx = server.object(browser.op_new_context({})["context"]["guid"])
            page = object.__new__(PageDispatcher)
            page.context = ctx
            page.injected = Mock()
            page.injected.context_id = Mock(return_value="util-ctx-1")
            page.injected.evaluate_in_caller = Mock(return_value="caller-oid-1")
            page.injected.adopt = Mock(return_value="util-oid-adopted")
            sent_page: List[tuple[str, Dict[str, Any]]] = []

            def _send(cmd, params):
                sent_page.append((cmd, dict(params)))
                return {"objectId": "native-oid-1"}

            page.send = _send
            Dispatcher.__init__(page, server, ctx)
            frame = FrameDispatcher(server, page, "main")

            # Both engines refuse type="importmap" (case-insensitive) for content & url!
            for bad_type in ("importmap", "ImportMap", " IMPORTMAP "):
                with pytest.raises(ProtocolException, match="importmap"):
                    frame.op_add_script_tag({"type": bad_type, "content": '{"imports":{}}'})
                with pytest.raises(ProtocolException, match="importmap"):
                    frame.op_add_script_tag({"type": bad_type, "url": "http://127.0.0.1/map.json"})

            if browser_name == "firefox":
                # Native Page.addScriptTag + Page.addStyleTag invoked directly!
                res = frame.op_add_script_tag({"content": "window.x = 1;"})
                assert res["element"]["guid"]
                assert sent_page[-1] == (
                    "Page.addScriptTag",
                    {
                        "frameId": "main",
                        "content": "window.x = 1;",
                        "executionContextId": "util-ctx-1",
                    },
                )
                res_style = frame.op_add_style_tag({"content": "body { color: red; }"})
                assert res_style["element"]["guid"]
                assert sent_page[-1][0] == "Page.addStyleTag"

                # Normalized "Failed to load" error preserves lowercase "failed to load".
                def _fail_load(_cmd, _params):
                    raise ProtocolError("Failed to load script: http://127.0.0.1/missing.js")

                page.send = _fail_load
                with pytest.raises(ProtocolException, match="failed to load"):
                    frame.op_add_script_tag({"url": "http://127.0.0.1/missing.js"})

                # Unknown command on older engine falls back cleanly to JS injection!
                def _unknown(_cmd, _params):
                    raise ProtocolError("Unknown command 'Page.addScriptTag'")

                page.send = _unknown
                fallback_res = frame.op_add_script_tag({"content": "window.y = 2;"})
                assert fallback_res["element"]["guid"]
                assert browser._legacy_add_tag is True
                page.injected.evaluate_in_caller.assert_called_once()
            else:
                # Chromium uses JS injection directly (no Juggler Page.addScriptTag).
                res_chr = frame.op_add_script_tag({"content": "window.z = 3;"})
                assert res_chr["element"]["guid"]
                assert sent_page == []
                page.injected.evaluate_in_caller.assert_called_once()
        finally:
            server.shutdown()


# =============================================================================
#  Wave B/C Review Regression Tests (P0-1, P0-3, P1-1, P1-2)
# =============================================================================

def test_p0_1_firefox_live_persona_updates_inheriting_contexts_once_and_preserves_explicit(
    tmp_path,
):
    """P0-1: On Firefox, live persona reload pushes per-context overrides ONLY to inheriting
    contexts that had launch-default overrides sent (preventing double languagechange on bare
    contexts) and NEVER mutates or overrides contexts with true per-context explicit overrides."""
    profile = generate_profile(seed=42, pin={"hardware.disk_mb": 65536})
    snap = initial_persona_snapshot(
        profile,
        timezone="America/New_York",
        locale="en-US",
        geolocation={"latitude": 40.7128, "longitude": -74.006, "accuracy": 25.0},
    )
    pfile = write_persona_file(tmp_path / "p0_1_ff", snap)
    server, conn, browser = _make_browser_dispatcher(
        browser_name="firefox",
        persona_file=pfile,
        persona_snapshot=snap,
    )
    try:
        # 1. Persistent context with session defaults sent (_explicit_*=False, _sent_*_override=True)
        persist_guid = browser.op_default_context({
            "timezoneId": "America/New_York",
            "locale": "en-US",
            "geolocation": {"latitude": 40.7128, "longitude": -74.006, "accuracy": 25.0},
        })["context"]["guid"]
        ctx_persist = server.object(persist_guid)
        ctx_persist._explicit_timezone = False
        ctx_persist._explicit_locale = False
        ctx_persist._explicit_geolocation = False

        # 2. Managed context inheriting session defaults (_explicit_*=False, _sent_*_override=True)
        inherit_guid = browser.op_new_context({
            "timezoneId": "America/New_York",
            "locale": "en-US",
            "geolocation": {"latitude": 40.7128, "longitude": -74.006, "accuracy": 25.0},
        })["context"]["guid"]
        ctx_inherit = server.object(inherit_guid)
        ctx_inherit._explicit_timezone = False
        ctx_inherit._explicit_locale = False
        ctx_inherit._explicit_geolocation = False

        # 3. Bare context with NO per-context overrides sent (_sent_*_override=False)
        bare_guid = browser.op_new_context({})["context"]["guid"]
        ctx_bare = server.object(bare_guid)
        assert ctx_bare._sent_timezone_override is False
        assert ctx_bare._sent_locale_override is False
        assert ctx_bare._sent_geolocation_override is False

        # 4. Managed context with true caller-explicit per-context overrides
        explicit_guid = browser.op_new_context({
            "timezoneId": "Asia/Tokyo",
            "locale": "ja-JP",
            "geolocation": {"latitude": 35.6895, "longitude": 139.6917, "accuracy": 15.0},
        })["context"]["guid"]
        ctx_explicit = server.object(explicit_guid)
        ctx_explicit._explicit_timezone = True
        ctx_explicit._explicit_locale = True
        ctx_explicit._explicit_geolocation = True

        conn.sent.clear()
        updated = dict(snap)
        updated["timezone"] = "Europe/Berlin"
        updated["languages"] = ["en-AU", "en-GB", "en"]
        updated["geolocation"] = {"latitude": 52.52, "longitude": 13.405, "accuracy": 30.0}
        write_persona_file(tmp_path / "p0_1_ff", updated)
        patch = browser._reload_persona_file()
        assert patch is not None

        # Browser.applyLivePersona was sent with finite timeout (not None).
        live_cmds = [(m, p) for m, p in conn.sent if m == "Browser.applyLivePersona"]
        assert len(live_cmds) == 1

        # Per-context set*Override sent ONLY to ctx_persist (no browserContextId) & ctx_inherit,
        # NEVER to ctx_bare (already updated by applyLivePersona -> single languagechange!)
        # and NEVER to ctx_explicit!
        tz_cmds = [p for m, p in conn.sent if m == "Browser.setTimezoneOverride"]
        loc_cmds = [p for m, p in conn.sent if m == "Browser.setLocaleOverride"]
        geo_cmds = [p for m, p in conn.sent if m == "Browser.setGeolocationOverride"]

        assert len(tz_cmds) == 2
        assert {c.get("browserContextId") for c in tz_cmds} == {None, ctx_inherit.context_id}
        assert all(c["timezoneId"] == "Europe/Berlin" for c in tz_cmds)

        assert len(loc_cmds) == 2
        assert {c.get("browserContextId") for c in loc_cmds} == {None, ctx_inherit.context_id}
        assert all(c["locale"] == "en-AU, en-GB, en" for c in loc_cmds)

        assert len(geo_cmds) == 2
        assert {c.get("browserContextId") for c in geo_cmds} == {None, ctx_inherit.context_id}
        assert all(c["geolocation"]["latitude"] == 52.52 for c in geo_cmds)

        # Inheriting contexts got exact custom tag "en-AU" (not snapped to "en-US") & updated options.
        for c in (ctx_persist, ctx_inherit, ctx_bare):
            assert c.options["timezoneId"] == "Europe/Berlin"
            assert c.options["locale"] == "en-AU"
            assert c.options["geolocation"]["latitude"] == 52.52

        # Explicit context options were NEVER mutated!
        assert ctx_explicit.options["timezoneId"] == "Asia/Tokyo"
        assert ctx_explicit.options["locale"] == "ja-JP"
        assert ctx_explicit.options["geolocation"]["latitude"] == 35.6895
    finally:
        server.shutdown()


def test_p0_3_chromium_dispatcher_enforces_s12_viewport_screen_touch_and_tap(
    monkeypatch, tmp_path
):
    """P0-3: ChromiumBrowserTypeDispatcher.op_launch & op_launch_persistent extract declared
    persona geometry and enforce S12 viewport, screen, has_touch, and tap() rules identically to Firefox."""
    stub_conn = _StubConn()
    stub_conn.version_number = "138.0.7204.0"
    monkeypatch.setattr(
        "invisible_playwright._cdp.dispatcher.CDPBridgeConnection.launch",
        classmethod(lambda cls, *a, **kw: stub_conn),
    )

    session = InvisiblePlaywright(
        seed=42,
        backend="chromium",
        timezone="America/New_York",
        locale="en-US",
    )
    session._locale = SessionLocale.of("en-US")
    prefs = session._build_prefs()

    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    btype = ChromiumBrowserTypeDispatcher(server, executable_path="/fake/chrome")
    try:
        b_chan = btype.op_launch({
            "executablePath": "/fake/chrome",
            "firefoxUserPrefs": prefs,
        })
        browser = server.object(b_chan["browser"]["guid"])
        usable_w, usable_h = session._profile.screen.viewport
        scr_w, scr_h = session._profile.screen.css_width, session._profile.screen.css_height
        assert browser.declared_screen == (scr_w, scr_h)
        assert browser.declared_usable_viewport == (usable_w, usable_h)
        assert browser.declared_max_touch_points == 0

        # Oversized viewport refused
        with pytest.raises(ProtocolException, match="exceeds the usable viewport"):
            browser.op_new_context({"viewport": {"width": usable_w + 1, "height": 600}})
        # Mismatched screen refused (with and without noDefaultViewport)
        with pytest.raises(ProtocolException, match="does not match"):
            browser.op_new_context({"screen": {"width": 800, "height": 600}})
        with pytest.raises(ProtocolException, match="does not match"):
            browser.op_new_context({"noDefaultViewport": True, "screen": {"width": 800, "height": 600}})
        # hasTouch=True refused on 0-touch persona
        with pytest.raises(ProtocolException, match="max_touch_points == 0"):
            browser.op_new_context({"hasTouch": True})

        # tap() refused on 0-touch persona
        ctx = server.object(browser.op_new_context({})["context"]["guid"])
        page = object.__new__(PageDispatcher)
        page.context = ctx
        page.actions = types.SimpleNamespace(keyboard=Mock(modifier_mask=Mock(return_value=0)))
        page.send = Mock()
        with pytest.raises(ProtocolException, match="max_touch_points == 0"):
            page.op_touchscreen_tap({"x": 10, "y": 20})

        # op_launch_persistent also enforces declared geometry on the default context!
        with pytest.raises(ProtocolException, match="max_touch_points == 0"):
            btype.op_launch_persistent({
                "userDataDir": str(tmp_path / "chr_persist"),
                "executablePath": "/fake/chrome",
                "firefoxUserPrefs": prefs,
                "hasTouch": True,
            })
    finally:
        server.shutdown()


def test_p1_1_watcher_teardown_closes_conn_before_joining_and_retries_transient_oserror(
    tmp_path, monkeypatch
):
    """P1-1: (a) op_close() closes conn FIRST to unblock an in-flight applyLivePersona RPC with
    finite timeout=10.0 so teardown never stalls 5s or leaks a thread; (b) transient OSError and
    empty mid-write JSON do NOT commit _persona_last_stat so the next tick retries cleanly."""
    profile = generate_profile(seed=42, pin={"hardware.disk_mb": 65536})
    snap = initial_persona_snapshot(profile, timezone="America/New_York", locale="en-US")
    pfile = write_persona_file(tmp_path / "p1_1_teardown", snap)

    in_rpc = threading.Event()
    unblock_rpc = threading.Event()
    seen_timeouts: List[Any] = []

    class _BlockingConn(_StubConn):
        def send(self, method: str, params: Any = None, session: Any = None, timeout: Any = None) -> Any:
            if method == "Browser.applyLivePersona":
                seen_timeouts.append(timeout)
                in_rpc.set()
                unblock_rpc.wait(timeout=5.0)
                raise server_mod.juggler.TargetClosedError("closed")
            return super().send(method, params, session=session, timeout=timeout)

        def close(self) -> None:
            super().close()
            unblock_rpc.set()

    server = JugglerServer()
    server.attach(types.SimpleNamespace(emit_message=lambda _m: None))
    conn = _BlockingConn()
    btype = BrowserTypeDispatcher(server)
    browser = BrowserDispatcher(
        server,
        btype,
        conn,
        "162.0",
        persona_file=pfile,
        persona_snapshot=snap,
    )
    try:
        # Trigger a live persona write so the watcher enters the blocked RPC.
        updated = dict(snap)
        updated["timezone"] = "Europe/Berlin"
        write_persona_file(tmp_path / "p1_1_teardown", updated)
        assert in_rpc.wait(timeout=3.0), "watcher did not enter Browser.applyLivePersona"
        assert seen_timeouts == [10.0], f"expected finite timeout=10.0, got {seen_timeouts}"

        t0 = time.monotonic()
        browser.op_close({})
        dt = time.monotonic() - t0
        assert dt < 1.0, f"op_close stalled {dt:.2f}s waiting on persona watcher"
        leftover = [t for t in threading.enumerate() if t.name == "invpw-persona-watch" and t.is_alive()]
        assert leftover == []
    finally:
        unblock_rpc.set()
        server.shutdown()

    # Part (b): Transient OSError & empty mid-write JSON do NOT commit _persona_last_stat.
    pfile2 = write_persona_file(tmp_path / "p1_1_retry", snap)
    server2, conn2, browser2 = _make_browser_dispatcher(
        persona_file=pfile2, persona_snapshot=snap
    )
    try:
        browser2._stop_persona_watcher()  # drive deterministic ticks directly
        sig_initial = browser2._persona_last_stat
        updated2 = dict(snap)
        updated2["timezone"] = "Europe/London"
        valid_bytes = json.dumps(updated2).encode("utf-8")
        responses = iter([
            PermissionError("sharing violation"),
            b"",
            valid_bytes,
        ])

        def _flaky_read_bytes(self_path):
            item = next(responses)
            if isinstance(item, BaseException):
                raise item
            return item

        monkeypatch.setattr(Path, "read_bytes", _flaky_read_bytes)
        new_sig = (999999, len(valid_bytes), 42)
        browser2._persona_last_stat = sig_initial

        # Tick 1: transient PermissionError -> _persona_last_stat NOT committed!
        with pytest.warns(RuntimeWarning, match="could not read"):
            browser2._reload_persona_file()
        assert browser2._persona_last_read_parsed is False
        if browser2._persona_last_read_parsed:
            browser2._persona_last_stat = new_sig
        assert browser2._persona_last_stat == sig_initial

        # Tick 2: empty mid-write file -> _persona_last_stat NOT committed!
        browser2._reload_persona_file()
        assert browser2._persona_last_read_parsed is False
        if browser2._persona_last_read_parsed:
            browser2._persona_last_stat = new_sig
        assert browser2._persona_last_stat == sig_initial

        # Tick 3: valid bytes with SAME stat sig -> retries & succeeds!
        patch2 = browser2._reload_persona_file()
        assert patch2 is not None
        assert patch2.timezone == "Europe/London"
        assert browser2._persona_last_read_parsed is True
    finally:
        server2.shutdown()


def test_p1_1_chromium_apply_live_persona_explicit_rollback_workers_and_hw_snapshot(tmp_path):
    """P1-1: Chromium applyLivePersona respects explicit overrides, rolls back on failure,
    pushes timezone/locale to running worker_sessions, and _prepare_persona_file uses _chromium_hw."""
    # 1. Explicit override preservation + rollback on failure
    bridge = object.__new__(CDPBridgeConnection)
    bridge._lock = threading.RLock()
    ctx_inherit = _ContextState(
        context_id="ctx-inh",
        timezone_id="America/New_York",
        locale="en-US",
        accept_languages="en-US, en",
        geolocation={"latitude": 40.7, "longitude": -74.0, "accuracy": 20.0},
    )
    ctx_explicit = _ContextState(
        context_id="ctx-exp",
        timezone_id="Asia/Tokyo",
        locale="ja-JP",
        accept_languages="ja-JP, ja",
        geolocation={"latitude": 35.6, "longitude": 139.7, "accuracy": 15.0},
        explicit_timezone=True,
        explicit_locale=True,
        explicit_geolocation=True,
    )
    bridge._contexts = {"ctx-inh": ctx_inherit, "ctx-exp": ctx_explicit}
    st_inh = _PageSessionState(session_id="s-inh", target_id="t-inh", context_id="ctx-inh", cdp_session_id="s-inh")
    st_exp = _PageSessionState(session_id="s-exp", target_id="t-exp", context_id="ctx-exp", cdp_session_id="s-exp")
    bridge._pages = {"s-inh": st_inh, "s-exp": st_exp}

    applied: List[str] = []
    bridge._apply_ctx_to_page = lambda st, ctx: applied.append(ctx.context_id)
    bridge._send_browser_command(
        "Browser.applyLivePersona",
        {
            "timezoneId": "Europe/Berlin",
            "locale": "en-AU, en-GB, en",
            "geolocation": {"latitude": 52.52, "longitude": 13.405, "accuracy": 20.0},
        },
        timeout=5.0,
    )
    assert applied == ["ctx-inh"]
    assert ctx_inherit.timezone_id == "Europe/Berlin"
    assert ctx_inherit.locale == "en-AU"
    assert ctx_inherit.accept_languages == "en-AU, en-GB, en"
    # Explicit context untouched!
    assert ctx_explicit.timezone_id == "Asia/Tokyo"
    assert ctx_explicit.locale == "ja-JP"
    assert ctx_explicit.geolocation == {"latitude": 35.6, "longitude": 139.7, "accuracy": 15.0}

    # Failure during _apply_ctx_to_page rolls back _ContextState cleanly!
    def _boom(_st, ctx):
        if ctx.timezone_id == "Asia/Singapore":
            raise ProtocolError("Emulation.setTimezoneOverride failed")

    bridge._apply_ctx_to_page = _boom
    with pytest.raises(ProtocolError, match="setTimezoneOverride"):
        bridge._send_browser_command(
            "Browser.applyLivePersona",
            {"timezoneId": "Asia/Singapore", "locale": "fr-FR, fr"},
            timeout=5.0,
        )
    assert ctx_inherit.timezone_id == "Europe/Berlin"
    assert ctx_inherit.locale == "en-AU"

    # 2. _apply_ctx_to_page pushes Emulation.setTimezoneOverride & setLocaleOverride to running worker_sessions!
    raw_sent: List[tuple[str, Any, Any]] = []
    bridge._raw = types.SimpleNamespace(
        send=lambda m, p=None, session=None, timeout=None: raw_sent.append((m, p, session)),
        post=lambda m, p=None, session=None: raw_sent.append((m, p, session)),
    )
    bridge._version_product = "Chrome/138.0.7204.0"
    bridge._user_agent = "Mozilla/5.0 Chrome/138.0.7204.0"
    bridge._apply_ctx_to_session = lambda *a, **kw: None
    st_inh.worker_sessions.add("w-sess-1")
    CDPBridgeConnection._apply_ctx_to_page(bridge, st_inh, ctx_inherit)
    assert ("Emulation.setTimezoneOverride", {"timezoneId": "Europe/Berlin"}, "w-sess-1") in raw_sent
    assert ("Emulation.setLocaleOverride", {"locale": "en-AU"}, "w-sess-1") in raw_sent

    # 3. _prepare_persona_file initializes Chromium snapshot from self._chromium_hw + preserves custom languages!
    chr_session = InvisiblePlaywright(
        seed=42,
        backend="chromium",
        pin={"hardware.concurrency": 12, "gpu.renderer": "ANGLE (Intel, Custom Mesa, OpenGL 4.6)"},
        timezone="America/New_York",
        locale="en-US",
        profile_dir=tmp_path / "chr_snap",
    )
    chr_session._locale = SessionLocale.of("en-US")
    prefs = chr_session._build_prefs()
    p_path = chr_session._prepare_persona_file(prefs)
    assert p_path is not None
    snap_disk = json.loads(p_path.read_text(encoding="utf-8"))
    assert snap_disk["processors"] == 12
    assert snap_disk["gpu"]["renderer"] == "ANGLE (Intel, Custom Mesa, OpenGL 4.6)"
    assert snap_disk["gpu"]["vendor"] == chr_session._chromium_hw.webgl_vendor

    # Custom language tag "en-AU" preserved verbatim in _on_live_persona_change!
    fake_patch = types.SimpleNamespace(
        timezone="Australia/Sydney",
        locale="en-AU, en-GB, en",
        geolocation=None,
        has_geolocation=False,
    )
    chr_session._on_live_persona_change(fake_patch)
    assert chr_session._locale is not None
    assert chr_session._locale.primary == "en-AU"
    assert chr_session._locale.languages == ("en-AU", "en-GB", "en")
    assert chr_session._locale.region == "AU"


def test_p1_2_smooth_drift_persistent_remote_stale_geo_none_geo_and_lock(monkeypatch):
    """P1-2: Persistent context new_page drift hook, RemoteEndpoint explicit tracking &
    BrowserContext.newPage hook & pinned context_options protection, concurrent _assert_uscita_invariata
    lock, stale geolocation clearing on TZ shift with lat/lon=None, and explicit geolocation=None."""
    # 1. Stale geolocation cleared when drifted IP shifts timezone with lat=None, lon=None
    LONDON_NO_COORDS = _session.EgressGeo(
        country="GB", timezone="Europe/London", latitude=None, longitude=None
    )
    monkeypatch.setattr(_session, "lookup_egress_geo", lambda ip: LONDON_NO_COORDS)
    server, conn, browser = _make_browser_dispatcher()
    try:
        ctx_inh = server.object(
            browser.op_new_context({
                "timezoneId": "America/New_York",
                "geolocation": {"latitude": 40.71, "longitude": -74.01, "accuracy": 20.0},
            })["context"]["guid"]
        )
        ctx_inh._explicit_timezone = False
        ctx_inh._explicit_geolocation = False
        ctx_inh._inherits_session_timezone = True
        ctx_inh._inherits_session_geolocation = True

        ctx_exp_none = server.object(browser.op_new_context({})["context"]["guid"])
        ctx_exp_none._explicit_geolocation = True
        ctx_exp_none._inherits_session_geolocation = False

        endpoint = remote_mod.RemoteEndpoint(
            server,
            browser.parent,
            browser,
            context_defaults={
                "timezoneId": "America/New_York",
                "geolocation": {"latitude": 40.71, "longitude": -74.01, "accuracy": 20.0},
            },
        )
        session = InvisiblePlaywright(
            seed=42, proxy={"server": "http://p:8080"}, egress_drift="follow"
        )
        session._timezone = "America/New_York"
        session._geolocation = {"latitude": 40.71, "longitude": -74.01, "accuracy": 20.0}
        session._webrtc_egress_ip = "198.51.100.1"
        session._egress_baseline_geo = NYC
        session._browser_dispatcher = browser
        session._remote_endpoint = endpoint

        update = _session.compute_drift_update(
            "203.0.113.55", 42, timezone_explicit=False, locale_explicit=False
        )
        assert update is not None and update.timezone == "Europe/London" and update.geolocation is None
        conn.sent.clear()
        session._apply_drift_update(update)

        assert session._timezone == "Europe/London"
        assert session._geolocation is None
        assert "geolocation" not in endpoint.context_defaults
        assert endpoint.context_defaults["timezoneId"] == "Europe/London"
        geo_cmds = [p for m, p in conn.sent if m == "Browser.setGeolocationOverride"]
        assert len(geo_cmds) == 1
        assert geo_cmds[0]["browserContextId"] == ctx_inh.context_id
        assert geo_cmds[0]["geolocation"] is None
        assert ctx_inh.options["geolocation"] is None

        # 2. RemoteEndpoint: pinned context_options NOT overwritten, BrowserContext.newPage invokes hook,
        #    and client-explicit params recorded BEFORE merging defaults!
        hook_calls: List[str] = []
        endpoint_pinned = remote_mod.RemoteEndpoint(
            server,
            browser.parent,
            browser,
            context_defaults={
                "timezoneId": "Asia/Tokyo",
                "locale": "en-US",
                "geolocation": {"latitude": 35.68, "longitude": 139.69, "accuracy": 20.0},
            },
            on_before_context=lambda: hook_calls.append("checked"),
            pinned_context_options=("timezoneId", "geolocation"),
        )
        endpoint_pinned.update_context_defaults(
            timezone_id="Europe/Berlin",
            locale="de-DE",
            geolocation={"latitude": 52.52, "longitude": 13.4, "accuracy": 20.0},
            has_geolocation=True,
        )
        assert endpoint_pinned.context_defaults["timezoneId"] == "Asia/Tokyo"
        assert endpoint_pinned.context_defaults["geolocation"]["latitude"] == 35.68
        assert endpoint_pinned.context_defaults["locale"] == "de-DE"

        # BrowserContext.newPage invokes on_before_context!
        hook_calls.clear()
        endpoint_pinned._prepared({"guid": ctx_inh.guid, "method": "newPage", "params": {}})
        assert hook_calls == ["checked"]

        # Client-explicit timezoneId / geolocation=None recorded before merging defaults!
        ep_unpinned = remote_mod.RemoteEndpoint(
            server,
            browser.parent,
            browser,
            context_defaults={
                "timezoneId": "America/New_York",
                "locale": "en-US",
                "geolocation": {"latitude": 40.71, "longitude": -74.01, "accuracy": 20.0},
            },
        )
        prepared_explicit = ep_unpinned._prepared({
            "guid": browser.guid,
            "method": "newContext",
            "params": {"timezoneId": "Asia/Tokyo", "geolocation": None},
        })
        assert prepared_explicit["params"]["_invpw_explicit_overrides"] == {
            "timezone": True,
            "locale": False,
            "geolocation": True,
        }
        assert prepared_explicit["params"]["geolocation"] is None
        c_remote = server.object(browser.op_new_context(prepared_explicit["params"])["context"]["guid"])
        assert c_remote._explicit_timezone is True
        assert c_remote._explicit_locale is False
        assert c_remote._explicit_geolocation is True
        assert "_invpw_explicit_overrides" not in c_remote.options

        # 3. Explicit geolocation=None in _patch_new_context_defaults marks geolocation_explicit=True
        marked: List[dict] = []
        s_sync = InvisiblePlaywright(seed=42, timezone="America/New_York", locale="en-US")
        s_sync._locale = SessionLocale.of("en-US")
        s_sync._geolocation = {"latitude": 40.71, "longitude": -74.01, "accuracy": 20.0}
        s_sync._mark_context_inheritance = lambda ctx, **kw: marked.append(kw)
        fake_ctx = types.SimpleNamespace(new_page=lambda **k: None, add_cookies=lambda c: None)
        fake_browser = types.SimpleNamespace(
            new_context=lambda **kw: fake_ctx,
            new_page=lambda **kw: types.SimpleNamespace(context=fake_ctx),
        )
        s_sync._patch_new_context_defaults(fake_browser)
        fake_browser.new_context(geolocation=None)
        assert marked[-1]["geolocation_explicit"] is True
        fake_browser.new_context()
        assert marked[-1]["geolocation_explicit"] is False

        # 4. Concurrent _assert_uscita_invariata() serializes via _uscita_lock so 2nd thread sees updated defaults!
        probe_entered = threading.Event()
        release_probe = threading.Event()
        probe_count = [0]

        def _slow_probe(*_a, **_k):
            probe_count[0] += 1
            probe_entered.set()
            release_probe.wait(timeout=3.0)
            return _session.USCITA_DERIVATA, "203.0.113.99"

        monkeypatch.setattr(_session, "egress_ancora_valido", _slow_probe)
        s_conc = InvisiblePlaywright(seed=42, proxy={"server": "http://p:8080"}, egress_drift="follow")
        s_conc._timezone = "America/New_York"
        s_conc._webrtc_egress_ip = "198.51.100.1"
        s_conc._egress_baseline_geo = NYC

        observed_tz_t2: List[Optional[str]] = []
        t1 = threading.Thread(target=s_conc._assert_uscita_invariata)
        t1.start()
        assert probe_entered.wait(timeout=2.0)

        def _caller2():
            s_conc._assert_uscita_invariata()
            observed_tz_t2.append(s_conc._timezone)

        t2 = threading.Thread(target=_caller2)
        t2.start()
        # Let caller2 block on _uscita_lock, then release probe.
        time.sleep(0.05)
        assert observed_tz_t2 == [], "second concurrent caller must wait for in-flight probe"
        release_probe.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert probe_count[0] == 1
        assert observed_tz_t2 == ["Europe/London"]

        # 5. Async concurrent _assert_uscita_invariata() also serializes via asyncio.Lock!
        async def _check_async_lock():
            a_entered = threading.Event()
            a_release = threading.Event()
            a_probes = [0]

            def _a_slow_probe(*_a, **_k):
                a_probes[0] += 1
                a_entered.set()
                a_release.wait(timeout=3.0)
                return _session.USCITA_DERIVATA, "203.0.113.99"

            monkeypatch.setattr(_session, "egress_ancora_valido", _a_slow_probe)
            sa = AsyncInvisiblePlaywright(
                seed=42, proxy={"server": "http://p:8080"}, egress_drift="follow"
            )
            sa._timezone = "America/New_York"
            sa._webrtc_egress_ip = "198.51.100.1"
            sa._egress_baseline_geo = NYC

            async def _first():
                await sa._assert_uscita_invariata()
                return sa._timezone

            async def _second():
                while not a_entered.is_set():
                    await asyncio.sleep(0.005)
                await sa._assert_uscita_invariata()
                return sa._timezone

            async def _unblock():
                while not a_entered.is_set():
                    await asyncio.sleep(0.005)
                await asyncio.sleep(0.04)
                a_release.set()

            tz1, tz2, _ = await asyncio.gather(_first(), _second(), _unblock())
            assert a_probes[0] == 1
            assert tz1 == "Europe/London"
            assert tz2 == "Europe/London"

        asyncio.run(_check_async_lock())
    finally:
        server.shutdown()


def test_p1_2_persistent_context_new_page_is_guarded_sync_and_async(tmp_path, monkeypatch):
    """P1-2: Both sync and async persistent contexts wrap new_page with _assert_uscita_invariata()."""
    # Sync persistent context
    s_sync = InvisiblePlaywright(
        seed=42,
        timezone="America/New_York",
        locale="en-US",
        profile_dir=tmp_path / "p_sync",
    )
    checks: List[str] = []
    s_sync._assert_uscita_invariata = lambda: checks.append("sync")

    # Verify launcher.py / async_api.py source wraps self._persistent_context.new_page
    assert "_persistent_new_page_guarded" in inspect.getsource(InvisiblePlaywright.__enter__)
    assert "_persistent_new_page_guarded" in inspect.getsource(AsyncInvisiblePlaywright.__aenter__)

    # Exercise full __enter__ persistent branch with stubbed sync_playwright!
    stub_ctx = types.SimpleNamespace(new_page=lambda **kw: "page-1", close=lambda: None)
    stub_btype = types.SimpleNamespace(launch_persistent_context=lambda **kw: stub_ctx)
    stub_pw = types.SimpleNamespace(firefox=stub_btype, stop=lambda: None)
    monkeypatch.setattr("invisible_playwright.launcher.sync_playwright", lambda: types.SimpleNamespace(start=lambda: stub_pw))
    monkeypatch.setattr("invisible_playwright.launcher.resolve_executable", lambda _p, **_k: tmp_path / "ff")
    monkeypatch.setattr(
        "invisible_playwright.launcher.prepare_session_geo",
        lambda *a, **k: types.SimpleNamespace(
            timezone="America/New_York",
            egress_ip="198.51.100.1",
            locale=SessionLocale.of("en-US"),
            udp_exit=None,
            geolocation_override=lambda: None,
        ),
    )
    monkeypatch.setattr(s_sync, "_build_env", lambda _prefs=None: {})
    monkeypatch.setattr(s_sync, "_build_prefs", lambda: {COMPOSED_PREF: True, COMPOSER_STAMP_PREF: CURRENT_COMPOSER_STAMP})
    monkeypatch.setattr(s_sync, "_resolve_headless", lambda: True)
    monkeypatch.setattr(s_sync, "_arm_cursor_engine", lambda _o: None)

    with s_sync as ctx:
        assert ctx.new_page() == "page-1"
    assert checks == ["sync"]

    # Exercise full async __aenter__ persistent branch with stubbed async_playwright!
    async def _run_async():
        s_async = AsyncInvisiblePlaywright(
            seed=42,
            timezone="America/New_York",
            locale="en-US",
            profile_dir=tmp_path / "p_async",
        )
        a_checks: List[str] = []

        async def _a_check():
            a_checks.append("async")

        s_async._assert_uscita_invariata = _a_check

        async def _a_new_page(**_kw):
            return "async-page-1"

        async def _a_close():
            return None

        async def _a_stop():
            return None

        a_ctx = types.SimpleNamespace(new_page=_a_new_page, close=_a_close)

        async def _a_launch_p(**_kw):
            return a_ctx

        async def _a_start():
            return types.SimpleNamespace(
                firefox=types.SimpleNamespace(launch_persistent_context=_a_launch_p),
                stop=_a_stop,
            )

        monkeypatch.setattr("invisible_playwright.async_api.async_playwright", lambda: types.SimpleNamespace(start=_a_start))
        monkeypatch.setattr("invisible_playwright.async_api.resolve_executable", lambda _p, **_k: tmp_path / "ff")
        monkeypatch.setattr(
            "invisible_playwright.async_api.prepare_session_geo",
            lambda *a, **k: types.SimpleNamespace(
                timezone="America/New_York",
                egress_ip="198.51.100.1",
                locale=SessionLocale.of("en-US"),
                udp_exit=None,
                geolocation_override=lambda: None,
            ),
        )
        monkeypatch.setattr(s_async, "_build_env", lambda _prefs=None: {})
        monkeypatch.setattr(s_async, "_build_prefs", lambda: {COMPOSED_PREF: True, COMPOSER_STAMP_PREF: CURRENT_COMPOSER_STAMP})
        monkeypatch.setattr(s_async, "_resolve_headless", lambda: True)
        monkeypatch.setattr(s_async, "_arm_cursor_engine", lambda _o: None)

        async with s_async as ctx_a:
            assert await ctx_a.new_page() == "async-page-1"
        assert a_checks == ["async"]

    asyncio.run(_run_async())
