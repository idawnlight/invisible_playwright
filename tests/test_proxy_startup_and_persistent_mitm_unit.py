"""Unit tests for proxy startup, MITM TLS opt-in, and persistent-profile crash prefs.

Covers:
  - `build_prefs` sets `survive_hard_kill=True` (`browser.sessionstore.resume_from_crash = False`,
    `toolkit.startup.max_resumed_crashes = -1`) so managed Firefox profiles do not restore
    crashed tabs or prompt for Safe Mode on relaunch.
  - `session_geo` accepts keyword-only `verify` and `probe_egress` and forwards them to
    `prepare_session_geo` only when non-default (preserving existing unit-test monkeypatches).
  - `default_session` forwards `timezone`, `locale`, and `ignore_https_errors`, skipping
    egress probing when both `timezone` and `locale` are explicit and passing `verify=False`
    only when `ignore_https_errors=True` (strict `verify=True` fail-closed by default).
  - `session_for_launch` and `op_launch` / `op_launch_persistent` forward `timezoneId`,
    `locale`, and `ignoreHTTPSErrors` so persistent launches behind unreachable or MITM
    proxies behave predictably.
"""
from __future__ import annotations

import json
import pathlib
import re

import pytest

import invisible_core
from invisible_core import GeoTimezoneError, SessionGeo, decide_session_locale
from invisible_core._fpforge import generate_profile
from invisible_core.juggler.connection import EventListeners
from invisible_playwright import _session
from invisible_playwright._cursor import ENGINE_PYTHON
from invisible_playwright._juggler import server as server_mod
from invisible_playwright._juggler.server import BrowserTypeDispatcher, JugglerServer

import _lab_egress
from _browser_census import closes_with_the_test

pytestmark = pytest.mark.unit

# Captured at import time before conftest's autouse `_offline_session_geo` fixture
# patches `_session.session_geo`, so tests exercising the real function can restore
# only `_session.session_geo` without undoing other autouse safety fixtures.
_REAL_SESSION_GEO = _session.session_geo

_USER_JS_LINE = re.compile(r'^user_pref\("([^"]+)",\s*(.*)\);\s*$')


def _read_user_js(path: pathlib.Path) -> dict:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _USER_JS_LINE.match(line)
        if match:
            out[match.group(1)] = json.loads(match.group(2))
    return out


class _StubEngine(EventListeners):
    def __init__(self) -> None:
        EventListeners.__init__(self)
        closes_with_the_test(self)
        self.sent: list[tuple[str, dict | None]] = []

    def send(self, method: str, params=None, session=None, timeout: float = 30.0):
        self.sent.append((method, params))
        if method == "Browser.newPage":
            self.dispatch_event("Browser.attachedToTarget", {
                "sessionId": "s-1",
                "targetInfo": {"targetId": "t-1", "type": "page"},
            }, None)
            self.dispatch_event("Page.frameAttached", {"frameId": "f-1"}, "s-1")
            self.dispatch_event("Page.ready", {}, "s-1")
            return {"targetId": "t-1"}
        return {"browserContextId": "ctx-1", "targetId": "t-1"}

    def post(self, method: str, params=None, session=None):
        self.sent.append((method, params))

    def startup_send(self, method: str, params=None):
        return self.send(method, params)

    def close(self, timeout: float = 5.0) -> None:
        pass


@pytest.fixture
def offline_lab_mmdb(monkeypatch, tmp_path) -> pathlib.Path:
    mmdb = tmp_path / "lab.mmdb"
    mmdb.write_bytes(_lab_egress.lab_database_bytes())
    monkeypatch.setenv("STEALTHFOX_GEOIP_MMDB", str(mmdb))
    return mmdb


