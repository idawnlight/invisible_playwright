"""A context route keeps the browser HTTP cache enabled.

Sending ``Browser.setCacheDisabled(True)`` alongside ``Browser.setRequestInterception``
causes Firefox to emit ``Pragma: no-cache`` and ``Cache-Control: no-cache`` on
every request of a routed page, exposing a detectable difference from retail
browsing. Routing must toggle interception alone and never disable the cache.
"""
from __future__ import annotations

import pytest

from invisible_core.juggler.connection import EventListeners
from invisible_playwright._juggler.server import (
    BrowserContextDispatcher, BrowserDispatcher, Server,
)
from _browser_census import closes_with_the_test


class _Engine(EventListeners):
    """Records every command the server sends."""

    def __init__(self):
        super().__init__()
        closes_with_the_test(self)
        self.sent = []

    def startup_send(self, method, params=None):
        return self.send(method, params, timeout=None)

    def send(self, method, params=None, session=None, timeout=30.0):
        self.sent.append((method, params))
        return {}


def _context(context_id="C1"):
    engine = _Engine()
    browser = BrowserDispatcher(Server(), None, engine, "162.0", session_seed=1)
    context = BrowserContextDispatcher(browser.server, browser, {}, context_id)
    browser.contexts.append(context)
    return engine, context


def _flags(engine, command):
    return [p for m, p in engine.sent if m == command]


@pytest.mark.unit
def test_a_route_keeps_the_cache_enabled():
    engine, context = _context("C1")

    context.op_set_interception({"patterns": [{"glob": "**/*"}]})

    assert _flags(engine, "Browser.setRequestInterception") == [
        {"browserContextId": "C1", "enabled": True}]
    assert _flags(engine, "Browser.setCacheDisabled") == []


@pytest.mark.unit
def test_removing_the_last_route_does_not_touch_cache_state():
    engine, context = _context("C1")
    context.op_set_interception({"patterns": [{"glob": "**/*"}]})
    engine.sent.clear()

    context.op_set_interception({"patterns": []})

    assert _flags(engine, "Browser.setRequestInterception") == [
        {"browserContextId": "C1", "enabled": False}]
    assert _flags(engine, "Browser.setCacheDisabled") == []


@pytest.mark.unit
def test_default_context_route_does_not_disable_cache():
    engine, context = _context(None)

    context.op_set_interception({"patterns": [{"glob": "**/*"}]})

    assert _flags(engine, "Browser.setRequestInterception") == [
        {"enabled": True}]
    assert _flags(engine, "Browser.setCacheDisabled") == []
