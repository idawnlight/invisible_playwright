"""Unit tests for Wave 2 Chromium CDP bridge improvements:

1. Page.close and Target.detachedFromTarget abort pending Fetch.requestPaused
   interceptions and clear per-page tracking state without blocking or raising.
2. Heap.collectGarbage runs browser-level critical memory pressure (BFCache
   eviction) plus per-session JS memory purge and V8 GC without ever calling
   Runtime.enable.
3. Network.enable declares bounded response buffer limits matching Firefox's
   100 MiB total / 10 MiB per-resource caps.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

import pytest

from invisible_core.juggler import connection as juggler_conn
from invisible_playwright._cdp import bridge as cdp_bridge

pytestmark = pytest.mark.unit


class _FakeRawCDP:
    def __init__(self, fail_cmds: Optional[Dict[str, Exception]] = None) -> None:
        self.sent: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.posted: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        self.failed_sessions: List[set[str]] = []
        self._fail_cmds = dict(fail_cmds or {})

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        self.sent.append((method, dict(params or {}), session))
        exc = self._fail_cmds.get(method)
        if exc is not None:
            raise exc
        return {}

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
    ) -> None:
        self.posted.append((method, dict(params or {}), session))
        exc = self._fail_cmds.get(method)
        if exc is not None:
            raise exc

    def fail_sessions_pending(
        self, sessions: set[str], reason: str, *, closed: bool = False
    ) -> None:
        self.failed_sessions.append(set(sessions))


def _make_stub_bridge(raw: _FakeRawCDP) -> cdp_bridge.CDPBridgeConnection:
    conn = object.__new__(cdp_bridge.CDPBridgeConnection)
    conn._raw = raw
    conn._lock = threading.RLock()
    conn._ctx_cv = threading.Condition(conn._lock)
    conn._pages = {}
    conn._target_to_session = {}
    conn._child_to_page = {}
    conn._listeners = []
    return conn


def test_network_enable_declares_bounded_buffer_limits() -> None:
    params = cdp_bridge._CDP_NETWORK_ENABLE_PARAMS
    assert params["maxTotalBufferSize"] == 100 * 1024 * 1024
    assert params["maxResourceBufferSize"] == 10 * 1024 * 1024


def test_abort_page_paused_requests_fails_all_held_fetches_and_clears_state() -> None:
    raw = _FakeRawCDP()
    conn = _make_stub_bridge(raw)
    st = cdp_bridge._PageSessionState(
        session_id="page-1", target_id="target-1", context_id="ctx-1"
    )
    st.paused_requests["net-1"] = "fetch-1"
    st.paused_requests["net-2"] = "fetch-2"
    st.paused_sessions["net-2"] = "oopif-1"
    st.req_sessions["net-1"] = "page-1"
    st.sent_requests.add("net-1")
    st.deferred_paused["net-3"] = {"requestId": "net-3"}
    st.unpaused_requests["net-4"] = {"requestId": "net-4"}

    conn._abort_page_paused_requests(st, clear_tracking=True)

    assert ("Fetch.failRequest", {"requestId": "fetch-1", "errorReason": "Aborted"}, "page-1") in raw.posted
    assert ("Fetch.failRequest", {"requestId": "fetch-2", "errorReason": "Aborted"}, "oopif-1") in raw.posted
    assert not st.paused_requests
    assert not st.paused_sessions
    assert not st.deferred_paused
    assert not st.unpaused_requests
    assert not st.sent_requests
    assert not st.req_sessions

    # Idempotent second call posts nothing.
    before = len(raw.posted)
    conn._abort_page_paused_requests(st, clear_tracking=True)
    assert len(raw.posted) == before


def test_abort_page_paused_requests_tolerates_closed_transport() -> None:
    raw = _FakeRawCDP(fail_cmds={"Fetch.failRequest": juggler_conn.TargetClosedError("closed")})
    conn = _make_stub_bridge(raw)
    st = cdp_bridge._PageSessionState(
        session_id="page-1", target_id="target-1", context_id="ctx-1"
    )
    st.paused_requests["net-1"] = "fetch-1"
    st.paused_requests["net-2"] = "fetch-2"

    # Must not raise even if every post fails.
    conn._abort_page_paused_requests(st)
    assert len(raw.posted) == 2
    assert not st.paused_requests


def test_collect_memory_purges_browser_and_sessions_without_runtime_enable() -> None:
    raw = _FakeRawCDP()
    conn = _make_stub_bridge(raw)

    conn._collect_memory(["page-1", "oopif-1"], timeout=3.0)

    methods = [m for m, _, _ in raw.sent]
    assert "Runtime.enable" not in methods
    assert raw.sent[0] == (
        "Memory.simulatePressureNotification",
        {"level": "critical"},
        None,
    )
    assert ("Memory.forciblyPurgeJavaScriptMemory", {}, "page-1") in raw.sent
    assert ("HeapProfiler.collectGarbage", {}, "page-1") in raw.sent
    assert ("Memory.forciblyPurgeJavaScriptMemory", {}, "oopif-1") in raw.sent
    assert ("HeapProfiler.collectGarbage", {}, "oopif-1") in raw.sent


def test_collect_memory_continues_after_individual_session_errors() -> None:
    raw = _FakeRawCDP(
        fail_cmds={
            "Memory.simulatePressureNotification": juggler_conn.ProtocolError("unsupported"),
            "Memory.forciblyPurgeJavaScriptMemory": juggler_conn.TargetClosedError("gone"),
        }
    )
    conn = _make_stub_bridge(raw)

    conn._collect_memory(["page-1"], timeout=None)

    assert ("HeapProfiler.collectGarbage", {}, "page-1") in raw.sent