def test_build_prefs_sets_survive_hard_kill_prefs() -> None:
    profile = generate_profile(seed=42)
    prefs = _session.build_prefs(
        profile=profile,
        locale=decide_session_locale("en-US"),
        timezone="America/New_York",
        extra_prefs=None,
        virtual_display=False,
        cursor_engine=ENGINE_PYTHON,
        humanize=False,
    )
    assert prefs["browser.sessionstore.resume_from_crash"] is False
    assert prefs["toolkit.startup.max_resumed_crashes"] == -1

    overridden = _session.build_prefs(
        profile=profile,
        locale=decide_session_locale("en-US"),
        timezone="America/New_York",
        extra_prefs={"browser.sessionstore.resume_from_crash": True},
        virtual_display=False,
        cursor_engine=ENGINE_PYTHON,
        humanize=False,
    )
    assert overridden["browser.sessionstore.resume_from_crash"] is True


def test_session_geo_omits_default_kwargs_and_forwards_non_default(monkeypatch) -> None:
    monkeypatch.setattr(_session, "session_geo", _REAL_SESSION_GEO)
    expected = SessionGeo("America/New_York", None, locale=decide_session_locale("en-US"))

    # Strict 4-argument stub matching legacy unit-test monkeypatches.
    strict_calls = []

    def strict_prepare(timezone, proxy, locale, *, seed=None):
        strict_calls.append((timezone, proxy, locale, seed))
        return expected

    monkeypatch.setattr(invisible_core, "prepare_session_geo", strict_prepare)
    assert _session.session_geo("", None, "auto", seed=7) is expected
    assert strict_calls == [("", None, "auto", 7)]

    # Non-default `verify` and `probe_egress` are forwarded explicitly.
    recorded = []

    def recording_prepare(timezone, proxy, locale, *, seed=None, **kwargs):
        recorded.append((timezone, proxy, locale, seed, kwargs))
        return expected

    monkeypatch.setattr(invisible_core, "prepare_session_geo", recording_prepare)
    _session.session_geo("auto", {"server": "http://127.0.0.1:8080"}, "auto", seed=9, verify=False)
    _session.session_geo("America/New_York", {"server": "http://127.0.0.1:1"}, "en-US",
                         seed=11, verify="/tmp/ca.pem", probe_egress=False)
    assert recorded == [
        ("auto", {"server": "http://127.0.0.1:8080"}, "auto", 9, {"verify": False}),
        ("America/New_York", {"server": "http://127.0.0.1:1"}, "en-US", 11,
         {"verify": "/tmp/ca.pem", "probe_egress": False}),
    ]


def test_default_session_ignore_https_errors_controls_tls_verify_fail_closed_by_default(
    monkeypatch, offline_lab_mmdb
) -> None:
    from invisible_core import _geo

    monkeypatch.setattr(_session, "session_geo", _REAL_SESSION_GEO)
    mitm_proxy = {"server": "http://127.0.0.1:8080"}
    observed_verify = []

    def fake_discover(proxy=None, *, timeout=10, verify=True):
        observed_verify.append(verify)
        if verify is not False:
            raise GeoTimezoneError("CERTIFICATE_VERIFY_FAILED", kind="proxy_unreachable")
        return _lab_egress.LAB_EGRESS_IP

    monkeypatch.setattr(_geo, "discover_egress_ip", fake_discover)

    # Default ignore_https_errors=False preserves strict verify=True fail-closed behavior.
    with pytest.raises(GeoTimezoneError):
        _session.default_session(None, mitm_proxy)
    assert observed_verify == [True]

    # Explicit ignore_https_errors=True forwards verify=False and resolves auto timezone/locale.
    prefs, _env = _session.default_session(None, mitm_proxy, ignore_https_errors=True)
    assert observed_verify == [True, False]
    assert prefs["browser.sessionstore.resume_from_crash"] is False
    assert "en-US" in prefs["intl.accept_languages"]


