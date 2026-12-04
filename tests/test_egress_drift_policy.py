"""Unit tests for geo-tolerant proxy egress drift policies."""
from __future__ import annotations

import asyncio
import inspect
import pytest

from invisible_playwright import InvisiblePlaywright, _session, launch_server
from invisible_playwright.async_api import InvisiblePlaywright as AsyncInvisiblePlaywright

TOKYO = _session.EgressGeo(country="JP", timezone="Asia/Tokyo", latitude=35.6895, longitude=139.6917)
YOKOHAMA = _session.EgressGeo(country="JP", timezone="Asia/Tokyo", latitude=35.4437, longitude=139.6380)  # ~28 km
OSAKA = _session.EgressGeo(country="JP", timezone="Asia/Tokyo", latitude=34.6937, longitude=135.5023)  # ~396 km
NYC = _session.EgressGeo(country="US", timezone="America/New_York", latitude=40.7128, longitude=-74.0060)
NEWARK = _session.EgressGeo(country="US", timezone="America/New_York", latitude=40.7357, longitude=-74.1724)  # ~14 km
BOSTON = _session.EgressGeo(country="US", timezone="America/New_York", latitude=42.3601, longitude=-71.0589)  # ~306 km
CHICAGO = _session.EgressGeo(country="US", timezone="America/Chicago", latitude=41.8781, longitude=-87.6298)
DETROIT_US = _session.EgressGeo(country="US", timezone="America/Detroit", latitude=42.3314, longitude=-83.0458)
WINDSOR_CA = _session.EgressGeo(country="CA", timezone="America/Detroit", latitude=42.3149, longitude=-83.0364)  # ~2 km, different country
NO_COORDS_US = _session.EgressGeo(country="US", timezone="America/New_York", latitude=None, longitude=None)


def _patch_geo(monkeypatch, mapping: dict[str, _session.EgressGeo | None]) -> None:
    monkeypatch.setattr(_session, "lookup_egress_geo", lambda ip: mapping.get(ip))


def _patch_probe(monkeypatch, ip_or_fn) -> None:
    from invisible_core import _geo

    if callable(ip_or_fn):
        monkeypatch.setattr(_geo, "discover_egress_ip", ip_or_fn)
    else:
        monkeypatch.setattr(_geo, "discover_egress_ip", lambda *a, **k: ip_or_fn)


@pytest.mark.unit
def test_default_policy_is_city(monkeypatch):
    monkeypatch.delenv(_session.EGRESS_DRIFT_ENV, raising=False)
    assert _session.DEFAULT_EGRESS_DRIFT == "city"
    assert _session.resolve_egress_drift(None) == "city"
    for cls in (InvisiblePlaywright, AsyncInvisiblePlaywright):
        assert cls(seed=1)._egress_drift == "city"
    assert "egress_drift" in inspect.signature(launch_server).parameters


@pytest.mark.unit
def test_env_override_and_explicit_precedence(monkeypatch):
    monkeypatch.setenv(_session.EGRESS_DRIFT_ENV, "timezone")
    assert _session.resolve_egress_drift(None) == "timezone"
    assert InvisiblePlaywright(seed=1)._egress_drift == "timezone"
    assert AsyncInvisiblePlaywright(seed=1)._egress_drift == "timezone"

    assert _session.resolve_egress_drift("strict") == "strict"
    assert InvisiblePlaywright(seed=1, egress_drift=" STRICT ")._egress_drift == "strict"
    assert AsyncInvisiblePlaywright(seed=1, egress_drift="off")._egress_drift == "off"


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["", "country", "loose", 123, False])
def test_invalid_policy_raises_value_error(bad):
    with pytest.raises(ValueError, match="egress_drift"):
        _session.resolve_egress_drift(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="egress_drift"):
        InvisiblePlaywright(seed=1, egress_drift=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="egress_drift"):
        AsyncInvisiblePlaywright(seed=1, egress_drift=bad)  # type: ignore[arg-type]


