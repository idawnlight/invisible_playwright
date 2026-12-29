"""Unit tests for native Chromium proxy auth env plumbing and screenshot retry."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List
from unittest import mock

import pytest

from invisible_core.juggler import connection as juggler_conn
from invisible_playwright._cdp import bridge


def _make_minimal_bridge(raw_send) -> tuple[bridge.CDPBridgeConnection, bridge._PageSessionState]:
    conn = object.__new__(bridge.CDPBridgeConnection)
    conn._lock = threading.RLock()
    conn._ctx_cv = threading.Condition()
    conn._closed = False
    conn._pages = {}
    conn._contexts = {None: bridge._ContextState(context_id=None, cdp_context_id=None)}
    conn._cdp_to_juggler_cid = {}
    conn._disposed_cids = {}
    conn._disposed_cdp_cids = {}
    conn._proxy_auth = None
    conn._launch_proxy_server = None
    conn._persistent = False
    state = bridge._PageSessionState(
        session_id="page-1",
        target_id="target-1",
        context_id=None,
        main_frame_id="frame-1",
    )
    conn._pages["page-1"] = state
    raw = mock.MagicMock()
    raw.send.side_effect = raw_send
    conn._raw = raw
    return conn, state


def test_screenshot_retries_transient_not_attached_error():
    calls: List[str] = []

    def fake_send(method: str, params: Dict[str, Any] | None = None, *, session=None, timeout=None):
        calls.append(method)
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"clientWidth": 800, "clientHeight": 600}}
        if method == "Page.captureScreenshot":
            if calls.count("Page.captureScreenshot") <= 2:
                raise juggler_conn.ProtocolError(
                    "Page.captureScreenshot: Not attached to an active page"
                )
            return {"data": "iVBORw0KGgo="}
        return {}

    conn, _state = _make_minimal_bridge(fake_send)
    res = conn._send_page_command(
        "page-1",
        "Page.screenshot",
        {"clip": {"x": 0, "y": 0, "width": 100, "height": 100}, "mimeType": "image/png"},
        timeout=5.0,
    )
    assert res == {"data": "iVBORw0KGgo="}
    assert calls.count("Page.captureScreenshot") == 3


def test_screenshot_not_attached_fails_immediately_when_page_detached():
    def fake_send(method: str, params: Dict[str, Any] | None = None, *, session=None, timeout=None):
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"clientWidth": 800, "clientHeight": 600}}
        if method == "Page.captureScreenshot":
            conn._pages.pop("page-1", None)
            raise juggler_conn.ProtocolError(
                "Page.captureScreenshot: Not attached to an active page"
            )
        return {}

    conn, _state = _make_minimal_bridge(fake_send)
    with pytest.raises(juggler_conn.TargetClosedError):
        conn._send_page_command(
            "page-1",
            "Page.screenshot",
            {"clip": {"x": 0, "y": 0, "width": 100, "height": 100}, "mimeType": "image/png"},
            timeout=5.0,
        )


def test_screenshot_not_attached_reports_page_crashed_immediately():
    def fake_send(method: str, params: Dict[str, Any] | None = None, *, session=None, timeout=None):
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"clientWidth": 800, "clientHeight": 600}}
        if method == "Page.captureScreenshot":
            state.crashed_sessions.add("page-1")
            raise juggler_conn.ProtocolError(
                "Page.captureScreenshot: Not attached to an active page"
            )
        return {}

    conn, state = _make_minimal_bridge(fake_send)
    with pytest.raises(juggler_conn.TargetClosedError, match="Page crashed"):
        conn._send_page_command(
            "page-1",
            "Page.screenshot",
            {"clip": {"x": 0, "y": 0, "width": 100, "height": 100}, "mimeType": "image/png"},
            timeout=5.0,
        )


def test_set_context_proxy_passes_native_proxy_credentials():
    captured: Dict[str, Any] = {}

    def fake_send(method: str, params: Dict[str, Any] | None = None, *, session=None, timeout=None):
        if method == "Target.createBrowserContext":
            captured.update(params or {})
            return {"browserContextId": "cdp-ctx-new"}
        return {}

    conn, _state = _make_minimal_bridge(fake_send)
    conn._contexts["ctx-1"] = bridge._ContextState(
        context_id="ctx-1", cdp_context_id="cdp-ctx-old"
    )
    conn._send_browser_command(
        "Browser.setContextProxy",
        {
            "browserContextId": "ctx-1",
            "type": "http",
            "host": "127.0.0.1",
            "port": 1081,
            "username": "alice",
            "password": "secret",
        },
        timeout=5.0,
    )
    assert captured["proxyServer"] == "http://127.0.0.1:1081"
    assert captured["proxyUsername"] == "alice"
    assert captured["proxyPassword"] == "secret"


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process-group killpg test")
def test_posix_spawn_process_kill_does_not_killpg_after_leader_reaped():
    proc = bridge._PosixSpawnProcess(999999, -1, session_marker=None)
    proc.returncode = 0
    with mock.patch("os.killpg") as m_killpg, mock.patch("os.kill") as m_kill:
        proc.kill()
        m_killpg.assert_not_called()
        m_kill.assert_not_called()