def test_default_session_skips_egress_probe_only_when_both_timezone_and_locale_explicit(
    monkeypatch,
) -> None:
    from invisible_core import _geo, _udp_exit

    monkeypatch.setattr(_session, "session_geo", _REAL_SESSION_GEO)
    dead_proxy = {"server": "http://127.0.0.1:1"}

    def boom(*_args, **_kwargs):
        raise AssertionError("egress probe must not run when timezone and locale are explicit")

    monkeypatch.setattr(_geo, "discover_egress_ip", boom)
    monkeypatch.setattr(_udp_exit, "start_measurement", boom)

    prefs, _env = _session.default_session(
        None,
        dead_proxy,
        timezone="America/New_York",
        locale="en-US",
    )
    assert prefs["browser.sessionstore.resume_from_crash"] is False
    assert prefs["toolkit.startup.max_resumed_crashes"] == -1
    assert prefs["intl.accept_languages"].startswith("en-US")

    # Partial explicit arguments must keep egress probing enabled for the remaining auto field.
    seen_kwargs = []
    stub_geo = SessionGeo("America/New_York", None, locale=decide_session_locale("en-US"))

    def spy_geo(timezone, proxy, locale, seed=None, **kwargs):
        seen_kwargs.append((timezone, locale, kwargs))
        return stub_geo

    monkeypatch.setattr(_session, "session_geo", spy_geo)
    _session.default_session(None, dead_proxy, timezone="America/New_York", locale="auto")
    _session.default_session(None, dead_proxy, timezone="", locale="en-US")
    _session.default_session(None, dead_proxy, timezone="auto", locale="en-US")
    _session.default_session(None, dead_proxy, timezone="America/New_York", locale="en-US")

    assert seen_kwargs == [
        ("America/New_York", "auto", {}),
        ("", "en-US", {}),
        ("auto", "en-US", {}),
        ("America/New_York", "en-US", {"probe_egress": False}),
    ]


def test_session_for_launch_preserves_two_arg_monkeypatch_and_forwards_non_default(
    monkeypatch,
) -> None:
    proxy = {"server": "http://127.0.0.1:8080"}

    # Legacy 2-argument monkeypatch must continue to work on default calls.
    strict_calls = []

    def two_arg_default_session(executable, p=None):
        strict_calls.append((executable, p))
        return {"base.pref": 1}, {"ENV_A": "1"}

    monkeypatch.setattr(_session, "default_session", two_arg_default_session)
    prefs, env = server_mod.session_for_launch({"caller.pref": 2}, "firefox", proxy)
    assert strict_calls == [("firefox", proxy)]
    assert prefs == {"base.pref": 1, "caller.pref": 2}
    assert env == {"ENV_A": "1"}

    # Non-default values are forwarded explicitly.
    recorded = []

    def recording_default_session(executable, p=None, **kwargs):
        recorded.append((executable, p, kwargs))
        return {"base.pref": 1}, {}

    monkeypatch.setattr(_session, "default_session", recording_default_session)
    server_mod.session_for_launch(
        {},
        "firefox",
        proxy,
        timezone="America/New_York",
        locale="en-US",
        ignore_https_errors=True,
    )
    assert recorded == [
        ("firefox", proxy, {
            "timezone": "America/New_York",
            "locale": "en-US",
            "ignore_https_errors": True,
        }),
    ]