@pytest.mark.unit
def test_same_ip_fast_path_skips_geo_lookup(monkeypatch):
    def fail_lookup(_ip: str):
        raise AssertionError("lookup_egress_geo must not run when IP is unchanged")

    monkeypatch.setattr(_session, "lookup_egress_geo", fail_lookup)
    _patch_probe(monkeypatch, "198.51.100.10")
    for policy in ("strict", "city", "timezone"):
        outcome, current = _session.egress_ancora_valido(
            {"server": "http://p:1"}, "198.51.100.10", policy=policy
        )
        assert outcome == _session.USCITA_REGGE
        assert current == "198.51.100.10"


@pytest.mark.unit
def test_strict_rejects_same_city_ip_change(monkeypatch):
    _patch_geo(monkeypatch, {"198.51.100.1": TOKYO, "198.51.100.2": YOKOHAMA})
    _patch_probe(monkeypatch, "198.51.100.2")
    outcome, current = _session.egress_ancora_valido(
        {"server": "http://p:1"}, "198.51.100.1", policy="strict"
    )
    assert outcome == _session.USCITA_DERIVATA
    assert current == "198.51.100.2"


@pytest.mark.unit
def test_city_allows_nearby_same_country_and_timezone(monkeypatch):
    _patch_geo(monkeypatch, {"198.51.100.1": TOKYO, "198.51.100.2": YOKOHAMA})
    _patch_probe(monkeypatch, "198.51.100.2")
    outcome, current = _session.egress_ancora_valido(
        {"server": "http://p:1"}, "198.51.100.1", policy="city"
    )
    assert outcome == _session.USCITA_REGGE
    assert current == "198.51.100.2"


@pytest.mark.unit
def test_city_rejects_far_city_different_tz_different_country_or_missing_coords(monkeypatch):
    _patch_geo(
        monkeypatch,
        {
            "10.0.0.1": TOKYO,
            "10.0.0.2": OSAKA,
            "10.0.0.3": NYC,
            "10.0.0.4": BOSTON,
            "10.0.0.5": CHICAGO,
            "10.0.0.6": DETROIT_US,
            "10.0.0.7": WINDSOR_CA,
            "10.0.0.8": NO_COORDS_US,
        },
    )
    cases = [
        ("10.0.0.1", "10.0.0.2"),  # Tokyo -> Osaka (~396 km)
        ("10.0.0.3", "10.0.0.4"),  # NYC -> Boston (~306 km)
        ("10.0.0.3", "10.0.0.5"),  # NYC -> Chicago (different timezone)
        ("10.0.0.6", "10.0.0.7"),  # Detroit US -> Windsor CA (~2 km, different country)
        ("10.0.0.3", "10.0.0.8"),  # Missing coordinates on current IP
        ("10.0.0.3", "10.0.0.99"),  # Unknown IP not in MMDB
    ]
    for launch_ip, new_ip in cases:
        _patch_probe(monkeypatch, new_ip)
        outcome, current = _session.egress_ancora_valido(
            {"server": "http://p:1"}, launch_ip, policy="city"
        )
        assert outcome == _session.USCITA_DERIVATA, (launch_ip, new_ip)
        assert current == new_ip


@pytest.mark.unit
def test_timezone_allows_distant_same_country_tz_and_missing_coords(monkeypatch):
    _patch_geo(
        monkeypatch,
        {
            "10.0.0.1": NYC,
            "10.0.0.2": BOSTON,
            "10.0.0.3": NO_COORDS_US,
            "10.0.0.4": CHICAGO,
            "10.0.0.5": DETROIT_US,
            "10.0.0.6": WINDSOR_CA,
        },
    )
    for new_ip in ("10.0.0.2", "10.0.0.3"):
        _patch_probe(monkeypatch, new_ip)
        outcome, current = _session.egress_ancora_valido(
            {"server": "http://p:1"}, "10.0.0.1", policy="timezone"
        )
        assert outcome == _session.USCITA_REGGE
        assert current == new_ip

    # Different timezone or different country or unknown IP still drifts
    for launch_ip, new_ip in (
        ("10.0.0.1", "10.0.0.4"),
        ("10.0.0.5", "10.0.0.6"),
        ("10.0.0.1", "10.0.0.99"),
    ):
        _patch_probe(monkeypatch, new_ip)
        outcome, _ = _session.egress_ancora_valido(
            {"server": "http://p:1"}, launch_ip, policy="timezone"
        )
        assert outcome == _session.USCITA_DERIVATA


@pytest.mark.unit
def test_off_policy_never_probes(monkeypatch):
    def explode(*a, **k):
        raise AssertionError("discover_egress_ip must not run when policy='off'")

    _patch_probe(monkeypatch, explode)
    outcome, current = _session.egress_ancora_valido(
        {"server": "http://p:1"}, "203.0.113.5", policy="off"
    )
    assert outcome == _session.USCITA_REGGE
    assert current is None


@pytest.mark.unit
@pytest.mark.parametrize("is_async", [False, True])
def test_session_anti_step_drift_anchors_to_launch_geo(monkeypatch, is_async):
    """Repeated hops are always measured from the launch geo, never from the previous hop."""
    hop1 = _session.EgressGeo(country="US", timezone="America/New_York", latitude=41.55, longitude=-73.50)  # ~102 km from NYC
    hop2 = _session.EgressGeo(country="US", timezone="America/New_York", latitude=42.20, longitude=-72.60)  # ~104 km from hop1, ~203 km from NYC
    _patch_geo(monkeypatch, {"198.51.100.1": NYC, "198.51.100.2": hop1, "198.51.100.3": hop2})

    cls = AsyncInvisiblePlaywright if is_async else InvisiblePlaywright
    session = cls(seed=42, proxy={"server": "http://p:8080"}, egress_drift="city")
    session._webrtc_egress_ip = "198.51.100.1"
    session._egress_baseline_geo = NYC

    def run_check():
        session._ultimo_controllo_uscita = float("-inf")
        if is_async:
            asyncio.run(session._assert_uscita_invariata())
        else:
            session._assert_uscita_invariata()

    # Hop 1 (~102 km from NYC) is within 150 km -> allowed, baseline stays NYC
    _patch_probe(monkeypatch, "198.51.100.2")
    run_check()
    assert session._egress_baseline_geo == NYC
    assert session._webrtc_egress_ip == "198.51.100.1"

    # Hop 2 (~203 km from NYC) exceeds 150 km from launch -> rejected
    _patch_probe(monkeypatch, "198.51.100.3")
    with pytest.raises(_session.ProxyEgressDrifted, match="policy='city'"):
        run_check()


@pytest.mark.unit
@pytest.mark.parametrize("is_async", [False, True])
def test_session_off_policy_skips_probe(monkeypatch, is_async):
    def explode(*a, **k):
        raise AssertionError("probe should not run under egress_drift='off'")

    _patch_probe(monkeypatch, explode)
    cls = AsyncInvisiblePlaywright if is_async else InvisiblePlaywright
    session = cls(seed=42, proxy={"server": "http://p:8080"}, egress_drift="off")
    session._webrtc_egress_ip = "198.51.100.1"
    if is_async:
        asyncio.run(session._assert_uscita_invariata())
    else:
        session._assert_uscita_invariata()


@pytest.mark.unit
def test_lookup_egress_geo_makes_no_network_call_without_mmdb(monkeypatch):
    monkeypatch.delenv("STEALTHFOX_GEOIP_MMDB", raising=False)
    monkeypatch.setattr("invisible_core._geo.geoip_mmdb_path", lambda: None)

    def forbid_download():
        raise AssertionError("lookup_egress_geo must never trigger a network download")

    monkeypatch.setattr("invisible_core._geoip_db.ensure_geoip_mmdb", forbid_download)
    assert _session.lookup_egress_geo("203.0.113.8") is None