def test_op_launch_persistent_forwards_tz_locale_and_ignore_https_errors_with_dead_proxy(
    monkeypatch, tmp_path
) -> None:
    from invisible_core import _geo, _udp_exit

    monkeypatch.setattr(_session, "session_geo", _REAL_SESSION_GEO)

    def boom(*_args, **_kwargs):
        raise AssertionError("dead proxy should not be probed when timezoneId and locale are explicit")

    monkeypatch.setattr(_geo, "discover_egress_ip", boom)
    monkeypatch.setattr(_udp_exit, "start_measurement", boom)

    profile_dir = tmp_path / "persistent-profile"
    profile_dir.mkdir()
    engine = _StubEngine()
    launch_seen = {}

    def fake_launch(executable, prof, **kwargs):
        launch_seen["profile"] = pathlib.Path(prof)
        launch_seen["proxy"] = kwargs.get("proxy")
        launch_seen["prefs"] = _read_user_js(pathlib.Path(prof) / "user.js")
        return engine

    monkeypatch.setattr(server_mod.juggler, "launch", fake_launch)

    srv = JugglerServer()
    srv.attach(type("R", (), {"emit_message": lambda self, m: None})())
    try:
        result = BrowserTypeDispatcher(srv).op_launch_persistent({
            "executablePath": "x",
            "userDataDir": str(profile_dir),
            "proxy": {"server": "http://127.0.0.1:1"},
            "timezoneId": "America/New_York",
            "locale": "en-US",
            "ignoreHTTPSErrors": True,
        })
    finally:
        srv.shutdown()

    assert "browser" in result and "context" in result
    assert launch_seen["profile"] == profile_dir
    assert launch_seen["proxy"] is not None
    assert launch_seen["prefs"]["browser.sessionstore.resume_from_crash"] is False
    assert launch_seen["prefs"]["toolkit.startup.max_resumed_crashes"] == -1
    assert launch_seen["prefs"]["intl.accept_languages"].startswith("en-US")
    assert any(
        method == "Browser.setIgnoreHTTPSErrors" and (params or {}).get("ignoreHTTPSErrors") is True
        for method, params in engine.sent
    )


def test_op_launch_persistent_mitm_proxy_auto_tz_honors_ignore_https_errors(
    monkeypatch, tmp_path, offline_lab_mmdb
) -> None:
    from invisible_core import _geo

    monkeypatch.setattr(_session, "session_geo", _REAL_SESSION_GEO)
    mitm_proxy = {"server": "http://127.0.0.1:8080"}
    observed_verify = []

    def fake_discover(proxy=None, *, timeout=10, verify=True):
        observed_verify.append(verify)
        if verify is not False:
            raise GeoTimezoneError("CERTIFICATE_VERIFY_FAILED", kind="proxy_unreachable")
        return _lab_egress.LAB_EGRESS_IP

    monkeypatch.setattr(_geo, "discover_egress_ip", fake_discover)

    launch_seen = {}

    def fake_launch(executable, prof, **kwargs):
        launch_seen["prefs"] = _read_user_js(pathlib.Path(prof) / "user.js")
        return _StubEngine()

    monkeypatch.setattr(server_mod.juggler, "launch", fake_launch)

    # Without ignoreHTTPSErrors -> fail closed on MITM certificate.
    profile_fail = tmp_path / "profile-fail"
    profile_fail.mkdir()
    srv1 = JugglerServer()
    srv1.attach(type("R", (), {"emit_message": lambda self, m: None})())
    try:
        with pytest.raises(GeoTimezoneError):
            BrowserTypeDispatcher(srv1).op_launch_persistent({
                "executablePath": "x",
                "userDataDir": str(profile_fail),
                "proxy": mitm_proxy,
            })
    finally:
        srv1.shutdown()
    assert observed_verify == [True]

    # With ignoreHTTPSErrors=True -> verify=False reaches prepare_session_geo and launch succeeds.
    profile_ok = tmp_path / "profile-ok"
    profile_ok.mkdir()
    srv2 = JugglerServer()
    srv2.attach(type("R", (), {"emit_message": lambda self, m: None})())
    try:
        result = BrowserTypeDispatcher(srv2).op_launch_persistent({
            "executablePath": "x",
            "userDataDir": str(profile_ok),
            "proxy": mitm_proxy,
            "ignoreHTTPSErrors": True,
        })
    finally:
        srv2.shutdown()
    assert "browser" in result and "context" in result
    assert observed_verify == [True, False]
    assert launch_seen["prefs"]["browser.sessionstore.resume_from_crash"] is False
    assert launch_seen["prefs"]["toolkit.startup.max_resumed_crashes"] == -1
