"""The Python side of the Playwright protocol, backed by Juggler.

⛔ EVERY SHAPE IN THIS FILE WAS MEASURED, NOT DEDUCED. `scripts/capture_protocol.py`
records a real session against the Node driver, and the initializers, the object
parentage, the event names and the ordering below come from that recording. The
difference matters: reading `_impl` tells you which initializer fields are
CONSUMED today, and the fields a future code path will want are exactly the ones
that reading cannot show you.

**WHAT THE RECORDING SAID, and some of it is not what you would guess:**

- `goto`, `click`, `fill`, `title`, `content` and `querySelector` are sent to
  the **Frame**, not the Page. The Page owns almost nothing.
- `mouseMove` IS sent to the Page. It used to arrive nineteen times for one
  click in a humanised session, because the in-process client's cursor
  travelled; the walk is the server's now (`pointer.py`), so a click arrives
  once, from every client, and the page still sees the walk.
- `BrowserContext` is created with three children already alive - `Debugger`,
  `Tracing`, `APIRequestContext` - and each is announced BEFORE the context that
  names it, then re-parented with `__adopt__`.
- A `Frame` is created before its `Page` and adopted afterwards, so the Page
  initializer can point at a `mainFrame` that already exists.

**THE ORDER IS THE PROTOCOL.** `Connection.dispatch` looks a guid up in a plain
dict and raises `Cannot find object` when it is missing, so a `__create__` that
arrives after the message naming it is not a race that usually works: it is a
hard failure. Everything here creates first and returns the channel second.
"""
from __future__ import annotations

import base64
import contextlib
import http
import json
import os
import pathlib
import re
import uuid
import queue
import sys
import tempfile
import secrets
import threading
import collections
import time
import urllib.parse
import warnings
from typing import Tuple, Any, Callable, Dict, List, Optional

from invisible_core.juggler import PageActs, popup_number
from invisible_core.juggler import connection as juggler
from invisible_core.juggler.actions import Actions
from invisible_core.juggler.deadline import Deadline
from . import _bindings, dialogs
from . import perimeter
from ._aria_yaml import (
    AriaSnapshotError,
    parse_aria_snapshot,
    render_aria_snapshot_as_yaml,
)
from ._reaped import SessionRemoval
from ._threads import ThreadStarterLease
from .pointer import Pointer
from .dispatcher import (Deferred, Dispatcher, ExpectNotMet, ProtocolException,
                         Server, current_call)
from invisible_core.juggler.injected import (CALLER_WORLD, ContextDestroyed,
                                             EvaluationError, FrameDetached,
                                             InjectedScript, UTILITY_WORLD,
                                             js_truthy)
from invisible_core.juggler.keyboard import MODIFIER_MASK
from invisible_core.juggler.keyboard import layouts_for as keyboard_layouts_for
from invisible_core.juggler.keyboard import profiles_pref
from invisible_core.juggler.lifecycle import Lifecycle, NavigationError

# ⛔ RE-EXPORTED ON PURPOSE, not merely imported. These leaf helpers moved out
# of this file so that the classes below read as one story instead of being
# interleaved with functions - but the transport tests import `_serialize`
# from HERE, and a move that breaks its callers to tidy a file is not a
# tidy-up. One definition, two names to reach it. (The profile helpers and the
# `user.js` writer are the core's since 0.30.0, and their tests are there.)
from ._arguments import Argument, refuse_handles
from ._marshal import (_js_number, _as_script, _button, _caller_timeout,
                       _console_text, _error_location,
                       _deserialize, _guid_of,
                       _headers_array, _js_string, _location,
                       _resource_type, _serialize)
# ⛔ THE PARSER IS THE CORE'S, and briefly it was not: a copy of it lived
# here for the length of one fix. Two readings of what a proxy is would be
# the same duplication that produced the defect, one layer down.
from invisible_core import (
    COMPOSER_STAMP_PREF,
    CURRENT_COMPOSER_STAMP,
    ProxyEndpoint,
    SessionLocale,
    parse_proxy,
    usable_viewport_for_panel,
    validate_composed_prefs_stamp,
    validate_live_persona_update,
    validate_profile_dir,
    validate_viewport_dict,
    validate_viewport_for_screen,
    validate_windows_timezone,
)
from invisible_core._proxy import UDP_EXIT_VALUES
from invisible_core._udp_exit import UdpExitCache, context_proxy_command, launch_proxy_command, stun_servers

from invisible_core import write_user_js
from invisible_core.juggler import (SessionFiles, domain_matches, host_of,
                                    only_set, read_version, remove_profile)












# ── the leaves we do not implement, and say so ──────────────────────────────
class DisposableDispatcher(Dispatcher):
    """The handle `add_init_script` gives back so a caller can remove it.

    ⛔ IT IS PART OF THE CONTRACT, NOT AN EXTRA. `_page.py` and
    `_browser_context.py` both wrap the reply in `from_channel(...)`, so a
    server that answers `None` does not merely lose the handle - it raises
    `AttributeError: 'NoneType' object has no attribute '_object'` inside the
    client, on a call that otherwise worked. The first implementation here
    returned None and that is exactly what happened.
    """

    TYPE = "Disposable"
    METHODS = {"dispose": "op_dispose"}

    def __init__(self, server, parent, undo) -> None:
        self._undo = undo
        super().__init__(server, parent, {})

    def op_dispose(self, params: Dict) -> Any:
        try:
            self._undo()
        except Exception:
            # ⛔ A caller tidying up must not be handed an error because the
            # page it belonged to is already gone.
            pass
        self.dispose()
        return None


class RefusingDispatcher(Dispatcher):
    """An object that exists so the tree is well formed, and refuses the rest.

    ⛔ IT EXISTS BECAUSE THE PROTOCOL REQUIRES IT, NOT BECAUSE WE SUPPORT IT.
    `BrowserContext`'s initializer names a `tracing`, a `debugger` and a
    `requestContext`, and `_browser_context.py` reads all three with
    `from_channel` at construction time. Leaving them out does not disable
    tracing: it raises a KeyError before any page exists.

    So they are created, and every method on them refuses with a reason. That is
    the whole of section 5.4: out of perimeter must FAIL LOUDLY, never no-op and
    never AttributeError.
    """

    REASON = "not implemented"

    def call(self, method: str, params: Dict) -> Any:
        if method in self.METHODS:
            return super().call(method, params)
        raise ProtocolException(
            "%s.%s is outside what invisible_playwright implements: %s. This "
            "is a deliberate refusal, not a gap - see "
            "32-stacco-da-playwright.md section 5.4."
            % (self.TYPE, method, self.REASON))


class TracingDispatcher(RefusingDispatcher):
    TYPE = "Tracing"
    REASON = ("tracing is outside the automation core; it records a session "
              "for the trace viewer and drives none of it")
    METHODS = {"tracingStop": "stop_noop", "tracingStopChunk": "stop_noop"}

    def stop_noop(self, params: Dict) -> Any:
        # ⛔ These two answer instead of refusing because `close()` calls them
        # on the way out: refusing here would turn every clean shutdown into an
        # error about a feature the caller never asked for.
        return {}


class DebuggerDispatcher(RefusingDispatcher):
    TYPE = "Debugger"
    REASON = "the inspector and its paused state are not part of this fork"


class APIRequestContextDispatcher(RefusingDispatcher):
    TYPE = "APIRequestContext"
    REASON = ("APIRequestContext performs HTTP outside the page, which is not "
              "browser automation and carries none of the browser fingerprint")
    METHODS = {"dispose": "dispose_self"}

    def dispose_self(self, params: Dict) -> Any:
        self.dispose()
        return None


# ── handles ─────────────────────────────────────────────────────────────────
#: What `_retry` prints when an action on a handle times out. The loop takes a
#: selector for its message and never queries it once an element is given, so
#: this is a label rather than a lookup - and `None not actionable in 30s` is
#: what the alternative reads like.
_HANDLE = "<element handle>"

#: ⛔ ABSENT, NOT "FINISHED WITH NO ERROR". `BrowserDispatcher._finished_early` keeps the error of a download the
#: engine finished before it announced it, and a download that SUCCEEDED has `None` for an error: popping with a
#: `None` default and testing `is not None` read a success as "nothing was recorded", so the artifact was never
#: marked finished and `save_as`, `path` and `failure` waited forever on a download that was complete. This
#: marker is what a pop returns when nothing was recorded, so the two are told apart.
_NOT_FINISHED_EARLY = object()
#: How many finishes of downloads not announced yet a browser keeps (see `BrowserDispatcher._on_download_finished`).
_EARLY_FINISHES_KEPT = 64


def _key_delay(params: Dict) -> Optional[float]:
    """The caller's `delay` for a key operation, in milliseconds, or None.

    ⛔ ONE PLACE READS IT, for the same reason `_act_opts` and `_pointer` exist:
    six key operations take it, and the copies that each read it on their own
    were how `page.type(sel, text, delay=100)`, `locator.type`,
    `press_sequentially` and `locator.press(delay=...)` came to accept it and
    drop it, while `keyboard.type` and the element-handle `type` honoured it.

    It means two things and the callers say which: for `type` it is the gap
    between two keys, for `press` the time the key stays down, as Playwright
    documents both. Either way it overrides the session's hand rather than
    replacing a rhythm that is otherwise missing.
    """
    delay = params.get("delay")
    return None if delay is None else float(delay)

#: How the session's SEED reaches this server, which otherwise knows no seed at
#: all. The launcher composes the pref dict in full and `op_launch` already
#: receives it, so this adds no plumbing; `op_launch` takes the key back out
#: before writing `user.js`, so it never reaches a profile.
#:
#: ⛔ THE SEED CROSSES, NOT A PERSONA, and the second consumer is what settled
#: it. This carried a ready-made `TypingPersona` while the keyboard was the
#: only thing that wanted a rhythm. Then the click wanted one too, from a
#: DIFFERENT persona drawn from the same seed, and a transport carrying one
#: built object would have had to grow a second field - then a third. What is
#: actually session-scoped is the seed; a persona is something you build where
#: you use it.
#:
#: ⛔ NOT under `stealthfox.*`. That prefix means "the patched binary reads
#: this", and a reader who found this key there would go looking in C++ for
#: something answered in Python.
SESSION_SEED_PREF = "invisible.server.session_seed"

#: The motion-duration cap `humanize=<seconds>` implies, in MILLISECONDS.
#:
#: ⛔ IT TRAVELS RATHER THAN BEING RE-DERIVED HERE, and in milliseconds because
#: Gecko has no float pref type - `1.0` written as a number arrives with the
#: right value and the wrong type. The cap is decided once, by
#: `_cursor.max_seconds_for`, from the caller's `humanize=`; the server applying
#: a cap of its own would be a second answer to a question the caller answered,
#: and would show up as a drag that ignores a budget every click obeys.
MOTION_BUDGET_PREF = "invisible.server.motion_budget_ms"

#: WHETHER THIS SERVER DRAWS THE POINTER'S WALK (`pointer.py`): true when the
#: launcher chose the Python generator (`_cursor.resolve_cursor_engine`). It
#: travels like the seed, for the same reason: the choice is made once, by the
#: caller's `humanize=` and the environment, and this server answering it by
#: itself would be a second answer. False with a seed present is a session whose
#: pointer is the engine's own (`binary`) or nobody's (`off`): drawing a path
#: here as well would humanise twice.
POINTER_PREF = "invisible.server.pointer"

#: Set by the launcher's `build_prefs` on every pref dict it composes, and taken
#: out here like the three above: the profile a launch writes is a composed
#: session, or the server composes one (`session_for_launch`).
COMPOSED_PREF = "invisible.server.composed"
#: WHERE THE SESSION MEASURES A SOCKS5 PROXY'S UDP EXIT FROM (`udp_stun_servers=` of the launch, "ip:port" joined by
#: commas). Like the seed it rides in the prefs the launcher composes, because that dict is the one thing that
#: reaches this server from the session, and it is taken out in `op_launch` before the profile is written: it is
#: a parameter of the Python launch, never a browser declaration. The server keeps it on the browser, so the launch
#: and every later `new_context(proxy=...)` measure with the SAME list.
UDP_STUN_PREF = "invisible.server.udp_stun_servers"
#: THE VERDICT OF THAT MEASUREMENT (`SessionGeo.udp_exit`: `coherent`, `no`, `unmeasured`), made by the launcher's geo step
#: and handed to this server the same way as the list above: in the prefs, taken out in `op_launch` before the profile is
#: written. The core keeps no verdict in memory, so this is the only road it travels: `launch_proxy_command` declares what
#: it is given, and `unmeasured` when it is given none. Not written when nothing was measured (no proxy, or not SOCKS5).
UDP_EXIT_PREF = "invisible.server.udp_exit"
#: The persona's keyboards, as Windows writes its input profiles (LANGID:KLID
#: joined by semicolons, the language's first), decided by the core from the
#: session's language AND country (`keyboard.profiles_for`). Server-only, like
#: the seed: taken out of the prefs before the profile is written.
from invisible_core.juggler.keyboard import KEYBOARD_LAYOUT_PREF  # noqa: E402
#: Server-only carrier prefs for the live persona watcher (Slice S13); stripped
#: before writing `user.js` so they never reach the browser profile.
PERSONA_FILE_PREF = "invisible.server.persona_file"
PERSONA_SNAPSHOT_PREF = "invisible.server.persona_snapshot"


def take_session_motion(prefs: Dict) -> tuple:
    """Split the launch prefs into what the BROWSER gets and what the SESSION
    keeps: the seed of its rhythms, and the budget one movement may spend.

    ⛔ A FUNCTION RATHER THAN THREE LINES INSIDE `op_launch`, because the thing
    worth testing is that the keys come OUT: a version that read them and forgot
    to remove them would behave identically in every observable way except for
    writing a session identifier into the profile, which no test that drives a
    browser would notice.

    ⛔ A MALFORMED VALUE RAISES rather than falling back to no rhythm. Emitting
    input at pipe speed is precisely the failure these personae exist to
    remove, and a fallback would make it the quiet default whenever the
    launcher sent something unexpected.
    """
    rest = dict(prefs)
    seed = rest.pop(SESSION_SEED_PREF, None)
    budget_ms = rest.pop(MOTION_BUDGET_PREF, None)
    rest.pop(POINTER_PREF, None)
    rest.pop(COMPOSED_PREF, None)
    rest.pop(COMPOSER_STAMP_PREF, None)
    rest.pop(UDP_STUN_PREF, None)
    rest.pop(UDP_EXIT_PREF, None)
    rest.pop(PERSONA_FILE_PREF, None)
    rest.pop(PERSONA_SNAPSHOT_PREF, None)
    return (rest,
            (None if seed is None else int(seed)),
            (None if budget_ms is None else int(budget_ms) / 1000.0))


def session_persona_config(prefs: Dict) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Read the live persona file path and initial snapshot before `take_session_motion` strips them."""
    raw_file = prefs.get(PERSONA_FILE_PREF)
    persona_file = str(raw_file) if isinstance(raw_file, str) and raw_file.strip() else None
    raw_snap = prefs.get(PERSONA_SNAPSHOT_PREF)
    snapshot: Optional[Dict[str, Any]] = None
    if isinstance(raw_snap, dict):
        snapshot = dict(raw_snap)
    elif isinstance(raw_snap, str) and raw_snap.strip():
        try:
            parsed = json.loads(raw_snap)
            if isinstance(parsed, dict):
                snapshot = parsed
        except ValueError:
            snapshot = None
    return persona_file, snapshot


def _extract_declared_persona_geometry(
    prefs: Dict[str, Any],
) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int]], Optional[int]]:
    """Extract (declared_screen, declared_usable_viewport, declared_max_touch_points) from composed prefs."""
    sw = prefs.get("zoom.stealth.screen.width")
    sh = prefs.get("zoom.stealth.screen.height")
    declared_screen: Optional[Tuple[int, int]] = None
    if type(sw) is int and type(sh) is int and sw > 0 and sh > 0:
        declared_screen = (sw, sh)

    usable_vp: Optional[Tuple[int, int]] = None
    dw = prefs.get("zoom.stealth.screen.device_width")
    dh = prefs.get("zoom.stealth.screen.device_height")
    dpr_raw = prefs.get("layout.css.devPixelsPerPx")
    taskbar_raw = prefs.get("zoom.stealth.screen.taskbar_px", 48)
    taskbar_px = taskbar_raw if (type(taskbar_raw) is int and taskbar_raw >= 0) else 48
    dpr: Optional[float] = None
    if dpr_raw is not None:
        try:
            parsed_dpr = float(dpr_raw)
            if parsed_dpr > 0:
                dpr = parsed_dpr
        except (TypeError, ValueError):
            dpr = None

    if type(dw) is int and type(dh) is int and dw > 0 and dh > 0 and dpr is not None:
        try:
            usable_vp = usable_viewport_for_panel(dw, dh, dpr, taskbar_px)
        except ValueError:
            avail_dh = prefs.get("zoom.stealth.screen.avail_device_height")
            max_ui = prefs.get("zoom.stealth.screen.maximized_ui")
            if (
                declared_screen is not None
                and type(avail_dh) is int
                and type(max_ui) is int
                and avail_dh > max_ui
            ):
                usable_h = int((avail_dh - max_ui) / dpr + 0.5)
                if usable_h > 0:
                    usable_vp = (declared_screen[0], usable_h)
    if usable_vp is None and declared_screen is not None:
        eff_dpr = dpr if dpr is not None else 1.0
        try:
            usable_vp = usable_viewport_for_panel(
                int(round(declared_screen[0] * eff_dpr)),
                int(round(declared_screen[1] * eff_dpr)),
                eff_dpr,
                taskbar_px,
            )
        except ValueError:
            usable_vp = declared_screen

    raw_touch = prefs.get("zoom.stealth.max_touch_points")
    declared_touch: Optional[int] = raw_touch if type(raw_touch) is int else None
    return declared_screen, usable_vp, declared_touch


def _proxy_dict_and_caps(
    raw_proxy: Any,
) -> Tuple[Dict[str, Any], Optional[bool], Optional[bool]]:
    """Normalize a proxy dict or ProxyEndpoint into (proxy_dict, connect_by_name, port80_connect)."""
    if isinstance(raw_proxy, ProxyEndpoint):
        scheme = "socks5" if raw_proxy.type == "socks" else raw_proxy.type
        host = f"[{raw_proxy.host}]" if ":" in raw_proxy.host else raw_proxy.host
        d: Dict[str, Any] = {"server": f"{scheme}://{host}:{raw_proxy.port}"}
        if raw_proxy.username:
            d["username"] = raw_proxy.username
        if raw_proxy.password:
            d["password"] = raw_proxy.password
        if raw_proxy.bypass:
            d["bypass"] = ",".join(raw_proxy.bypass)
        return d, raw_proxy.connect_by_name, raw_proxy.port80_connect
    return raw_proxy, None, None


def _refuse_tap_if_no_touch_hardware(browser: Any) -> None:
    """Refuse touch tap gestures when the persona declares max_touch_points == 0."""
    if getattr(browser, "declared_max_touch_points", None) == 0:
        raise ProtocolException(
            "tap() is not supported when hasTouch is unavailable on a desktop persona "
            "with max_touch_points == 0: use click() instead "
            "(or pin hardware.max_touch_points > 0 at launch)"
        )


def session_udp_stun_servers(prefs: Dict) -> Optional[list]:
    """The STUN servers the launcher named (`UDP_STUN_PREF`), validated again, or None for the defaults. Read
    BEFORE `take_session_motion` takes the key out."""
    value = prefs.get(UDP_STUN_PREF)
    if not value:
        return None
    return ["%s:%d" % server for server in stun_servers(str(value).split(","))]


def session_udp_exit(prefs: Dict) -> Optional[str]:
    """The verdict the launcher measured (`UDP_EXIT_PREF`), or None when it named none or a value the core does not
    declare: such a proxy is declared `unmeasured`, never `coherent`. Read BEFORE `take_session_motion` takes the key out."""
    value = prefs.get(UDP_EXIT_PREF)
    return value if value in UDP_EXIT_VALUES else None


def session_for_launch(prefs: Dict, executable: str, proxy: Optional[Dict] = None,
                       timezone: str = "",
                       locale: Any = "auto",
                       ignore_https_errors: bool = False) -> tuple:
    """What a launch writes into its profile and adds to its environment: always a
    composed session. Returns (prefs, session_env).

    ⛔ A LAUNCH THAT NAMES NO SESSION IS FIREFOX READING THE HOST. The launcher
    (`InvisiblePlaywright`, `launch_server`) composes the session, marks its prefs
    (COMPOSED_PREF) and sends the environment it composed; a bare
    `BrowserType.launch` from any other client of this server named only the
    prefs it chose, usually none, and `user.js` held nothing of the core's. That
    browser was the engine with Mozilla's defaults: no persona, every value a page
    reads taken from the machine, and on Linux the first-run policy tab of
    TelemetryReportingPolicy (the Terms of Use not accepted), a second tab in the
    first window that `Browser.newPage` refuses with "Unexpected number of tabs in
    the new window: 2". Measured 2026-11-11 on firefox-61 and on the firefox-62
    candidate, 15 of 15 bare launches.

    And the PREFS ARE HALF OF IT. The engine reads its font list at startup from
    the manifest an environment variable names (`build_env`); without it the
    engine lists the fonts of the machine. So an unmarked launch gets the session
    `InvisiblePlaywright()` composes with the server's defaults (a new seed,
    humanize off as in `launch_server`): its prefs, with the caller's on top, and
    the variables of its environment, which `op_launch` adds wherever the caller
    named none of the same name. A marked launch comes with both already.

    `proxy` is the launch's own (`launch(proxy=...)`): the session is composed
    through it as `InvisiblePlaywright(proxy=...)` composes, so the egress it
    measures there (timezone, locale) and the network it declares are the proxy's,
    not this machine's. The engine is told the proxy by `op_launch`, as before.
    """
    if COMPOSED_PREF in prefs or COMPOSER_STAMP_PREF in prefs:
        try:
            validate_composed_prefs_stamp(prefs)
        except ValueError as exc:
            raise ProtocolException(
                "refusing stale or un-stamped composed firefoxUserPrefs: %s" % exc
            ) from exc
        if COMPOSED_PREF in prefs:
            return dict(prefs), {}
    from invisible_playwright._session import _is_explicit_tag, default_session
    extra: Dict[str, Any] = {}
    if timezone:
        extra["timezone"] = timezone
    if _is_explicit_tag(locale):
        extra["locale"] = locale
    if ignore_https_errors:
        extra["ignore_https_errors"] = True
    session_prefs, session_env = default_session(executable, proxy, **extra)
    # The verdict of the UDP measurement is the one `default_session` made, never one the caller wrote.
    return dict(session_prefs, **{k: v for k, v in prefs.items() if k != UDP_EXIT_PREF}), dict(session_env)


def session_draws_pointer(prefs: Dict) -> bool:
    """Did the launcher ask this server to draw the pointer's walk? Read from
    the prefs BEFORE `take_session_motion` takes the key out."""
    return bool(prefs.get(POINTER_PREF))


def _launch_environment(named) -> Dict[str, str]:
    """The environment a launched browser gets, from what the caller named.

    `named` is the protocol's `env`: a list of ``{"name", "value"}`` pairs,
    or nothing. Naming nothing (no list, or an empty one) means "inherit this
    process's environment"; naming anything means "this, and only this" - so
    a variable the caller left out is a variable the browser does not get.
    The `None` half of a hidden surface's `launch_env()` depends on the
    second sentence, and the network of a bare launch on the first.
    """
    if not named:
        return dict(os.environ)
    return {e["name"]: e["value"] for e in named}


def _upload_paths(server: "JugglerServer", params: Dict, context: Optional["BrowserContextDispatcher"] = None) -> list:
    """The local paths a `setInputFiles` request stands for.

    ⛔ ONE READER, because there are two senders. The same request arrives at
    the Frame (a selector) and at the ElementHandle (a chooser already holding
    the input), and the wire shape is the same for both. Two dispatchers each
    unpacking that by hand is two places that know one fact, and the second
    one is always the one that falls behind.

    ⛔ THREE SHAPES, AND ONLY ONE WAS READ. The client sends `localPaths` for
    files, `localDirectory` for a folder (`<input webkitdirectory>`), and
    `payloads` - name, MIME type and base64 bytes - when the caller hands
    over content instead of a path. Only `localPaths` was read, so the other
    two became an EMPTY upload: the input was cleared, `change` fired with
    no files, and the call returned as if it had worked. Measured on 0.25.7:
    a payload `note.txt` arrived as `files.length == 0`.

    A payload is written to a file this session owns and goes through the
    same engine command as a path, so the page receives it the way it
    receives a file a user picked - and, as for a user's pick, Firefox derives
    the file's type from its name; the payload's `mimeType` is not carried.
    `streams` are what a client on a REMOTE connection (`connect`) sends for a
    path: it copied each file into a `WritableStream` made by
    `createTempFiles` (`BrowserContextDispatcher.op_create_temp_files`) and
    names those streams here. Each one is a file of this session, already
    closed, and goes through the engine like any other path.

    ⛔ A STREAM IS USABLE ONLY BY THE CONTEXT THAT MADE IT. `context` is the
    one of the frame or the handle doing the `setInputFiles`; a stream that is
    not its child is answered as the stock server answers a guid outside the
    connection (`streams[i]: no object with guid <g>`), whether it belongs to
    another context of the same client or to another client's. Without a
    context no stream is usable.

    ⛔ A FOLDER IS REFUSED, BY NAME. The engine's `Page.setFileInputFiles`
    takes files: handed the folder's path it took the TAB down (the next call
    answered "cannot find session"), measured on firefox-34 and on the engine
    after it. Read as an empty list, as before, the engine answered with an
    exception naming neither the folder nor the reason. Both are worse than
    saying it. A folder over `connect` is `directoryStream` (and
    `createTempFiles` with a `rootDirName`): the same sentence.
    """
    directory = params.get("localDirectory")
    if directory:
        raise _folder_refused(directory)
    if params.get("directoryStream"):
        raise _folder_refused("a folder streamed by the client")
    streams = params.get("streams")
    if streams:
        return [_streamed_file(server, channel, context, "streams[%d]" % n) for n, channel in enumerate(streams)]
    raw = params.get("localPaths") or params.get("files")
    if raw:
        return [entry.get("name") if isinstance(entry, dict) else entry
                for entry in raw]
    return [server.stage_upload(payload)
            for payload in params.get("payloads") or []]


def _folder_refused(what: str) -> ProtocolException:
    """The refusal of an upload of a folder, in the one sentence every door of it says."""
    return ProtocolException(
        "set_input_files with a folder (%s) is not supported: the engine "
        "takes files, so pass the files inside it instead" % what)


def _streamed_file(server: "JugglerServer", channel: Any, context: Any, where: str) -> str:
    """The path of the file a `streams` entry of `setInputFiles` names: a `WritableStream` of `context` that the client closed.

    The sentences are the stock server's (`_tChannelImplFromWire`, playwright 1.61.0 coreBundle.js:18308-18318): `<where>: no object with guid <g>`,
    `<where>: object with guid <g> has type <t>, expected WritableStream`. A stream of another context is "no object": it is not in the scope the
    request came from.
    """
    guid = channel.get("guid") if isinstance(channel, dict) else None
    if not isinstance(guid, str):
        raise ProtocolException("%s: expected guid for WritableStream" % where)
    with server._lock:
        stream = server._objects.get(guid)
    if stream is None or (isinstance(stream, WritableStreamDispatcher) and (context is None or stream.parent is not context)):
        raise ProtocolException("%s: no object with guid %s" % (where, guid))
    if not isinstance(stream, WritableStreamDispatcher):
        raise ProtocolException("%s: object with guid %s has type %s, expected WritableStream" % (where, guid, stream.TYPE))
    if not stream.closed:
        raise ProtocolException(
            "the stream %s is not closed: the client has not finished copying the file, and the page would read half of it" % guid)
    return stream.path


#: Names a Windows file system opens as a DEVICE, not a file (`CON`, `NUL`, `COM1`...), with or without an extension.
_WINDOWS_DEVICES = frozenset(["CON", "PRN", "AUX", "NUL"] + ["COM%d" % n for n in range(1, 10)] + ["LPT%d" % n for n in range(1, 10)])
_BACKSLASH, _NUL = chr(92), chr(0)


def _upload_file_name(name: Any) -> str:
    """The name a client gave a file it streams, if and only if it is ONE file name.

    ⛔ THE NAME IS WHAT A CLIENT CHOSE, and it is joined to a folder of this machine. `stage_upload` reduces a payload's name to its last component
    and writes it; here the name is REFUSED when it is anything else, because a path that is not a bare name is a client that means something
    other than "a file called this" (a folder, a way out of the call's folder), and writing it somewhere is the wrong answer to that.
    """
    if not isinstance(name, str) or not name:
        raise ProtocolException("a streamed file needs a name: the page reads it as File.name")
    bad = (name in (".", "..") or "/" in name or _BACKSLASH in name or _NUL in name
           or os.path.isabs(name) or os.path.splitdrive(name)[0] != "")
    if os.name == "nt":
        bad = (bad or ":" in name or name[-1] in ". "
               or name.split(".")[0].rstrip(" ").upper() in _WINDOWS_DEVICES)
    if bad:
        raise ProtocolException(
            "the name %r of a streamed file is not a file name: it must be one name, with no folder, no drive and no '..' in it" % name)
    return name


#: The four numbers JSON cannot carry, as the engine names them in a
#: RemoteObject's `unserializableValue` (`juggler/content/Runtime.js`).
_UNSERIALIZABLE = {"NaN": float("nan"), "-0": -0.0,
                   "Infinity": float("inf"), "-Infinity": float("-inf")}


def _remote_value(remote: Dict) -> Any:
    """The value of a RemoteObject that carries no objectId: a primitive."""
    if "unserializableValue" in remote:
        return _UNSERIALIZABLE[remote["unserializableValue"]]
    return remote.get("value")


#: Calls what the caller's script produced with the receivers, then the
#: argument: Playwright's utility script calls `result(...args)` on what
#: `eval` produced.

# The names a page and a caller use for a permission (`grant_permissions(["geolocation"])`, the ones of
# `navigator.permissions`) are not the names the engine keeps them under (`geo`, `desktop-notification`): the
# engine's permission manager knows a grant only by its own name, and a name it does not know is stored as
# nothing, so the page is still asked, or refused, as if nothing had been granted. This is the table of the
# Playwright client for this browser (playwright-core `ffBrowser.js`, `doGrantPermissions`), and a name outside
# it is an error there as it is here: a grant that does nothing, in silence, is worse than a refusal.
_WEB_PERMISSION_TO_ENGINE = {
    "geolocation": "geo",
    "persistent-storage": "persistent-storage",
    "push": "push",
    "notifications": "desktop-notification",
    "screen-wake-lock": "screen-wake-lock",
}

#: Standard Playwright/CDP web permission names accepted on the Chromium backend.
_CHROMIUM_WEB_PERMISSIONS = frozenset({
    "geolocation",
    "midi",
    "midi-sysex",
    "notifications",
    "camera",
    "microphone",
    "background-sync",
    "ambient-light-sensor",
    "accelerometer",
    "gyroscope",
    "magnetometer",
    "accessibility-events",
    "clipboard-read",
    "clipboard-write",
    "payment-handler",
    "storage-access",
    "local-fonts",
    "push",
    "persistent-storage",
    "screen-wake-lock",
    "idle-detection",
    "periodic-background-sync",
    "system-wake-lock",
    "window-management",
    "local-network-access",
    "top-level-storage-access",
})

#: Load states defined by Playwright's protocol (excludes Puppeteer-only states
#: such as `networkidle2` that `invisible_core`'s lifecycle also tracks).
_PLAYWRIGHT_LOAD_STATES = frozenset(("commit", "domcontentloaded", "load", "networkidle"))

#: Playwright sends `local`/`session`; legacy callers may pass full DOM names.
_STORAGE_KINDS = {
    "local": "localStorage",
    "session": "sessionStorage",
    "localStorage": "localStorage",
    "sessionStorage": "sessionStorage",
}


def _engine_permissions(permissions, *, browser_name: str = "firefox") -> List[str]:
    if browser_name == "chromium":
        out = []
        for permission in permissions:
            if permission not in _CHROMIUM_WEB_PERMISSIONS:
                raise ProtocolException("Unknown permission: %s" % (permission,))
            out.append(permission)
        return out
    engine_names = []
    for permission in permissions:
        if permission not in _WEB_PERMISSION_TO_ENGINE:
            raise ProtocolException("Unknown permission: %s" % (permission,))
        engine_names.append(_WEB_PERMISSION_TO_ENGINE[permission])
    return engine_names

_CALL = "(f, ...a) => f(...a)"
#: Reads a caller's object by value, from the reference that holds it.
_READ = "o => o"
#: The receivers of `eval_on_selector_all`: one array, in the caller's world.
_ARRAY = "(...a) => a"
#: The queries of a selector with an ELEMENT as root, which the core's `InjectedScript.query_selector` and `query_selector_all` cannot be asked (they pass `document`):
#: the injected script's own `querySelector(parsed, root, strict)` and `querySelectorAll(parsed, root)`, the ones stock runs with `scope || document`
#: (`FrameSelectors.query`, `queryAll`). The list of a `querySelectorAll` is read once (`FrameDispatcher._all`) and released there.
_QUERY_IN = ("(injected, root, selector, strict) => injected.querySelector("
             "injected.parseSelector(selector), root, strict) || null")
_QUERY_ALL_IN = ("(injected, root, selector) => injected.querySelectorAll("
                 "injected.parseSelector(selector), root)")
_SCROLL_CONTENTS_FALLBACK_JS = (
    "(el) => {"
    "  if (!el || !el.isConnected) return 'error:notconnected';"
    "  const win = el.ownerDocument && el.ownerDocument.defaultView;"
    "  const st = win && win.getComputedStyle ? win.getComputedStyle(el) : null;"
    "  if (!st || st.display !== 'contents') return 'error:notvisible';"
    "  const stack = [];"
    "  for (let i = el.childNodes.length - 1; i >= 0; i--) stack.push(el.childNodes[i]);"
    "  let target = null;"
    "  while (stack.length) {"
    "    const n = stack.pop();"
    "    if (n.nodeType === 1) {"
    "      const nst = win.getComputedStyle(n);"
    "      if (nst && nst.display === 'none') continue;"
    "      if (n.getClientRects && n.getClientRects().length > 0) { target = n; break; }"
    "      for (let i = n.childNodes.length - 1; i >= 0; i--) stack.push(n.childNodes[i]);"
    "    } else if (n.nodeType === 3 && n.nodeValue && n.nodeValue.trim()) {"
    "      const range = el.ownerDocument.createRange();"
    "      range.selectNodeContents(n);"
    "      if (range.getClientRects().length > 0) { target = n.parentElement; break; }"
    "    }"
    "  }"
    "  if (!target) return 'error:notvisible';"
    "  while (target && target.getClientRects && target.getClientRects().length === 0)"
    "    target = target.parentElement;"
    "  if (!target) return 'error:notvisible';"
    "  target.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
    "  return 'done';"
    "}"
)
_JS_STACK_FRAME_RE = re.compile(
    r"^(?:\s+at\s+\S|[A-Za-z0-9_$.<>]*@.*:\d+(?::\d+)?$)"
)
_ARIA_REF_FRAME_RE = re.compile(r"^aria-ref=f(\d+)e\d+(?:\s*>>\s*|$)")
_FRAME_CTRL_RE = re.compile(
    r"(?:^|\s*>>\s*)internal:control=(enter-frame|any-frame)(?:\s*>>\s*|$)"
)
_COUNT_MATCHES_IN = (
    "(injected, root, selector) => {"
    "  const parsed = injected.parseSelector(selector);"
    "  return injected.querySelectorAll(parsed, root || document).length;"
    "}"
)
_CHILD_IFRAMES_IN = (
    "(injected, root) => {"
    "  const out = [];"
    "  const node = root || document;"
    "  if (node && node.nodeType === 1 && (node.tagName === 'IFRAME' || node.tagName === 'FRAME'))"
    "    out.push(node);"
    "  if (node && node.querySelectorAll)"
    "    for (const el of node.querySelectorAll('iframe, frame')) out.push(el);"
    "  return out;"
    "}"
)


_COMPOSITE_ENGINES = (
    "internal:or=",
    "internal:and=",
    "internal:has=",
    "internal:has-not=",
    "internal:chain=",
)


def _split_selector_parts(selector: str) -> List[str]:
    """Split a Playwright selector on top-level ` >> ` respecting quoted strings."""
    parts: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(selector)
    quote: Optional[str] = None
    while i < n:
        ch = selector[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(selector[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ">" and i + 1 < n and selector[i + 1] == ">":
            parts.append("".join(buf).strip())
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _rewrite_composite_part(
    part: str,
    outer_enter_prefix: str,
    raw_selector: str,
    as_locator: Optional[Callable[[str], str]] = None,
) -> str:
    """Validate composite selector operands (`internal:or=`, `internal:and=`,
    `internal:has=`, `internal:has-not=`, `internal:chain=`): refuse nested
    `internal:control=any-frame` and strip a matching outer `enter-frame`
    prefix from `internal:or=` / `internal:and=` operands."""
    for prefix in _COMPOSITE_ENGINES:
        if not part.startswith(prefix):
            continue
        payload = part[len(prefix):]
        try:
            inner = json.loads(payload)
        except Exception:
            return part
        if not isinstance(inner, str):
            return part
        if "internal:control=any-frame" in inner:
            loc = as_locator(raw_selector) if callable(as_locator) else raw_selector
            raise ProtocolException(
                f'frameLocator() is not allowed inside composite locators, while querying "{loc}"'
            )
        if (
            outer_enter_prefix
            and prefix in ("internal:or=", "internal:and=")
            and inner.startswith(outer_enter_prefix)
        ):
            stripped = inner[len(outer_enter_prefix):].strip()
            return prefix + json.dumps(stripped, ensure_ascii=False)
        return part
    return part


def _split_frame_selector(
    selector: str,
    *,
    as_locator: Optional[Callable[[str], str]] = None,
) -> List[Tuple[str, str]]:
    """Split a Playwright selector on top-level `internal:control=enter-frame`
    and `internal:control=any-frame` boundaries."""
    if "internal:control=enter-frame" not in selector and "internal:control=any-frame" not in selector:
        return [("tail", selector)]
    parts = _split_selector_parts(selector)
    steps: List[Tuple[str, str]] = []
    buf: List[str] = []
    enter_prefixes: List[str] = []
    for part in parts:
        if part == "internal:control=enter-frame":
            head = " >> ".join(buf)
            steps.append(("enter-frame", head))
            if head:
                enter_prefixes.append(head + " >> internal:control=enter-frame >> ")
            buf = []
        elif part == "internal:control=any-frame":
            head = " >> ".join(buf)
            steps.append(("any-frame", head))
            buf = []
        else:
            buf.append(part)
    if not buf and steps and steps[-1][0] == "any-frame":
        raise ProtocolException("Selector cannot be empty after frameLocator()")
    outer_enter_prefix = "".join(enter_prefixes)
    rewritten_tail = [
        _rewrite_composite_part(p, outer_enter_prefix, selector, as_locator=as_locator)
        for p in buf
    ]
    steps.append(("tail", " >> ".join(rewritten_tail)))
    return steps


def _strip_js_stack(text: str) -> str:
    """Strip trailing JS stack trace lines while preserving multi-line error
    bodies such as Playwright's `strict mode violation` element listing."""
    lines = str(text or "").splitlines()
    kept: List[str] = []
    for idx, line in enumerate(lines):
        if idx > 0 and _JS_STACK_FRAME_RE.match(line):
            break
        kept.append(line)
    msg = "\n".join(kept).rstrip()
    if msg.startswith("Error: "):
        msg = msg[len("Error: "):]
    return msg


def _prefix_timeout(exc: BaseException, timeout_s: Optional[float], *,
                    suffix: str = "") -> TimeoutError:
    msg = str(exc)
    if timeout_s is not None:
        prefix = f"Timeout {round(timeout_s * 1000)}ms exceeded."
        if prefix not in msg:
            msg = f"{prefix}\n{msg}" if msg else prefix
    if suffix and suffix not in msg:
        msg = f"{msg}{suffix}"
    return TimeoutError(msg)


def _run_in_frame(
    frame: Any,
    params: Dict,
    fn: Callable[[str, str, Optional[float]], Any],
    *,
    needs_visible_frame: bool = False,
) -> Any:
    """Resolve a selector across frames (waiting up to timeout), check
    ancestor iframe visibility when required, and retry on `FrameDetached`.

    Written as a module-level helper so unit tests that invoke unbound
    `FrameDispatcher.op_*(stub, params)` with a minimal stand-in carrying only
    `enter_frames` work without inheriting `FrameDispatcher`.
    """
    raw_selector = params["selector"]
    if not isinstance(frame, FrameDispatcher) or "enter_frames" in frame.__dict__:
        frame_id, selector = frame.enter_frames(raw_selector)
        return fn(frame_id, selector, frame._timeout(params))
    timeout_s = frame._timeout(params)
    if not frame._has_frame_control(raw_selector):
        return fn(frame.frame_id, raw_selector, timeout_s)
    deadline = Deadline(timeout_s)
    force = frame._act_opts(params)["force"]
    while True:
        frame_id, selector = frame._resolve_frame_impl(
            raw_selector, deadline=deadline, allow_missing=False
        )
        assert frame_id is not None
        if (
            needs_visible_frame
            and frame_id != frame.frame_id
            and not force
            and not frame._is_frame_visible(frame_id)
        ):
            if deadline.passed():
                ms = round((timeout_s or 0) * 1000)
                raise TimeoutError(
                    f"Timeout {ms}ms exceeded.\n"
                    f"Call log:\n  - element is inside a hidden frame, retrying"
                )
            time.sleep(deadline.slice(0.05))
            continue
        try:
            return fn(frame_id, selector, deadline.left())
        except FrameDetached:
            if deadline.passed() or not frame._has_frame_control(raw_selector):
                raise
            time.sleep(deadline.slice(0.05))
        except (EvaluationError, ProtocolException) as exc:
            msg = str(exc)
            if (
                "strict mode violation" in msg
                and frame._has_frame_control(raw_selector)
                and "waiting for " not in msg
            ):
                loc = frame._as_locator_safe(raw_selector)
                raise ProtocolException(
                    f"{msg}\nCall log:\n  - waiting for {loc}"
                ) from exc
            raise
#: Playwright's own sentence for a node that is no longer in the document (`throwElementIsNotAttached`).
_NOT_ATTACHED = "Element is not attached to the DOM"
#: The waits between the turns of an action that retries, in seconds (`ElementHandle._retryAction`: 0, 20, 100, 100, then 500 ms for every turn after).
_RETRY_WAITS = (0.0, 0.02, 0.1, 0.1, 0.5)


def _object_lookup(dispatcher):
    """The server's registry as a function of a guid, for the handles an argument names; None where there is no server to ask."""
    return getattr(getattr(dispatcher, "server", None), "object", None)


def _call_callers_function(injected: InjectedScript, context: str, function: str,
                           receivers, argument: Argument, *, by_value: bool) -> Dict:
    """`function(...receivers, arg)` in the caller's world: the argument goes
    as a protocol value (or as the object the decoder made of it, see
    `_arguments`), never into a text. `_CALL` is the same text whatever the
    argument is: it is what the caller's code sees in `new Error().stack`."""
    return injected.call_raw(
        context, _CALL,
        [{"objectId": function}] + [{"objectId": r} for r in receivers]
        + [argument.call_argument()],
        by_value=by_value)


class _Predicate:
    """The caller's `wait_for_function` predicate, turn by turn, as
    Playwright's poll runs it ([B340]): the script is evaluated once in a
    world, and when it produced a function, that function is called again on
    every turn after, with the argument (Playwright keeps it as
    `evaledExpression`); a script that is not a function is evaluated again on
    each turn. A world that goes takes the function with it, and the next turn
    evaluates the script in the new one."""

    def __init__(self, injected: InjectedScript, frame_id: str, params: Dict, *,
                 objects=None) -> None:
        self.injected = injected
        self.frame_id = frame_id
        self.params = params
        self.objects = objects
        #: (context, objectId) of the function, in the world that made it.
        self.function: Optional[tuple] = None
        #: The argument, decoded ONCE for the world the function lives in and
        #: kept across the turns (stock parses its arguments once, too); a new
        #: world has new objects, so a new one.
        self.argument: Optional[Argument] = None

    def turn(self, receivers=()) -> Optional[Dict]:
        """The value as a RemoteObject when JavaScript judges it truthy, None
        when not; a falsy object is released here. `ContextDestroyed` passes
        through, and any other failure releases the function first."""
        injected = self.injected
        context = injected.caller_context(self.frame_id)
        try:
            if self.function is None or self.function[0] != context:
                self.function = None
                self._drop_argument()
                remote = injected.evaluate_raw(
                    context, _as_script(self.params["expression"]))
                if remote.get("type") != "function":
                    return self._judged(context, remote)
                self.function = (context, remote["objectId"])
            if self.argument is None:
                self.argument = Argument(injected, context, self.frame_id,
                                         self.params.get("arg"), self.objects)
            return self._judged(context, _call_callers_function(
                injected, context, self.function[1], receivers, self.argument,
                by_value=False))
        except ContextDestroyed:
            self.function = None
            raise
        except BaseException:
            self.release()
            raise

    def _judged(self, context: str, remote: Dict) -> Optional[Dict]:
        if js_truthy(remote):
            return remote
        if "objectId" in remote:
            self.injected.release(context, remote["objectId"])
        return None

    def _drop_argument(self) -> None:
        argument, self.argument = self.argument, None
        if argument is not None:
            argument.release()

    def release(self) -> None:
        self._drop_argument()
        if self.function is not None:
            context, object_id = self.function
            self.function = None
            self.injected.release(context, object_id)


def _run_callers_code(injected: InjectedScript, frame_id: str, params: Dict,
                      receivers=(), *, by_value: bool,
                      world: str = "caller", objects=None) -> Dict:
    """THE ONE PLACE the caller's code runs ([B340]), the way Playwright's
    utility script runs it: the caller's text is evaluated as a script in the
    caller's world (`_as_script`), and when what it produced is a function,
    that function is called with the receivers and the argument. The engine's
    RemoteObject comes back, by value or by reference.

    ⛔ THE PAGE SEES THE CALLER'S TEXT AND NOTHING ELSE. Until [B340] it was
    put inside `(() => { const r = (TEXT); return typeof r === 'function' ?
    r(ARG) : r; })()`, which refused every statement ("missing ) in
    parenthetical" on `setTimeout(...);`, which Playwright runs) and was this
    package's own code around the caller's, in a place a page can look at. The
    call that follows is a protocol call like every other this server makes.

    Sent once ([B285]): a world that goes under it is `ContextDestroyed`. The
    function's reference is released after its call, and an object read by
    value after the read, so a call leaves nothing behind in the page.

    THE ARGUMENT IS READ BEFORE THE CODE RUNS, as Playwright's node side reads
    it (`_arguments.Argument`): a handle that cannot be used is refused with
    Playwright's own text and the caller's code never starts. `objects` is the
    registry the handles are looked up in.
    """
    context = (injected.context_id(frame_id) if world == "isolated"
               else injected.caller_context(frame_id))
    argument = Argument(injected, context, frame_id, params.get("arg"), objects)
    try:
        remote = injected.evaluate_raw(context, _as_script(params["expression"]))
        if remote.get("type") == "function":
            try:
                return _call_callers_function(injected, context, remote["objectId"],
                                              receivers, argument, by_value=by_value)
            finally:
                injected.release(context, remote["objectId"])
        if by_value and "objectId" in remote:
            try:
                return injected.call_raw(context, _READ,
                                         [{"objectId": remote["objectId"]}],
                                         by_value=True)
            finally:
                injected.release(context, remote["objectId"])
        return remote
    finally:
        argument.release()


def _round_px(value: float) -> int:
    """To the nearest whole pixel, halves up (Python's `round` goes to even: 0.5 -> 0, 1.5 -> 2)."""
    import math
    return int(math.floor(value + 0.5))


class ElementHandleDispatcher(Dispatcher):
    TYPE = "ElementHandle"
    METHODS = {
        "dispose": "op_dispose",
        "boundingBox": "op_bounding_box",
        "checkHitTarget": "op_check_hit_target",
        "evaluateExpression": "op_evaluate",
        "evaluateExpressionHandle": "op_evaluate_handle",
        "textContent": "op_text_content",
        "innerText": "op_inner_text",
        "innerHTML": "op_inner_html",
        "inputValue": "op_input_value",
        "getAttribute": "op_get_attribute",
        "scrollIntoViewIfNeeded": "op_scroll_into_view",
        "screenshot": "op_screenshot",
        "ownerFrame": "op_owner_frame",
        "contentFrame": "op_content_frame",
        "getProperty": "op_get_property",
        "getPropertyList": "op_get_property_list",
        "jsonValue": "op_json_value",
        # Actions. The wire names are the client's, read from `_element_handle`
        # rather than guessed: `selectOption` is camelCase and the other eight
        # are not, which is exactly the kind of asymmetry a guess gets wrong.
        "click": "op_click",
        "hover": "op_hover",
        "fill": "op_fill",
        "type": "op_type",
        "press": "op_press",
        "focus": "op_focus",
        "check": "op_check",
        "uncheck": "op_uncheck",
        "selectOption": "op_select_option",
        "setInputFiles": "op_set_input_files",
        # What the client sends a handle and this table lacked, each through the
        # path its sibling has: the Frame's queries with this element as root,
        # the injected script's state of THIS node, the actions of THIS node,
        # the caller's code with this element as its receiver.
        "querySelector": "op_query_selector",
        "querySelectorAll": "op_query_selector_all",
        "evalOnSelector": "op_eval_on_selector",
        "evalOnSelectorAll": "op_eval_on_selector_all",
        "isVisible": "op_is_visible",
        "isHidden": "op_is_hidden",
        "isEnabled": "op_is_enabled",
        "isDisabled": "op_is_disabled",
        "isChecked": "op_is_checked",
        "isEditable": "op_is_editable",
        "waitForElementState": "op_wait_for_element_state",
        "waitForSelector": "op_wait_for_selector",
        "dblclick": "op_dblclick",
        "tap": "op_tap",
        "selectText": "op_select_text",
        "dispatchEvent": "op_dispatch_event",
    }
    _LATER_METHODS = frozenset(("waitForSelector",))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    def call(self, method: str, params: Dict) -> Any:
        page = getattr(getattr(self, "frame", None), "page", None)
        if method != "dispose" and getattr(page, "_crashed", False):
            raise juggler.TargetClosedError("Page crashed")
        try:
            result = super().call(method, params)
        except (
            juggler.TargetClosedError,
            juggler.ProtocolError,
            ContextDestroyed,
            FrameDetached,
            NavigationError,
        ) as exc:
            if method != "dispose" and getattr(page, "_crashed", False):
                raise juggler.TargetClosedError("Page crashed") from exc
            if (
                isinstance(exc, juggler.ProtocolError)
                and "did not handle mouse event" in str(exc)
                and (getattr(page, "_announced_closed", False) or getattr(page, "disposed", False))
            ):
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                ) from exc
            raise
        if isinstance(result, Deferred) and method != "dispose":
            orig_work = result._work

            def _wrapped() -> Any:
                try:
                    return orig_work()
                except (
                    juggler.TargetClosedError,
                    juggler.ProtocolError,
                    ContextDestroyed,
                    FrameDetached,
                    NavigationError,
                ) as exc:
                    if getattr(page, "_crashed", False):
                        raise juggler.TargetClosedError("Page crashed") from exc
                    if (
                        isinstance(exc, juggler.ProtocolError)
                        and "did not handle mouse event" in str(exc)
                        and (getattr(page, "_announced_closed", False) or getattr(page, "disposed", False))
                    ):
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed"
                        ) from exc
                    raise

            result._work = _wrapped
        return result

    def __init__(self, server, frame: "FrameDispatcher", object_id: str,
                 preview: str = "", *, world: str = "utility",
                 remote: Optional[Dict] = None, node: bool = True,
                 context: Optional[str] = None) -> None:
        self.frame = frame
        self.object_id = object_id
        # ⛔ WHETHER THE UTILITY-WORLD OBJECT IS A NODE, and what a handle can
        # be handed to the caller's code as. A node crosses worlds (`Page.
        # adoptNode`); any other object of the utility world cannot, and the
        # properties `get_property` and `get_property_list` make are of it.
        # `context` is the caller's world a "caller" handle was born in: a
        # handle of a world that has gone is not the caller's to use any more.
        self.node = node
        self.context = context
        # A caller-world PRIMITIVE has no objectId: its value is the engine's
        # RemoteObject, kept here so `json_value` can answer it [B324].
        self.remote = remote or {}
        # ⛔ WHICH WORLD THE objectId BELONGS TO, and every operation below
        # runs there. Almost every handle is born in the utility world, where
        # the rest of this server lives. A value the CALLER'S code produced in
        # its own world is made into a handle by
        # `FrameDispatcher._handle_from_caller`: a node is adopted into
        # utility, anything else stays "caller". An objectId is not portable between
        # worlds, and until 0.36.0 only `json_value` read this field: every
        # other operation on an `evaluate_handle` or `wait_for_function` result
        # asked the utility world about an objectId it had never seen and
        # failed with "Cannot find object" [B324].
        self.world = world
        # Record the context that minted this objectId (when available) so
        # `op_dispose` never blocks waiting for a future context or sends a
        # release against a newer document's context after navigation.
        self._origin_context = context or self._current_context_nonblocking()
        # ⛔ THE PARENT IS THE FRAME, NOT THE PAGE, and the parent is not
        # bookkeeping: `_element_handle.py` does `self._frame = cast("Frame",
        # parent)` - the client learns which frame a handle belongs to from the
        # guid tree and from nothing else. With the Page as parent, every call
        # that reads a timeout off that frame died with
        # `'Page' object has no attribute '_timeout'`, an error that names
        # neither the handle nor the parentage.
        #
        # ⛔ Measured against the driver on the same session: it creates
        # ElementHandle as a child of Frame, and this server created it as a
        # child of Page. The protocol diff did not catch it because it compared
        # types, initializer fields and events - not PARENTAGE, which is now a
        # fourth dimension it checks.
        super().__init__(server, frame,
                         {"preview": preview or "JSHandle@node"})

    # ⛔ Same reason as `page` just above, one level further: an element handle
    # reaches the injected script through the frame and the page, and thirteen
    # call sites used to spell that path out.
    @property
    def injected(self) -> "InjectedScript":
        return self.page.injected


    @property
    def page(self) -> "PageDispatcher":
        return self.frame.page

    def _current_context_nonblocking(self) -> Optional[str]:
        page = getattr(self.frame, "page", None)
        injected = getattr(page, "injected", None)
        contexts = getattr(injected, "contexts", None)
        if isinstance(contexts, dict):
            world_name = CALLER_WORLD if self.world == "caller" else UTILITY_WORLD
            return contexts.get((self.frame.frame_id, world_name))
        return None

    def _handle_context(self) -> str:
        if self.world == "isolated":
            return self.injected.context_id(self.frame.frame_id)
        return self.injected.caller_context(self.frame.frame_id)

    def _in_caller(self, declaration: str, *args: Dict, by_value: bool) -> Dict:
        """`declaration` called in the handle's non-element world, with `null`
        where the utility world passes the injected script: the same
        declarations serve both worlds, so there is one of each."""
        return self.injected.call_raw(
            self._handle_context(), declaration,
            [{"value": None}, {"objectId": self.object_id}] + list(args),
            by_value=by_value)

    def op_dispose(self, params: Dict) -> Any:
        if self.object_id:
            contexts = getattr(self.injected, "contexts", None)
            if isinstance(contexts, dict):
                current = self._current_context_nonblocking()
                # Never block waiting for a future execution context during
                # cleanup: if the handle's context is gone (navigation, detach,
                # or crash), the engine already reclaimed the remote object.
                if current is not None and (
                    self._origin_context is None or self._origin_context == current
                ):
                    try:
                        self.injected.release(current, self.object_id)
                    except Exception:
                        pass
            elif self.world in ("caller", "isolated"):
                try:
                    self.injected.release(self._handle_context(), self.object_id)
                except Exception:
                    pass
            else:
                try:
                    self.injected.dispose(self.frame.frame_id, self.object_id)
                except Exception:
                    # ⛔ A handle whose context is already gone is not an error worth
                    # raising: the caller is tidying up, and the node it pointed at
                    # stopped existing on its own.
                    pass
        self.dispose()
        return None

    def op_bounding_box(self, params: Dict) -> Any:
        return {"value": self.injected.bounding_box(
            self.frame.frame_id, self.object_id)}

    def op_check_hit_target(self, params: Dict) -> Any:
        """Would an event at this MAIN-FRAME point land on this element?

        ⛔ NOT A PLAYWRIGHT METHOD, and the product no longer calls it: the
        server's own pointer (`pointer.py`) asks `Actions.hit_target` directly
        about the off-centre point it is about to aim at. It stays for whoever
        wants to ask the same question of a handle, and for the tests that pin
        the answer. The point is in the space `boundingBox` answers in, and the answer
        is the one the action's own check gives (`Actions.hit_target`): the
        same frame shift, the same shadow-aware test. A second hit test here
        would be a second definition of where a click lands.
        """
        point = params["point"]
        return {"value": self.page.actions.hit_target(
            self.frame.frame_id, self.object_id,
            (float(point["x"]), float(point["y"]))) == "done"}

    def op_evaluate(self, params: Dict) -> Any:
        """`handle.evaluate(fn, arg)` - and the SECOND argument is the point.

        ⛔ IT USED TO CALL `r(el)` AND DROP `arg` ON THE FLOOR, and that was
        not a corner: Playwright's contract is `fn(element, arg)`, so every
        caller passing data got `undefined` where their value should be. The
        expression then threw inside the page, the client turned it into an
        evaluation error, and callers that treat a failed probe as "no" - which
        is the sane way to write a probe - simply took the wrong branch in
        silence.

        ⛔ THE COST, MEASURED. The humanised cursor (then the client's, asking
        through `_hits`; the server's pointer asks the action's own hit test
        now) asked the element whether an off-centre point actually lands on
        it, passing `{x, y}` as exactly this argument. With `arg` dropped the check threw
        every single time, was caught, and answered False - so the landing
        override was never applied and EVERY click fell on the exact geometric
        centre of its element. That is the tell `_landing_override`'s own
        docstring describes: one exact number, identical in every install,
        readable from a single event. The whole landing feature was inert on
        this transport and nothing failed.

        It was found by diffing the protocol against the Node driver: the
        driver's `click` carried a `position` and ours did not.
        """
        if self.world in ("caller", "isolated"):
            return {"value": _serialize(_remote_value(_run_callers_code(
                self.injected, self.frame.frame_id, params, [self.object_id],
                by_value=True, world=self.world, objects=_object_lookup(self))))}
        return {"value": _serialize(self.frame._call_on_elements(
            self.frame.frame_id, [self.object_id], params))}

    def op_evaluate_handle(self, params: Dict) -> Any:
        """`handle.evaluate_handle(fn, arg)`: `fn(element, arg)` in the
        caller's (or isolated) world, as `op_evaluate`, and a HANDLE of what it
        returned (`_handle_from_caller`, as the frame's `evaluate_handle`)."""
        target_world = "isolated" if self.world == "isolated" else "caller"
        if self.world in ("caller", "isolated"):
            remote = _run_callers_code(
                self.injected, self.frame.frame_id, params, [self.object_id],
                by_value=False, world=target_world, objects=_object_lookup(self))
        else:
            remote = self.frame._call_on_elements(
                self.frame.frame_id, [self.object_id], params, by_value=False)
        return {"handle": self.frame._handle_from_caller(remote, world=target_world).channel}

    # ── the queries and the state of THIS element ───────────────────────────
    #
    # ⛔ THE FRAME'S, WITH THE ELEMENT AS ROOT. A selector asked of a handle is
    # looked for inside it (stock: `selectors.query(selector, options, this)`),
    # which is the Frame's own query with a root: one definition of how a
    # selector is resolved, entering frames included.
    def op_query_selector(self, params: Dict) -> Any:
        return self.frame._query_selector(params, root=self.object_id)

    def op_query_selector_all(self, params: Dict) -> Any:
        return self.frame._query_selector_all(params, root=self.object_id)

    def op_eval_on_selector(self, params: Dict) -> Any:
        return self.frame._eval_on_selector(params, root=self.object_id)

    def op_eval_on_selector_all(self, params: Dict) -> Any:
        return self.frame._eval_on_selector_all(params, root=self.object_id)

    def op_wait_for_selector(self, params: Dict) -> Any:
        """Wait for a descendant selector inside this element handle."""
        raw_selector = params["selector"]
        state = params.get("state") or "visible"
        timeout_s = self.frame._timeout(params)
        strict = self.frame._act_opts(params)["strict"]
        deadline = Deadline(timeout_s)
        while True:
            try:
                connected = self.injected.call(
                    self.frame.frame_id,
                    "(injected, el) => !!(el && el.isConnected)",
                    {"objectId": self.object_id},
                    timeout=deadline.left(),
                )
            except ContextDestroyed:
                raise
            except (EvaluationError, juggler.ProtocolError) as exc:
                emsg = str(exc)
                if any(
                    m in emsg
                    for m in ("notconnected", "detached", "Cannot find object", "not attached")
                ):
                    connected = False
                else:
                    raise
            if not connected:
                if state in ("hidden", "detached"):
                    return {"element": None}
                raise ProtocolException(_NOT_ATTACHED)

            frame_id, sel = self.frame._resolve_frame(
                raw_selector, root=self.object_id, allow_missing=True
            )
            if frame_id is None:
                if state in ("hidden", "detached"):
                    return {"element": None}
            else:
                scope = self.frame._scope(frame_id, self.object_id)
                matched = self.frame._first(frame_id, sel, scope, strict=strict)
                if state == "detached":
                    if not matched:
                        return {"element": None}
                    self.injected.dispose(frame_id, matched)
                elif state == "hidden":
                    if not matched:
                        return {"element": None}
                    try:
                        frame_vis = (
                            True
                            if frame_id == self.frame.frame_id
                            else self.frame._is_frame_visible(frame_id)
                        )
                        if not frame_vis or self.injected.element_state(
                            frame_id, matched, "hidden"
                        ):
                            return {"element": None}
                    finally:
                        self.injected.dispose(frame_id, matched)
                elif matched:
                    if state == "attached":
                        handle = ElementHandleDispatcher(
                            self.server, self.page.frame_for(frame_id), matched
                        )
                        return {"element": handle.channel}
                    frame_vis = (
                        True
                        if frame_id == self.frame.frame_id
                        else self.frame._is_frame_visible(frame_id)
                    )
                    if frame_vis and self.injected.element_state(
                        frame_id, matched, "visible"
                    ):
                        handle = ElementHandleDispatcher(
                            self.server, self.page.frame_for(frame_id), matched
                        )
                        return {"element": handle.channel}
                    self.injected.dispose(frame_id, matched)
            if deadline.passed():
                ms = round((timeout_s or 0) * 1000)
                raise TimeoutError(
                    f"Timeout {ms}ms exceeded. Waiting for {raw_selector!r} to be {state}"
                )
            time.sleep(deadline.slice(0.05))

    def _state(self, state: str, *, if_detached: Optional[bool] = None) -> bool:
        """The state of THIS node, read once and not waited for (stock's
        `Frame._elementState` with `:scope`). A node that is not in the
        document has none: Playwright's own error, or `if_detached` for the
        state that is only a "no" (`isVisible`)."""
        try:
            return self.injected.element_state(
                self.frame.frame_id, self.object_id, state)
        except EvaluationError as failure:
            if "error:notconnected" not in str(failure):
                raise
            if if_detached is None:
                raise ProtocolException(_NOT_ATTACHED) from failure
            return if_detached

    def op_is_visible(self, params: Dict) -> Any:
        return {"value": self._state("visible", if_detached=False)}

    def op_is_hidden(self, params: Dict) -> Any:
        return {"value": not self._state("visible", if_detached=False)}

    def op_is_enabled(self, params: Dict) -> Any:
        return {"value": self._state("enabled")}

    def op_is_disabled(self, params: Dict) -> Any:
        return {"value": self._state("disabled")}

    def op_is_checked(self, params: Dict) -> Any:
        return {"value": self._state("checked")}

    def op_is_editable(self, params: Dict) -> Any:
        return {"value": self._state("editable")}

    def op_wait_for_element_state(self, params: Dict) -> Any:
        """Wait until THIS node is in `state`: the injected script's own
        actionability check, asked again after 0, 20, 100, 100 and then 500 ms
        (stock's `ElementHandle.waitForElementState` through `_retryAction`).
        A node that left the document is not waited for: it never will be, and
        stock says so at once."""
        state = params["state"]
        deadline = Deadline(self.frame._timeout(params))
        turn = 0
        while True:
            verdict = self.injected.element_states(
                self.frame.frame_id, self.object_id, [state])
            if verdict.get("ok"):
                return None
            if verdict.get("missing") == "error:notconnected":
                raise ProtocolException(_NOT_ATTACHED)
            if deadline.passed():
                raise TimeoutError(
                    "Timeout %dms exceeded. Waiting for the element to be %s"
                    % (round(deadline.seconds * 1000), state))
            time.sleep(deadline.slice(_RETRY_WAITS[min(turn, len(_RETRY_WAITS) - 1)]))
            turn += 1

    def op_text_content(self, params: Dict) -> Any:
        return {"value": self.injected.text_content(
            self.frame.frame_id, self.object_id)}

    def op_inner_text(self, params: Dict) -> Any:
        val = self.injected.inner_text(self.frame.frame_id, self.object_id)
        return {"value": "" if val is None else val}

    def op_inner_html(self, params: Dict) -> Any:
        val = self.injected.inner_html(self.frame.frame_id, self.object_id)
        return {"value": "" if val is None else val}

    def op_input_value(self, params: Dict) -> Any:
        val = self.injected.input_value(self.frame.frame_id, self.object_id)
        return {"value": "" if val is None else val}

    def op_get_attribute(self, params: Dict) -> Any:
        return {"value": self.injected.get_attribute(
            self.frame.frame_id, self.object_id, params["name"])}

    def _utility_handle(self, remote: Dict, ctx_id: str) -> "ElementHandleDispatcher":
        """Wrap a utility-world RemoteObject, preserving primitives without an objectId."""
        object_id = (remote or {}).get("objectId") or ""
        is_node = bool(object_id and (remote or {}).get("subtype") == "node")
        return ElementHandleDispatcher(
            self.server,
            self.frame,
            object_id,
            world="utility",
            remote=remote or {},
            node=is_node,
            context=ctx_id if object_id else None,
        )

    def op_get_property(self, params: Dict) -> Any:
        if not self.object_id:
            return {"handle": ElementHandleDispatcher(
                self.server, self.frame, "", world=self.world,
                remote={"type": "undefined"}, node=False).channel}
        if self.world in ("caller", "isolated"):
            remote = self._in_caller("(injected, o, n) => o[n]",
                                   {"value": params["name"]}, by_value=False)
            return {"handle": self.frame._handle_from_caller(remote, world=self.world).channel}
        ctx_id = self._origin_context or self.injected.context_id(self.frame.frame_id)
        remote = self.injected.call_raw(
            ctx_id,
            "(o, n) => o[n]",
            [{"objectId": self.object_id}, {"value": params["name"]}],
            by_value=False,
        )
        return {"handle": self._utility_handle(remote, ctx_id).channel}

    def op_get_property_list(self, params: Dict) -> Any:
        """⛔ ONE HANDLE PER PROPERTY, and each one holds its value alive. On a
        large object this is the most expensive call in the file, which is why
        `json_value` exists and should be preferred when the values are
        serialisable."""
        if not self.object_id:
            return {"properties": []}
        if self.world in ("caller", "isolated"):
            names = self._in_caller(
                "(injected, o) => o === Object(o) ? Object.keys(o) : []",
                by_value=True).get("value") or []
            return {"properties": [
                {"name": name, "value": self.frame._handle_from_caller(self._in_caller(
                    "(injected, o, n) => o[n]", {"value": name},
                    by_value=False), world=self.world).channel}
                for name in names]}
        ctx_id = self._origin_context or self.injected.context_id(self.frame.frame_id)
        names = self.injected.call_raw(
            ctx_id,
            "(o) => o === Object(o) ? Object.keys(o) : []",
            [{"objectId": self.object_id}],
            by_value=True,
        ).get("value") or []
        out = []
        for name in names:
            remote = self.injected.call_raw(
                ctx_id,
                "(o, n) => o[n]",
                [{"objectId": self.object_id}, {"value": name}],
                by_value=False,
            )
            handle = self._utility_handle(remote, ctx_id)
            out.append({"name": name, "value": handle.channel})
        return {"properties": out}

    def op_json_value(self, params: Dict) -> Any:
        """The handle's value, read IN THE WORLD THE HANDLE LIVES IN.

        ⛔ Almost every handle here is a utility-world one and takes the first
        branch. The exception is what `waitForFunction` hands back: the
        caller's expression ran in the page's own world, so its result exists
        only there. Reading it through the utility world asks Juggler about an
        objectId that context has never seen, and the answer is not an error a
        caller can act on - it is an evaluation failure on a handle they were
        just given.
        """
        if not self.object_id:
            return {"value": _serialize(_remote_value(self.remote))}
        if self.world in ("caller", "isolated"):
            if self.world == "isolated":
                return {"value": _serialize(_remote_value(self._in_caller(
                    "(injected, o) => o", by_value=True)))}
            return {"value": _serialize(self.injected.json_value_in(
                self.frame.frame_id, "caller", self.object_id))}
        return {"value": _serialize(self.injected.call(
            self.frame.frame_id, "(injected, o) => o",
            {"objectId": self.object_id}))}

    def op_scroll_into_view(self, params: Dict) -> Any:
        """Bring the element into view, through the core's
        `InjectedScript.scroll_into_view`, the one the click path uses too.

        The core sends the engine's `Page.scrollIntoViewIfNeeded` (firefox-58):
        the page's own `scrollIntoView` through the Xray, only when the element
        is not in full view, centred. Until firefox-58 that command failed on
        every node [B184] and the core scrolled with a script in the page.
        A `rect` in the call is handed on; the public method sends none.
        """
        timeout_s = self.frame._timeout(params)
        deadline = Deadline(timeout_s)
        rect = params.get("rect")
        reason = "element is not visible"
        while True:
            try:
                state_res = self.injected.element_states(
                    self.frame.frame_id, self.object_id, ["stable"]
                )
            except (EvaluationError, juggler.ProtocolError) as exc:
                emsg = str(exc)
                if any(
                    m in emsg
                    for m in (
                        "notconnected",
                        "detached",
                        "Cannot find object",
                        "not attached",
                    )
                ):
                    raise ProtocolException(_NOT_ATTACHED) from exc
                raise
            if isinstance(state_res, dict) and not state_res.get("ok"):
                missing = str(state_res.get("missing") or "")
                if "notconnected" in missing:
                    raise ProtocolException(_NOT_ATTACHED)
                reason = (
                    "element is not stable"
                    if missing == "stable"
                    else f"element is not {missing or 'visible'}"
                )
            else:
                try:
                    self.injected.scroll_into_view(
                        self.frame.frame_id, self.object_id, rect
                    )
                    return None
                except (juggler.ProtocolError, EvaluationError) as exc:
                    emsg = str(exc)
                    if (
                        "detached" in emsg
                        or "notconnected" in emsg
                        or "Cannot find object" in emsg
                    ):
                        raise ProtocolException(_NOT_ATTACHED) from exc
                    if (
                        "does not have a layout object" in emsg
                        or "not visible" in emsg.lower()
                    ):
                        ctx_id = self.injected.contexts.get(
                            (self.frame.frame_id, UTILITY_WORLD)
                        )
                        fb = "error:notvisible"
                        if ctx_id is not None:
                            try:
                                r = self.injected.call_raw(
                                    ctx_id,
                                    _SCROLL_CONTENTS_FALLBACK_JS,
                                    [{"objectId": self.object_id}],
                                    by_value=True,
                                    timeout=deadline.left(),
                                )
                                fb = (
                                    r.get("value")
                                    if isinstance(r, dict)
                                    else "error:notvisible"
                                )
                            except (
                                ContextDestroyed,
                                EvaluationError,
                                juggler.ProtocolError,
                            ):
                                fb = "error:notvisible"
                        if fb == "done":
                            return None
                        if fb == "error:notconnected":
                            raise ProtocolException(_NOT_ATTACHED)
                        reason = "element is not visible"
                    else:
                        raise
            if deadline.passed():
                ms = round((timeout_s or 0) * 1000)
                raise TimeoutError(
                    f"Timeout {ms}ms exceeded.\n"
                    f"Call log:\n"
                    f"  - attempting scroll into view action\n"
                    f"  - retrying scroll into view action\n"
                    f"    - {reason}"
                )
            time.sleep(deadline.slice(0.05))

    def op_screenshot(self, params: Dict) -> Any:
        """A picture of this element: scroll it into view, take its box, and
        ask the page's own screenshot for exactly that rectangle.

        ⛔ THE BOX IS IN THE MAIN FRAME'S VIEWPORT, AND THE ENGINE'S CLIP IS IN
        DOCUMENT COORDINATES. `Page.getContentQuads` answers in the main frame's
        space whatever frame the element is in (it carries a node up every
        `<iframe>`, across processes), so the same box is right for an element
        of the page, of a frame of another site and of a frame nested in it.
        What is missing to reach the document is the main frame's scroll, read
        after the element has been scrolled in. The screenshot itself is the
        page's (`PageDispatcher.op_screenshot`): a second path would be a second
        place for the type, the quality and the scale to disagree.

        The rectangle is rounded to whole pixels outward-stable, the way
        Playwright's screenshotter does: the left and top edges to the nearest
        pixel, the size from the rounded right and bottom edges.
        """
        # An element with no layout object (display: none, detached) cannot be scrolled to: the engine says so
        # with an exception of its own. For the caller that is the same answer as an empty box.
        try:
            self.injected.scroll_into_view(self.frame.frame_id, self.object_id, None)
            box = self.injected.bounding_box(self.frame.frame_id, self.object_id)
        except Exception:
            box = None
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise ValueError("Element is not visible")
        page = self.page
        scroll = page.injected.evaluate(
            page.frame.frame_id, "({x: window.scrollX, y: window.scrollY})") or {"x": 0, "y": 0}
        left = _round_px(box["x"] + scroll["x"])
        top = _round_px(box["y"] + scroll["y"])
        right = _round_px(box["x"] + scroll["x"] + box["width"])
        bottom = _round_px(box["y"] + scroll["y"] + box["height"])
        clip = {"x": left, "y": top,
                "width": max(right - left, 1), "height": max(bottom - top, 1)}
        return page.op_screenshot(dict(params, clip=clip, _document_clip=True))

    def op_owner_frame(self, params: Dict) -> Any:
        return {"frame": self.frame.channel}

    def op_content_frame(self, params: Dict) -> Any:
        """The frame this element CONTAINS, for an iframe.

        ⛔ Answers null rather than raising when the element is not a frame
        owner: that is what the client expects, and raising would turn an
        ordinary "this div is not an iframe" into a failed script.
        """
        result = self.page.send("Page.describeNode",
                                {"frameId": self.frame.frame_id,
                                 "objectId": self.object_id}) or {}
        content_frame_id = result.get("contentFrameId")
        if not content_frame_id:
            return {"frame": None}
        frame = self.page.frame_for(content_frame_id)
        return {"frame": frame.channel}




# ── frame ───────────────────────────────────────────────────────────────────
    # ── acting on THIS element ──────────────────────────────────────────────
    #
    # Nine, and the number is a decision. The client offers fifty-five methods on
    # a handle and this driver served fourteen, all of them reads: every action
    # answered "no method 'click'", which is honest and useless. These are the
    # ones a person migrating from Playwright hits in the first hour -
    # `page.query_selector(...).click()` is ordinary code - and the rest keep
    # reporting themselves as missing rather than being filled in for symmetry.
    #
    # ⛔ THEY GO THROUGH THE SAME `actions` AND THE SAME HAND AS THE SELECTOR
    # VERSIONS, and that is the whole design. The pointer actions (click,
    # dblclick, hover, tap, check, uncheck) are drawn by `FrameDispatcher._by_hand`
    # (`Pointer.act`): a path onto the element, a landing point of the session's
    # own, and then the core's action with the hit-target check and the
    # actionability retry. They used to call `actions` directly, and the core's
    # approach with no client cursor is ONE `mousemove` onto the exact centre of the
    # element's box and a press there: a handle click was a jump to the centre where
    # the selector's was a walk, two click behaviours with two fingerprints, which
    # is the one thing this package exists not to have.
    #
    # What differs from a selector click is exactly what SHOULD differ: the node
    # is not looked up again, because a handle names one node and re-querying
    # would find a different element with the same description (the hand aims at
    # the handle's own object, `element=`); and the node is not disposed
    # afterwards, because the caller still holds it. The keyboard and text
    # actions (fill, type, press, focus, selectText, setInputFiles) have no hand to
    # draw: their rhythm lives in the core's action, which both doors call.
    #
    # The parameter helpers are the frame's. `self.frame._timeout` rather than a
    # copy: the rules for reading a timeout, a position and the pointer flags out
    # of a request are one thing, and two readers of one wire format drift.

    def _act_args(self, params: Dict) -> Dict:
        """⛔ THE PER-ACTION OPTIONS COME THROUGH HERE TOO, and that is why
        every operation on this class uses this helper rather than spelling the
        three arguments out. `strict` is inert on a handle - the node is given,
        not looked up - but `trial` and `force` are not, and an operation that
        built its own argument set would be the one written without them.
        """
        return {"timeout": self.frame._timeout(params),
                "frame_id": self.frame.frame_id,
                "element_id": self.object_id,
                **self.frame._act_opts(params)}

    def _by_hand(self, params: Dict, run: Callable[[Any, Any], Any]) -> Any:
        """A pointer action of THIS node with the session's hand in front of it: the Frame's own (`FrameDispatcher._by_hand`, the one
        walk), aimed at the handle's object and not at a selector. `run(position, timeout)` is the plain action; it takes the position
        and the timeout the hand chose, and everything else from `_act_args`."""
        return self.frame._by_hand(params, self.frame.frame_id, _HANDLE, run, element=self.object_id)

    def op_click(self, params: Dict) -> Any:
        pointer = self.frame._pointer(params)
        self.frame._waiting_after(params, lambda: self._by_hand(
            params, lambda position, timeout: self.frame.actions.click(
                _HANDLE, **{**self._act_args(params), "timeout": timeout},
                position=position, **pointer)))
        return None

    def op_hover(self, params: Dict) -> Any:
        self._by_hand(params, lambda position, timeout: self.frame.actions.hover(
            _HANDLE, **{**self._act_args(params), "timeout": timeout}, position=position))
        return None

    def op_dblclick(self, params: Dict) -> Any:
        pointer = self.frame._pointer(params)
        # dblclick sets its own clickCount; the caller's is not a second one.
        pointer.pop("clicks", None)
        self._by_hand(params, lambda position, timeout: self.frame.actions.dblclick(
            _HANDLE, **{**self._act_args(params), "timeout": timeout},
            position=position, **pointer))
        return None

    def op_tap(self, params: Dict) -> Any:
        _refuse_tap_if_no_touch_hardware(
            getattr(getattr(self.frame.page, "context", None), "browser", None)
        )
        self._by_hand(params, lambda position, timeout: self.frame.actions.tap(
            _HANDLE, **{**self._act_args(params), "timeout": timeout}, position=position))
        return None

    def op_select_text(self, params: Dict) -> Any:
        self.frame.actions.select_text(_HANDLE, **self._act_args(params))
        return None

    def op_dispatch_event(self, params: Dict) -> Any:
        self.frame.actions.dispatch_event(
            _HANDLE, params["type"], self.frame._event_init(params),
            **self._act_args(params))
        return None

    def op_check(self, params: Dict) -> Any:
        self._by_hand(params, lambda position, timeout: self.frame.actions.check(
            _HANDLE, **{**self._act_args(params), "timeout": timeout}, position=position))
        return None

    def op_uncheck(self, params: Dict) -> Any:
        self._by_hand(params, lambda position, timeout: self.frame.actions.uncheck(
            _HANDLE, **{**self._act_args(params), "timeout": timeout}, position=position))
        return None

    def op_fill(self, params: Dict) -> Any:
        self.frame.actions.fill(_HANDLE, params["value"], **self._act_args(params))
        return None

    def op_type(self, params: Dict) -> Any:
        """One key per character, and it does NOT clear first.

        The same distinction the selector version carries: `fill` replaces,
        `type` appends. Swapping them is how a field meant to hold `bar` ends up
        holding `foobar`.
        """
        self.frame.actions.type_text(_HANDLE, params["text"],
                                     delay=_key_delay(params) or 0.0,
                                     **self._act_args(params))
        return None

    def op_press(self, params: Dict) -> Any:
        self.frame._waiting_after(params, lambda: self.frame.actions.press(
            _HANDLE, params["key"], dwell_ms=_key_delay(params),
            **self._act_args(params)))
        return None

    def op_focus(self, params: Dict) -> Any:
        self.frame.actions.focus(_HANDLE, **self._act_args(params))
        return None

    def op_select_option(self, params: Dict) -> Any:
        chosen = self.frame.actions.select_option(
            None, params.get("options") or [], **self._act_args(params))
        return {"values": chosen or []}

    def op_set_input_files(self, params: Dict) -> Any:
        """⛔ THE DOOR `FileChooser.set_files()` COMES THROUGH, and it was shut.

        A chooser already holds the input element, so the client never sends a
        selector: it asks this dispatcher for `setInputFiles`, and until now
        there was no such method here. The refusal was honest - the dispatcher
        said the operation is inside the perimeter and therefore a gap - but a
        gap it was, and the whole listening half of the file-chooser feature
        led to it.

        Same action as the Frame's, same helper reading the request: one
        upload, not two.
        """
        self.frame.actions.set_input_files(
            _HANDLE, _upload_paths(self.server, params, self.frame.page.context),
            **self._act_args(params))
        return None

class FrameDispatcher(Dispatcher):
    TYPE = "Frame"
    METHODS = {
        "goto": "op_goto",
        "querySelector": "op_query_selector",
        "click": "op_click",
        "fill": "op_fill",
        "title": "op_title",
        "content": "op_content",
        "textContent": "op_text_content",
        "innerText": "op_inner_text",
        "innerHTML": "op_inner_html",
        "inputValue": "op_input_value",
        "getAttribute": "op_get_attribute",
        "isVisible": "op_is_visible",
        "isHidden": "op_is_hidden",
        "isEnabled": "op_is_enabled",
        "isDisabled": "op_is_disabled",
        "isChecked": "op_is_checked",
        "isEditable": "op_is_editable",
        "hover": "op_hover",
        "dblclick": "op_dblclick",
        "check": "op_check",
        "uncheck": "op_uncheck",
        "focus": "op_focus",
        "blur": "op_blur",
        "selectText": "op_select_text",
        "press": "op_press",
        "type": "op_type",
        "evaluateExpression": "op_evaluate",
        "evaluateExpressionHandle": "op_evaluate_handle",
        "querySelectorAll": "op_query_selector_all",
        "queryCount": "op_query_count",
        "waitForSelector": "op_wait_for_selector",
        "waitForFunction": "op_wait_for_function",
        "waitForTimeout": "op_wait_for_timeout",
        "setContent": "op_set_content",
        "evalOnSelector": "op_eval_on_selector",
        "evalOnSelectorAll": "op_eval_on_selector_all",
        "readAll": "op_read_all",
        "selectOption": "op_select_option",
        "setInputFiles": "op_set_input_files",
        "tap": "op_tap",
        "dispatchEvent": "op_dispatch_event",
        "dragAndDrop": "op_drag_and_drop",
        "frameElement": "op_frame_element",
        "expect": "op_expect",
        "resolveSelector": "op_resolve_selector",
        "ariaSnapshot": "op_aria_snapshot",
        "drop": "op_drop",
        "registerSelectorEngine": "op_register_selector_engine",
        "waitForElementState": "op_wait_for_element_state",
        "setTestIdAttributeName": "op_set_test_id",
        "addScriptTag": "op_add_script_tag",
        "addStyleTag": "op_add_style_tag",
    }
    _LATER_METHODS = frozenset((
        "goto",
        "setContent",
        "waitForLoadState",
        "waitForSelector",
        "waitForFunction",
        "waitForTimeout",
        "expect",
        "click",
        "dblclick",
        "hover",
        "tap",
        "check",
        "uncheck",
        "fill",
        "type",
        "press",
        "focus",
        "selectOption",
        "selectText",
        "setInputFiles",
        "dragAndDrop",
        "dispatchEvent",
    ))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    #: ⛔ A FRAME THAT LEFT THE PAGE STAYS HERE, and answers every call with Playwright's own error. The driver never
    #: disposes a Frame when it detaches (it disposes the Page, the contexts, the handles; the frames go with the page,
    #: or are collected when their bucket is full): a call on a detached frame reaches its dispatcher and is refused
    #: "Frame was detached". Disposing it on detach, as this class did, made the same call a call on a guid that no
    #: longer exists, and the client read it as `Target page, context or browser has been closed`: the page is not
    #: closed, and a script that handles "detached" (an iframe a framework removed) never saw it.
    detached = False

    def emit(self, method: str, params: Optional[Dict] = None) -> None:
        if method == "loadstate" and params:
            add_state = params.get("add")
            remove_state = params.get("remove")
            if (add_state is not None and add_state not in _PLAYWRIGHT_LOAD_STATES) or (
                remove_state is not None and remove_state not in _PLAYWRIGHT_LOAD_STATES
            ):
                return
            # ⛔ A LOAD STATE IS TOLD ONCE. The hand-over reconciles the frame with the lifecycle and the page's own listener then hears the
            # same `DOMContentLoaded`/`load`: whichever comes second finds the state already told and says nothing (a `page.on("load")`
            # that fired twice). A commit removes the states first, so the next document's are told again.
            state = params.get("add")
            told = bool(state) and not params.get("remove") and state in self.told_states
            if state in ("domcontentloaded", "load"):
                page = self.page
                with page._announce_lock:
                    # ⛔ KEPT FOR THE REPLAY EVEN WHEN THE CLIENT KNOWS IT ALREADY (from the snapshot of the initializer, or from the
                    # reconciliation): the replay after the announcement is what makes `page.on("load")` run for a popup that loaded
                    # before the client heard of it, once per frame and state.
                    if not page._announced and not any(
                            f is self and p.get("add") == state for f, p in page._said_before_announcement):
                        page._said_before_announcement.append((self, dict(params)))
                    if not told:
                        self._track_states(params)
                        super().emit(method, params)
                return
            if told:
                return
            self._track_states(params)
        super().emit(method, params)

    def _track_states(self, params: Dict) -> None:
        if params.get("add"):
            self.told_states.add(params["add"])
        if params.get("remove"):
            self.told_states.discard(params["remove"])

    def detach(self) -> None:
        """The frame left the page: its handles go (their frame is no more), the frame itself stays and refuses."""
        self.detached = True
        self.server.dispose_many(self.server.descendants_of(self), None)

    def call(self, method: str, params: Dict) -> Any:
        if self.detached:
            raise ProtocolException("Frame was detached")
        page = getattr(self, "page", None)
        if getattr(page, "_crashed", False) and method not in (
            "goto",
            "waitForTimeout",
            "setTestIdAttributeName",
            "registerSelectorEngine",
        ):
            raise juggler.TargetClosedError("Page crashed")
        try:
            result = super().call(method, params)
        except (
            juggler.TargetClosedError,
            juggler.ProtocolError,
            ContextDestroyed,
            FrameDetached,
            NavigationError,
        ) as exc:
            if getattr(page, "_crashed", False):
                raise juggler.TargetClosedError("Page crashed") from exc
            if (
                isinstance(exc, juggler.ProtocolError)
                and "did not handle mouse event" in str(exc)
                and (getattr(page, "_announced_closed", False) or getattr(page, "disposed", False))
            ):
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                ) from exc
            raise
        if isinstance(result, Deferred):
            orig_work = result._work

            def _wrapped() -> Any:
                try:
                    return orig_work()
                except (
                    juggler.TargetClosedError,
                    juggler.ProtocolError,
                    ContextDestroyed,
                    FrameDetached,
                    NavigationError,
                ) as exc:
                    if getattr(page, "_crashed", False):
                        raise juggler.TargetClosedError("Page crashed") from exc
                    if (
                        isinstance(exc, juggler.ProtocolError)
                        and "did not handle mouse event" in str(exc)
                        and (getattr(page, "_announced_closed", False) or getattr(page, "disposed", False))
                    ):
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed"
                        ) from exc
                    raise

            result._work = _wrapped
        return result

    def gc_bucket(self) -> str:
        """Playwright counts the main frame and the others apart (`frameDispatcher.ts`)."""
        return "MainFrame" if getattr(self, "parent_frame", None) is None else "Frame"

    def __init__(self, server, page: "PageDispatcher", frame_id: str,
                 url: str = "", name: str = "",
                 load_states: Optional[List[str]] = None,
                 parent_frame: Optional["FrameDispatcher"] = None,
                 told_commit: Any = None) -> None:
        self.page = page
        self.frame_id = frame_id
        #: Which commit of the lifecycle the client was last told (its place in the engine's stream): two documents at the same address
        #: and with the same name differ only by this (`PageDispatcher._reconcile_frame`).
        self.told_commit = told_commit
        self.parent_frame = parent_frame
        if parent_frame is None:
            self._frame_seq = 0
        else:
            next_seq = getattr(page, "_next_frame_seq", 0) + 1
            page._next_frame_seq = next_seq
            self._frame_seq = next_seq
        #: ⛔ Kept here because the INITIALIZER is a snapshot: the client reads
        #: the url from it once, at creation, and afterwards only from
        #: `navigated` events. A frame created before it navigates keeps an
        #: empty url forever unless something updates this.
        self.url = url
        #: The load states the client has been told this frame has (the initializer's, then each `loadstate`): what the hand-over of the
        #: page from its buffer to its dispatcher compares the lifecycle's states with (`PageDispatcher._reconcile_frame`).
        filtered_states = [
            s for s in (load_states or ["commit"]) if s in _PLAYWRIGHT_LOAD_STATES
        ] or ["commit"]
        self.told_states = set(filtered_states)
        #: The address the client has been TOLD (the initializer's, then each `navigated` once it has gone up). `url`
        #: is set a moment before the event is sent; a BindingCall waits for this one (`_announce_binding`).
        self.committed_url = url
        #: Same reason, and both navigation events report it: a same-document
        #: navigation carries no name, so it has to repeat the one the frame
        #: already has rather than blank it.
        self.name = name
        super().__init__(server, page if parent_frame else page.context,
                         {"url": url, "name": name,
                          "parentFrame": parent_frame.channel if parent_frame else None,
                          "loadStates": filtered_states})

    # ── the engines, which belong to the page ───────────────────────────────
    #
    # ⛔ PROPERTIES, AND THE POINT IS HOW MANY PLACES KNOW. A frame does its
    # work through three engines it does not own - the actionability loop, the
    # injected script and the lifecycle - and each one used to be reached by
    # climbing: `self.page.actions`, thirty-eight times across this class.
    # Thirty-eight places knew that the actions engine lives on the page. Now
    # one does, and thirty-eight read as what they mean.
    @property
    def actions(self) -> "Actions":
        return self.page.actions

    @property
    def injected(self) -> "InjectedScript":
        return self.page.injected

    @property
    def lifecycle(self) -> "Lifecycle":
        return self.page.lifecycle


    # ── navigation ──────────────────────────────────────────────────────────
    def _navigation_url(self, url: str) -> str:
        """The address `goto` navigates to: `url` resolved against the
        context's `baseURL`, as Playwright's server does in `goto`
        (`new URL(given, base).toString()`, and the given text as it is when
        that throws). Until [B342] `baseURL` was read nowhere in this server,
        so `goto("/empty.html")` with a base failed with "Invalid url".

        ⛔ RESOLVED BY THE ENGINE'S OWN URL PARSER, in the utility world, not
        with `urllib.parse.urljoin`: the URL standard and Python's RFC 3986
        join disagree at the edges (dot segments, special schemes,
        percent-encoding, hosts), and the address resolved here is the one the
        engine then navigates to, so one parser does both. It costs one
        evaluation, and only when the context has a base."""
        base = self.page.context.options.get("baseURL")
        if not base:
            if (
                isinstance(url, str)
                and url
                and "://" not in url
                and re.match(
                    r"^(?:localhost(?::\d+)?|\[[^\]]+\](?::\d+)?|"
                    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?::\d+)?|"
                    r"[a-zA-Z0-9-]+:\d+)(?:/|\?|#|$)",
                    url,
                )
            ):
                return "http://" + url
            return url
        return self.injected.call(
            self.frame_id,
            "(injected, given, base) => { try { return new URL(given, base).toString(); }"
            " catch (e) { return given; } }",
            url, base)

    def op_goto(self, params: Dict) -> Any:
        page = getattr(self, "page", None)
        target_url = self._navigation_url(params["url"])
        if params.get("referer") is not None and page is not None:
            page_headers = getattr(page, "_extra_headers", None) or ()
            ctx_headers = (
                getattr(getattr(page, "context", None), "options", None) or {}
            ).get("extraHTTPHeaders") or ()
            for hdr in (*page_headers, *ctx_headers):
                if (
                    isinstance(hdr, dict)
                    and str(hdr.get("name") or "").lower() == "referer"
                ):
                    raise ProtocolException(
                        f'"referer" is already specified as extra HTTP header at {target_url}'
                    )
        if page is not None and getattr(self, "parent_frame", None) is None:
            page._crashed = False
            clear_crashed = getattr(self.lifecycle, "clear_crashed", None)
            if clear_crashed is not None:
                clear_crashed()
            inj_clear = getattr(getattr(page, "injected", None), "clear_crashed", None)
            if inj_clear is not None:
                inj_clear()
        timeout_s = self._timeout(params)
        try:
            result = self.lifecycle.goto(
                target_url, frame_id=self.frame_id,
                until=params.get("waitUntil") or "load",
                timeout=timeout_s,
                referer=params.get("referer"))
        except (TimeoutError, juggler.ReplyTimeout) as exc:
            raise _prefix_timeout(
                exc, timeout_s, suffix=f" at {target_url}" if target_url else ""
            ) from exc
        except (NavigationError, juggler.ProtocolError) as exc:
            msg = str(exc)
            if target_url and target_url not in msg:
                msg = f"{msg} at {target_url}"
            raise type(exc)(msg) from exc
        # Navigation events come from the engine, not a snapshot taken when
        # goto's lifecycle wait finished: another navigation may follow it.
        # ⛔ `goto` answers with a Response CHANNEL or null, never with a URL.
        # `_frame.py` calls `from_nullable_channel` on it.
        #
        # ⛔ AND IT WAS HARDCODED TO null UNTIL 2026-09-08, WHICH WAS THE WHOLE
        # OF [B200]: the network layer was already right - the events, the
        # statuses and `expect_response` all worked - and only the RETURN VALUE
        # was missing, so nothing in this project saw it for a month because
        # nothing in this project reads what `goto` answers. Crawlee does, and
        # treats a None as a failed load, so every request it made failed.
        return {"response": self.page.navigation_response(
            result["navigationId"])}

    # ── reading ─────────────────────────────────────────────────────────────
    def op_title(self, params: Dict) -> Any:
        val = self.injected.title(self.frame_id)
        return {"value": "" if val is None else val}

    def op_content(self, params: Dict) -> Any:
        if params.get("includeShadow"):
            if isinstance(self.injected, InjectedScript):
                val = self.injected.evaluate(
                    self.frame_id,
                    """(() => {
                      const escapeAttr = s => String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;');
                      const escapeText = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                      const VOID = new Set(['area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr']);
                      const RAW = new Set(['script','style','xmp','iframe','noembed','noframes','plaintext','noscript']);
                      const ser = (node) => {
                        if (node.nodeType === 10) {
                          let d = '<!DOCTYPE ' + node.name;
                          if (node.publicId) d += ' PUBLIC "' + node.publicId + '"';
                          if (node.systemId) d += (node.publicId ? ' "' : ' SYSTEM "') + node.systemId + '"';
                          return d + '>';
                        }
                        if (node.nodeType === 3) {
                          const p = node.parentElement && node.parentElement.localName;
                          return RAW.has(p) ? node.nodeValue : escapeText(node.nodeValue);
                        }
                        if (node.nodeType === 8) return '<!--' + node.nodeValue + '-->';
                        if (node.nodeType === 1) {
                          const tag = node.localName;
                          let out = '<' + tag;
                          for (const attr of node.attributes) {
                            out += ' ' + attr.name + '="' + escapeAttr(attr.value) + '"';
                          }
                          out += '>';
                          if (VOID.has(tag)) return out;
                          const sr = node.shadowRoot;
                          if (sr && sr.mode === 'open') {
                            out += '<template shadowrootmode="open">';
                            for (const c of sr.childNodes) out += ser(c);
                            out += '</template>';
                          }
                          if (tag === 'template' && node.content) {
                            for (const c of node.content.childNodes) out += ser(c);
                          } else {
                            for (const c of node.childNodes) out += ser(c);
                          }
                          return out + '</' + tag + '>';
                        }
                        let out = '';
                        for (const c of node.childNodes) out += ser(c);
                        return out;
                      };
                      return ser(document);
                    })()""",
                )
            else:
                val = self.injected.content(self.frame_id, include_shadow=True)
        else:
            val = self.injected.content(self.frame_id)
        return {"value": "" if val is None else val}

    def op_query_selector(self, params: Dict) -> Any:
        return self._query_selector(params)

    def _query_selector(self, params: Dict, root: Optional[str] = None) -> Any:
        """`querySelector`, of the frame (`root` None: the document) or of an
        element handle (`root`: its objectId, so the match is looked for
        inside it, as stock's `FrameSelectors.query` with `scope`)."""
        frame_id, selector = self._resolve_frame(
            params["selector"], root=root, allow_missing=True
        )
        if frame_id is None:
            return {"element": None}
        object_id = self._first(frame_id, selector, self._scope(frame_id, root),
                                self._act_opts(params)["strict"])
        if not object_id:
            return {"element": None}
        handle = ElementHandleDispatcher(
            self.server, self.page.frame_for(frame_id), object_id)
        return {"element": handle.channel}

    def _enter(self, selector: str, root: Optional[str]):
        """`enter_frames`, with `root` the element the selector is looked for
        in (None: the document, and the call is the one a frame has always made)."""
        if root is None:
            return self.enter_frames(selector)
        return self.enter_frames(selector, root=root)

    def _scope(self, frame_id: str, root: Optional[str]) -> Optional[str]:
        """The root a selector's last chunk runs in: the element when the
        selector stayed in the element's frame, none once it entered another
        (stock's `resolveFrameForSelector`: `if (frame !== this.frame) scope =
        undefined`)."""
        return root if frame_id == self.frame_id else None

    def _first(self, frame_id: str, selector: str, root: Optional[str] = None,
               strict: bool = False) -> Optional[str]:
        """The objectId of the first match of `selector` in `frame_id`'s world
        (a node the caller must dispose), inside `root` when there is one and
        in the document when there is not. THE ONE PLACE a selector is
        resolved with an element as root."""
        if root is None:
            if strict:
                return self.injected.query_selector(frame_id, selector, strict=True)
            return self.injected.query_selector(frame_id, selector)
        return self.injected.call(frame_id, _QUERY_IN, {"objectId": root},
                                  selector, strict, by_value=False)

    def _all(self, frame_id: str, selector: str,
             root: Optional[str] = None) -> List[str]:
        """Every match of `selector`, as objectIds the caller must dispose;
        inside `root` when there is one. The list that held them is released
        here."""
        if root is None:
            return self.injected.query_selector_all(frame_id, selector)
        found = self.injected.call(frame_id, _QUERY_ALL_IN, {"objectId": root},
                                   selector, by_value=False)
        try:
            # ⛔ THE ARRAY IS READ ONCE, whatever its length: the core's own
            # `query_selector_all` asks for the length and then for each place
            # (N + 2 commands for N matches), and `properties` is the engine's
            # `Runtime.getObjectProperties`, which lists the places of the array
            # with the object of each node. The places are named "0", "1", ...
            # and are put in numeric order here, so "10" never comes before "2".
            places = self.injected.properties(
                self.injected.context_id(frame_id), found)
            indexed = sorted((int(place["name"]), place["value"].get("objectId"))
                             for place in places if place["name"].isdigit())
            return [object_id for _, object_id in indexed if object_id]
        finally:
            self.injected.dispose(frame_id, found)

    def _read(self, params: Dict, what: str, *args) -> Any:
        """A read of the element `params["selector"]` names, as Playwright's
        `_callOnElementOnceMatches` makes it: wait, within the caller's
        timeout, for an element to match, and read it.

        ⛔ UNTIL 0.34.1 IT DID NOT WAIT, AND IT READ THROUGH A HANDLE. It
        resolved once and failed with "no element matches" at once, where
        Playwright waits: `inner_text` on an element added 700 ms later failed
        immediately. And it was two commands, find then read, with a
        navigation able to fall between them: right after `goto` on a page
        that replaces itself the read was refused with the engine's raw
        `Failed to find execution context`, 5 times in 5 (2026-10-12,
        invisible_dots and here). `read_match` finds and reads in ONE command
        of values, which the core makes again in the frame's current world if
        the one it was aimed at has gone; this loop only waits for a match.
        """
        raw_selector = params["selector"]
        strict = self._act_opts(params)["strict"]
        deadline = Deadline(self._timeout(params))

        def expired(sel_label: str) -> TimeoutError:
            return TimeoutError(
                "Timeout %dms exceeded. Waiting for %r to match an element"
                % (round((deadline.seconds or 0) * 1000), sel_label))

        while True:
            frame_id, selector = self._resolve_frame(
                raw_selector, deadline=deadline
            )
            try:
                found, value = self.injected.read_match(
                    frame_id, selector, what, *args, strict=strict,
                    timeout=deadline.left())
            except FrameDetached:
                if deadline.passed() or not self._has_frame_control(raw_selector):
                    raise
                time.sleep(deadline.slice(0.05))
                continue
            except juggler.ReplyTimeout as exc:
                # The probe's bound is what was left of the caller's time, so
                # its running out IS the caller's time running out: this
                # read's timeout, not the probe's. Not asked of the clock
                # again: on Windows a wait can end before it says so. With no
                # limit the probe had no bound, and this is something else.
                if deadline.seconds is not None:
                    raise expired(selector) from exc
                raise
            if found:
                return {"value": value}
            if deadline.passed():
                raise expired(selector)
            time.sleep(deadline.slice(0.05))

    def op_text_content(self, params: Dict) -> Any:
        return self._read(params, "textContent")

    def op_inner_text(self, params: Dict) -> Any:
        res = self._read(params, "innerText")
        return {"value": "" if res.get("value") is None else res["value"]}

    def op_inner_html(self, params: Dict) -> Any:
        res = self._read(params, "innerHTML")
        return {"value": "" if res.get("value") is None else res["value"]}

    def op_input_value(self, params: Dict) -> Any:
        res = self._read(params, "inputValue")
        return {"value": "" if res.get("value") is None else res["value"]}

    def op_get_attribute(self, params: Dict) -> Any:
        return self._read(params, "attribute", params["name"])

    def _visibility(self, params: Dict, state: str) -> Any:
        """`is_visible` / `is_hidden` answer NOW, as in Playwright: they do not
        wait, and an element that is not there is not visible, and is hidden.
        Until 0.34.1 a missing element raised "no element matches"."""
        frame_id, selector = self._resolve_frame(
            params["selector"], allow_missing=True
        )
        if frame_id is None:
            return {"value": state == "hidden"}
        if frame_id != self.frame_id and not self._is_frame_visible(frame_id):
            return {"value": state == "hidden"}
        found, value = self.injected.read_match(
            frame_id, selector, "state", state,
            strict=self._act_opts(params)["strict"])
        return {"value": value if found else state == "hidden"}

    def op_is_visible(self, params: Dict) -> Any:
        return self._visibility(params, "visible")

    def op_is_hidden(self, params: Dict) -> Any:
        return self._visibility(params, "hidden")

    def op_is_enabled(self, params: Dict) -> Any:
        return self._read(params, "state", "enabled")

    def op_is_disabled(self, params: Dict) -> Any:
        return self._read(params, "state", "disabled")

    def op_is_checked(self, params: Dict) -> Any:
        return self._read(params, "state", "checked")

    def op_is_editable(self, params: Dict) -> Any:
        return self._read(params, "state", "editable")

    def op_evaluate(self, params: Dict) -> Any:
        """⛔ THE CALLER'S WORLD, not the utility one, and the distinction is
        the semantics of the API rather than a preference.

        `page.evaluate()` is the user's code, and it must see what the page
        added: its globals, its functions, the expandos a framework puts on
        nodes. The utility world sees the same DOM through a plain Xray, so
        those are exactly what it does NOT see. The caller's world (invisible-
        core's `evaluate_in_caller`, [B322]) sees them, and resolves every
        name the standard defines to the native definition: a site that
        wrapped `querySelector` to count its callers does not see this code's
        calls. Until firefox-49 this ran in the page's own realm, and a
        Cloudflare challenge refused the clearance of a session whose evaluate
        had looked up its token field.

        The first draft ran it in utility and it was caught by the opposite
        assertion to the one you would expect: a test checking that the PAGE
        cannot see a closed shadow root found that it could - because the code
        asking was not running as the page at all.

        Everything else in this file stays in utility on purpose. The
        caller's code leaves it, because the caller asked for the page's
        additions.
        """
        # ⛔ `repeatable` comes only from the fork's `evaluate_read`, a read
        # its caller declares free of effects: made again on the page that
        # replaced the one it went to. Everything else is the caller's code,
        # sent once ([B285]).
        target_world = "isolated" if params.get("isolated") is True else "caller"
        def attempt(deadline=None):
            return _remote_value(_run_callers_code(
                self.injected, self.frame_id, params, by_value=True,
                world=target_world, objects=_object_lookup(self)))
        if params.get("repeatable") is True:
            return {"value": _serialize(self.injected.in_current_world(
                attempt, timeout=30.0))}
        return {"value": _serialize(attempt())}

    # ── acting ──────────────────────────────────────────────────────────────
    # ⛔ frame-crossing selectors
    ENTER_FRAME = " >> internal:control=enter-frame >> "
    ANY_FRAME = "internal:control=any-frame"

    @staticmethod
    def _has_frame_control(selector: str) -> bool:
        return (
            "internal:control=enter-frame" in selector
            or "internal:control=any-frame" in selector
        )

    def _as_locator_safe(self, selector: str, *, lang: Optional[str] = None) -> str:
        try:
            res = self.injected.call(
                self.frame_id,
                "(injected, sel, lang) => injected.utils.asLocator(lang || injected._sdkLanguage, sel)",
                selector,
                lang,
            )
            if isinstance(res, str) and res:
                return res
        except Exception:
            pass
        return selector

    def _is_frame_visible(self, frame_id: str) -> bool:
        """True when `frame_id` and every ancestor `<iframe>` owner up to the
        main frame is visible."""
        page = getattr(self, "page", None)
        if page is None or not hasattr(page, "frame_for"):
            return True
        try:
            cur = page.frame_for(frame_id)
        except Exception:
            return True
        while cur is not None and getattr(cur, "parent_frame", None) is not None:
            parent = cur.parent_frame
            owner = None
            try:
                owner = self.injected.adopt(cur.frame_id, into=parent.frame_id)
                if not owner:
                    return False
                if not self.injected.element_state(parent.frame_id, owner, "visible"):
                    return False
            except Exception:
                return False
            finally:
                if owner:
                    try:
                        self.injected.dispose(parent.frame_id, owner)
                    except Exception:
                        pass
            cur = parent
        return True

    def _attached_descendant_frames(
        self, root_frame: "FrameDispatcher"
    ) -> List["FrameDispatcher"]:
        """Return `[root_frame]` followed by all attached, non-disposed
        descendant frames in tree order."""
        page = getattr(root_frame, "page", None)
        if page is None:
            return [root_frame]
        lifecycle = getattr(page, "lifecycle", None)
        children_by_parent: Dict[str, List[str]] = {}
        known_frames = getattr(lifecycle, "_frames", None)
        if isinstance(known_frames, dict):
            for fid, lf in list(known_frames.items()):
                if getattr(lf, "detached", False):
                    continue
                pid = getattr(lf, "parent", None)
                if pid:
                    children_by_parent.setdefault(pid, []).append(fid)
        with getattr(page, "_frames_lock", contextlib.nullcontext()):
            for fid, fd in list(getattr(page, "_frames", {}).items()):
                if getattr(fd, "detached", False) or getattr(fd, "disposed", False):
                    continue
                pf = getattr(fd, "parent_frame", None)
                if pf is not None:
                    lst = children_by_parent.setdefault(pf.frame_id, [])
                    if fid not in lst:
                        lst.append(fid)
        out: List["FrameDispatcher"] = []
        seen: set = set()
        stack: List["FrameDispatcher"] = [root_frame]
        while stack:
            cur = stack.pop(0)
            if cur.frame_id in seen or getattr(cur, "detached", False) or getattr(cur, "disposed", False):
                continue
            seen.add(cur.frame_id)
            out.append(cur)
            for child_fid in children_by_parent.get(cur.frame_id, ()):
                if child_fid in seen:
                    continue
                try:
                    child_disp = page.frame_for(child_fid)
                except Exception:
                    continue
                if not getattr(child_disp, "detached", False) and not getattr(child_disp, "disposed", False):
                    stack.append(child_disp)
        return out

    def _child_frames_inside_element(
        self, frame: "FrameDispatcher", scope_oid: str
    ) -> List["FrameDispatcher"]:
        """Return all attached descendant frames whose `<iframe>` sits inside
        (or is) `scope_oid` in `frame`."""
        page = getattr(frame, "page", None)
        if page is None:
            return []
        arr = None
        iframe_oids: List[str] = []
        try:
            arr = frame.injected.call(
                frame.frame_id, _CHILD_IFRAMES_IN, {"objectId": scope_oid},
                by_value=False,
            )
            if arr:
                places = frame.injected.properties(
                    frame.injected.context_id(frame.frame_id), arr
                )
                indexed = sorted(
                    (int(p["name"]), p["value"].get("objectId"))
                    for p in places
                    if p["name"].isdigit() and isinstance(p.get("value"), dict)
                )
                iframe_oids = [oid for _, oid in indexed if oid]
        except Exception:
            return []
        finally:
            if arr:
                try:
                    frame.injected.dispose(frame.frame_id, arr)
                except Exception:
                    pass
        result: List["FrameDispatcher"] = []
        seen_fids: set = set()
        try:
            for oid in iframe_oids:
                try:
                    described = page.send(
                        "Page.describeNode",
                        {"frameId": frame.frame_id, "objectId": oid},
                    ) or {}
                except Exception:
                    continue
                inner = described.get("contentFrameId")
                if not inner or inner in seen_fids:
                    continue
                try:
                    child = page.frame_for(inner)
                except Exception:
                    continue
                for desc in self._attached_descendant_frames(child):
                    if desc.frame_id not in seen_fids:
                        seen_fids.add(desc.frame_id)
                        result.append(desc)
        finally:
            for oid in iframe_oids:
                try:
                    frame.injected.dispose(frame.frame_id, oid)
                except Exception:
                    pass
        return result

    def _probe_steps(
        self,
        frame: "FrameDispatcher",
        steps: List[Tuple[str, str]],
        root: Optional[str],
        raw_selector: str,
        prefix_heads: List[str],
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Single non-blocking probe of parsed frame-control `steps`."""
        kind, head = steps[0]
        rest = steps[1:]
        if kind == "tail":
            return frame.frame_id, head, None

        if kind == "enter-frame":
            next_prefix = prefix_heads + ([head] if head else [])
            try:
                owner = frame._first(frame.frame_id, head, root, strict=True)
            except (ContextDestroyed, FrameDetached):
                return None, None, self._as_locator_safe(" >> ".join(next_prefix)) + ".content_frame"
            if not owner:
                return None, None, self._as_locator_safe(" >> ".join(next_prefix)) + ".content_frame"
            try:
                described = frame.page.send(
                    "Page.describeNode",
                    {"frameId": frame.frame_id, "objectId": owner},
                ) or {}
                inner = described.get("contentFrameId")
                if not inner:
                    try:
                        preview = frame.injected.call(
                            frame.frame_id,
                            "(injected, el) => injected.previewNode(el)",
                            {"objectId": owner},
                        ) or head
                    except Exception:
                        preview = head
                    raise ProtocolException(
                        f"<iframe> was expected, got {preview}"
                    )
            finally:
                try:
                    frame.page.injected.dispose(frame.frame_id, owner)
                except Exception:
                    pass
            next_frame = frame.page.frame_for(inner)
            return self._probe_steps(next_frame, rest, None, raw_selector, next_prefix)

        # kind == "any-frame"
        candidates: List[Tuple["FrameDispatcher", List[Tuple[str, str]], Optional[str]]] = []
        if not head and root is None:
            for cand in self._attached_descendant_frames(frame):
                candidates.append((cand, rest, None))
        else:
            scope_oids: List[str] = []
            owned_scope = False
            try:
                if head:
                    scope_oids = frame._all(frame.frame_id, head, root)
                    owned_scope = True
                elif root is not None:
                    scope_oids = [root]
            except (ContextDestroyed, FrameDetached):
                return None, None, self._as_locator_safe(raw_selector)
            try:
                if scope_oids:
                    if head:
                        first_kind, first_expr = rest[0]
                        scoped_first = (
                            first_kind,
                            f"{head} >> {first_expr}" if first_expr else head,
                        )
                        candidates.append((frame, [scoped_first] + rest[1:], root))
                    else:
                        candidates.append((frame, rest, root))
                    seen_child: set = {frame.frame_id}
                    for soid in scope_oids:
                        for child_fr in self._child_frames_inside_element(frame, soid):
                            if child_fr.frame_id not in seen_child:
                                seen_child.add(child_fr.frame_id)
                                candidates.append((child_fr, rest, None))
            finally:
                if owned_scope:
                    for soid in scope_oids:
                        try:
                            frame.injected.dispose(frame.frame_id, soid)
                        except Exception:
                            pass

        matched: List[Tuple[str, str]] = []
        seen_match_fids: set = set()
        for cand_frame, cand_steps, cand_root in candidates:
            try:
                res_fid, res_tail, _ = self._probe_steps(
                    cand_frame, cand_steps, cand_root, raw_selector, prefix_heads
                )
            except ProtocolException:
                raise
            except (ContextDestroyed, FrameDetached, EvaluationError, juggler.ProtocolError):
                continue
            if res_fid is None or res_tail is None:
                continue
            if res_fid in seen_match_fids:
                continue
            try:
                eff_root = cand_root if res_fid == cand_frame.frame_id else None
                cnt = self.injected.call(
                    res_fid,
                    _COUNT_MATCHES_IN,
                    {"objectId": eff_root} if eff_root else None,
                    res_tail,
                    timeout=2.0,
                ) or 0
            except (
                ContextDestroyed,
                FrameDetached,
                juggler.ReplyTimeout,
                juggler.ProtocolError,
                EvaluationError,
            ):
                continue
            if cnt > 0:
                seen_match_fids.add(res_fid)
                matched.append((res_fid, res_tail))
                if len(matched) > 1:
                    loc_str = self._as_locator_safe(raw_selector)
                    raise ProtocolException(
                        f"frameLocator() matched elements in multiple frames\n"
                        f"Call log:\n  - waiting for {loc_str}"
                    )
        if len(matched) == 1:
            return matched[0][0], matched[0][1], None
        return None, None, self._as_locator_safe(raw_selector)

    def _resolve_frame(
        self,
        selector: str,
        *,
        root: Optional[str] = None,
        deadline: Optional[Deadline] = None,
        allow_missing: bool = False,
    ) -> Tuple[Optional[str], str]:
        """Resolve a selector that may contain `enter-frame`, `any-frame`, or
        cross-frame `aria-ref=f<N>e<M>` into `(frame_id, tail)`."""
        if "enter_frames" in self.__dict__:
            if root is None:
                return self.enter_frames(selector)
            return self.enter_frames(selector, root=root)
        return self._resolve_frame_impl(
            selector, root=root, deadline=deadline, allow_missing=allow_missing
        )

    def _resolve_frame_impl(
        self,
        selector: str,
        *,
        root: Optional[str] = None,
        deadline: Optional[Deadline] = None,
        allow_missing: bool = False,
    ) -> Tuple[Optional[str], str]:
        start_frame: "FrameDispatcher" = self
        m_ref = _ARIA_REF_FRAME_RE.match(selector)
        if m_ref is not None:
            page_obj = getattr(self, "page", None)
            by_seq = getattr(page_obj, "frame_by_seq", None)
            target = by_seq(int(m_ref.group(1))) if callable(by_seq) else None
            if target is not None:
                start_frame = target
        steps = _split_frame_selector(selector, as_locator=self._as_locator_safe)
        if len(steps) == 1:
            return start_frame.frame_id, steps[0][1]

        while True:
            fid, tail, waiting_label = self._probe_steps(
                start_frame, steps, root, selector, []
            )
            if fid is not None and tail is not None:
                return fid, tail
            if allow_missing:
                return None, selector
            if deadline is None:
                raise ProtocolException(
                    f"the frame owner matched nothing while waiting for {waiting_label}"
                )
            if deadline.passed():
                ms = round((deadline.seconds or 0) * 1000)
                raise TimeoutError(
                    f"Timeout {ms}ms exceeded.\n"
                    f"Call log:\n  - waiting for {waiting_label}"
                )
            time.sleep(deadline.slice(0.05))

    def enter_frames(self, selector: str, root: Optional[str] = None):
        """`(frame_id, tail)` for a selector that crosses into an iframe.

        `root` is the element an element handle looks inside: the owner of the
        FIRST frame is looked for in it, and nothing after (stock's
        `scope: i === 0 ? scope : undefined`).
        """
        fid, tail = self._resolve_frame_impl(
            selector, root=root, deadline=None, allow_missing=False
        )
        assert fid is not None
        return fid, tail


    def _timeout(self, params: Dict) -> Optional[float]:
        return _caller_timeout(params)

    def _pointer(self, params: Dict) -> Dict:
        """`button`, `modifiers` and `clickCount`, read in ONE place.

        ⛔ THEY WERE NEVER READ AT ALL, and the operations looked complete
        because the click happened. `page.click(button="right")` produced a
        LEFT click - no `contextmenu` event, no error - and
        `modifiers=["Shift"]` produced a click whose `event.shiftKey` was
        false. Both are documented options of the API this package promises to
        answer, and both were dropped between the wire and the engine.

        ⛔ AND THE FIELD-COVERAGE GATE COULD NOT SEE IT, which is worth
        writing down rather than hiding: that gate compares what a CAPTURED
        session sent against what the code reads, and the captured session
        clicks once, with the left button and no modifier. A field nobody
        exercised is a field it cannot report. It was the e2e - the slowest and
        least clever instrument here - that caught this.

        ⛔ The masks are Firefox's, not Gecko's, and right and middle are
        swapped in the `buttons` encoding: both tables live in `keyboard.py`
        and are read from there rather than re-derived.
        """
        names = params.get("modifiers") or []
        mask = 0
        for name in names:
            if name == "ControlOrMeta":
                name = "Meta" if sys.platform == "darwin" else "Control"
            mask |= MODIFIER_MASK.get(name, 0)
        return {
            "button": _button(params.get("button")),
            # ⛔ A modifier the CALLER named is added to whatever the keyboard
            # is actually holding, never substituted for it: a click made
            # inside `keyboard.down("Shift")` and one made with
            # `modifiers=["Shift"]` must reach the page identically.
            "modifiers": mask,
            "clicks": int(params.get("clickCount") or 1),
            # ⛔ The wait between `mousedown` and `mouseup`, in milliseconds,
            # which is what Playwright documents `delay` to be for a click. It
            # was dropped here with the other three, so a press had no duration
            # at all and the caller had no way to give it one. It reads as an
            # override of the session's hand, not as the only rhythm available.
            "delay_ms": params.get("delay"),
        }

    def _act_opts(self, params: Dict) -> Dict:
        """Every per-action option the wire carries, read in ONE place.

        ⛔ ONE PLACE KNOWS THE NAMES OF THESE PARAMETERS, and that is the point
        of a helper this small. `trial` reaches seven operations, and seven
        copies of `params.get("trial")` is how the eighth gets written without
        one - which is exactly how it came to be accepted on 31 public
        signatures and read by nobody, so `click(trial=True)` clicked.

        ⛔ AND THAT SHAPE IS WHY THIS READS THREE OPTIONS RATHER THAN ONE.
        The helper used to answer only `trial`, so `strict` and `force` had to
        be wired option by option, action by action - and they never were: both
        were accepted by the public API and read by nobody. `strict` is the
        expensive one. Every Locator method sends `strict=True` (28 call sites
        in `_locator.py`), so `page.locator("button").click()` on a page with
        two buttons clicked the FIRST one instead of refusing - the automation
        acting on an element nobody chose, with nothing said. Reading them
        together means the ninth action cannot be written with one and without
        the others.

        What they MEAN lives in `Actions._retry`, the only thing that knows
        what actionable is. This just carries them across the wire.
        """
        raw_strict = params.get("strict")
        if raw_strict is None:
            ctx_opts = getattr(
                getattr(getattr(self, "page", None), "context", None),
                "options",
                None,
            )
            strict = (
                bool(ctx_opts.get("strictSelectors"))
                if isinstance(ctx_opts, dict)
                else False
            )
        else:
            strict = bool(raw_strict)
        opts: Dict[str, Any] = {
            "trial": bool(params.get("trial")),
            "strict": strict,
            "force": bool(params.get("force")),
        }
        if params.get("scroll") is not None:
            opts["scroll"] = params["scroll"]
        return opts

    def _position(self, params: Dict):
        """The caller's offset inside the element, or None.

        ⛔ ONE PLACE READS IT. Six pointer operations take it, and six copies
        of `params.get("position")` is exactly the shape that lets the seventh
        be written without it - which is how this option came to be dropped by
        all of them at once.
        """
        return self._point(params.get("position"))

    @staticmethod
    def _point(value: Any) -> Optional[Dict]:
        if isinstance(value, dict) and "x" in value and "y" in value:
            return value
        return None

    def _waiting_after(self, params: Dict, act: Callable[[], Any]) -> Any:
        """Run `act`, then wait for the navigations it set off, unless the
        caller passed `noWaitAfter`: Playwright's `waitForSignalsCreatedBy`,
        which its click and press run (dblclick, tap, hover and check do not).
        The page's main frame is the one waited on, as there.

        ⛔ WITHOUT IT A FORM SUBMITTED BY A CLICK WAS NOT THERE WHEN THE CLICK
        RETURNED. From Firefox 157 the submission is a planned navigation that
        starts after the click (the retail's dom.forms.submit_async_navigation):
        `page.click("input[type=submit]")` came back 7 ms before the POST was
        announced, so the requests read right after it were none, where 151 and
        Microsoft's client both had it (Playwright's own suite,
        test_should_parse_the_data_if_content_type_is_form_urlencoded, failed
        3/3). The engine reports the plan as Page.linkClicked, and
        `Lifecycle.wait_for_action_signals` waits it out.
        """
        if params.get("noWaitAfter"):
            return act()
        lifecycle, main = self.page.lifecycle, self.page.main_frame_id
        since = lifecycle.mark(main)
        deadline = Deadline(self._timeout(params))
        result = act()
        if getattr(self.page, "_announced_closed", False) or getattr(self.page, "disposed", False):
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        lifecycle.wait_for_action_signals(main, since, deadline.left(floor=0.05))
        return result

    def _by_hand(self, params: Dict, frame_id: str, selector: str,
                 run: Callable[[Any, Any], Any], *, element: Optional[str] = None) -> Any:
        """Run a pointer action with the hand of the session in front of it.

        ⛔ THE WALK ONTO THE ELEMENT IS DRAWN HERE, once, for every client: it
        used to be the in-process client's, so a client that was not ours sent
        one `Frame.click` and the page saw one `mousemove` (`pointer.py`).
        `run(position, timeout)` is the plain action; with no hand (humanising
        off, the engine's own expansion) it is all that happens, with the
        caller's own arguments.

        ⛔ ONE WALK FOR EVERY DOOR. An ElementHandle's pointer actions come through
        here too, with `element` the object id of the node they name: the hand then
        aims at THAT node (`selector` is not looked up) and leaves it undisposed.
        """
        hand = self.page.pointer
        if hand is None or not hand.active:
            return run(self._position(params), self._timeout(params))
        return hand.act(frame_id, selector, self._position(params),
                        self._timeout(params), run,
                        trial=self._act_opts(params)["trial"], element=element)

    def op_click(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._waiting_after(
                params,
                lambda: self._by_hand(
                    params, frame_id, selector,
                    lambda position, _t: self.actions.click(
                        selector, timeout=timeout_left, frame_id=frame_id,
                        **self._act_opts(params), position=position,
                        **self._pointer(params))),
            ),
            needs_visible_frame=True,
        )
        return None

    def op_dblclick(self, params: Dict) -> Any:
        pointer = self._pointer(params)
        # dblclick sets its own clickCount; the caller's is not a second one.
        pointer.pop("clicks", None)
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._by_hand(
                params, frame_id, selector,
                lambda position, _t: self.actions.dblclick(
                    selector, timeout=timeout_left, frame_id=frame_id,
                    **self._act_opts(params), position=position,
                    **pointer)),
            needs_visible_frame=True,
        )
        return None

    def op_hover(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._by_hand(
                params, frame_id, selector,
                lambda position, _t: self.actions.hover(
                    selector, timeout=timeout_left, frame_id=frame_id,
                    **self._act_opts(params), position=position)),
            needs_visible_frame=True,
        )
        return None

    def op_fill(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.fill(
                selector, params["value"],
                timeout=timeout_left, frame_id=frame_id,
                **self._act_opts(params)),
            needs_visible_frame=True,
        )
        return None

    def op_check(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._by_hand(
                params, frame_id, selector,
                lambda position, _t: self.actions.check(
                    selector, timeout=timeout_left, frame_id=frame_id,
                    **self._act_opts(params), position=position)),
            needs_visible_frame=True,
        )
        return None

    def op_uncheck(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._by_hand(
                params, frame_id, selector,
                lambda position, _t: self.actions.uncheck(
                    selector, timeout=timeout_left, frame_id=frame_id,
                    **self._act_opts(params), position=position)),
            needs_visible_frame=True,
        )
        return None

    def op_focus(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.focus(
                selector, timeout=timeout_left, frame_id=frame_id,
                **self._act_opts(params)),
        )
        return None

    def op_blur(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.blur(
                selector, timeout=timeout_left, frame_id=frame_id,
                **self._act_opts(params)),
        )
        return None

    def op_select_text(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.select_text(
                selector, timeout=timeout_left, frame_id=frame_id,
                **self._act_opts(params)),
            needs_visible_frame=True,
        )
        return None

    def op_press(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._waiting_after(
                params,
                lambda: self.actions.press(
                    selector, params["key"], timeout=timeout_left,
                    frame_id=frame_id, dwell_ms=_key_delay(params),
                    **self._act_opts(params)),
            ),
        )
        return None

    def op_type(self, params: Dict) -> Any:
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.type_text(
                selector, params["text"],
                timeout=timeout_left, frame_id=frame_id,
                delay=_key_delay(params) or 0.0,
                **self._act_opts(params)),
        )
        return None

    def op_select_option(self, params: Dict) -> Any:
        # ⛔ A bare string never reaches the option filter: it starts from
        # `matches = true` and narrows only on valueOrLabel / value / label /
        # index, so a plain string matches everything and picks the FIRST
        # option. Measured: ["b"] answered ['a'].
        chosen = _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.select_option(
                selector, params.get("options") or [], frame_id=frame_id,
                timeout=timeout_left, **self._act_opts(params)),
            needs_visible_frame=True,
        )
        return {"values": chosen or []}

    def op_set_input_files(self, params: Dict) -> Any:
        paths = _upload_paths(self.server, params, self.page.context)
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.set_input_files(
                selector, paths, timeout=timeout_left,
                frame_id=frame_id, **self._act_opts(params)),
        )
        return None

    def op_tap(self, params: Dict) -> Any:
        _refuse_tap_if_no_touch_hardware(
            getattr(getattr(self.page, "context", None), "browser", None)
        )
        # Stock's `Frame.tap` opens with this refusal (the handle's `tap` has none): without touch the page has no `ontouchstart` to hear it, so a tap that went on would answer success and do nothing.
        if not self.page.context.options.get("hasTouch"):
            raise ProtocolException(
                "The page does not support tap. Use hasTouch context option to enable touch support.")
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self._by_hand(
                params, frame_id, selector,
                lambda position, _t: self.actions.tap(
                    selector, timeout=timeout_left, frame_id=frame_id,
                    **self._act_opts(params), position=position)),
            needs_visible_frame=True,
        )
        return None

    def op_dispatch_event(self, params: Dict) -> Any:
        init = self._event_init(params)
        _run_in_frame(
            self,
            params,
            lambda frame_id, selector, timeout_left: self.actions.dispatch_event(
                selector, params["type"], init,
                timeout=timeout_left, frame_id=frame_id,
                **self._act_opts(params)),
        )
        return None

    @staticmethod
    def _event_init(params: Dict) -> Dict:
        """The `eventInit` of a `dispatchEvent`, as the plain dictionary the
        core builds the event from. THE ONE PLACE it is read, for a frame's
        selector and for an element handle.

        ⛔ THE ARGUMENT ARRIVES IN PLAYWRIGHT'S SERIALISED ENVELOPE, not as a
        plain value: `{"value": {...}, "handles": []}`. Passing it through is
        rejected by Juggler's closed-world schema with `Found property
        "<root>.args[3].handles" - [] which is not described in this scheme`,
        and the message names a field the caller never wrote. Nothing to do
        with frames: it failed on the main frame too, and only an iframe test
        happened to exercise it.

        ⛔ A HANDLE IN THE INIT IS REFUSED, NOT SENT AS null: the event is built
        in the utility world by the core, where the handle's object does not
        exist (stock takes it to the page's own world)."""
        refuse_handles(params.get("eventInit"), "dispatch_event's eventInit",
                       "the utility world, through the core")
        return _deserialize(params.get("eventInit")) or {}

    def op_drag_and_drop(self, params: Dict) -> Any:
        timeout = self._timeout(params)
        deadline = Deadline(timeout)
        src_fid, src_sel = self._resolve_frame(params["source"], deadline=deadline)
        dst_fid, dst_sel = self._resolve_frame(params["target"], deadline=deadline)
        assert src_fid is not None and dst_fid is not None
        source_position = self._point(params.get("sourcePosition"))
        target_position = self._point(params.get("targetPosition"))
        opts = self._act_opts(params)

        def run(sp: Optional[Dict], tp: Optional[Dict], to: Optional[float]) -> Any:
            return self.actions.drag_and_drop(
                src_sel,
                dst_sel,
                timeout=to,
                source_frame_id=src_fid,
                target_frame_id=dst_fid,
                source_position=sp,
                target_position=tp,
                **opts,
            )

        hand = self.page.pointer
        if hand is not None and hand.active and not opts["trial"]:
            hand.drag(
                src_fid, src_sel, source_position,
                dst_fid, dst_sel, target_position,
                timeout, run,
            )
        else:
            run(source_position, target_position, timeout)
        return None

    def op_set_content(self, params: Dict) -> Any:
        """⛔ Goes through `document.open/write/close` in the CALLER'S world.

        The utility world has an EXTENDED principal, and Gecko requires
        `document.open()` to run under a principal EQUAL to the document's, so
        from there it answers `The operation is insecure` every single time -
        the same defect the fork already fixed inside the driver. The caller's
        world has the page's principal.
        """
        wait_until = params.get("waitUntil") or "load"
        if wait_until not in _PLAYWRIGHT_LOAD_STATES:
            raise ProtocolException(
                "waitUntil: expected one of (load|domcontentloaded|networkidle|commit), got %r"
                % (wait_until,)
            )
        deadline = Deadline(self._timeout(params))
        for state in ("domcontentloaded", "load", "networkidle"):
            if state in self.told_states:
                self.emit("loadstate", {"remove": state})
        self.lifecycle.begin_content(self.frame_id)
        script = (
            "(async () => {"
            "  const html = %s;"
            "  const waitUntil = %s;"
            "  const add = EventTarget.prototype.addEventListener;"
            "  const rem = EventTarget.prototype.removeEventListener;"
            "  document.open();"
            "  let dcl = false;"
            "  let loaded = false;"
            "  let resolveDcl;"
            "  let resolveLoad;"
            "  const dclPromise = new Promise(r => { resolveDcl = r; });"
            "  const loadPromise = new Promise(r => { resolveLoad = r; });"
            "  const onDcl = () => { if (!dcl) { dcl = true; resolveDcl(); } };"
            "  const onLoad = () => { onDcl(); if (!loaded) { loaded = true; resolveLoad(); } };"
            "  add.call(document, 'DOMContentLoaded', onDcl, { once: true });"
            "  add.call(window, 'load', onLoad, { once: true });"
            "  document.write(html);"
            "  document.close();"
            "  if (!dcl && document.readyState === 'complete') { onDcl(); }"
            "  if (waitUntil === 'domcontentloaded') {"
            "    if (!dcl) { await dclPromise; }"
            "    if (!loaded) { rem.call(window, 'load', onLoad); }"
            "  } else if (waitUntil === 'load' || waitUntil === 'networkidle') {"
            "    if (!loaded) { await loadPromise; }"
            "  } else {"
            "    if (!dcl) { rem.call(document, 'DOMContentLoaded', onDcl); }"
            "    if (!loaded) { rem.call(window, 'load', onLoad); }"
            "  }"
            "  return { dcl, loaded };"
            "})()"
            % (_js_string(params["html"]), _js_string(wait_until))
        )
        try:
            outcome = self.injected.evaluate_in_caller(
                self.frame_id,
                script,
                by_value=True,
                timeout=deadline.left(),
            )
        except juggler.ReplyTimeout as exc:
            if deadline.seconds is not None:
                raise TimeoutError(
                    "Timeout %dms exceeded. Waiting for set_content(%s)"
                    % (round(deadline.seconds * 1000), wait_until)
                ) from exc
            raise
        reached = ["commit"]
        if isinstance(outcome, dict):
            if outcome.get("dcl") or outcome.get("loaded"):
                reached.append("domcontentloaded")
            if outcome.get("loaded"):
                reached.append("load")
        elif wait_until in ("load", "networkidle"):
            reached.extend(("domcontentloaded", "load"))
        elif wait_until == "domcontentloaded":
            reached.append("domcontentloaded")
        self.lifecycle.finish_content(self.frame_id, reached)
        for state in reached:
            self.emit("loadstate", {"add": state})
        if wait_until == "networkidle":
            try:
                self.lifecycle.wait_for_state(
                    self.frame_id,
                    "networkidle",
                    timeout=deadline.left(floor=0.05),
                )
            except (TimeoutError, juggler.ReplyTimeout) as exc:
                if deadline.seconds is not None:
                    raise TimeoutError(
                        "Timeout %dms exceeded. Waiting for set_content(%s)"
                        % (round(deadline.seconds * 1000), wait_until)
                    ) from exc
                raise
        return None

    def op_wait_for_timeout(self, params: Dict) -> Any:
        # `waitTimeout`, not `timeout`, because that is what the client sends.
        # Playwright's protocol.yml declares this one parameter under its own
        # name precisely BECAUSE `timeout` is reserved on this channel: every
        # other call carries a per-call action timeout under that key, and
        # `_connection.py` rewrites it on the way out.
        #
        # Reading the wrong key made this a no-op that reported success. A
        # request for 2000ms returned in 1ms, in both the sync and the async
        # API, and in every caller of either, for as long as this server has
        # existed. Nothing failed, so nothing showed.
        #
        # ⛔ THE CLIENT IS NOT THE PLACE TO FIX THIS. `_pw/_impl/_frame.py` is
        # vendored upstream Playwright and its line is correct; patching it
        # there would leave this defect in the code this project owns, and the
        # next re-vendor would silently undo the repair.
        total_s = (params.get("waitTimeout") or 0) / 1000.0
        if total_s <= 0:
            return None
        deadline = time.monotonic() + total_s
        page = getattr(self, "page", None)
        lifecycle = getattr(page, "lifecycle", None)
        shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
        while True:
            if (
                self.disposed
                or self.detached
                or getattr(page, "disposed", False)
                or getattr(page, "_announced_closed", False)
                or getattr(lifecycle, "_gone", False)
                or (shutdown_ev is not None and shutdown_ev.is_set())
            ):
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            step = min(0.2, left)
            if shutdown_ev is not None:
                shutdown_ev.wait(step)
            else:
                time.sleep(step)

    def op_wait_for_load_state(self, params: Dict) -> Any:
        timeout_s = self._timeout(params)
        try:
            self.lifecycle.wait_for_state(
                self.frame_id, params.get("state") or "load",
                timeout=timeout_s)
        except (TimeoutError, juggler.ReplyTimeout) as exc:
            raise _prefix_timeout(exc, timeout_s) from exc
        return None

    def op_wait_for_selector(self, params: Dict) -> Any:
        raw_selector = params["selector"]
        state = params.get("state") or "visible"
        timeout_s = self._timeout(params)
        strict = self._act_opts(params)["strict"]
        if "enter_frames" in self.__dict__:
            frame_id, selector = self.enter_frames(raw_selector)
            try:
                object_id = self.actions.wait_for_selector(
                    selector, state=state, timeout=timeout_s,
                    frame_id=frame_id, strict=strict)
            except (TimeoutError, juggler.ReplyTimeout) as exc:
                raise _prefix_timeout(exc, timeout_s) from exc
            if object_id is None:
                return {"element": None}
            handle = ElementHandleDispatcher(
                self.server, self.page.frame_for(frame_id), object_id)
            return {"element": handle.channel}

        deadline = Deadline(timeout_s)
        while True:
            if state in ("hidden", "detached"):
                frame_id, selector = self._resolve_frame_impl(
                    raw_selector, deadline=deadline, allow_missing=True
                )
                if frame_id is None:
                    return {"element": None}
                if (
                    state == "hidden"
                    and frame_id != self.frame_id
                    and not self._is_frame_visible(frame_id)
                ):
                    return {"element": None}
            else:
                frame_id, selector = self._resolve_frame_impl(
                    raw_selector, deadline=deadline, allow_missing=False
                )
                assert frame_id is not None
                if (
                    state == "visible"
                    and frame_id != self.frame_id
                    and not self._is_frame_visible(frame_id)
                ):
                    if deadline.passed():
                        ms = round((timeout_s or 0) * 1000)
                        raise TimeoutError(
                            f"Timeout {ms}ms exceeded.\n"
                            f"Call log:\n  - element is inside a hidden frame, retrying"
                        )
                    time.sleep(deadline.slice(0.05))
                    continue
            try:
                object_id = self.actions.wait_for_selector(
                    selector, state=state, timeout=deadline.left(),
                    frame_id=frame_id, strict=strict)
            except FrameDetached:
                if state in ("hidden", "detached"):
                    return {"element": None}
                if deadline.passed() or not self._has_frame_control(raw_selector):
                    raise
                time.sleep(deadline.slice(0.05))
                continue
            except (TimeoutError, juggler.ReplyTimeout) as exc:
                raise _prefix_timeout(exc, timeout_s) from exc
            if object_id is None:
                return {"element": None}
            handle = ElementHandleDispatcher(
                self.server, self.page.frame_for(frame_id), object_id)
            return {"element": handle.channel}

    def _call_on_elements(self, frame_id: str, elements: List[str],
                          params: Dict, *, as_array: bool = False,
                          by_value: bool = True) -> Any:
        """The caller's code on elements this server holds in the utility
        world, run in the caller's world by `_run_callers_code` with the
        elements as its receivers, or as ONE array of them (`as_array`, for
        `eval_on_selector_all`). THE ONE PLACE element-scoped caller code
        runs [B322].

        `handle.evaluate`, `eval_on_selector` and `eval_on_selector_all` run
        the caller's code as much as `evaluate` does, so they run where it
        runs. Until firefox-49 they ran in the utility world, behind a plain
        Xray, where what the page added to a node (`el.__vue__`, the methods
        of a custom element's class) does not exist, while Playwright runs
        them as the page. The elements cross with `Page.adoptNode` (the same
        node, in the other world) and the copies are released after the call.
        The caller's code is sent once ([B285]); finding the elements is this
        package's read, made before it. The caller's code never sees this
        package's script.

        `by_value=False` answers the engine's RemoteObject of what the code
        returned instead of its value, for `_handle_from_caller`
        (`evaluate_handle` of an element handle)."""
        context = self.injected.caller_context(frame_id)
        adopted: List[str] = []
        array: Optional[str] = None
        try:
            if as_array and isinstance(self.injected, InjectedScript):
                array = self.injected.adopt_array_to_caller(frame_id, elements)
                if array is None:
                    raise ProtocolException(_NOT_ATTACHED)
                receivers = [array]
            else:
                for element in elements:
                    copy = self.injected.node_to_caller(frame_id, element)
                    if not copy:
                        raise ProtocolException(_NOT_ATTACHED)
                    adopted.append(copy)
                receivers = adopted
                if as_array:
                    array = self.injected.call_raw(
                        context, _ARRAY, [{"objectId": a} for a in adopted],
                        by_value=False)["objectId"]
                    receivers = [array]
            remote = _run_callers_code(
                self.injected, frame_id, params, receivers, by_value=by_value,
                objects=_object_lookup(self))
            return _remote_value(remote) if by_value else remote
        finally:
            if array:
                self.injected.release(context, array)
            for copy in adopted:
                self.injected.release(context, copy)

    def _handle_from_caller(self, remote: Dict, *,
                            world: str = "caller") -> "ElementHandleDispatcher":
        """A handle for a value the CALLER'S code produced in its world.
        THE ONE PLACE such a handle is made [B324].

        A node is adopted into the utility world, where every element read and
        action of this server runs - the same node, as `add_script_tag` and
        `fileChooserOpened` hand theirs back - and its caller-world objectId is
        released. Any other object, and a primitive, stays in the world that
        produced it (`caller` or `isolated`), and its handle's operations run
        there."""
        object_id = remote.get("objectId")
        if object_id and remote.get("subtype") == "node":
            if world == "isolated":
                return ElementHandleDispatcher(self.server, self, object_id)
            adopted = self.injected.adopt(self.frame_id, object_id)
            if not adopted:
                raise ProtocolException(
                    "the node the expression returned could not be handed back")
            self.injected.release(self.injected.caller_context(self.frame_id), object_id)
            return ElementHandleDispatcher(self.server, self, adopted)
        handle_ctx = (
            (self.injected.context_id(self.frame_id) if world == "isolated"
             else self.injected.caller_context(self.frame_id))
            if object_id else None
        )
        return ElementHandleDispatcher(
            self.server, self, object_id or "", world=world, remote=remote,
            context=handle_ctx)

    def op_wait_for_function(self, params: Dict) -> Any:
        """Poll the CALLER'S expression until it is truthy.

        ⛔ IN THE CALLER'S WORLD, and it used to poll in the utility one.
        `wait_for_function` has exactly the semantics of `evaluate`: it is the
        caller asking to run THEIR code against the page. From behind a plain
        Xray a page global does not exist, so an expression like
        `() => !!window.Fingerprint` is false forever and the call dies on its
        own timeout naming an expression that was true in the page all along.

        ⛔ Measured: five e2e tests - every one that waits for a real detector
        library to finish - failed on this transport and passed on the driver.
        Nothing else in the suite waits on a page global, which is why 181 of
        186 were green and the gap looked like a detector problem.

        ⛔ AND IT LEAVES THE UTILITY WORLD for the same reason as
        `op_evaluate`, into the same caller's world, where the standard APIs
        the predicate calls are the native ones ([B322]). What the predicate
        reads of the page's own additions is still the page's, so the interval
        stays coarse.
        """
        timeout_s = self._timeout(params)
        deadline = Deadline(timeout_s)
        expression = params["expression"]
        polling_ms = params.get("pollingInterval")
        if polling_ms is not None:
            try:
                interval_s = float(polling_ms) / 1000.0
            except (TypeError, ValueError) as exc:
                raise ProtocolException(
                    f"invalid pollingInterval: {polling_ms!r}"
                ) from exc
            if interval_s < 0:
                raise ProtocolException(
                    f"Cannot poll with non-positive interval: {polling_ms!r}"
                )
        else:
            interval_s = 0.05

        raw_selector = params.get("selector")
        strict = (
            True
            if "strict" not in params or params["strict"] is None
            else self._act_opts(params)["strict"]
        )
        predicate: Optional[_Predicate] = None
        predicate_fid: Optional[str] = None
        if not raw_selector:
            predicate = _Predicate(self.injected, self.frame_id, params,
                                   objects=_object_lookup(self))
            predicate_fid = self.frame_id
        first = True
        def _timeout_err() -> TimeoutError:
            ms = round((timeout_s or 0) * 1000)
            return TimeoutError(
                "Timeout %dms exceeded. the expression never became truthy in %.0fs: %s"
                % (ms, timeout_s or 0, expression[:120])
            )

        def _release_pred() -> None:
            if predicate is not None:
                predicate.release()

        while True:
            if not first and deadline.passed():
                _release_pred()
                raise _timeout_err()
            first = False
            target_fid = self.frame_id
            if raw_selector:
                remote = None
                adopted: Optional[str] = None
                adopted_ctx: Optional[str] = None
                try:
                    resolved_fid, sel = self._resolve_frame(
                        raw_selector, allow_missing=True
                    )
                    if resolved_fid is not None:
                        target_fid = resolved_fid
                        el_oid = self._first(target_fid, sel, strict=strict)
                        if el_oid:
                            try:
                                adopted = self.injected.node_to_caller(
                                    target_fid, el_oid
                                )
                            finally:
                                self.injected.dispose(target_fid, el_oid)
                            if adopted:
                                adopted_ctx = self.injected.caller_context(target_fid)
                                if predicate is None or predicate_fid != target_fid:
                                    _release_pred()
                                    predicate = _Predicate(
                                        self.injected, target_fid, params,
                                        objects=_object_lookup(self),
                                    )
                                    predicate_fid = target_fid
                                remote = predicate.turn(receivers=(adopted,))
                except (ContextDestroyed, FrameDetached):
                    remote = None
                finally:
                    if adopted and adopted_ctx:
                        try:
                            self.injected.release(adopted_ctx, adopted)
                        except Exception:
                            pass
            else:
                assert predicate is not None
                try:
                    remote = predicate.turn()
                except ContextDestroyed:
                    remote = None
            if remote is not None:
                _release_pred()
                # ⛔ A HANDLE, NEVER None. `_frame.py` wraps this reply in
                # `from_channel(...)`, so answering None is not "no handle" -
                # it is `AttributeError: 'NoneType' object has no attribute
                # '_object'` raised inside the client on a call that had just
                # succeeded. It stayed hidden while the poll timed out first.
                target_frame = (
                    self.page.frame_for(target_fid)
                    if target_fid != self.frame_id and hasattr(self.page, "frame_for")
                    else self
                )
                return {"handle": target_frame._handle_from_caller(remote).channel}
            remaining = deadline.left()
            if remaining is not None and remaining <= 0:
                _release_pred()
                # A TimeoutError, which the client receives as Playwright's,
                # as upstream raises for this wait (until 0.34.0 a plain Error).
                raise _timeout_err()
            if remaining is not None and interval_s > 0 and interval_s >= remaining:
                time.sleep(remaining)
                _release_pred()
                raise _timeout_err()
            step = interval_s if remaining is None else min(interval_s, remaining)
            if step > 0:
                time.sleep(step)

    def op_expect(self, params: Dict) -> Any:
        """`expect(...)`: the condition polled until it holds, within the
        caller's timeout, as Playwright's server does.

        ⛔ UNTIL 0.34.1 NO `expect` ON A LOCATOR COULD PASS. This answered ONE
        probe with `{matches, received}`, on the belief that the client
        retries; the client of this fork does not (`_frame.py` `_expect`): it
        sends once, takes a reply as success and an error carrying
        `errorDetails` as failure, and its channel unwraps a one-key result,
        so a two-key answer failed with an empty AssertionError. Every
        `to_be_*` and `to_have_count` failed, whatever the page held
        (2026-10-12). Polling is the server's, and so is the verdict:
        `isNot` inverts it, and a condition that never held is
        `ExpectNotMet` with the last value seen.

        ⛔ AND WHAT IS POLLED IS PLAYWRIGHT'S OWN READING ([B328]). Until 0.38
        this file re-wrote the conditions one by one, in Python, and had
        written two families: `to.have.count` and the `to.be.*` states.
        Everything else - `to_have_text`, `to_have_value`, `to_have_attribute`,
        `to_have_class`, `to_be_in_viewport`, `to_have_title`, `to_have_url`,
        `to_be_focused`, `to_be_empty`, `to_have_js_property`, `to_have_values`
        and the rest - answered "is not implemented yet", and Playwright's own
        suite was red on every one of them. The injected script this package
        already ships carries Playwright's `expect`, every condition of it, so
        the reading is that one function, called the way Playwright's server
        calls it (`_expectInternal` in `frames.ts`), and there is no second
        definition to fall behind. What stays here is what is the server's
        there too: the polling, the strict check, and the verdict.

        A JavaScript error in the reading - a strict-mode violation, a
        `to_have_values` on something that is not a multiple select - ends the
        wait at once and travels as the message, as upstream: it is not a
        condition that a later page could make hold.
        """
        expression = params.get("expression") or ""
        selector = params.get("selector")
        is_not = bool(params.get("isNot"))
        deadline = Deadline(self._timeout(params))
        last: Optional[Dict] = None
        # ⛔ THE CALL LOG, line for line where Playwright writes it ([B341]):
        # the title and the timeout (its dispatcher), what is waited for
        # (`frames.ts` `expect`), and each reading (`_expectInternal`). Until
        # [B341] a failed expect said what was expected and what was seen, and
        # nothing of the wait in between.
        call = current_call()
        locator_str: Optional[str] = None
        if selector:
            try:
                locator_str = self.injected.call(
                    self.frame_id,
                    "(injected, sel) => injected.utils.asLocator(injected._sdkLanguage, sel)",
                    selector)
            except Exception:
                locator_str = selector
        head = f"{call.title} {locator_str}" if locator_str else call.title
        timeout_suffix = (
            " with timeout %sms" % _js_number(params["timeout"])
            if params.get("timeout")
            else ""
        )
        call.log("  - %s%s" % (head, timeout_suffix))
        if locator_str:
            call.log("  - waiting for " + locator_str)
        while True:
            page_obj = getattr(self, "page", None)
            try:
                if (
                    getattr(self, "disposed", False)
                    or getattr(self, "detached", False)
                    or getattr(page_obj, "disposed", False)
                    or getattr(page_obj, "_announced_closed", False)
                ):
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed"
                    )
                reading = self._expect_probe(expression, selector, params)
            except ContextDestroyed:
                # A navigation under the reading: the next turn asks the new
                # document, as Playwright's polling survives one.
                reading = None
            except EvaluationError as e:
                message = _strip_js_stack(str(e))
                raise ExpectNotMet(message, {"customErrorMessage": message},
                                   call.lines)
            except ProtocolException as e:
                emsg = str(e)
                if (
                    "frameLocator() matched elements in multiple frames" in emsg
                    or "<iframe> was expected" in emsg
                ):
                    raise ExpectNotMet(
                        emsg, {"customErrorMessage": emsg}, call.lines
                    ) from None
                raise
            except (juggler.TargetClosedError, FrameDetached) as closed:
                if (
                    isinstance(closed, FrameDetached)
                    and selector
                    and self._has_frame_control(selector)
                    and not deadline.passed()
                ):
                    reading = None
                    time.sleep(deadline.slice(0.05))
                    continue
                details = {}
                if last is not None:
                    received: Dict[str, Any] = {}
                    if "received" in last:
                        received["value"] = _serialize(last["received"])
                    if last.get("ariaSnapshot") is not None:
                        received["ariaSnapshot"] = last["ariaSnapshot"]
                    if received:
                        details["received"] = received
                reason_fn = getattr(page_obj, "_effective_close_reason", None)
                close_reason = reason_fn() if callable(reason_fn) else None
                closed_msg = str(closed)
                if "Page crashed" in closed_msg:
                    custom = closed_msg
                elif close_reason:
                    custom = f"Target page, context or browser has been closed\n{close_reason}"
                elif "Target page, context or browser has been closed" in closed_msg:
                    custom = closed_msg
                else:
                    custom = (
                        f"Target page, context or browser has been closed\n{closed_msg}"
                        if closed_msg
                        else "Target page, context or browser has been closed"
                    )
                details["customErrorMessage"] = custom
                raise ExpectNotMet(custom, details, call.lines) from closed
            if reading is not None:
                for line in (reading.get("log"), reading.get("unexpected")):
                    if line:
                        call.log(line)
                if reading["matches"] != is_not:
                    return None
                last = reading
            if deadline.passed():
                details: Dict[str, Any] = {"timedOut": True}
                if last is not None:
                    received: Dict[str, Any] = {}
                    if "received" in last:
                        received["value"] = _serialize(last["received"])
                    if last.get("ariaSnapshot") is not None:
                        received["ariaSnapshot"] = last["ariaSnapshot"]
                    if received:
                        details["received"] = received
                    if last.get("missingReceived"):
                        details["customErrorMessage"] = "element(s) not found"
                raise ExpectNotMet(
                    "expect(%s%s) did not hold within %dms"
                    % ("not " if is_not else "", expression,
                       round(deadline.seconds * 1000)),
                    details, call.lines)
            time.sleep(deadline.slice(0.1))

    #: What Playwright's server hands the injected `expect` of the caller's
    #: options. `expectedValue` is added parsed, as its dispatcher does.
    _EXPECT_OPTIONS = ("expression", "expressionArg", "expectedText",
                       "expectedNumber", "useInnerText", "isNot", "selector",
                       "pseudo")

    #: One reading, as `_expectInternal` makes it: every element the selector
    #: matches, refused when a single-element condition matches more than one,
    #: and the first match handed to the injected script's `expect`.
    #: ⛔ `to.have.property` reads THE PAGE'S property: upstream sends that one
    #: condition to the main world, where the page's own expandos live. From
    #: this world the same object is `wrappedJSObject`, the page's view of the
    #: node, and every other condition stays on the native one.
    _EXPECT = (
        "async (injected, sel, options, frameVisible = true) => {"
        "  let elements = [];"
        "  let log = '';"
        "  if (sel !== null) {"
        "    const parsed = injected.parseSelector(sel);"
        "    elements = injected.querySelectorAll(parsed, document);"
        "    const isArray = options.expression === 'to.have.count'"
        "        || options.expression.endsWith('.array');"
        "    if (isArray)"
        "      log = `    - locator resolved to ${elements.length} element${elements.length === 1 ? '' : 's'}`;"
        "    else if (elements.length > 1)"
        "      throw injected.strictModeViolationError(parsed, elements);"
        "    else if (elements.length)"
        "      log = `    - locator resolved to ${injected.previewNode(elements[0])}`;"
        "  }"
        "  let element = elements[0];"
        "  if (options.expression === 'to.have.property' && element"
        "      && element.wrappedJSObject)"
        "    element = element.wrappedJSObject;"
        "  const r = frameVisible"
        "      ? await injected.expect(element, options, elements)"
        "      : await injected.expect(element, options, elements, false);"
        "  const out = { matches: !!r.matches,"
        "                missingReceived: !!r.missingReceived, log };"
        "  const value = r.received ? r.received.value : undefined;"
        "  if (!!r.matches === !!options.isNot && !r.missingReceived"
        "      && !Array.isArray(value)) {"
        "    const formatted = value && typeof value === 'object' && 'raw' in value"
        "        ? value.raw : value;"
        "    out.unexpected = `    - unexpected value \"${formatted}\"`;"
        "  }"
        "  if (r.received) {"
        "    out.received = r.received.value === undefined ? null : r.received.value;"
        "    if (r.received.ariaSnapshot !== undefined)"
        "      out.ariaSnapshot = r.received.ariaSnapshot;"
        "  }"
        "  return out; }")

    #: Resolves a single element in the utility world with strict-mode enforcement
    #: so Chromium can evaluate `to.have.property` against the main-world node
    #: wrapper (where page expandos live and `wrappedJSObject` does not exist).
    _EXPECT_RESOLVE_SINGLE = (
        "(injected, sel) => {"
        "  const parsed = injected.parseSelector(sel);"
        "  const elements = injected.querySelectorAll(parsed, document);"
        "  if (elements.length > 1)"
        "    throw injected.strictModeViolationError(parsed, elements);"
        "  return elements[0] || null;"
        "}"
    )

    _EXPECT_PROPERTY_CALLER = (
        "(element, options) => {"
        "  let target = element;"
        "  const properties = String(options.expressionArg || '').split('.');"
        "  let missing = false;"
        "  let received;"
        "  for (let i = 0; i < properties.length - 1; i++) {"
        "    if (target === null || target === undefined || typeof target !== 'object'"
        "        || !(properties[i] in target)) {"
        "      missing = true;"
        "      break;"
        "    }"
        "    target = target[properties[i]];"
        "  }"
        "  if (!missing)"
        "    received = target != null ? target[properties[properties.length - 1]] : undefined;"
        "  const expected = options.expectedValue;"
        "  const matches = received === expected"
        "      || (typeof received === 'number' && typeof expected === 'number'"
        "          && Number.isNaN(received) && Number.isNaN(expected));"
        "  const out = { matches: !!matches, missingReceived: false };"
        "  if (!!matches === !!options.isNot && !Array.isArray(received))"
        "    out.unexpected = `    - unexpected value \"${received}\"`;"
        "  if (received === undefined || received === null) {"
        "    out.received = null;"
        "  } else if (typeof received === 'boolean' || typeof received === 'string'"
        "             || (typeof received === 'number' && Number.isFinite(received))) {"
        "    out.received = received;"
        "  } else {"
        "    out.received = String(received);"
        "  }"
        "  return out;"
        "}"
    )

    def _browser_name(self) -> str:
        page = getattr(self, "page", None)
        ctx = getattr(page, "context", None)
        browser = getattr(ctx, "browser", None)
        return getattr(browser, "browser_name", "firefox") or "firefox"

    def _expect_property_in_caller(self, frame_id: str, sel: str, options: Dict) -> Dict:
        elem_oid = self.injected.call(
            frame_id, self._EXPECT_RESOLVE_SINGLE, sel, by_value=False
        )
        if not elem_oid:
            return {"matches": False, "missingReceived": True, "log": ""}
        caller_ctx = self.injected.caller_context(frame_id)
        caller_oid: Optional[str] = None
        try:
            preview = self.injected.call(
                frame_id,
                "(injected, el) => `    - locator resolved to ${injected.previewNode(el)}`",
                {"objectId": elem_oid},
            ) or ""
            caller_oid = self.injected.node_to_caller(frame_id, elem_oid)
            if not caller_oid:
                return {"matches": False, "missingReceived": True, "log": preview}
            res = self.injected.call_raw(
                caller_ctx,
                self._EXPECT_PROPERTY_CALLER,
                [{"objectId": caller_oid}, {"value": options}],
                by_value=True,
            )
            out = res.get("value") if isinstance(res, dict) else None
            if not isinstance(out, dict):
                return {"matches": False, "missingReceived": True, "log": preview}
            out["log"] = preview
            return out
        finally:
            if caller_oid:
                self.injected.release(caller_ctx, caller_oid)
            self.injected.dispose(frame_id, elem_oid)

    @staticmethod
    def _structured(argument: Any) -> bool:
        """Whether Playwright's serialized argument is an object, an array, a
        date, a regular expression, a URL, an error, a typed array or a handle:
        anything that is not a primitive."""
        value = argument.get("value") if isinstance(argument, dict) else None
        return isinstance(value, dict) and any(
            tag in value for tag in ("o", "a", "d", "r", "u", "e", "ta", "h"))

    def _expect_probe(self, expression: str, selector: Optional[str],
                      params: Dict) -> Dict:
        """One reading of an expect condition, on the page as it is NOW:
        `{matches, received?, ariaSnapshot?, missingReceived}`."""
        if expression == "to.have.property" and self._structured(params.get("expectedValue")):
            # ⛔ A FALSE "DIFFERENT" IS WORSE THAN A REFUSAL. Upstream compares in
            # the page's own realm; here the page's value is read from the
            # utility world, and Playwright's `deepEquals` refuses two objects
            # whose constructors are not the same one, which across realms they
            # never are. A primitive compares by value and is answered.
            raise ProtocolException(
                "expect('to.have.property') with an object, an array or a date "
                "as the expected value is not implemented yet: the page's value "
                "lives in another realm, and comparing it would always say it "
                "differs. A primitive value is compared.")
        if selector:
            frame_id, sel = self._resolve_frame(selector, allow_missing=True)
            if frame_id is None:
                is_not = bool(params.get("isNot"))
                if expression == "to.have.count":
                    expected_n = params.get("expectedNumber")
                    matches = (expected_n == 0)
                    out_missing: Dict[str, Any] = {
                        "matches": matches,
                        "missingReceived": False,
                        "received": 0,
                        "log": "    - locator resolved to 0 elements",
                    }
                    if matches == is_not:
                        out_missing["unexpected"] = '    - unexpected value "0"'
                    return out_missing
                if expression in ("to.be.hidden", "to.be.detached") and not is_not:
                    return {"matches": True, "missingReceived": True, "log": ""}
                if expression in ("to.be.visible", "to.be.attached", "to.be.in.viewport") and is_not:
                    return {"matches": False, "missingReceived": True, "log": ""}
                return {"matches": is_not, "missingReceived": True, "log": ""}
        else:
            frame_id, sel = self.frame_id, None
        options = {k: params[k] for k in self._EXPECT_OPTIONS if k in params}
        if params.get("expectedValue") is not None:
            refuse_handles(params["expectedValue"], "expect's expectedValue",
                           "the utility world, through the core")
            raw_expected = _deserialize(params["expectedValue"])
            if expression == "to.match.aria":
                try:
                    options["expectedValue"] = parse_aria_snapshot(raw_expected)
                except AriaSnapshotError as err:
                    msg = str(err)
                    raise ExpectNotMet(
                        msg, {"customErrorMessage": msg}, current_call().lines
                    ) from None
            else:
                options["expectedValue"] = raw_expected
        elif expression == "to.match.aria":
            msg = 'Aria snapshot must be a YAML sequence, elements starting with " -"'
            raise ExpectNotMet(
                msg, {"customErrorMessage": msg}, current_call().lines
            )
        if (
            expression == "to.have.property"
            and sel is not None
            and self._browser_name() == "chromium"
        ):
            return self._expect_property_in_caller(frame_id, sel, options)
        frame_visible = (
            True if frame_id == self.frame_id else self._is_frame_visible(frame_id)
        )
        if frame_visible:
            return self.injected.call(frame_id, self._EXPECT, sel, options) or {
                "matches": False, "missingReceived": True}
        return self.injected.call(
            frame_id, self._EXPECT, sel, options, frame_visible
        ) or {
            "matches": False, "missingReceived": True}

    _ARIA_SNAPSHOT_JSON = (
        "(injected, sel, strict, opts, frameSeq) => {"
        "  if (frameSeq) injected._frameSeq = frameSeq;"
        "  let el = null;"
        "  if (sel !== null) {"
        "    el = injected.querySelector(injected.parseSelector(sel), document, strict);"
        "  } else {"
        "    el = document.querySelector('body,frameset,:root:not(html)')"
        "         || document.body || document.documentElement;"
        "  }"
        "  if (!el) return { found: false };"
        "  const r = injected.ariaSnapshotJSON(el, opts);"
        "  return { found: true, json: r.json, iframeRefs: r.iframeRefs || [],"
        "           iframeDepths: r.iframeDepths || {}, baseURI: r.baseURI || '' };"
        "}"
    )

    def _aria_snapshot_json(
        self,
        selector: Optional[str],
        opts: Dict[str, Any],
        deadline: Deadline,
        *,
        strict: bool = True,
    ) -> Optional[Dict[str, Any]]:
        if selector:
            target_frame_id, sel = self._resolve_frame(selector, deadline=deadline)
            assert target_frame_id is not None
        else:
            target_frame_id, sel = self.frame_id, None
        page_obj = getattr(self, "page", None)
        target_frame = (
            page_obj.frame_for(target_frame_id)
            if page_obj is not None and hasattr(page_obj, "frame_for")
            else self
        )
        frame_seq = getattr(target_frame, "_frame_seq", 0)
        if selector is None and isinstance(self.injected, InjectedScript):
            while True:
                try:
                    rs = self.injected.evaluate(
                        target_frame_id,
                        "document.readyState",
                        timeout=deadline.left(),
                    )
                except Exception:
                    break
                if rs != "loading" or deadline.passed():
                    break
                time.sleep(deadline.slice(0.05))
        res = None
        while True:
            try:
                res = self.injected.call(
                    target_frame_id,
                    self._ARIA_SNAPSHOT_JSON,
                    sel,
                    bool(strict),
                    opts,
                    frame_seq,
                    timeout=deadline.left(),
                )
            except juggler.ReplyTimeout as exc:
                if deadline.seconds is not None:
                    raise TimeoutError(
                        "Timeout %dms exceeded. Waiting for aria_snapshot(%r)"
                        % (round(deadline.seconds * 1000), sel or "body")
                    ) from exc
                raise
            if res is None:
                return None
            if isinstance(res, dict) and res.get("found"):
                break
            if deadline.passed():
                raise TimeoutError(
                    "Timeout %dms exceeded. Waiting for aria_snapshot(%r)"
                    % (round((deadline.seconds or 0) * 1000), sel or "body")
                )
            time.sleep(deadline.slice(0.05))

        json_nodes = res.get("json") or []
        iframe_refs = list(res.get("iframeRefs") or ())
        iframe_depths = res.get("iframeDepths") or {}
        rendered_refs = [ref for ref in iframe_refs if ref in iframe_depths]
        if rendered_refs and page_obj is not None and hasattr(page_obj, "send"):
            child_by_ref: Dict[str, Dict[str, Any]] = {}
            parent_depth = opts.get("depth")
            for ref in rendered_refs:
                child_depth = (
                    parent_depth - iframe_depths[ref] - 1
                    if parent_depth is not None
                    else None
                )
                child_opts = dict(opts)
                if child_depth is not None:
                    child_opts["depth"] = child_depth
                owner = None
                try:
                    owner = self.injected.query_selector(
                        target_frame_id, f"aria-ref={ref}"
                    )
                    if not owner:
                        continue
                    described = page_obj.send(
                        "Page.describeNode",
                        {"frameId": target_frame_id, "objectId": owner},
                    ) or {}
                    inner_fid = described.get("contentFrameId")
                    if not inner_fid:
                        continue
                    child_frame = page_obj.frame_for(inner_fid)
                    child_snap = child_frame._aria_snapshot_json(
                        None, child_opts, deadline, strict=False
                    )
                    if child_snap is not None:
                        child_by_ref[ref] = child_snap
                except Exception:
                    continue
                finally:
                    if owner:
                        try:
                            self.injected.dispose(target_frame_id, owner)
                        except Exception:
                            pass

            def _merge(node: Any) -> None:
                if not isinstance(node, dict):
                    return
                if node.get("role") == "iframe" and isinstance(node.get("ref"), str):
                    child = child_by_ref.get(node["ref"])
                    if child is not None:
                        if opts.get("mode") == "ai":
                            node["baseURI"] = child.get("baseURI") or ""
                        if child.get("json"):
                            node.pop("text", None)
                            node["children"] = child["json"]
                    return
                for ch in node.get("children") or ():
                    _merge(ch)

            for root_node in json_nodes:
                _merge(root_node)
        return {"json": json_nodes, "baseURI": res.get("baseURI") or ""}

    def op_aria_snapshot(self, params: Dict) -> Any:
        """The accessibility tree, as the injected script builds it.

        ⛔ It runs in the UTILITY world like every other read, which matters
        more here than elsewhere: an aria snapshot walks the WHOLE document and
        reads a role, a name and a description off every node. Done in the
        page's world that is thousands of accessor calls a site could count -
        the most expensive read in the API turned into the loudest one.
        """
        selector = params.get("selector")
        opts: Dict[str, Any] = {"mode": params.get("mode") or "default"}
        for key in ("depth", "boxes", "doNotRenderActive"):
            if params.get(key) is not None:
                opts[key] = params[key]
        deadline = Deadline(self._timeout(params))
        strict = (
            bool(selector)
            if "strict" not in params or params["strict"] is None
            else self._act_opts(params)["strict"]
        )
        snap = self._aria_snapshot_json(selector, opts, deadline, strict=strict)
        if snap is None:
            return {"snapshot": ""}
        return {"snapshot": render_aria_snapshot_as_yaml(snap["json"])}

    def op_drop(self, params: Dict) -> Any:
        """⛔ REFUSED, and the reason is the protocol rather than the effort.

        `drop` carries an explicit DataTransfer payload - mime types and their
        values - and Juggler declares no command that can inject one:
        `dispatchDragEvent` exists INSIDE the content agent, reachable only
        from `Page.dispatchMouseEvent`, which synthesises the drag from real
        pointer movement and builds its own data.

        `drop()` with a payload therefore cannot be expressed. Faking it by
        dispatching an untrusted `drop` event from the injected script would
        produce `isTrusted: false` on a form that saw trusted events for
        everything else - which is the mixture [B175] exists about.

        ⛔ AND THIS USED TO SAY "so `drag_and_drop()` works, because that is a
        pointer gesture". It does not, and nothing checked: measured 2026-09-16,
        a drag onto a target that accepts the drop delivers no `dragenter`, no
        `dragover` and no `drop`, so the payload never arrives. The gesture
        moves the pointer correctly and transfers nothing. [B212] holds the
        measurement and where the cause is; the sentence is gone because a
        claim no gate can fail is how it survived.
        """
        raise ProtocolException(
            "drop() with an explicit data payload has no engine command: "
            "Juggler builds the DataTransfer from a real pointer drag, so "
            "there is nothing to inject one into. Use drag_and_drop(), which "
            "is a pointer gesture and works")

    def op_register_selector_engine(self, params: Dict) -> Any:
        """⛔ REFUSED for the same reason as `set_test_id_attribute`: the
        engines are handed to the injected script AT CONSTRUCTION, in
        `customEngines`, and the script is built once per frame. Registering
        one afterwards would need every live InjectedScript rebuilt, and a
        rebuild throws away every handle the caller is holding."""
        raise ProtocolException(
            "register_selector_engine() cannot be honoured after a page "
            "exists: custom engines are baked into the injected script when it "
            "is built, and rebuilding it would invalidate every handle the "
            "caller holds")

    def op_resolve_selector(self, params: Dict) -> Any:
        """The frame and selector a locator finally points at."""
        raw_selector = params.get("selector") or ""
        m_ref = _ARIA_REF_FRAME_RE.match(raw_selector)
        if m_ref is not None:
            page_obj_ref = getattr(self, "page", None)
            by_seq = getattr(page_obj_ref, "frame_by_seq", None)
            if callable(by_seq) and by_seq(int(m_ref.group(1))) is None:
                raise ProtocolException(f"No element matching {raw_selector}")
        elif raw_selector.startswith("aria-ref=e"):
            page_obj_ref = getattr(self, "page", None)
            by_seq = getattr(page_obj_ref, "frame_by_seq", None)
            if callable(by_seq) and by_seq(0) is None:
                raise ProtocolException(f"No element matching {raw_selector}")
        frame_id, selector = self.enter_frames(raw_selector)
        page_obj = getattr(self, "page", None)
        injected = getattr(page_obj, "injected", None)
        if not isinstance(injected, InjectedScript):
            return {"resolvedSelector": selector}
        element = self._first(frame_id, selector, strict=True)
        if not element:
            raise ProtocolException(f"No element matching {raw_selector}")
        try:
            generated = injected.call(
                frame_id,
                "(injected, node) => injected.generateSelectorSimple(node)",
                {"objectId": element},
            )
        finally:
            injected.dispose(frame_id, element)
        if not generated:
            raise ProtocolException(f"Unable to generate locator for {raw_selector}")
        parts = [generated]
        cur = page_obj.frame_for(frame_id)
        while cur is not None and cur.parent_frame is not None:
            parent = cur.parent_frame
            frame_el = injected.adopt(cur.frame_id, into=parent.frame_id)
            if frame_el:
                try:
                    parent_gen = injected.call(
                        parent.frame_id,
                        "(injected, node) => injected.generateSelectorSimple(node)",
                        {"objectId": frame_el},
                    )
                finally:
                    injected.dispose(parent.frame_id, frame_el)
                if not parent_gen or parent_gen == "error:notconnected":
                    raise ProtocolException(
                        f"Unable to generate locator for {raw_selector}"
                    )
                parts.append(parent_gen)
            cur = parent
        resolved = self.ENTER_FRAME.join(reversed(parts))
        sdk_lang = params.get("sdkLanguage") or "python"
        return {
            "resolvedSelector": resolved,
            "locatorCode": self._as_locator_safe(resolved, lang=sdk_lang),
        }

    def op_wait_for_element_state(self, params: Dict) -> Any:
        frame_id, selector = self.enter_frames(params["selector"])
        self.actions.wait_for_selector(
            selector, state=params["state"],
            timeout=self._timeout(params), frame_id=frame_id)
        return None

    def op_set_test_id(self, params: Dict) -> Any:
        raise ProtocolException(
            "set_test_id_attribute() cannot be honoured after the injected "
            "script is built: the attribute name is baked into it at "
            "construction. Pass it when the page is created instead of "
            "changing it mid-session")

    # ── tags the page runs ──────────────────────────────────────────────────
    def _add_tag(self, params: Dict, tag: str) -> Any:
        """`add_script_tag` / `add_style_tag`.

        ⛔ THE MAIN WORLD, and that is the whole correctness of this method. A
        tag appended from the utility world would execute BEHIND THE XRAY: it
        would define nothing the page can see, which is the exact opposite of
        what these two functions promise. The utility world is right for
        everything we read and wrong for the one thing the caller wants the
        page itself to run.

        ⛔ AND A `url` HAS TO BE AWAITED. Appending a `<script src=...>` and
        returning immediately hands back a handle to a tag whose code has not
        run yet, so the very next `evaluate` does not see what it defines. The
        load is awaited here, and a failure to load RAISES rather than
        answering an element that does nothing.

        ⛔ IT LIVES ON THE FRAME BECAUSE THAT IS WHERE THE CLIENT SENDS IT.
        `page.add_script_tag` is `page.main_frame.add_script_tag`, so the call
        arrives on the Frame channel. Registered on the Page alone, every
        `add_script_tag` and `add_style_tag` - page or child frame - answered
        `Frame has no method 'addScriptTag'`.
        """
        url = params.get("url")
        content = params.get("content")
        path = params.get("path")
        if path:
            content = pathlib.Path(path).read_text(encoding="utf-8")
        if url is None and content is None:
            raise ProtocolException(
                "add_%s_tag needs one of url, path or content" % tag)

        script_type = params.get("type") if tag == "script" else None
        if (
            tag == "script"
            and isinstance(script_type, str)
            and script_type.strip().lower() == "importmap"
        ):
            raise ProtocolException(
                'add_script_tag(type="importmap") is not supported: '
                "import maps cannot be injected after document parsing"
            )

        browser = getattr(getattr(self.page, "context", None), "browser", None)
        is_firefox = getattr(browser, "browser_name", "firefox") != "chromium"
        if (
            is_firefox
            and callable(getattr(self.page, "send", None))
            and not getattr(browser, "_legacy_add_tag", False)
        ):
            native = self._try_native_add_tag(
                tag,
                url=url,
                content=content,
                script_type=script_type,
                browser=browser,
            )
            if native is not None:
                return native

        if tag == "script":
            # `type` is the caller's: "module" makes the tag an ES module,
            # which a hardcoded text/javascript would quietly undo.
            build = ("const el = document.createElement('script');"
                     " el.type = %s;"
                     % _js_string(script_type or "text/javascript"))
            attribute = "src"
        else:
            build = ("const el = document.createElement('style');"
                          " el.type = 'text/css';")
            attribute = "href"
            if url is not None:
                build = ("const el = document.createElement('link');"
                              " el.rel = 'stylesheet';")

        if url is not None:
            body = (
                "(async () => { %s"
                "  el.%s = %s;"
                "  const done = new Promise((ok, no) => {"
                "    el.onload = ok;"
                "    el.onerror = () => no(new Error('failed to load ' + %s));"
                "  });"
                "  (document.head || document.documentElement).appendChild(el);"
                "  await done; return el; })()"
                % (build, attribute, _js_string(url), _js_string(url)))
        else:
            body = (
                "(() => { %s el.textContent = %s;"
                "  (document.head || document.documentElement).appendChild(el);"
                "  return el; })()" % (build, _js_string(content)))

        object_id = self.injected.evaluate_in_caller(
            self.frame_id, body, by_value=False)
        # ⛔ THE TAG IS BORN IN THE CALLER'S WORLD AND THE HANDLE LIVES IN
        # UTILITY. Every ElementHandle call goes through the utility world,
        # where a caller-world objectId answers `Cannot find object with id`. Adopted,
        # as `fileChooserOpened` adopts its input, it is the same node.
        adopted = self.injected.adopt(self.frame_id, object_id)
        if not adopted:
            raise ProtocolException(
                "add_%s_tag appended the tag but could not hand it back" % tag)
        handle = ElementHandleDispatcher(self.server, self, adopted)
        return {"element": handle.channel}

    def _try_native_add_tag(
        self,
        tag: str,
        *,
        url: Optional[str],
        content: Optional[str],
        script_type: Optional[str],
        browser: Any,
    ) -> Optional[Dict[str, Any]]:
        """Use native Juggler Page.addScriptTag / Page.addStyleTag when the engine provides it."""
        utility_ctx: Optional[str] = None
        ctx_fn = getattr(self.injected, "context_id", None)
        if callable(ctx_fn):
            try:
                candidate = ctx_fn(self.frame_id)
                if isinstance(candidate, str) and candidate:
                    utility_ctx = candidate
            except Exception:
                utility_ctx = None

        cmd = "Page.addScriptTag" if tag == "script" else "Page.addStyleTag"
        cmd_params: Dict[str, Any] = {"frameId": self.frame_id}
        if url is not None:
            cmd_params["url"] = url
        elif content is not None:
            cmd_params["content"] = content
        if tag == "script" and script_type:
            cmd_params["type"] = script_type
        if utility_ctx is not None:
            cmd_params["executionContextId"] = utility_ctx

        try:
            result = self.page.send(cmd, cmd_params)
        except juggler.ProtocolError as exc:
            err_lower = str(exc).lower()
            if any(
                tok in err_lower
                for tok in (
                    "unknown command",
                    "unknown method",
                    "does not implement method",
                    "is not supported",
                    "is not a function",
                )
            ):
                if browser is not None:
                    browser._legacy_add_tag = True
                return None
            if "failed to load" in err_lower:
                raise ProtocolException(
                    "failed to load %s (%s)" % (url or tag, exc)
                ) from exc
            raise

        if not isinstance(result, dict):
            return None
        object_id = result.get("objectId")
        if not object_id and isinstance(result.get("remoteObject"), dict):
            object_id = result["remoteObject"].get("objectId")
        if not object_id:
            raise ProtocolException(
                "add_%s_tag appended the tag but could not hand it back" % tag
            )
        if utility_ctx is None:
            object_id = self.injected.adopt(self.frame_id, object_id)
            if not object_id:
                raise ProtocolException(
                    "add_%s_tag appended the tag but could not hand it back" % tag
                )
        handle = ElementHandleDispatcher(self.server, self, object_id)
        return {"element": handle.channel}

    def op_add_script_tag(self, params: Dict) -> Any:
        return self._add_tag(params, "script")

    def op_add_style_tag(self, params: Dict) -> Any:
        return self._add_tag(params, "style")

    # ── frames as objects ───────────────────────────────────────────────────
    def op_frame_element(self, params: Dict) -> Any:
        parent = self.parent_frame
        if parent is None:
            raise ProtocolException("Frame has been detached or has no parent")
        object_id = self.injected.adopt(self.frame_id, into=parent.frame_id)
        if not object_id:
            raise ProtocolException("Frame has been detached")
        handle = ElementHandleDispatcher(self.server, parent, object_id)
        return {"element": handle.channel}

    # ── selectors that answer many ──────────────────────────────────────────
    def op_query_count(self, params: Dict) -> Any:
        frame_id, selector = self._resolve_frame(
            params["selector"], allow_missing=True
        )
        if frame_id is None:
            return {"value": 0}
        return {"value": self.injected.count(frame_id, selector)}

    def op_query_selector_all(self, params: Dict) -> Any:
        return self._query_selector_all(params)

    def _query_selector_all(self, params: Dict, root: Optional[str] = None) -> Any:
        frame_id, selector = self._resolve_frame(
            params["selector"], root=root, allow_missing=True
        )
        if frame_id is None:
            return {"elements": []}
        target = self.page.frame_for(frame_id)
        ids = self._all(frame_id, selector, self._scope(frame_id, root))
        handles = [ElementHandleDispatcher(self.server, target, oid)
                   for oid in ids]
        return {"elements": [h.channel for h in handles]}

    def op_eval_on_selector(self, params: Dict) -> Any:
        return self._eval_on_selector(params)

    def _eval_on_selector(self, params: Dict, root: Optional[str] = None) -> Any:
        """`page.eval_on_selector`: ONE attempt, as Playwright's `$eval`. It
        does not wait, and an element that is not there is an error; a frame
        that navigates between the query and the call is `ContextDestroyed`,
        which says so in Playwright's words. With `root` (an element handle's
        `eval_on_selector`) the match is looked for inside that element."""
        frame_id, selector = self._enter(params["selector"], root)
        object_id = self._first(frame_id, selector, self._scope(frame_id, root),
                                self._act_opts(params)["strict"])
        if not object_id:
            raise ProtocolException(
                'Failed to find element matching selector "%s"' % params["selector"])
        try:
            return {"value": _serialize(self._call_on_elements(
                frame_id, [object_id], params))}
        finally:
            self.injected.dispose(frame_id, object_id)

    def op_read_all(self, params: Dict) -> Any:
        """`locator.all_inner_texts()` and `all_text_contents()`: a read of
        every match, in one command of values, made again on the page that
        replaced the one it went to ([B282]). The fork's client asks for them
        here and not through `evalOnSelectorAll`, which carries the caller's
        code and sends it once ([B285]); upstream's client sends a fixed
        function through that door, and nothing on this side can tell it from
        a caller's."""
        what = params.get("what")
        if what not in ("innerText", "textContent"):
            raise ProtocolException(
                "readAll reads innerText or textContent, not %r" % what)
        frame_id, selector = self._resolve_frame(
            params["selector"], allow_missing=True
        )
        if frame_id is None:
            return {"value": []}
        raw = self.injected.read_all(frame_id, selector, what) or []
        return {"value": ["" if v is None else str(v) for v in raw]}

    def op_eval_on_selector_all(self, params: Dict) -> Any:
        return self._eval_on_selector_all(params)

    def _eval_on_selector_all(self, params: Dict, root: Optional[str] = None) -> Any:
        """`page.eval_on_selector_all`: the caller's function, sent ONCE. A
        frame that navigates under it is `ContextDestroyed`, as Playwright
        raises; sending it again ran it twice ([B285]). With `root` the
        matches are looked for inside that element."""
        frame_id, selector = self._resolve_frame(
            params["selector"], root=root, allow_missing=True
        )
        if frame_id is None:
            return {"value": _serialize(self._call_on_elements(
                self.frame_id, [], params, as_array=True))}
        ids = self._all(frame_id, selector, self._scope(frame_id, root))
        try:
            return {"value": _serialize(self._call_on_elements(
                frame_id, ids, params, as_array=True))}
        finally:
            for object_id in ids:
                self.injected.dispose(frame_id, object_id)

    def op_evaluate_handle(self, params: Dict) -> Any:
        target_world = "isolated" if params.get("isolated") is True else "caller"
        remote = _run_callers_code(self.injected, self.frame_id, params,
                                   by_value=False, world=target_world,
                                   objects=_object_lookup(self))
        return {"handle": self._handle_from_caller(remote, world=target_world).channel}


class DialogDispatcher(Dispatcher):
    """One open dialog, waiting for the caller to answer it.

    ⛔ A DIALOG THAT IS NEVER ANSWERED HANGS THE PAGE, and silently: the content
    process sits inside `window.alert` and the next command times out naming
    something unrelated (measured as `Runtime.callFunction: no response in
    30s`). The client answers on its own when nobody listens (see
    `BrowserContext._on_dialog`), which only works if this object reaches it:
    it is announced with `__create__` and then carried by the `dialog` event
    of the context, in that order, from `PageDispatcher._on_juggler_event`.

    ⛔ THE PAUSE IS HERE, in the worker that answers: `Page.answer_dialog`
    waits what the reader of the seed still needs, then sends. A call runs on
    the transport's worker pool, so the sleep holds up neither the loop nor
    the reader thread."""

    TYPE = "Dialog"
    METHODS = {"accept": "op_accept", "dismiss": "op_dismiss"}

    def __init__(self, server, page: "PageDispatcher", dialog_id: str,
                 kind: str, message: str, default_value: str) -> None:
        self.page = page
        self.dialog_id = dialog_id
        super().__init__(server, page, {
            "type": kind,
            "message": message,
            "defaultValue": default_value,
            "page": page.channel,
        })

    def op_accept(self, params: Dict) -> Any:
        answer = {"dialogId": self.dialog_id, "accept": True}
        if params.get("promptText") is not None:
            answer["promptText"] = params["promptText"]
        self.page.answer_dialog("Page.handleDialog", answer)
        return None

    def op_dismiss(self, params: Dict) -> Any:
        self.page.answer_dialog(
            "Page.handleDialog", {"dialogId": self.dialog_id, "accept": False})
        return None


def _pack_headers(entries: List[Dict[str, str]]) -> tuple:
    """Headers kept as a tuple of (name, value) pairs, names and short values interned.

    ⛔ A LIST OF DICTS PER MESSAGE WAS 3.6 KB PER REQUEST AND 4.9 KB PER RESPONSE (measured
    on a real browser, ten headers each): a dict costs more than the two strings it holds,
    and every response of a site repeats the same names and most of the same values. The
    registry keeps a request and its response for as long as the context lives, so a
    session of a hundred navigations held them by the thousand. The list of dicts the
    protocol wants is rebuilt when it is asked for (`_unpack_headers`)."""
    out = []
    for entry in entries:
        name, value = entry["name"], entry["value"]
        out.append((sys.intern(name),
                    sys.intern(value) if len(value) <= 256 else value))
    return tuple(out)


def _unpack_headers(pairs: tuple) -> List[Dict[str, str]]:
    return [{"name": name, "value": value} for name, value in pairs]


#: Certificates as the engine reports them, one object per distinct certificate: every
#: response of a host carries the same chain, a few KB, and each kept its own copy.
_DETAILS: Dict[str, Any] = {}


def _shared_details(details: Any) -> Any:
    if not details:
        return None
    try:
        key = json.dumps(details, sort_keys=True)
    except (TypeError, ValueError):
        return details
    shared = _DETAILS.get(key)
    if shared is None:
        if len(_DETAILS) >= 256:
            _DETAILS.pop(next(iter(_DETAILS)))
        shared = _DETAILS[key] = details
    return shared


_READ_LOCAL_STORAGE_JS = (
    "(() => {"
    " const items = [];"
    " try {"
    "   const storage = window.localStorage;"
    "   if (!storage) return items;"
    "   for (let i = 0; i < storage.length; i++) {"
    "     const key = storage.key(i);"
    "     if (key !== null) {"
    "       const val = storage.getItem(key);"
    "       if (val !== null) items.push({ name: String(key), value: String(val) });"
    "     }"
    "   }"
    " } catch (e) {"
    "   return null;"
    " }"
    " return items;"
    "})()"
)


def _read_local_storage_for_origin_js(expected_origin: Optional[str] = None) -> str:
    if not expected_origin:
        return _READ_LOCAL_STORAGE_JS
    return (
        "(() => {"
        f" if (window.location.origin !== {json.dumps(expected_origin)}) return '__WRONG_ORIGIN__';"
        " const items = [];"
        " try {"
        "   const storage = window.localStorage;"
        "   if (!storage) return items;"
        "   for (let i = 0; i < storage.length; i++) {"
        "     const key = storage.key(i);"
        "     if (key !== null) {"
        "       const val = storage.getItem(key);"
        "       if (val !== null) items.push({ name: String(key), value: String(val) });"
        "     }"
        "   }"
        " } catch (e) {"
        "   return null;"
        " }"
        " return items;"
        "})()"
    )


def _write_local_storage_js(
    items: List[Tuple[str, str]],
    expected_origin: Optional[str] = None,
) -> str:
    payload = json.dumps(items)
    check = (
        f" if (window.location.origin !== {json.dumps(expected_origin)}) return '__WRONG_ORIGIN__';"
        if expected_origin
        else ""
    )
    return (
        "(() => {"
        f"{check}"
        f" const items = {payload};"
        " window.localStorage.clear();"
        " for (const [k, v] of items) window.localStorage.setItem(k, v);"
        " return true;"
        "})()"
    )


def _origin_of(url: Optional[str]) -> Optional[str]:
    """Canonical HTTP(S) origin (`scheme://host[:port]`) with lowercase
    scheme/host and default `:80`/`:443` stripped, or None."""
    if not url or not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    host = parts.hostname
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    host_fmt = f"[{host}]" if ":" in host else host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


def _normalize_storage_origins(
    raw_origins: Any,
) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """Normalize `storageState.origins` into `(canonical_origin, [(name, value), ...])`."""
    if not isinstance(raw_origins, list):
        return []
    by_origin: "collections.OrderedDict[str, List[Tuple[str, str]]]" = collections.OrderedDict()
    for entry in raw_origins:
        if not isinstance(entry, dict):
            continue
        raw_origin = entry.get("origin")
        origin = _origin_of(raw_origin)
        if origin is None:
            raise ProtocolException(
                f"Error setting storage state: Invalid origin {raw_origin!r}"
            )
        items: List[Tuple[str, str]] = []
        for kv in entry.get("localStorage") or ():
            if isinstance(kv, dict) and kv.get("name") is not None and kv.get("value") is not None:
                items.append((str(kv["name"]), str(kv["value"])))
        by_origin[origin] = items
    return list(by_origin.items())


def _validate_storage_state(
    state: Any,
    *,
    indexed_db: Any = None,
    opfs: Any = None,
    credentials: Any = None,
) -> None:
    """Refuse unsupported storage-state features (credentials, OPFS, IndexedDB)."""
    if bool(credentials) or (isinstance(state, dict) and bool(state.get("credentials"))):
        raise ProtocolException(
            "virtual credentials in a storage state are not available: "
            "WebAuthn is outside the perimeter this package covers"
        )
    origins = state.get("origins") if isinstance(state, dict) else None
    has_opfs_origin = isinstance(origins, list) and any(
        isinstance(o, dict) and bool(o.get("opfs")) for o in origins
    )
    if bool(opfs) or has_opfs_origin:
        raise ProtocolException(
            "OPFS in a storage state is not available: "
            "origin private file system export/import is not implemented"
        )
    has_idb_origin = isinstance(origins, list) and any(
        isinstance(o, dict) and bool(o.get("indexedDB")) for o in origins
    )
    if bool(indexed_db) or has_idb_origin:
        raise ProtocolException(
            "IndexedDB in a storage state is not available: "
            "IndexedDB export/import is not implemented"
        )


def _prepare_cookies_for_engine(
    cookies: Any, *, browser_name: str = "firefox"
) -> List[Dict[str, Any]]:
    """Validate and normalize cookies for `Browser.setCookies`:
    - reject `about:blank` and `data:` URLs,
    - validate `expires`,
    - derive RFC 6265 default `domain`, `path`, and `secure` from `url`,
    - strip insecure `sameSite="None"` when `Secure` is false."""
    out: List[Dict[str, Any]] = []
    for c in cookies or ():
        if not isinstance(c, dict):
            continue
        item = dict(c)
        name = str(item.get("name") or "")
        raw_url = item.get("url")
        if isinstance(raw_url, str) and raw_url:
            low_url = raw_url.strip().lower()
            if (
                low_url == "about:blank"
                or low_url.startswith("about:blank?")
                or low_url.startswith("about:blank#")
            ):
                raise ProtocolException(f'Blank page can not have cookie "{name}"')
            if low_url.startswith("data:"):
                raise ProtocolException(f'Data URL page can not have cookie "{name}"')
            try:
                parts = urllib.parse.urlsplit(raw_url)
            except ValueError as exc:
                raise ProtocolException(f"Invalid cookie url {raw_url!r}") from exc
            if not item.get("domain") and parts.hostname:
                item["domain"] = parts.hostname
            if not item.get("path"):
                req_path = parts.path or ""
                if not req_path or not req_path.startswith("/") or req_path.count("/") == 1:
                    item["path"] = "/"
                else:
                    item["path"] = req_path[: req_path.rfind("/")] or "/"
            if item.get("secure") is None and parts.scheme.lower() == "https":
                item["secure"] = True
        expires = item.get("expires")
        if expires is not None:
            if (
                not isinstance(expires, (int, float))
                or isinstance(expires, bool)
                or (expires != -1 and (expires < 0 or expires > 253402300799))
            ):
                raise ProtocolException("Cookie should have a valid expires")
        if item.get("secure") is not None:
            is_secure = bool(item["secure"])
        else:
            is_secure = str(item.get("url") or "").lower().startswith("https://")
        if item.get("sameSite") == "None" and not is_secure:
            item.pop("sameSite", None)
        out.append(item)
    return out


def _validate_geolocation(geo: Any) -> None:
    """Validate Playwright geolocation coordinates and optional accuracy."""
    if not isinstance(geo, dict):
        raise ProtocolException("geolocation: expected object")
    lat = geo.get("latitude")
    if lat is None:
        raise ProtocolException("geolocation.latitude: expected float, got undefined")
    if not isinstance(lat, (int, float)) or isinstance(lat, bool):
        raise ProtocolException(
            f"geolocation.latitude: expected float, got {type(lat).__name__}"
        )
    if lat < -90 or lat > 90:
        raise ProtocolException(
            "geolocation.latitude: precondition -90 <= LATITUDE <= 90 failed."
        )
    lon = geo.get("longitude")
    if lon is None:
        raise ProtocolException("geolocation.longitude: expected float, got undefined")
    if not isinstance(lon, (int, float)) or isinstance(lon, bool):
        raise ProtocolException(
            f"geolocation.longitude: expected float, got {type(lon).__name__}"
        )
    if lon < -180 or lon > 180:
        raise ProtocolException(
            "geolocation.longitude: precondition -180 <= LONGITUDE <= 180 failed."
        )
    acc = geo.get("accuracy")
    if acc is not None:
        if not isinstance(acc, (int, float)) or isinstance(acc, bool):
            raise ProtocolException(
                f"geolocation.accuracy: expected float, got {type(acc).__name__}"
            )
        if acc < 0:
            raise ProtocolException(
                "geolocation.accuracy: precondition 0 <= ACCURACY failed."
            )


def _decoded_post_data_size(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bytes):
        return len(raw)
    if isinstance(raw, str):
        if not raw:
            return 0
        try:
            return len(base64.b64decode(raw))
        except Exception:
            return len(raw.encode("utf-8"))
    return 0


def _compute_request_headers_size(
    method: str, url: str, headers: List[Dict[str, str]]
) -> int:
    try:
        parts = urllib.parse.urlsplit(url or "")
        path = parts.path or "/"
        target = f"{path}?{parts.query}" if parts.query else path
    except ValueError:
        target = "/"
    size = len(f"{method or 'GET'} {target} HTTP/1.1\r\n".encode("latin-1", errors="replace"))
    for h in headers:
        name = h.get("name") or ""
        value = h.get("value") or ""
        size += len(f"{name}: {value}\r\n".encode("latin-1", errors="replace"))
    size += 2
    return max(0, size)


def _validate_route_url(orig_url: str, new_url: str) -> None:
    """Refuse a route URL override that changes protocol or lacks a scheme."""
    try:
        orig_parts = urllib.parse.urlsplit(orig_url or "")
        new_parts = urllib.parse.urlsplit(new_url or "")
    except ValueError:
        raise ProtocolException(
            "New URL must have same protocol as overridden URL"
        )
    if not new_parts.scheme or new_parts.scheme.lower() != orig_parts.scheme.lower():
        raise ProtocolException(
            "New URL must have same protocol as overridden URL"
        )


class RequestDispatcher(Dispatcher):
    TYPE = "Request"
    METHODS = {
        "response": "op_response",
        "rawRequestHeaders": "op_raw_request_headers",
        "failure": "op_failure",
    }

    def answers_later(self, method: str, params: Dict) -> bool:
        ready = getattr(self, "_response_ready", None)
        return method == "response" and ready is not None and not ready.is_set()

    def __init__(self, server, page: "PageDispatcher", params: Dict) -> None:
        self.page = page
        self.request_id = params.get("requestId")
        #: The navigation this request BELONGS to, or None when it is not a
        #: document load. ⛔ `NetworkObserver.js` sets it only on the main
        #: document channel, and hands the SAME id to every hop of a redirect
        #: chain, so it identifies a navigation exactly rather than by
        #: heuristic - which is what makes `PageDispatcher.navigation_response`
        #: able to answer `goto` with the response of the document it loaded.
        self.navigation_id = params.get("navigationId")
        #: Where the request went: the URL it was sent with, until a route
        #: sends it on somewhere else (`continued_at`). Its response is that
        #: URL's, as Playwright's server has it.
        self.url = params.get("url") or ""
        self._method = params.get("method") or "GET"
        self._post_data_size = _decoded_post_data_size(params.get("postData"))
        self._headers = _pack_headers(_headers_array(params.get("headers")))
        self.response: Optional["ResponseDispatcher"] = None
        self._response_ready = threading.Event()
        self._finished_event = threading.Event()
        #: Filled by `Network.requestFailed`. ⛔ None until it fails: an
        #: empty string would say "failed for no reason", which is a different
        #: answer from "did not fail".
        self.failure: Optional[str] = None
        frame_id = params.get("frameId") or page.frame.frame_id
        redirected_from = None
        rf_id = params.get("redirectedFrom")
        if rf_id:
            cand = getattr(page, "_requests", {}).get(rf_id)
            if cand is None or getattr(cand, "disposed", False):
                for old in reversed(getattr(page, "_request_log", ())):
                    if getattr(old, "request_id", None) == rf_id and not getattr(old, "disposed", False):
                        cand = old
                        break
            if cand is not None and not getattr(cand, "disposed", False):
                redirected_from = cand.channel
        super().__init__(server, page, {
            "url": self.url,
            "method": self._method,
            "headers": _unpack_headers(self._headers),
            # ⛔ OMITTED WHEN ABSENT, never sent as null. The client reads
            # `initializer.get("postData")` and base64-decodes anything that is
            # not None, so a null is harmless today and a raw string would be
            # corruption tomorrow; the driver omits the key entirely and this
            # matches it.
            #
            # ⛔ WHICH ENGINE SENDS IT. A stealth patch dated 2026-08-24
            # stopped reading the body of every POST; through firefox-35 that
            # left `request.post_data` None for every POST, inside a route
            # guard too (oss-invisible/core#90). From firefox-36 to
            # firefox-48 the engine read it only while interception was on, so
            # without a route it was None, like a form sent empty. From
            # firefox-49 it reads every body up to 10 MB, as upstream's does.
            # It is recorded here because this is where somebody will come
            # looking.
            **({"postData": params["postData"]}
               if params.get("postData") is not None else {}),
            **({"redirectedFrom": redirected_from}
               if redirected_from is not None else {}),
            "isNavigationRequest": bool(self.navigation_id),
            "resourceType": _resource_type(params),
            "frame": page.frame_for(frame_id).channel,
        })

    @property
    def raw_headers(self) -> List[Dict[str, str]]:
        return _unpack_headers(self._headers)

    def request_headers_size(self) -> int:
        return _compute_request_headers_size(
            getattr(self, "_method", "GET"),
            getattr(self, "url", ""),
            self.raw_headers,
        )

    def announced(self) -> None:
        """⛔ THE ANNOUNCEMENT CARRIED THEM AND NOTHING READS THEM AGAIN: the client takes
        a request's headers and POST body (up to 10 MB) from the `__create__`, and the
        server answers `rawRequestHeaders` from `_headers`. A NEW dict, not a pop: the
        message that went up may still be waiting in a queue, and it holds the old one."""
        self.initializer = {k: v for k, v in self.initializer.items()
                            if k not in ("headers", "postData")}

    def released(self) -> None:
        self._headers = ()
        self.response = None
        self.mark_ended()

    def mark_response(self, response: "ResponseDispatcher") -> None:
        """Record the received response and wake any waiter in `op_response`."""
        self.response = response
        ready = getattr(self, "_response_ready", None)
        if ready is not None:
            ready.set()

    def mark_ended(self) -> None:
        """Mark the request finished/failed/aborted/closed and wake all waiters."""
        ready = getattr(self, "_response_ready", None)
        if ready is not None:
            ready.set()
        finished = getattr(self, "_finished_event", None)
        if finished is not None:
            finished.set()

    def continued_at(self, url: str) -> None:
        """A route sent this request on to `url`.

        ⛔ THE ENGINE SAYS NOTHING OF IT: it applies a route's URL as an
        internal redirect, as upstream's does, so this is the one place that
        knows. Two things follow from it, and both are told here: the
        response is `url`'s (Playwright's server answers `response.url` with
        the overridden URL), and a navigation's document went to `url`, which
        is where the lifecycle judges its commit. Until this, a
        `route.fallback(url=...)` on a navigation made `goto` refuse the page
        the route had sent it to (B326)."""
        self.url = url
        if self.navigation_id:
            # Chromium's Fetch.continueRequest(url=...) transparently proxies
            # the response while committing Page.frameNavigated at the original
            # navigation URL; only Firefox Juggler commits at the overridden URL.
            browser = getattr(getattr(self.page, "context", None), "browser", None)
            if getattr(browser, "browser_name", "firefox") != "chromium":
                self.page.lifecycle.went_to(self.navigation_id, url)

    def op_response(self, params: Dict) -> Any:
        ready = getattr(self, "_response_ready", None)
        page = getattr(self, "page", None)
        if ready is not None and not ready.is_set():
            lifecycle = getattr(page, "lifecycle", None)
            shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
            while not ready.wait(0.2):
                if (
                    self.disposed
                    or getattr(page, "disposed", False)
                    or getattr(page, "_announced_closed", False)
                    or getattr(page, "_crashed", False)
                    or getattr(lifecycle, "_gone", False)
                    or (shutdown_ev is not None and shutdown_ev.is_set())
                ):
                    break
        resp = self.response
        if resp is not None and not resp.disposed:
            return {"response": resp.channel}
        if getattr(page, "_crashed", False) and not self.failure:
            raise juggler.TargetClosedError("Page crashed")
        return {"response": None}

    def op_raw_request_headers(self, params: Dict) -> Any:
        return {"headers": self.raw_headers}

    def op_failure(self, params: Dict) -> Any:
        """⛔ NULL means "it did not fail", and that is a different answer from
        an empty string. `_network.py` reads `errorText` and hands back None
        when there is none, so an empty string here would make every successful
        request look like it failed with a blank reason."""
        return {"error": {"errorText": self.failure} if self.failure else None}


class ResponseDispatcher(Dispatcher):
    TYPE = "Response"
    METHODS = {
        "body": "op_body",
        "rawResponseHeaders": "op_raw_response_headers",
        "securityDetails": "op_security_details",
        "serverAddr": "op_server_addr",
        "sizes": "op_sizes",
        "httpVersion": "op_http_version",
    }
    _LATER_METHODS = frozenset(("body", "sizes"))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    def __init__(self, server, request: RequestDispatcher,
                 params: Dict) -> None:
        self.request = request
        self.status = int(params.get("status") or 0)
        self._headers = _pack_headers(_headers_array(params.get("headers")))
        self.protocol_version = params.get("protocolVersion") or ""
        self._remote = (sys.intern(params.get("remoteIPAddress") or ""),
                        int(params.get("remotePort") or 0))
        self._transfer_size: Optional[int] = None
        self._encoded_body_size: Optional[int] = None
        raw_hdr_size = params.get("responseHeadersSize")
        self._response_headers_size: Optional[int] = (
            max(0, int(raw_hdr_size))
            if isinstance(raw_hdr_size, (int, float)) and not isinstance(raw_hdr_size, bool)
            else None
        )
        # The certificate the engine read off the channel, or None for a
        # response that did not come over TLS.
        self.security_details = _shared_details(params.get("securityDetails"))
        # ⛔ The parent is the REQUEST, which is where the driver puts it.
        # Unlike the ElementHandle case this one is not load-bearing today -
        # `_network.py` reads its request from the INITIALIZER, not from the
        # tree - but the parentage also decides what a disposal takes with it,
        # and a response outliving its request is not a shape anybody has
        # thought about. Matching the driver costs one word.
        super().__init__(server, request, {
            "url": request.url,
            "status": int(params.get("status") or 0),
            "statusText": params.get("statusText") or "",
            "headers": _unpack_headers(self._headers),
            "request": request.channel,
            "fromServiceWorker": bool(params.get("fromServiceWorker")),
            # ⛔ EVERY timing field is mandatory and -1 means "did not happen".
            # Leaving one out is a KeyError in `_network.py`; leaving it at 0
            # claims the phase took no time, which is a different lie.
            "timing": {"startTime": 0, "domainLookupStart": -1,
                       "domainLookupEnd": -1, "connectStart": -1,
                       "secureConnectionStart": -1, "connectEnd": -1,
                       "requestStart": -1, "responseStart": -1},
        })

    @property
    def raw_headers(self) -> List[Dict[str, str]]:
        return _unpack_headers(self._headers)

    @property
    def remote(self) -> Dict[str, Any]:
        return {"ipAddress": self._remote[0], "port": self._remote[1]}

    def announced(self) -> None:
        """The client took the headers and the timing from the `__create__` (a new dict,
        not a pop: see `RequestDispatcher.announced`)."""
        self.initializer = {k: v for k, v in self.initializer.items()
                            if k not in ("headers", "timing")}

    def released(self) -> None:
        self._headers = ()
        self.security_details = None
        req = getattr(self, "request", None)
        if req is not None and getattr(req, "response", None) is self:
            req.response = None

    def op_body(self, params: Dict) -> Any:
        """The response body, base64, straight from the engine.

        This raised unconditionally between 2026-08-24 and 2026-08-30, because
        `Network.getResponseBody` had been removed from Juggler while trimming
        it. The command is back, and so is this. Reported from outside by
        someone identifying protection vendors from three signals - URL,
        headers, and the body of the scripts - who was left with two.

        ⛔ ONE KEY, and it has to be one. `_connection.py` asserts
        `len(result) == 1` and returns that value unwrapped, so the engine's
        second field cannot be forwarded even though it is the more
        interesting of the two.
        """
        if 300 <= getattr(self, "status", 0) < 400:
            raise ProtocolException(
                "Response body is unavailable for redirect responses"
            )
        page = self.request.page

        # ⛔ THE ENGINE ONLY HAS THE BODY ONCE THE REQUEST HAS FINISHED, and
        # `response.body()` upstream does not wait, so calling it from a
        # `page.on("response")` handler is a race that the caller cannot see
        # and cannot fix. It bites the MAIN DOCUMENT almost every time and
        # subresources almost never, because the document is still streaming
        # when its response event fires: measured on a three-request page,
        # the JSON and the script came back and the document answered
        # `Request "17" is not found`.
        #
        # `_requests` holds exactly the requests still in flight - the page's
        # own handler pops them on `requestFinished` and on `requestFailed` -
        # so waiting on it asks the question this method actually means. The
        # deadline is short and its expiry is not fatal: the send below runs
        # anyway, and a genuine absence still surfaces as the engine's error
        # rather than as a hang.
        rid = self.request.request_id
        finished = getattr(self.request, "_finished_event", None)
        if finished is not None and rid in getattr(page, "_requests", {}):
            deadline = time.monotonic() + 10.0
            lifecycle = getattr(page, "lifecycle", None)
            shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
            while not finished.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if (
                    self.disposed
                    or getattr(page, "disposed", False)
                    or getattr(page, "_announced_closed", False)
                    or getattr(page, "_crashed", False)
                    or getattr(lifecycle, "_gone", False)
                    or (shutdown_ev is not None and shutdown_ev.is_set())
                ):
                    break
                finished.wait(min(0.2, left))

        if getattr(page, "_crashed", False):
            raise juggler.TargetClosedError("Page crashed")
        if (
            self.disposed
            or getattr(page, "disposed", False)
            or getattr(page, "_announced_closed", False)
            or getattr(getattr(self, "server", None), "_is_shut_down", False)
            or (
                getattr(getattr(self, "server", None), "_shutdown_event", None) is not None
                and self.server._shutdown_event.is_set()
            )
        ):
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )

        # ⛔ `page.send`, NOT `page.conn.send`: the command lives on
        # PageHandler, so it is scoped to a SESSION. Sent without one the
        # engine answers `Handler for does not implement method
        # "Network.getResponseBody"` - with a blank where the session should
        # be, which reads like a missing handler and is really a missing
        # address. The route commands next door live on PageHandler too, and
        # `RouteDispatcher._send` uses `page.send` for the same reason.
        answer = page.send(
            "Network.getResponseBody", {"requestId": rid}) or {}
        if answer.get("evicted"):
            # ⛔ The reason the old refusal existed, kept for the one case
            # where it is still true: this body really is gone. The engine
            # caps storage at 100 MB per tab and a tenth of that per response,
            # and evicts oldest-first past the cap. Handing back an empty
            # string would read as an empty page rather than a dropped body,
            # which is the same lie the removal note warned about.
            raise ProtocolException(
                "response.body() is not available: the engine evicted this "
                "body to stay under its response-storage cap (100 MB per tab, "
                "10 MB per response). Read the body sooner, or fetch the URL "
                "again if it is still there")
        return {"binary": answer.get("base64body") or ""}

    def op_raw_response_headers(self, params: Dict) -> Any:
        req = getattr(self, "request", None)
        page = getattr(req, "page", None) if req is not None else None
        conn = getattr(page, "conn", None) if page is not None else None
        peek = getattr(conn, "peek_response_extra_headers", None)
        rid = getattr(req, "request_id", None) if req is not None else None
        if peek is not None and rid:
            extra = peek(getattr(page, "session", None), rid)
            if extra:
                self._headers = _pack_headers(_headers_array(extra))
        return {"headers": self.raw_headers}

    def op_http_version(self, params: Dict) -> Any:
        """⛔ Juggler sends it on `requestFinished`, not on `responseReceived`,
        so a response asked before the request finished does not know yet. It
        answers what it has - the alternative is blocking a property read on a
        network event that may never come."""
        return {"value": self.protocol_version or "unknown"}

    def op_security_details(self, params: Dict) -> Any:
        """⛔ THIS ANSWERED None FOR EVERY RESPONSE, HTTPS INCLUDED, which a
        script reads as "not over TLS": a value, not a refusal. The engine sent
        `securityDetails: null` from 2026-08-24 through firefox-48, and this
        answer was written against that. The engine after firefox-48 reports
        the certificate as upstream does; this hands on whatever the engine
        sent, so an engine that still sends null answers None, as before."""
        return {"value": self.security_details}

    def op_server_addr(self, params: Dict) -> Any:
        return {"value": self.remote if self.remote["ipAddress"] else None}

    def op_sizes(self, params: Dict) -> Any:
        req = self.request
        page = getattr(req, "page", None)
        finished = getattr(req, "_finished_event", None)
        if finished is not None and not finished.is_set():
            deadline = time.monotonic() + 10.0
            lifecycle = getattr(page, "lifecycle", None)
            shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
            while not finished.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if (
                    self.disposed
                    or getattr(req, "disposed", False)
                    or getattr(page, "disposed", False)
                    or getattr(page, "_announced_closed", False)
                    or getattr(page, "_crashed", False)
                    or getattr(lifecycle, "_gone", False)
                    or (shutdown_ev is not None and shutdown_ev.is_set())
                ):
                    break
                finished.wait(min(0.2, left))
        req_body_size = max(0, int(getattr(req, "_post_data_size", 0) or 0))
        if hasattr(req, "request_headers_size"):
            req_headers_size = max(0, int(req.request_headers_size()))
        else:
            req_headers_size = _compute_request_headers_size(
                getattr(req, "_method", "GET"),
                getattr(req, "url", ""),
                getattr(req, "raw_headers", []),
            )
        encoded_body = getattr(self, "_encoded_body_size", None)
        transfer_size = getattr(self, "_transfer_size", None)
        explicit_hdr = getattr(self, "_response_headers_size", None)
        resp_body_size = max(0, int(encoded_body)) if encoded_body is not None else 0
        if explicit_hdr is not None:
            resp_headers_size = max(0, int(explicit_hdr))
        elif transfer_size is not None and encoded_body is not None:
            resp_headers_size = max(0, int(transfer_size) - int(encoded_body))
        elif transfer_size is not None:
            resp_headers_size = max(0, int(transfer_size))
        else:
            resp_headers_size = 0
        return {
            "sizes": {
                "requestBodySize": req_body_size,
                "requestHeadersSize": req_headers_size,
                "responseBodySize": resp_body_size,
                "responseHeadersSize": resp_headers_size,
            }
        }


class RouteDispatcher(Dispatcher):
    """One intercepted request, waiting for the caller to decide.

    ⛔ A ROUTE THAT IS NEVER ANSWERED HANGS THE PAGE, and it hangs it silently.
    The request sits held in the network layer; nothing errors, the page simply
    never finishes loading, and the failure surfaces as a timeout on whatever
    the caller does next. Playwright's client answers automatically when no
    handler matches - that safety net only works if this object reaches it,
    which is why the `route` event is emitted the instant the request is
    intercepted and never lazily.
    """

    TYPE = "Route"
    METHODS = {
        "abort": "op_abort",
        "continue": "op_continue",
        "fulfill": "op_fulfill",
        "redirectNavigationRequest": "op_redirect",
    }

    def __init__(self, server, request: "RequestDispatcher") -> None:
        self.request = request
        self.answered = False
        super().__init__(server, request.page, {"request": request.channel})

    def _send(self, command: str, params: Dict) -> Any:
        if self.answered:
            raise ProtocolException(
                "this route was already answered: a request can be aborted, "
                "continued or fulfilled exactly once")
        self.answered = True
        params = dict(params)
        params["requestId"] = self.request.request_id
        # ⛔ ON THE PAGE'S SESSION. The three interception commands are
        # `Network.*`, which Juggler serves per page; sent on the browser
        # session they came back "Handler for does not implement method", the
        # held request was never released and the page hung on its first
        # request. Every route that ever reached a handler failed this way.
        # ⛔ THE ANSWER TO A REQUEST THE BROWSER HAS ALREADY CLOSED IS NOT AN ERROR. The page cancels requests while a route is
        # deciding (a fetch aborted, an image replaced, an iframe removed, a beacon with its document): the engine takes
        # the request out of its held set at once, and the late `continue`/`abort`/`fulfill` meets "Cannot find request".
        # Stock Playwright sends these commands as may-fail and tells the client nothing (`sendMayFail`). Ours passed the
        # error up; the client kept it as the error of the whole connection and raised it on the NEXT route command,
        # which was never sent: its request stayed held in the engine, its handler failed too, and so on down the page
        # (measured on a real news page: six held requests in a row, one a beacon, networkidle never).
        # ⛔ EVERY protocol error of the three commands, not one wording of it. The engine says "Cannot find request" when
        # the request left its held set first, and "NS_BINDING_ABORTED [nsIInterceptedChannel.resetInterceptionWithURI]"
        # when the channel was cancelled while the answer was on its way: the same event, two messages. Stock's
        # `sendMayFail` swallows both, and a list of the wordings we have met would fail on the next one.
        try:
            result = self.request.page.send(command, params)
        except juggler.ProtocolError:
            result = None
        except juggler.TargetClosedError:
            result = None            # the page went away: nothing is held any more
        self.dispose()
        return result

    def op_abort(self, params: Dict) -> Any:
        """⛔ The error code travels: `NS_ERROR_ABORT` and `NS_ERROR_FAILURE`
        are not the same thing to a page that inspects the failure, and
        collapsing every reason into one is the sort of flattening a detector
        can read.

        ⛔ AND A `route.abort()` WITH NO CODE IS "failed", as Playwright's own
        server has it (`errorCode || "failed"`), which the engine turns into
        `NS_ERROR_FAILURE`. This defaulted to "aborted", so the navigation
        failed with `NS_ERROR_ABORT` where Playwright's Firefox says
        `NS_ERROR_FAILURE` (B325)."""
        return self._send("Network.abortInterceptedRequest",
                          {"errorCode": params.get("errorCode") or "failed"})

    def op_continue(self, params: Dict) -> Any:
        new_url = params.get("url")
        if new_url:
            _validate_route_url(self.request.url, new_url)
        payload = only_set({
            "url": new_url,
            "method": params.get("method"),
            "headers": _headers_array(params.get("headers"))
                       if params.get("headers") is not None else None,
            "postData": params.get("postData"),
        })
        if params.get("method"):
            self.request._method = str(params["method"])
        if params.get("headers") is not None:
            self.request._headers = _pack_headers(
                _headers_array(params.get("headers"))
            )
        if params.get("postData") is not None:
            self.request._post_data_size = _decoded_post_data_size(
                params.get("postData")
            )
        # Before the command, not after: the document may commit before its
        # reply is read, and the lifecycle judges the commit by this.
        if new_url:
            self.request.continued_at(new_url)
        return self._send("Network.resumeInterceptedRequest", payload)

    def op_fulfill(self, params: Dict) -> Any:
        """⛔ THE BODY IS BASE64 ON THE WIRE, always. The client already
        encodes it and names the field `body` with `isBase64` beside it;
        Juggler wants `base64body`. Handing over the raw string produces a page
        whose bytes are the base64 TEXT, which renders as gibberish rather than
        failing."""
        body = params.get("body")
        if body is not None and not params.get("isBase64"):
            import base64 as _b64
            body = _b64.b64encode(str(body).encode("utf-8")).decode("ascii")
        status = int(params.get("status") or 200)
        status_text = params.get("statusText")
        if not status_text:
            try:
                status_text = http.HTTPStatus(status).phrase
            except ValueError:
                status_text = "OK"
        return self._send("Network.fulfillInterceptedRequest", only_set({
            "status": status,
            "statusText": status_text,
            "headers": _headers_array(params.get("headers")),
            "base64body": body,
        }))

    def op_redirect(self, params: Dict) -> Any:
        new_url = params["url"]
        _validate_route_url(self.request.url, new_url)
        self.request.continued_at(new_url)
        return self._send("Network.resumeInterceptedRequest",
                          {"url": new_url})




# ── page ────────────────────────────────────────────────────────────────────
class _Adoption:
    """ONE ENGINE TARGET ON ITS WAY TO THE CLIENT: the single record of where it is, and the only thing an event about it may change.

    attached  - the engine said `Browser.attachedToTarget`; nothing is built yet
    building  - the adoption thread is making the `PageDispatcher` (init scripts, replay, the main frame)
    waiting   - the page is built and waits for the engine's `Page.ready` (a popup: for as long as the engine takes)
    announced - the client was told of the page (`page` event); it lives in the registries

    and `gone`, set by the engine's `Browser.detachedFromTarget` AT ANY MOMENT, whatever the state.

    ⛔ THE INVARIANT, which `test_every_order_of_the_events_of_a_popup_gives_one_page_event` proves over EVERY order of attach, frame,
    commit, ready, detach and of the adoption's own steps: a target that was attached and is not a page a caller asked for gives the client
    EXACTLY ONE `page` event, at its ready or at its disappearance (and its close right after, if it disappeared), unless its context closed
    first. The adoption never decides alone that a target is lost: every wait it makes looks at `gone`, every command it sends that finds
    the session gone ends in the same place as a detach. This replaces four patches of the same race (a detach before the ready, during
    the build, between the build and the wait, and a command answered 'cannot find session').
    """

    __slots__ = ("target_id", "opener", "context_id", "requested", "state", "gone", "internal", "page", "session", "trace", "t0", "downloads")

    #: What the engine says about a target that the trace keeps (the events of its page's birth and of its disappearance).
    TRACED = ("Page.frameAttached", "Page.navigationStarted", "Page.navigationCommitted", "Page.navigationAborted",
              "Page.ready", "Page.frameDetached", "Browser.detachedFromTarget")

    def __init__(self, target_id: str, opener: Optional["PageDispatcher"], context_id: Optional[str] = None,
                 session: Optional[str] = None) -> None:
        self.target_id = target_id
        self.opener = opener
        self.context_id = context_id
        self.session = session
        #: ⛔ A SHORT TRACE OF THE TARGET, IN MEMORY: what the engine said and what the adoption did, with the milliseconds since the attach.
        #: It costs a list of at most 60 short strings per target in flight and nothing afterwards; it is written in the warning and in the
        #: error when a popup is not announced or is dropped, so that a red run on a machine nobody can look at explains itself (the order
        #: of the events is what decides the outcome of an adoption).
        self.t0 = time.monotonic()
        self.trace: List[str] = ["attached +0ms"]
        #: The `download` events for the opener of a tab not announced yet, in order: said right after the `page` event of the tab, as
        #: Playwright's server says them (the popup is reported, then the download of the opener).
        self.downloads: List = []
        self.requested: Optional[bool] = None
        self.internal = False
        self.state = "attached"
        self.gone = False
        self.page: Optional["PageDispatcher"] = None

    def note(self, what: str) -> None:
        if len(self.trace) < 60:
            self.trace.append("%s +%dms" % (what, int((time.monotonic() - self.t0) * 1000)))

    def trace_text(self) -> str:
        return "events of the target: " + ", ".join(self.trace)


def _with_trace(failure: BaseException, trace: str) -> BaseException:
    """The same failure, its message followed by the trace of the target (the class is kept when it can be built from a message)."""
    if trace in str(failure) or "events of the target" in str(failure):
        return failure
    try:
        return type(failure)("%s [%s]" % (failure, trace))
    except Exception:
        return RuntimeError("%s [%s]" % (failure, trace))


#: The key of a context's `viewport` that says the size is only the one the core declares for the main window (`context_geometry`), not one
#: the user chose. The session puts it on its default context options (`_default_context_kwargs`); a viewport the user passes has no such
#: key, so it replaces the declared one whole. It travels to the engine as `isDeclaredDefault` of `Browser.setDefaultViewport`, where a popup
#: that names no size is then left to its own window; it never reaches the client (`_viewport_as_told`).
DECLARED_VIEWPORT_KEY = "isDeclaredDefault"


def declared_viewport(viewport: Dict[str, Any]) -> Dict[str, Any]:
    """`viewport` (the core's `{"width", "height"}`) marked as the declared default of the session."""
    return dict(viewport, **{DECLARED_VIEWPORT_KEY: True})


def _viewport_is_declared(viewport: Optional[Dict[str, Any]]) -> bool:
    return bool(viewport and viewport.get(DECLARED_VIEWPORT_KEY))


#: The keys of a context's declared geometry that a context with NO viewport emulation does not get: in Playwright `no_viewport=True` means no pin, so the
#: window keeps its own size (the engine gives the real window the declared frame and maximizes it). The ONE list of the three paths that merge the
#: declared defaults into a context: the in-process launchers (`merged_context_kwargs`), the served browser (`remote.py`) and the engine commands
#: (`_apply_context_options`).
NO_VIEWPORT_DROPS = ("viewport", "screen")


def context_defaults_for(defaults: Dict[str, Any], no_viewport: Any) -> Dict[str, Any]:
    """The session's declared context defaults for a context that asks for `no_viewport` (Playwright's `noViewport` / `noDefaultViewport`) or not."""
    if not no_viewport:
        return dict(defaults)
    return {key: value for key, value in defaults.items() if key not in NO_VIEWPORT_DROPS}


def merged_context_kwargs(defaults: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    """The keywords a `new_context` / `new_page` is made with: the declared defaults (none of the pinned geometry under `no_viewport=True`), then the user's."""
    merged = context_defaults_for(defaults, user.get("no_viewport"))
    merged.update(user)
    return merged


def _context_has_no_viewport(options: Dict[str, Any]) -> bool:
    """Whether the context was made with `no_viewport=True` (the client says it as `noDefaultViewport`): its pages are not pinned."""
    return bool(options.get("noDefaultViewport"))


def _viewport_as_told(viewport: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The size the client is told: the width and the height, never the mark."""
    if not viewport:
        return None
    return {"width": int(viewport["width"]), "height": int(viewport["height"])}


def _target_is_gone(error: BaseException) -> bool:
    """Whether a failed command failed because the target or its session no longer exists (the engine closed the tab under it)."""
    if isinstance(error, juggler.TargetClosedError):
        return True
    text = str(error).lower()
    return "cannot find session" in text or "target closed" in text or "session closed" in text
class BindingCallDispatcher(Dispatcher):
    """One call of an exposed function, waiting for the client's answer.

    The client runs the Python function and sends `resolve` or `reject`; the answer goes back into the promise the page is
    holding, in the context the call came from (`controller.deliver`, see `_bindings`)."""

    TYPE = "BindingCall"
    METHODS = {"resolve": "op_resolve", "reject": "op_reject"}

    def __init__(self, server, page: "PageDispatcher", frame: "FrameDispatcher", context_id: str, native: str,
                 name: str, seq: int, args: List[Any]) -> None:
        self.page = page
        self.context_id = context_id
        self.native = native
        self.seq = seq
        super().__init__(server, page, {
            "frame": frame.channel, "name": name,
            "args": [_serialize(a) for a in args]})

    @staticmethod
    def _deliver(page: "PageDispatcher", context_id: str, native: str, seq: int, ok: bool, value: Any) -> None:
        """`value` is a plain JSON value, or the `Argument` of an answer."""
        end = page._binding_ends.get((context_id, native))
        if end is None:
            return          # the document left (or never handed its end over): nobody is waiting
        try:
            answer = value.call_argument() if isinstance(value, Argument) else {"value": value}
            page.injected.call_raw(context_id, _bindings.DELIVER,
                                   [{"objectId": end}, {"value": seq}, {"value": ok}, answer],
                                   by_value=True, timeout=10.0)
        except Exception:
            pass            # the document left: nobody is waiting for the answer

    def op_resolve(self, params: Dict) -> Any:
        """The answer goes to the page the way Playwright's goes: through `parseEvaluationResultValue`, so a Date is a Date and a NaN is a NaN
        (`_arguments.Argument`), in the context the call came from.

        ⛔ AN ANSWER THIS CANNOT DELIVER REJECTS THE PAGE'S PROMISE WITH THE REASON, and does not leave it waiting for ever: a JSHandle (its
        object lives in the caller's world, the answer is read in the page's own) or a BigInt that is the whole answer."""
        argument = None
        try:
            argument = Argument(self.page.injected, self.context_id, None, params.get("result"),
                                what="result", handles_allowed=False)
            argument.call_argument()
        except Exception as failure:
            if argument is not None:
                argument.release()
            self._deliver(self.page, self.context_id, self.native, self.seq, False, str(failure) or "binding failed")
            self.dispose()
            return None
        try:
            self._deliver(self.page, self.context_id, self.native, self.seq, True, argument)
        finally:
            argument.release()
        self.dispose()
        return None

    def op_reject(self, params: Dict) -> Any:
        error = (params.get("error") or {}).get("error") or {}
        self._deliver(self.page, self.context_id, self.native, self.seq, False,
                      error.get("message") or error.get("name") or "binding failed")
        self.dispose()
        return None


class PageDispatcher(Dispatcher):
    TYPE = "Page"
    #: No hand until `_build` gives it one: a page without it acts as the
    #: caller wrote.
    pointer: Optional[Pointer] = None
    METHODS = {
        "screencastFrameAck": "op_noop",
        "mouseMove": "op_mouse_move",
        "mouseDown": "op_mouse_down",
        "mouseUp": "op_mouse_up",
        "mouseClick": "op_mouse_click",
        "mouseWheel": "op_mouse_wheel",
        "keyboardDown": "op_key_down",
        "keyboardUp": "op_key_up",
        "keyboardPress": "op_key_press",
        "keyboardType": "op_key_type",
        "keyboardInsertText": "op_key_insert",
        "close": "op_close",
        "goBack": "op_go_back",
        "goForward": "op_go_forward",
        "reload": "op_reload",
        "updateSubscription": "op_update_subscription",
        "setViewportSize": "op_set_viewport_size",
        "emulateMedia": "op_emulate_media",
        "screenshot": "op_screenshot",
        "screencastStart": "op_screencast_start",
        "screencastStop": "op_screencast_stop",
        "bringToFront": "op_bring_to_front",
        "exposeBinding": "op_expose_binding",
        "touchscreenTap": "op_touchscreen_tap",
        "requests": "op_requests",
        "__waitInfo__": "op_noop",
        "requestGC": "op_request_gc",
        "addScriptTag": "op_add_script_tag",
        "addStyleTag": "op_add_style_tag",
        "consoleMessages": "op_console_messages",
        "pageErrors": "op_page_errors",
        "clearConsoleMessages": "op_clear_console_messages",
        "clearPageErrors": "op_clear_page_errors",
        "webStorageItems": "op_storage_items",
        "webStorageGetItem": "op_storage_get",
        "webStorageSetItem": "op_storage_set",
        "webStorageRemoveItem": "op_storage_remove",
        "webStorageClear": "op_storage_clear",
        "runBeforeUnload": "op_run_before_unload",
        "addInitScript": "op_add_init_script",
        "setNetworkInterceptionPatterns": "op_set_interception",
        "setExtraHTTPHeaders": "op_set_extra_headers",
        "setWebSocketInterceptionPatterns": "op_set_ws_interception",
    }
    _LATER_METHODS = frozenset(("goBack", "goForward", "reload", "screenshot"))
    _CRASH_ALLOWED_METHODS = frozenset((
        "close",
        "goBack",
        "goForward",
        "reload",
        "updateSubscription",
        "__waitInfo__",
    ))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    def call(self, method: str, params: Dict) -> Any:
        if self._crashed and method not in self._CRASH_ALLOWED_METHODS:
            raise juggler.TargetClosedError("Page crashed")
        try:
            result = super().call(method, params)
        except (
            juggler.TargetClosedError,
            juggler.ProtocolError,
            ContextDestroyed,
            FrameDetached,
            NavigationError,
        ) as exc:
            if self._crashed and method not in ("close", "updateSubscription", "__waitInfo__"):
                raise juggler.TargetClosedError("Page crashed") from exc
            if (
                method not in ("close", "updateSubscription", "__waitInfo__")
                and isinstance(exc, juggler.ProtocolError)
                and "did not handle mouse event" in str(exc)
                and (self._announced_closed or self.disposed)
            ):
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                ) from exc
            raise
        if isinstance(result, Deferred) and method not in ("close", "updateSubscription", "__waitInfo__"):
            orig_work = result._work

            def _wrapped() -> Any:
                try:
                    return orig_work()
                except (
                    juggler.TargetClosedError,
                    juggler.ProtocolError,
                    ContextDestroyed,
                    FrameDetached,
                    NavigationError,
                ) as exc:
                    if self._crashed:
                        raise juggler.TargetClosedError("Page crashed") from exc
                    if (
                        isinstance(exc, juggler.ProtocolError)
                        and "did not handle mouse event" in str(exc)
                        and (self._announced_closed or self.disposed)
                    ):
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed"
                        ) from exc
                    raise

            result._work = _wrapped
        return result

    _crashed = False
    _is_popup = False
    _resources_released = False
    _screencast_seq = 0

    def __init__(self, server, context: "BrowserContextDispatcher",
                 session: str, target_id: str, number: int,
                 opener: Optional["PageDispatcher"] = None, is_gone=None) -> None:
        self.context = context
        #: Whether the engine has taken the target away (the adoption's record says so): every wait of the build looks at it.
        self._is_gone = is_gone or (lambda: False)
        #: True while `page.route()` holds this page's requests. The context
        #: keeps its own flag: a request is offered to the page's handlers
        #: first, and the client falls through to the context's.
        self.intercepting = False
        self.session = session
        self.target_id = target_id
        #: ⛔ THIS PAGE'S NUMBER IN THE SESSION, GIVEN, NOT COUNTED: the one
        #: the client reserved at the `new_page()` call, or for a page the
        #: site opened the one `_behaviour.popup_number` derives from its
        #: opener (see `BrowserDispatcher._spawn_adoption`). Every act of the
        #: page draws under it, and it travels to the client in the
        #: initializer so the cursor draws under the same one.
        self.number = number
        #: How many pages the site has opened from this one, which is the
        #: rank of the next one among them. Moved only under the browser's
        #: `_targets_lock`, on the reader thread, in the engine's order.
        self.popups_opened = 0
        # ⛔ The once-guard for `announce_closed` lives under this lock, not
        # in a bare attribute: the close arrives on up to four threads
        # (`op_close`, the reader's detach, an adoption finishing early, a
        # context closing underfoot) and check-then-set without it emits
        # `close` twice when the two interleave between the test and the set.
        # Re-entrant: it is also the gate of this page's events (`_deliver`),
        # and an event whose handling ends the page closes it from inside.
        self._close_lock = threading.RLock()
        self._announced_closed = False
        self._resources_released = False
        self._is_popup = opener is not None
        self._crashed = False
        self._close_reason: Optional[str] = None
        self._extra_headers: List[Dict[str, Any]] = []
        # The id Juggler gave the running screencast, or None. One per page,
        # because the engine holds one capture sink per window.
        self._screencast_id: Optional[str] = None
        # ⛔ THE THREE FIELDS BELOW ARE ONE STATE AND MOVE TOGETHER, under
        # `_screencast_lock`: the id, whether a start is still waiting for its
        # reply, and the frame that came in during that wait. The frames
        # arrive on the reader thread and the start/stop on a worker, and the
        # engine lets ONE frame be in flight until it is acknowledged, so a
        # frame the handler cannot acknowledge ends the stream for good (see
        # `_on_screencast_frame`).
        self._screencast_lock = threading.Lock()
        self._screencast_starting = False
        self._screencast_early: Optional[Dict] = None
        self._screencast_seq = 0
        conn = context.browser.conn
        # ⛔ THIS PAGE'S OWN EVENTS ARE HELD FROM HERE, not dropped. A page the
        # SITE opened has usually sent its document request, and often had the
        # response, before this object exists: the replay below hands those to
        # the lifecycle and the injected script, which ignore the network, and
        # the ones arriving between the replay and `_install_events` went to
        # nobody. Measured 2026-10-04 on firefox-35: for a `window.open` and a
        # `target=_blank` popup `context.on("request")`/`("response")` saw the
        # stylesheet, the image and the favicon, and never the document itself
        # - the response a PDF opened in a new tab lives in. The subscriber is
        # registered BEFORE the replay, so the buffered events reach it too,
        # and it holds rather than handles until the channel exists. The idea
        # and its de-duplication are richardpowellus's, from #268.
        #
        # ⛔ AFTER THE LIFECYCLE AND THE INJECTED SCRIPT, NOT BEFORE THEM. The
        # connection calls its subscribers in the order they registered, and
        # this page's handler reads what those two already learned from the
        # same event: registered first, a child frame's `frameAttached` reached
        # the page before the lifecycle knew the frame, and the frame came out
        # with no parent (`test_nested_frame_actions`, two failures, measured
        # 2026-10-04). What matters for the hold is only that it precedes the
        # replay.
        self._held: Optional[List] = []
        self._held_lock = threading.Lock()
        self._frames_lock = threading.RLock()
        #: The events that did not fit in the hold (`HELD_CAP`): counted, and said once when the hold ends (`_install_events`).
        self._held_dropped = 0
        #: ⛔ THE `domcontentloaded` AND `load` OF A POPUP THAT ARE SAID BEFORE IT IS ANNOUNCED. The page is built at once and announced when
        #: the engine says Page.ready, which is also when its document commits, so the document may have loaded before the client hears
        #: of the page: a `page.on("load")` registered in the handler of the `page` event would never fire. Playwright's own page is
        #: reported after its ready and the listener hears the load. Those two states are said again right after the announcement, in
        #: their order (the first time they set the state the client reads, so `wait_for_load_state` returns at once).
        self._announce_lock = threading.RLock()
        self._announced = False
        self._said_before_announcement: List = []
        # ⛔ SUBSCRIBE AND BE HANDED THE MISSED EVENTS IN ONE STEP, with the events of the sessions held (`events_gate`): an event the
        # engine's reader delivers between the subscription and the replay would reach the lifecycle BEFORE the older ones the replay
        # brings, and the lifecycle would end at the older state (a popup at about:blank after its destination committed). Nothing in the
        # step waits for an event or a reply: the readers are subscribed, the buffer is handed over, the gate opens.
        try:
            with context.browser.events_gate():
                self.lifecycle = Lifecycle(conn, session)
                self.injected = InjectedScript(conn, session)
                conn.add_listener(self._route_juggler_event)
                # ⛔ THE EVENTS THIS PAGE ALREADY MISSED, handed over now that the two things that need them exist. `Page.frameAttached` and
                # the `Runtime.executionContextCreated` pair are sent by the browser BEFORE the `Browser.newPage` reply that told us which
                # session to build this object for, so without the replay the lifecycle waits twenty seconds for a main frame that was
                # announced before it was born.
                #
                # ⛔ AND IT DELIBERATELY DOES NOT REACH `_on_juggler_event`, which is not wired yet and cannot be: that handler emits on
                # `self.channel`, and the channel does not exist until `super().__init__` has run, which needs the main frame this replay
                # is what delivers. The events that precede a page describe its birth, and the initializer built below carries that - the
                # main frame is in it by name. (The page's own listener holds them: `_held`.)
                self.replayed_events = context.browser.replay(session, conn.dispatch_event)
        except BaseException:
            conn.remove_listener(self._route_juggler_event)
            for part in ("lifecycle", "injected"):
                try:
                    getattr(self, part).detach()
                except Exception:
                    pass
            raise
        try:
            self._build(server, context, session, conn, opener)
        except BaseException:
            # A popup can be gone before its main frame is announced: the
            # three subscribers registered above must not outlive the attempt.
            conn.remove_listener(self._route_juggler_event)
            self.lifecycle.detach()
            self.injected.detach()
            raise

    def _main_frame_unless_gone(self) -> str:
        """The main frame id, waiting for the engine to announce it - for as long as the target exists. A tab that is closed before the
        engine announced its frame (a download's) never will: the wait ends at once and a frame of our own name keeps the object whole."""
        waited = 0.0
        while True:
            try:
                return self.lifecycle.wait_for_main_frame(timeout=0.1)
            except TimeoutError:
                waited += 0.1
                if self._is_gone():
                    self.gone_while_building = True
                    return "gone-" + str(self.target_id)
                if waited >= 20.0:
                    raise

    def _build(self, server, context: "BrowserContextDispatcher",
               session: str, conn, opener: Optional["PageDispatcher"]) -> None:
        """The rest of the construction, under `__init__`'s cleanup."""
        self._is_popup = opener is not None
        # ⛔ A TARGET THAT GOES AWAY WHILE ITS PAGE IS BEING INITIALIZED (a download's empty tab, closed by the engine within milliseconds)
        # makes the engine answer "cannot find session" to the command. That is the detach-before-ready case again, caught a step later:
        # the page is still built, flagged gone, and announced and closed as Playwright's is - not discarded with a warning.
        self.gone_while_building = False
        try:
            self.injected.install()
        except Exception as failure:
            if not _target_is_gone(failure):
                raise
            self.gone_while_building = True
        self.actions = context.browser.actions_for_page(
            session, self.lifecycle, self.injected, self.number)
        #: The viewport as the client was told it (the initializer's, then
        #: `setViewportSize`): the hand plans inside it, unless the page is not pinned (`planning_viewport`).
        fallback_fn = getattr(context.browser, "default_viewport_fallback", None)
        fallback_vp = fallback_fn() if callable(fallback_fn) else {"width": 1280, "height": 720}
        self.viewport_size = _viewport_as_told(context.options.get("viewport")) or fallback_vp
        #: ⛔ A POPUP THE ENGINE DID NOT PIN has no viewport of its own: its size is its window's, which can still change after its first
        #: script, so the client is told none (`viewport_size` None, Playwright's meaning of a page whose viewport is not emulated) and
        #: the wrapper reads the size when it needs it (`planning_viewport`). True from birth for a popup under the declared default;
        #: `setViewportSize` pins the page and ends it.
        self.viewport_unpinned = self._is_unpinned(context, opener)
        self._last_window_size: Optional[Dict[str, int]] = None
        #: ⛔ THE HAND, built where the page's number and the session's seed
        #: meet: one stream per page, the seed the client's cursor drew from
        #: (`_cursor.page_motion_seed`). See `pointer.py`.
        self.pointer = Pointer(
            self.actions, self.injected, self.number,
            context.browser.session_seed, context.browser.motion_budget_s,
            self.planning_viewport,
            draws=context.browser.pointer_draws)
        self._frames: Dict[str, Any] = {}
        self._next_frame_seq = 0
        #: The child frames the client was told of (`frameAttached`), to tell it of the ones born before the hook was in.
        self._told_attached: set = set()
        self._requests: Dict[str, Any] = {}
        #: navigationId -> the document RequestDispatcher of that navigation.
        #: ⛔ AN INDEX, NOT A SECOND COPY: the response itself keeps living on
        #: the request, and this only answers "which request loaded navigation
        #: N". It cannot be replaced by a scan of `_request_log`, which is
        #: capped, nor of `_requests`, which is emptied on `requestFinished` -
        #: and by the time `goto` stops waiting for `load` the document request
        #: has finished. Capped like the logs, and a REDIRECT overwrites its
        #: own entry hop by hop, so the last writer is the final hop, which is
        #: the response Playwright answers with.
        self._navigation_requests: Dict[str, Any] = {}
        # ⛔ CAPPED, and that is not a detail: a page printing in a loop
        # would exhaust the memory of the process DRIVING it. Playwright keeps
        # the same logs and caps them for the same reason.
        self._console_log: List[Dict] = []
        self._error_log: List[Dict] = []
        self._nav_gen: int = 0
        #: ⛔ Capped like the others: a page that fetches in a loop
        #: must not exhaust the process driving it.
        self._request_log: List[Any] = []
        #: Dialogs still open, by id: when they opened (monotonic seconds),
        #: their rank on this page and their text. `answer_dialog` reads them
        #: to answer after a reader's pause, see `dialogs.plan_answer_ms`.
        self._dialogs_open: Dict[str, Any] = {}
        self._dialogs_seen = 0
        #: `page.expose_binding` names -> the script that makes the function (see `_bindings`).
        self._exposed: Dict[str, str] = {}
        #: The calls of exposed functions, announced in the order they were made, by one worker (see `_on_binding_called`).
        self._binding_jobs: "queue.Queue" = queue.Queue()
        self._binding_running = False
        self._binding_lock = threading.Lock()
        #: (execution context, native name) -> objectId of the function that answers the calls made there (see `_bindings`).
        self._binding_ends: Dict[tuple, str] = {}
        self.main_frame_id = self._main_frame_unless_gone()
        # ⛔ The Frame is created BEFORE the Page and adopted after: the Page
        # initializer has to name a mainFrame the client can already resolve.
        # ⛔ WITH WHAT THE LIFECYCLE ALREADY KNOWS OF IT, as every other frame is made (`frame_for`): the initializer is a snapshot, and
        # a popup commits and loads on its own time - what it did between its attach and this line was heard by the lifecycle and by
        # nobody that tells the client.
        known = self.lifecycle.frame(self.main_frame_id)
        initial_url = getattr(known, "url", "") or ""
        if (
            self._is_popup
            and not getattr(self.lifecycle, "ready", False)
            and initial_url == "about:blank"
            and (not getattr(known, "_commits", None) or known._commits[-1][1] is None)
        ):
            initial_url = ""
        self.frame = FrameDispatcher(
            server, self, self.main_frame_id,
            url=initial_url,
            name=getattr(known, "name", "") or "",
            load_states=[
                s for s in sorted(getattr(known, "states", []) or [])
                if s in _PLAYWRIGHT_LOAD_STATES
            ] or None,
            told_commit=self._last_commit(known))
        record = getattr(context, "_record_origin", None)
        if record is not None:
            record(self.frame.url)
        viewport = self.told_viewport()
        # `pageNumber` is ours, not Playwright's: the number the page's
        # rhythms are drawn under (`pointer.py` and the actions' nonce read it
        # from `self.number`), told to the client so that it can name the page
        # the way the server does.
        initializer = {"mainFrame": self.frame.channel, "isClosed": False,
                       "pageNumber": self.number}
        if viewport is not None:
            initializer["viewportSize"] = viewport
        if opener is not None:
            # ⛔ THE OPENER TRAVELS IN THE INITIALIZER, and nowhere else. The
            # client resolves `page.opener()` from it and emits `popup` on the
            # opener when the context announces the page - so a page built
            # without it is tracked but orphaned: present in `context.pages`
            # while its opener never fires `popup` and `opener()` is None.
            initializer["opener"] = opener.channel
        super().__init__(server, context, initializer,
                         optional_channels=("opener",))
        if self.disposed:
            try:
                self.frame.dispose()
            except Exception:
                pass
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        if not self.adopt(self.frame):
            try:
                self.frame.dispose()
            except Exception:
                pass
            self.dispose()
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        # ⛔ AFTER the Page exists: an event that fires during construction
        # would name a guid the client has not been told about yet.
        self._install_events()

    @property
    def browser(self) -> "BrowserDispatcher":
        return self.context.browser

    # ⛔ Six call sites used to reach `self.actions.keyboard`. The actions
    # engine owns the keyboard; a page pressing a key does not need to know
    # that, and now does not say it.
    @property
    def keyboard(self):
        return self.actions.keyboard


    # ⛔ THREE LEVELS, WRITTEN OUT EIGHT TIMES: `self.context.browser.conn`.
    # A page talks to the browser connection constantly, and every one of those
    # eight lines also asserted that a context has a browser and a browser has
    # a `conn`. One property, and the shape of the tree stops being everybody's
    # business.
    @property
    def conn(self) -> "juggler.Connection":
        return self.context.browser.conn



    def wait_until_ready(self, timeout: float = 20.0) -> None:
        """Return once the engine has said `Page.ready`; the caller announces the page to the client after it.

        ⛔ ANNOUNCED READY, BUT BUILT AT ONCE. Playwright's own page is reported as new on Page.ready (FFPage), and not before: the engine
        commits the page's initial about:blank after the frame is announced, and a `goto` sent before that commit is 'interrupted by
        another navigation to about:blank'. That is what the wait is for. It is NOT done inside the constructor, because the page has
        to exist while it waits: the first request of a popup opened by a link is held by a route (the context's, the served browser's)
        until the page's own routing answers it, and a popup whose commit waits for that answer never becomes ready if the page that
        would answer it is not built yet. Built, the page also follows the commit and the `load` that come with its own ready; built
        after them, the client would be told a frame of `about:blank` that is loaded already and never hears the `load`.
        """
        self.lifecycle.wait_for_page_ready(timeout=timeout)

    def announce(self, context: "BrowserContextDispatcher", replay: bool) -> None:
        """Tell the client of the page (the context's `page` event) and, for a popup, say again the load states it reached before:
        under one lock, so a state said live in between waits for the ones that came first."""
        # ⛔ NOT A PAGE THAT WAS CLOSED BEFORE ITS ANNOUNCEMENT (the context or the browser closed while it was being adopted): the close
        # has sent `close` and `__dispose__` for its guid, and a `page` event that names it makes the client throw. The close's lock first,
        # as in `_deliver`: the close is either over (nothing is announced) or waits for the announcement (and follows it).
        with self._close_lock, self._announce_lock:
            if self._announced_closed or self.disposed or context.is_closing_or_closed:
                self._announced = True
                self._said_before_announcement = []
                return
            context.emit("page", {"page": self.channel})
            earlier, self._said_before_announcement = self._said_before_announcement, []
            self._announced = True
            if replay:
                for frame, params in earlier:
                    if not frame.detached:
                        frame.told_states.discard(params["add"])      # said again on purpose: the emit would call it a duplicate
                        frame.emit("loadstate", params)

    def settle_events(self) -> None:
        """Return once every event the engine sent before this call has been handled: its reply comes after them, on one stream."""
        if self._is_popup:
            # Under Fission, a popup's `Page.ready` leaves on the `'page'` actor channel while `Page.navigationCommitted`
            # follows `frameDocumentInserted` on the `'frames'` channel a few milliseconds later; `Browser.getInfo` only
            # round-trips the parent process, so give an in-flight main-frame commit a brief window to land first.
            deadline = time.monotonic() + 0.15
            with self.lifecycle._cv:
                while not self._announced_closed:
                    f = self.lifecycle.frames.get(self.main_frame_id)
                    if (
                        f is None
                        or f.navigation is None
                        or "commit" in f.states
                        or f.navigation in f.aborted
                    ):
                        break
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    self.lifecycle._cv.wait(left)
        try:
            self.conn.send("Browser.getInfo", {}, timeout=5.0)
        except Exception:
            pass
        if self._is_popup and getattr(self.lifecycle, "ready", False):
            self._reconcile_frames()

    def _install_events(self) -> None:
        """Turn Juggler events into protocol events.

        ⛔ THE SUBSCRIPTION IS NOT OPTIONAL AND IT IS NOT FREE. Playwright asks
        the server to enable categories with `updateSubscription`, and this
        server ignores that and always sends: the events are cheap here because
        they are already crossing the pipe for the lifecycle, and a category
        that is off is a `page.on("console")` that silently never fires.

        ⛔ AND `console` AND `pageError` GO TO THE CONTEXT, not to the Page.
        `_browser_context.py` listens for them and re-emits on the page it
        finds in `params["page"]`. Emitting them on the Page instead produces
        no error at all: the handler simply never runs, and the user concludes
        their page prints nothing.
        """
        # ⛔ Registered on the connection's list, never chained, and already
        # in `__init__`: what is left here is to stop holding. EVERY event held
        # is delivered, of whatever kind, in the order it arrived: a `console`
        # message, a `pageError`, a `dialog` (an `alert()` blocks the page until
        # the client accepts it, and a client never told of it cannot), a
        # `crash`, a load state, a request. (Until 0.51.1 only the `Network.*`
        # ones were, and the rest were dropped.) The ones this handler does not
        # read - `Page.frameAttached` and the other events the lifecycle owns -
        # reach nothing here, and the lifecycle's own announcements are
        # reconciled below. A live event waits for the held ones and keeps
        # their order: a response handled before its request is dropped as
        # unknown.
        #
        # ⛔ AND EACH EVENT ONCE, AT ITS LAST PLACE. One that arrived after the
        # subscriber was registered but before the replay marked the session
        # live was both buffered by the browser and held here, so the replay
        # hands it over a second time, behind events older than it. It is the
        # same params object both times; keeping its last occurrence restores
        # the order the engine sent them in and announces each request once.
        #
        # ⛔ THE HOLD ENDS WHEN IT IS EMPTY, NOT WHEN IT IS TAKEN. The held events are delivered in rounds, outside the lock, and
        # `_held` is cleared only by a round that finds nothing: while a round is being delivered, a live event from the reader still
        # goes to the hold and waits for its turn. (Clearing it first, a live event went straight to its handler beside the round,
        # and a response could be handled before the request it answers.)
        delivered: Dict[int, Any] = {}      # the params objects already delivered, kept alive so their ids are not reused

        def give_back(held: List) -> None:
            last = {id(params): i for i, (_, params) in enumerate(held)}
            for i, (method, params) in enumerate(held):
                if last[id(params)] == i and id(params) not in delivered:
                    delivered[id(params)] = params
                    try:
                        self._deliver(method, params)
                    except Exception:
                        pass

        # A round ends when the reader is quiet. After FOUR rounds the rest is given back with the lock held (the old way): a page
        # that prints in a tight loop while it is born cannot keep the hold open for ever. The handlers do not wait for the reader, so
        # the lock is only a delay for it.
        for _ in range(4):
            with self._held_lock:
                held = self._held
                if not held:
                    self._held = None
                    break
                self._held = []
            give_back(held)
        else:
            with self._held_lock:
                while self._held:
                    held, self._held = self._held, []
                    give_back(held)
                self._held = None
        if self._held_dropped:
            warnings.warn(
                "invisible_playwright: %d event(s) of the page of target %s were lost while it was handed over to its dispatcher: more than "
                "%d were held (the cap that bounds the memory of a page that never finishes building)"
                % (self._held_dropped, self.target_id, self.HELD_CAP), RuntimeWarning, stacklevel=2)
        # ⛔ THE HAND-OVER IS ONE STEP, UNDER THE LIFECYCLE'S LOCK (`_hear_lifecycle`). What the client is told of a frame comes from two
        # places: the initializer, a snapshot of what the lifecycle knew when the frame dispatcher was made, and the lifecycle's own
        # announcements through a hook installed here. An event the lifecycle heard AFTER the snapshot and BEFORE the hook was told to
        # nobody - the commit of a popup's destination left its frame at `about:blank` for good - and the `DOMContentLoaded`/`load` held
        # at the same time were dropped with every held event that is not a `Network.*` one. Now the hook goes in and what the client was
        # not told is said in the same step, with the lock held: an event the lifecycle has heard is compared with what the client was
        # told, and the difference is said; one it has not heard yet waits for the lock and is announced by the hook.
        self._hear_lifecycle()

    def _hear_lifecycle(self) -> None:
        """Take what only the lifecycle can decide and send it up.

        ⛔ networkidle IS NOT AN ENGINE EVENT: it is born in
        `Lifecycle._settle` on a silence deadline, and until 2026-10-04 it went
        no further than the lifecycle's own waits. The client never got
        `loadstate {"add": "networkidle"}`, so `page.wait_for_load_state(
        "networkidle")`, `wait_for_url(..., wait_until="networkidle")` and
        `expect_navigation(wait_until="networkidle")` - which wait for exactly
        that event - timed out on a loaded, silent page. One definition, two
        consumers: `goto`'s wait and this event.

        The hook is installed and the frames are reconciled with what the client was told in the same step, with the lifecycle's lock held
        (not while the held events are delivered: their handlers may ask the engine, and the reader thread that answers needs the lock).
        """
        with self.lifecycle._cv:
            # ⛔ NOT ON A PAGE THAT CLOSED IN THE MEANTIME. The close detaches the lifecycle (no hook) and tells the client the page is gone
            # (`__dispose__`); the flag is set under the close's lock before it waits for this one. A hook put back now, and a frame
            # made under a page the client has dropped, is a `__create__` under a parent that no longer exists.
            if self._announced_closed or self.disposed:
                return
            self.lifecycle.announce = self._on_lifecycle
            self._reconcile_frames()

    @staticmethod
    def _last_commit(known: Any) -> Any:
        """The place in the engine's stream of the last document the lifecycle holds for this frame (None: none with an id)."""
        commits = getattr(known, "_commits", None)
        return commits[-1][0] if commits else None

    CANON_STATES = ("commit", "domcontentloaded", "load", "networkidle")

    def _forget_said_before_announcement(self, frame: "FrameDispatcher") -> None:
        """The load states a frame said before the page was announced belong to the document it had then: a commit drops them."""
        with self._announce_lock:
            if not self._announced:
                self._said_before_announcement = [e for e in self._said_before_announcement if e[0] is not frame]

    def _reconcile_frames(self) -> None:
        """Say to the client what the lifecycle heard between the snapshot of the initializer and the hook: the frames born or gone, the
        document a frame committed, the load states it reached. Under the lifecycle's lock."""
        lifecycle = self.lifecycle
        if self._announced_closed or self.disposed:
            return
        for frame_id in list(self._frames):
            if frame_id not in lifecycle.frames:
                child = self._frames.pop(frame_id, None)
                if frame_id in self._told_attached:
                    self._told_attached.discard(frame_id)
                    self.emit("frameDetached", {"frame": child.channel})
                child.detach()
        for frame_id in sorted(lifecycle.frames, key=lifecycle._depth):
            if frame_id == self.frame.frame_id:
                continue
            if self._announced_closed or self.disposed:
                return
            child = self.frame_for(frame_id)
            if getattr(child, "disposed", False):
                continue
            if frame_id not in self._told_attached:
                self._told_attached.add(frame_id)
                self.emit("frameAttached", {"frame": child.channel})
        for frame_id, known in list(lifecycle.frames.items()):
            frame = self.frame if frame_id == self.frame.frame_id else self._frames.get(frame_id)
            if frame is not None and not getattr(frame, "disposed", False):
                self._reconcile_frame(frame, known)

    def _reconcile_frame(self, frame: "FrameDispatcher", known: Any) -> None:
        url, name = known.url or "", known.name or ""
        commit = self._last_commit(known)
        if (
            self._is_popup
            and frame is self.frame
            and not getattr(self.lifecycle, "ready", False)
            and not getattr(self, "_announced", False)
            and url == "about:blank"
            and (not getattr(known, "_commits", None) or known._commits[-1][1] is None)
        ):
            url = ""
        # A document the client was not told: a different address or name, or the same ones with another commit (a reload, a
        # navigation to the same address, between the snapshot and the hook).
        if url and ((url, name) != (frame.url, frame.name) or commit != frame.told_commit):     # no address yet: nothing committed
            # what a commit says (`_on_lifecycle`), once
            self._forget_said_before_announcement(frame)
            for state in self.CANON_STATES:
                frame.emit("loadstate", {"remove": state})
            frame.url, frame.name, frame.told_commit = url, name, commit
            navigation = known._commits[-1][1] if known._commits else None
            frame.emit("navigated", {"url": url, "name": name, "newDocument": self.navigation_document(navigation)})
            frame.committed_url = url
            record = getattr(getattr(self, "context", None), "_record_origin", None)
            if record is not None:
                record(url)
        for state in self.CANON_STATES:
            if state not in _PLAYWRIGHT_LOAD_STATES:
                continue
            if state in known.states and state not in frame.told_states:
                frame.emit("loadstate", {"add": state})
            elif state not in known.states and state in frame.told_states and state != "commit":
                frame.emit("loadstate", {"remove": state})

    def _on_lifecycle(self, what: str, frame_id: str,
                      url: Optional[str] = None, *, name: str = "",
                      navigation: Optional[str] = None) -> None:
        if self._announced_closed or self.disposed:
            return
        # ⛔ THE CLIENT'S FRAMES COME FROM HERE ALONE. The lifecycle owns the
        # frame tree: it says a frame is born when its id is new, and gone when
        # it detaches or its parent's new document replaces it. Until 0.34.1
        # this page answered the engine's raw `frameAttached`/`frameDetached`
        # itself, so the main frame re-announced by every cross-process
        # navigation was announced to the client again, and an iframe whose
        # parent moved away was never retired: after six navigations
        # `page.frames` held eight entries for two frames (2026-10-12).
        if what == "frameDetached":
            child = self._frames.pop(frame_id, None)
            self._told_attached.discard(frame_id)
            if child is not None:
                self.emit("frameDetached", {"frame": child.channel})
                child.detach()
            return
        if what == "frameAttached":
            # Never the main frame: the lifecycle announces an id it sees for
            # the first time, and this page is built after its main frame was
            # seen (`wait_for_main_frame`); the initializer carries it.
            try:
                child = self.frame_for(frame_id)
            except juggler.TargetClosedError:
                return
            if getattr(child, "disposed", False):
                return
            self._told_attached.add(frame_id)
            self.emit("frameAttached", {"frame": child.channel})
            return
        try:
            child = self.frame_for(frame_id)
        except juggler.TargetClosedError:
            return
        if getattr(child, "disposed", False):
            return
        if what == "networkidle":
            child.emit("loadstate", {"add": "networkidle"})
        elif what == "sameDocument":
            # ⛔ THE CLIENT HAS TO HEAR THIS ONE TOO, and until 2026-09-20 it
            # did not. A pushState, a hash change, the route change of every
            # single-page application arrives as `Page.sameDocumentNavigation`
            # and not as a `navigationCommitted`; the lifecycle updated its own
            # record of the frame's URL and nothing went up, so `page.url` kept
            # the URL of the last full load and `wait_for_url` never resolved.
            # Measured against a page that routes in the client: the fetch
            # returned 200, the content changed, `location.href` changed, and
            # `page.url` still named the previous document thirty seconds
            # later - a click that worked, reported as a timeout.
            #
            # ⛔ AND IT IS SENT FROM HERE, NOT FROM `_on_juggler_event`, because
            # of ORDER: the lifecycle calls this under its lock before it wakes
            # a waiter, so a `goto` to a fragment answers after its `navigated`
            # (as upstream does). Sent from the page's own listener it raced
            # the answer, and `page.url` read one step behind (2026-10-04).
            #
            # No `newDocument`: that key is how the client tells a full load
            # from this, and `wait_for_navigation` reads `newDocument.request`
            # to answer with a Response. There is no document here, so there
            # is nothing to announce - the same shape upstream's
            # `_onSameDocumentNavigation` sends.
            child.url = url or ""
            child.emit("navigated", {"url": child.url, "name": child.name})
            record = getattr(getattr(self, "context", None), "_record_origin", None)
            if record is not None:
                record(child.url)
        elif what == "commit":
            # ⛔ FROM HERE, LIKE `sameDocument`, AND FOR THE SAME REASON. Sent
            # from `_on_juggler_event`, this page's own listener, it ran after
            # the lifecycle had woken the wait the commit ended, and raced its
            # answer: on a 157 engine `page.click("#next")` - which waits for
            # the commit of the navigation it planned - returned with
            # `page.url` still on the page it had left (2026-10-27). Not while
            # the page is closed: `_deliver` would not have delivered it.
            if self._announced_closed:
                return
            if (
                self._is_popup
                and frame_id == self.frame.frame_id
                and not getattr(self.lifecycle, "ready", False)
                and not getattr(self, "_announced", False)
                and (url or "") == "about:blank"
                and navigation is None
            ):
                return
            if frame_id == self.frame.frame_id:
                self._nav_gen = getattr(self, "_nav_gen", 0) + 1
                self._crashed = False
                clear_crashed = getattr(self.lifecycle, "clear_crashed", None)
                if clear_crashed is not None:
                    clear_crashed()
                inj_clear = getattr(getattr(self, "injected", None), "clear_crashed", None)
                if inj_clear is not None:
                    inj_clear()
            if getattr(child, "_has_committed", False):
                seq = getattr(self, "_next_frame_seq", 0) + 1
                self._next_frame_seq = seq
                child._frame_seq = seq
            elif (url or "") and (url or "") != "about:blank":
                child._has_committed = True
            self._forget_said_before_announcement(child)
            for state in ("commit", "domcontentloaded", "load", "networkidle"):
                child.emit("loadstate", {"remove": state})
            child.told_commit = self._last_commit(self.lifecycle.frame(frame_id))
            child.url = url or ""
            child.name = name or ""
            child.emit("navigated", {
                "url": child.url,
                "name": child.name,
                "newDocument": self.navigation_document(navigation),
            })
            child.emit("loadstate", {"add": "commit"})
            child.committed_url = child.url
            record = getattr(getattr(self, "context", None), "_record_origin", None)
            if record is not None:
                record(child.url)

    #: Events held while the page is being built. The birth of a page is a
    #: burst of a few dozen; a page that never finishes building must not
    #: grow this without bound. The ones beyond the cap are lost, and not in
    #: silence: they are counted and said once, with the count, when the
    #: hold ends (`_install_events`).
    HELD_CAP = 512

    def _route_juggler_event(self, method: str, params: Dict,
                             session) -> None:
        if session != self.session:
            return
        if self._held is not None:
            with self._held_lock:
                if self._held is not None:
                    if len(self._held) < self.HELD_CAP:
                        self._held.append((method, params))
                    else:
                        self._held_dropped += 1
                    return
        self._deliver(method, params)

    def _deliver(self, method: str, params: Dict) -> None:
        """Hand one event of this page's session to its handler: the ONE way in,
        for the live events and for the ones held at birth.

        ⛔ UNDER THE CLOSE'S OWN LOCK, AND NOTHING ONCE THE PAGE IS CLOSED. The
        close (`announce_closed`) runs on the caller's thread or on the
        engine's detach, the events on the reader thread, and the two were not
        serialized: the reader could be inside this page's handler, or enter
        it, after the client had been sent `close` and `__dispose__`. A
        `Network.responseReceived` then created a Response under a request the
        client had dropped with its page, and the context's `response` event
        named an object the client never built, so the client threw
        `'dict' object has no attribute '_object'` (3 runs out of 4 of 150
        open-and-close cycles, measured 2026-10-15). Taken here, an event being
        handled finishes before the close is announced, and an event after it
        reaches nothing: for the client the page and everything under it are
        gone.
        """
        with self._close_lock:
            if self._announced_closed or self.disposed:
                return
            self._on_juggler_event(method, params)

    def _detach_listeners(self) -> None:
        """Unsubscribe this page and everything it owns.

        ⛔ ALL THREE, AND THIS IS THE HALF OF THE FIX THAT IS EASY TO FORGET.
        A page registers three subscribers - its Lifecycle, its InjectedScript
        and itself - and before the registry none of them was ever removed:
        that is how a browser reached 979 subscribers at page 325 and then
        stopped delivering events altogether. Adding a listener without a
        matching removal is the same defect written in a new shape.
        """
        conn = self.conn
        conn.remove_listener(self._route_juggler_event)
        self.lifecycle.detach()
        self.injected.detach()
        # A screencast owns a capture thread in the browser, reading a window
        # that is about to go. The engine stops it when the page is disposed
        # too; asking first means a page closed from here never leaves a
        # frame in flight with nobody to acknowledge it.
        with self._screencast_lock:
            running = self._screencast_id
            self._screencast_id = None
            self._screencast_early = None
        if running:
            conn.post("Page.stopScreencast", {}, session=self.session)

    def _on_screencast_frame(self, params: Dict) -> None:
        """One `Page.screencastFrame`: up to the client, and acknowledged.

        ⛔ ON THE READER THREAD, and both halves have to respect that.
        The frame goes up to the client as the event `Screencast`
        listens for - base64 stays base64, the client decodes - under
        the names the vendored client reads (`viewportWidth`, not the
        engine's `deviceWidth`). The ack goes back with `post`: a `send`
        here would wait for a reply only this thread can deliver.

        ⛔ A FRAME THAT ARRIVES BEFORE `op_screencast_start` KNOWS THE ID IS
        HELD, NOT DROPPED. The engine keeps one frame in flight until it is
        acknowledged (`kMaxFramesInFlight` is 1, and its heartbeat only
        repeats a frame when none is in flight), so a frame this thread drops
        without an ack is the last frame of the stream: no error, no more
        frames, `start()` having returned. And it was not a theory: the reader
        wakes the caller on the start's reply and goes straight on to the next
        message, so a frame behind the reply is handled before the caller has
        stored the id - 84 of 200 start cycles stalled that way in
        `tests/test_screencast_ack_race.py` with the frame right behind the
        reply. The newest such frame is kept (a second cannot exist: the
        first is unacknowledged) and `op_screencast_start` hands it on once
        the id is in.
        """
        with self._screencast_lock:
            screencast_id = self._screencast_id
            if not screencast_id:
                if self._screencast_starting:
                    self._screencast_early = params
                return
        self._hand_up_screencast_frame(screencast_id, params)

    def _hand_up_screencast_frame(self, screencast_id: str, params: Dict) -> None:
        # The id is the one the frame was accepted under, read once: a stop
        # between the check and the ack must not turn the ack into one for
        # "None".
        with self._screencast_lock:
            self._screencast_seq = getattr(self, "_screencast_seq", 0) + 1
            seq = self._screencast_seq
        self.emit("screencastFrame", {
            "data": params.get("data") or "",
            "timestamp": float(params.get("timestamp") or 0),
            "viewportWidth": int(params.get("deviceWidth") or 0),
            "viewportHeight": int(params.get("deviceHeight") or 0),
            "frameId": int(seq),
        })
        self.conn.post("Page.screencastFrameAck",
                       {"screencastId": screencast_id},
                       session=self.session)

    def _on_juggler_event(self, method: str, params: Dict) -> None:
        if method == "Page.screencastFrame":
            self._on_screencast_frame(params)
        elif method == "Runtime.console":
            raw_args = params.get("args") or []
            arg_channels: List[Dict[str, Any]] = []
            target_frame = getattr(self, "frame", None)
            ctx_id = params.get("executionContextId")
            if (
                target_frame is not None
                and getattr(self, "server", None) is not None
                and not getattr(self, "disposed", False)
                and not getattr(target_frame, "disposed", False)
            ):
                if ctx_id and getattr(self, "injected", None) is not None:
                    foc = getattr(self.injected, "frame_of_context", None)
                    fid = foc(ctx_id) if callable(foc) else None
                    if fid and hasattr(self, "frame_for"):
                        try:
                            cand = self.frame_for(fid)
                            if not getattr(cand, "disposed", False):
                                target_frame = cand
                        except Exception:
                            pass
                for a in raw_args:
                    if not isinstance(a, dict):
                        continue
                    oid = str(a.get("objectId") or "")
                    preview = _console_text([a])
                    is_node = a.get("subtype") == "node"
                    try:
                        h = ElementHandleDispatcher(
                            self.server,
                            target_frame,
                            oid,
                            preview=preview,
                            world="caller",
                            remote=a,
                            node=is_node,
                            context=ctx_id if oid else None,
                        )
                        if not h.disposed:
                            arg_channels.append(h.channel)
                    except Exception:
                        pass
            entry = {
                "page": self.channel,
                "type": params.get("type") or "log",
                "text": _console_text(raw_args),
                "args": arg_channels,
                "location": _location(params.get("location")),
                "timestamp": time.time() * 1000.0,
            }
            self._remember(self._console_log, (getattr(self, "_nav_gen", 0), entry))
            self.context.emit("console", entry)
        elif method == "Page.uncaughtError":
            # Same single-dict rule as the console branch above.
            raw_msg = str(params.get("message") or "")
            raw_name = params.get("name")
            if isinstance(raw_name, str) and raw_name:
                err_name, err_msg = raw_name, raw_msg
            else:
                text = raw_msg
                if text.startswith("Uncaught "):
                    text = text[len("Uncaught "):]
                if ": " in text:
                    cand_name, cand_msg = text.split(": ", 1)
                    if "\n" not in cand_name and " " not in cand_name and cand_name:
                        err_name, err_msg = cand_name, cand_msg
                    else:
                        err_name, err_msg = "Error", raw_msg
                else:
                    err_name, err_msg = "Error", raw_msg
            failure = {
                "page": self.channel,
                "error": {"error": {
                    "name": err_name,
                    "message": err_msg,
                    "stack": params.get("stack") or "",
                }},
                "location": _error_location(params.get("location")),
            }
            self._remember(self._error_log, (getattr(self, "_nav_gen", 0), failure))
            self.context.emit("pageError", failure)
        elif method == "Page.dialogOpened":
            # Clocked at the event, on the reader thread, so the answer's pause
            # counts from when the dialog opened, not from when a handler
            # got round to it.
            self._dialogs_seen += 1
            self._dialogs_open[params["dialogId"]] = (
                time.monotonic(), self._dialogs_seen,
                params.get("message") or "")
            # ⛔ THE OBJECT IS ANNOUNCED BEFORE THE EVENT THAT CARRIES IT:
            # `__create__` happens in the constructor, `dialog` after it, from
            # this one thread.
            dialog = DialogDispatcher(self.server, self, params["dialogId"],
                                      params.get("type") or "alert",
                                      params.get("message") or "",
                                      params.get("defaultValue") or "")
            if not dialog.disposed:
                self.context.emit("dialog", {"dialog": dialog.channel})
        elif method == "Page.fileChooserOpened":
            # ⛔ OFF THIS THREAD, and it is a deadlock rather than a slowdown.
            # `_on_juggler_event` runs INSIDE the connection's read loop, and
            # everything this event needs - adopting the node into the utility
            # world, then asking the element whether it takes several files -
            # is a command whose answer only that same read loop can deliver.
            # Doing it here would block the reader waiting for a message the
            # reader is the one who has to receive.
            # ⛔ AND NOT STARTED HERE EITHER: `Thread.start` waits for the new thread to run, and this is the reader.
            # The browser's thread starter does it (`ThreadStarter`).
            self.context.browser.thread_starter.start(
                target=self._announce_file_chooser, args=(params,))
        elif method == "Page.bindingCalled":
            self._on_binding_called(params)
        elif method == "Page.crashed":
            self._crashed = True
            self._end_inflight_requests()
            on_crashed = getattr(self.lifecycle, "on_crashed", None)
            if on_crashed is not None:
                on_crashed()
            with self.injected._contexts_changed:
                self.injected._contexts_changed.notify_all()
            self.emit("crash")
        # ⛔ `Page.frameAttached` / `Page.frameDetached` ARE NOT READ HERE: the
        # client hears a frame from `_on_lifecycle`, which the lifecycle calls
        # when a frame is really born or really gone. A child frame still has
        # to be announced, or `page.frames` holds only the main one and every
        # iframe locator finds nothing (the judge caught that once: seven
        # frame tests passed through the Node driver and failed through us).
        elif method == "Page.eventFired":
            state = {"load": "load",
                     "DOMContentLoaded": "domcontentloaded"}.get(
                         params.get("name") or "")
            if state and state in _PLAYWRIGHT_LOAD_STATES:
                # ⛔ EVERY frame, not only the main one: a child that never
                # reaches `load` leaves a wait on it hanging forever.
                self.frame_for(params["frameId"]).emit(
                    "loadstate", {"add": state})
        elif (method.startswith("Network.")
              and self.lifecycle.favicons.is_favicon(params.get("requestId"))):
            # The browser's own favicon request, as Playwright treats it
            # (`invisible_core.juggler.favicon`): no event reaches the client
            # and no route handler sees it. Held by a route, it goes on to the
            # network instead of being aborted, as from any Firefox.
            # ⛔ ASKED, NOT KEPT: the lifecycle read this event first and holds
            # the session's one memory of it, so this page and the lifecycle
            # cannot disagree about a request, a redirect or a replay.
            if method == "Network.requestWillBeSent" and params.get("isIntercepted"):
                self._let_through(params.get("requestId"))
        elif (method == "Network.requestWillBeSent" and params.get("method") == "OPTIONS"
              and not params.get("isIntercepted")):
            # ⛔ AS PLAYWRIGHT'S OWN SERVER (ffNetworkManager `_onRequestWillBeSent`: `if (event.method === "OPTIONS" &&
            # !event.isIntercepted) return;`): an OPTIONS request that no route holds is a CORS preflight, which the browser
            # makes for the page and the page cannot see; a client never hears of it. Reported here, a page with a
            # preflighted fetch showed one request more than on stock Firefox (10 per page on cnbc.com, 18 on scmp.com),
            # in `page.on("request")`, in `route`, in a request counter. Its response and its end find no request and are
            # dropped with it.
            pass
        elif method == "Network.requestWillBeSent":
            request = RequestDispatcher(self.server, self, params)
            if request.disposed:
                if params.get("isIntercepted"):
                    self._let_through(params.get("requestId"))
                return
            rid = params.get("requestId")
            prev = self._requests.get(rid)
            if prev is not None and prev is not request:
                prev.mark_ended()
            self._requests[rid] = request
            self._remember(self._request_log, request)
            if request.navigation_id:
                self._remember_navigation(request)
            self.context.emit("request", {"request": request.channel,
                                          "page": self.channel})
            if params.get("isIntercepted"):
                self._offer_route(request)
        elif method == "Network.responseReceived":
            request = self._requests.get(params.get("requestId"))
            # A request the registry already collected (`GC_LIMITS`) is not named again.
            if request is not None and not request.disposed:
                response = ResponseDispatcher(self.server, request, params)
                if not response.disposed:
                    request.mark_response(response)
                    self.context.emit("response", {"response": response.channel,
                                                   "page": self.channel})
                else:
                    request.mark_ended()
        elif method == "Network.requestFinished":
            request = self._requests.pop(params.get("requestId"), None)
            if request is not None:
                if not request.disposed:
                    resp = request.response
                    if resp is not None and resp.disposed:
                        resp = None
                    if resp is not None:
                        resp.protocol_version = (
                            params.get("protocolVersion") or "")
                        if params.get("rawHeaders"):
                            resp._headers = _pack_headers(
                                _headers_array(params.get("rawHeaders"))
                            )
                        ts = params.get("transferSize")
                        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                            resp._transfer_size = max(0, int(ts))
                        ebs = params.get("encodedBodySize")
                        if isinstance(ebs, (int, float)) and not isinstance(ebs, bool):
                            resp._encoded_body_size = max(0, int(ebs))
                        rhs = params.get("responseHeadersSize")
                        if isinstance(rhs, (int, float)) and not isinstance(rhs, bool):
                            resp._response_headers_size = max(0, int(rhs))
                    self.context.emit("requestFinished", {
                        "request": request.channel,
                        "response": resp.channel if resp is not None else None,
                        "responseEndTiming": params.get("responseEndTime") or 0,
                        "page": self.channel,
                    })
                request.mark_ended()
        elif method == "Network.requestFailed":
            request = self._requests.pop(params.get("requestId"), None)
            if request is not None:
                if not request.disposed:
                    request.failure = params.get("errorCode") or "failed"
                    self.context.emit("requestFailed", {
                        "request": request.channel,
                        # ⛔ NOT OPTIONAL. `_browser_context.py` reads it with
                        # `params["responseEndTiming"]`, square brackets, so its
                        # absence is a `KeyError` INSIDE the client's event
                        # handler - and that handler runs on the read loop, so the
                        # error surfaces attached to whatever command happened to
                        # be in flight. It was measured as
                        # `Browser.close: 'responseEndTiming'`, which names a
                        # command that has nothing to do with it. The sibling
                        # event `requestFinished` already carried it; this one was
                        # missed, and only a flow with a FAILING request reaches
                        # it, which is why five files of transport judging never
                        # did.
                        "responseEndTiming": params.get("responseEndTime") or 0,
                        "failureText": params.get("errorCode") or "failed",
                        "page": self.channel,
                    })
                request.mark_ended()
        # `Page.navigationCommitted` and `Page.sameDocumentNavigation` are not
        # handled here: the lifecycle announces them (`_on_lifecycle`), so the
        # `navigated` they cause goes up BEFORE a wait they end answers.

    #: How many entries are kept. ⛔ A CAP, not a history: a page printing in
    #: a loop would exhaust the memory of the process DRIVING it, and a driver
    #: that dies because the page printed too much is a failure nobody will
    #: look for in the page.
    LOG_LIMIT = 500

    @staticmethod
    def _remember(log: list, entry: Dict) -> None:
        log.append(entry)
        if len(log) > PageDispatcher.LOG_LIMIT:
            del log[0]

    def _remember_navigation(self, request: "RequestDispatcher") -> None:
        """Index a document request by the navigation it belongs to.

        ⛔ THE KEY IS RE-INSERTED, not merely overwritten, so that a redirect
        chain keeps ONE entry and keeps it at the young end of the dict. A
        plain assignment would leave the entry at the position of the first
        hop, and the eviction below - which drops the oldest key - would then
        be able to throw away a navigation that is still in progress.
        """
        index = self._navigation_requests
        index.pop(request.navigation_id, None)
        index[request.navigation_id] = request
        while len(index) > PageDispatcher.LOG_LIMIT:
            del index[next(iter(index))]

    def navigation_document(self, navigation_id: Optional[str]) -> Dict:
        """The request field is optional, not nullable in Playwright's protocol."""
        request = self._navigation_requests.get(navigation_id)
        if request is not None and not request.disposed:
            return {"request": request.channel}
        return {}

    def navigation_response(self, navigation_id: Optional[str]) -> Any:
        """The Response CHANNEL for a finished navigation, or None.

        ⛔ None IS A REAL ANSWER, and Playwright gives it in exactly the cases
        that reach here with nothing to return: a same-document navigation or
        an anchor (no navigationId at all, so `goto` never even started a
        document load), and a navigation whose document request failed or was
        served without a response. Answering with an empty object instead
        would turn "there is no response" into "here is a response with no
        status", which is the shape of lie rule 12 is about.

        The three cases collapse into ONE lookup on purpose: a `None` id, an
        id nothing was indexed under, and an indexed request that has no
        response yet all mean the same thing here. An explicit guard on the
        id was written first and removed - it could not change the answer,
        since `get(None)` misses like any other miss, so it was a second
        place deciding a question this line already decides.
        """
        request = self._navigation_requests.get(navigation_id)
        if request is None or request.disposed:
            return None
        resp = request.response
        if resp is None or resp.disposed:
            return None
        return resp.channel

    def _announce_file_chooser(self, params: Dict) -> None:
        """Build the handle the client expects and emit `fileChooser`.

        ⛔ `isMultiple` IS NOT IN THE ENGINE EVENT. Juggler sends the element
        and the context it lives in, nothing else, while the client's
        `FileChooser` is constructed with it - so it has to be ASKED of the
        element. Defaulting it to false would be a value invented here to fill
        a field, which is the shape of thing that is right until the first
        `<input multiple>`.
        """
        def dropped(why: str) -> None:
            # ⛔ A CHOOSER THAT CANNOT BE ANNOUNCED LEAVES A TRACE, whatever the reason. The client waits for an event nobody will send and ends on
            # its own timeout, saying nothing of why; `handler_errors` is where this repository keeps a dropped event (the adoption of a
            # target does the same), and the four exits below were bare `return`s: the only ones of this function that left nothing.
            conn = self.conn
            if len(conn.handler_errors) < 32:
                conn.handler_errors.append("fileChooser: %s" % why)

        try:
            if getattr(self, "_announced_closed", False) or getattr(self, "disposed", False):
                return
            element = params.get("element") or {}
            object_id = element.get("objectId")
            context_id = params.get("executionContextId")
            if not object_id or not context_id:
                dropped("the engine's event names no %s: %r" % (
                    "element" if not object_id else "execution context", params))
                return
            frame_id = self.injected.frame_of_context(context_id)
            if not frame_id:
                # ⛔ Not a guess at the main frame: an element adopted into
                # the wrong frame's world answers about a different document.
                # Saying nothing loses the event; saying the wrong thing loses
                # the trust in every event.
                dropped("execution context %s belongs to no frame this page knows" % context_id)
                return
            adopted = self.injected.adopt(frame_id, object_id)
            if not adopted:
                if getattr(self, "_announced_closed", False) or getattr(self, "disposed", False):
                    return
                dropped("the input %s could not be adopted into frame %s" % (object_id, frame_id))
                return
            multiple = bool(self.injected.call(
                frame_id, "(injected, el) => !!el.multiple",
                {"objectId": adopted}))
            close_lock = getattr(self, "_close_lock", None)
            cm = close_lock if close_lock is not None else contextlib.nullcontext()
            with cm:
                if getattr(self, "_announced_closed", False) or getattr(self, "disposed", False):
                    return
                frame = self.frame_for(frame_id)
                if getattr(frame, "disposed", False):
                    return
                handle = ElementHandleDispatcher(self.server, frame, adopted,
                                                 "JSHandle@node")
                if getattr(handle, "disposed", False):
                    return
                self.emit("fileChooser", {"element": handle.channel,
                                          "isMultiple": multiple})
        except Exception as failure:
            if (getattr(self, "_announced_closed", False)
                    or getattr(self, "disposed", False)
                    or _target_is_gone(failure)):
                return
            dropped(str(failure))

    def frame_for(self, frame_id: str) -> "FrameDispatcher":
        """The dispatcher for a frame of this page, made on first sight.

        ⛔ ONE DISPATCHER PER FRAME ID, AND THE REGISTRY IS WHY. Building a
        new one each time would announce a second `__create__` for the same
        frame, and the client would hold two ChannelOwners that disagree about
        the load states - the second one starting empty while the first is the
        one events are delivered to.
        """
        if frame_id == self.frame.frame_id:
            return self.frame
        # ⛔ CHECK AND CREATE IN ONE STEP. The reader thread (a held `eventFired` of a child, a frame the lifecycle announces) and the
        # adoption thread (the reconciliation of the hand-over) both come here for a frame that is new: without the lock each saw
        # no dispatcher and made one, two `__create__` for one frame, and the load states went to one of them. Recursive: the parent
        # is made by the same call.
        with self._frames_lock:
            existing = self._frames.get(frame_id)
            if existing is not None and not existing.disposed:
                return existing
            if self._announced_closed or self.disposed:
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed")
            frame = self.lifecycle.frame(frame_id)
            parent_id = getattr(frame, "parent", None)
            made = FrameDispatcher(
                self.server, self, frame_id,
                url=getattr(frame, "url", "") or "",
                parent_frame=self.frame_for(parent_id) if parent_id else None,
                load_states=[
                    s for s in sorted(getattr(frame, "states", []) or [])
                    if s in _PLAYWRIGHT_LOAD_STATES
                ] or ["commit"],
                told_commit=self._last_commit(frame))
            if not made.disposed:
                self._frames[frame_id] = made
            return made

    def frame_by_seq(self, seq: int) -> Optional["FrameDispatcher"]:
        if seq == 0:
            return self.frame
        with self._frames_lock:
            for fr in self._frames.values():
                if not fr.disposed and not fr.detached and getattr(fr, "_frame_seq", None) == seq:
                    return fr
        return None

    def op_set_interception(self, params: Dict) -> Any:
        """`page.route()`: hold this page's requests until a handler answers.

        It was missing, and the dispatcher refused it as a gap. Juggler's
        `Network.setRequestInterception` is per page and, like the context's,
        a boolean: the client filters by url and continues what it does not
        want.
        """
        wanted = bool(params.get("patterns"))
        if wanted:
            self.browser.require_interception("page.route()")
        self.send("Network.setRequestInterception", {"enabled": wanted})
        self.intercepting = wanted
        return None

    def op_set_extra_headers(self, params: Dict) -> Any:
        headers = list(params.get("headers") or [])
        self.send("Network.setExtraHTTPHeaders", {"headers": headers})
        self._extra_headers = headers
        return None

    def op_set_ws_interception(self, params: Dict) -> Any:
        raise ProtocolException(
            perimeter.refusal("setWebSocketInterceptionPatterns")
        )

    def _offer_route(self, request: "RequestDispatcher") -> None:
        """Hand a held request to whoever asked to hold it.

        ⛔ THE PAGE'S CHANNEL WHEN THE PAGE ASKED, the context's otherwise. The
        client's `Page._on_route` runs the page's handlers and then falls
        through to the context's, so a request emitted on the page reaches
        both; one emitted on the context never reaches a `page.route()`.

        ⛔ AND A HELD REQUEST NOBODY CLAIMS IS RELEASED HERE. Interception can
        be switched off while a request is already held; emitting nothing
        would leave it held for ever and hang the page silently.
        """
        if self.intercepting:
            owner = self
        elif self.context.intercepting:
            owner = self.context
        else:
            self._let_through(request.request_id)
            return
        route = RouteDispatcher(self.server, request)
        if route.disposed:
            self._let_through(request.request_id)
            return
        owner.emit("route", {"route": route.channel})

    def _let_through(self, request_id: str) -> None:
        """Release a held request to the network, unchanged.

        Two requests come here: one held while the context's interception was
        switched off (turning the CONTEXT's off releases nothing), and the
        favicon, which no handler may see.

        ⛔ POSTED, NOT SENT. This runs inside the handler of the request's own
        event, on the reader thread, and `send` waits for a reply only that
        thread can read: a deadlock (`Connection.post`). Measured 2026-10-17
        the moment the favicon came here: the page's next `evaluate` waited
        30 s for an answer behind it. The context branch had the same `send`
        from the same thread, unnoticed only because that path is rare. An
        error reply is dropped with the rest, which is what this wants: the
        engine may have released the request already (turning the PAGE's
        interception off resumes every request it holds) and say "Cannot find
        request".
        """
        self.conn.post("Network.resumeInterceptedRequest",
                       {"requestId": request_id}, session=self.session)

    def send(self, command: str, params: Dict,
             timeout: Optional[float] = None) -> Any:
        """A Juggler command on THIS page's session.

        ⛔ The session is not optional and it is not a detail: without it the
        command lands on whichever page the browser feels like, and with two
        pages open the events of one are indistinguishable from the other.

        ⛔ `timeout` IS THE CALLER'S, or none. Until 0.34.0 every command here
        had 30 s of its own, which is shorter than a `screenshot(timeout=)`
        the caller lengthened and is a bound Playwright does not have at all
        on the rest (viewport, media, bring_to_front, screencast, dialogs).
        Without one the reply still ends: the engine answers, or the pipe
        closes and the connection raises TargetClosedError at once.
        """
        return self.conn.send(command, params, session=self.session,
                              timeout=timeout)

    def answer_dialog(self, command: str, params: Dict) -> Any:
        """The pause, then the answer. ⛔ THE ANSWER ALWAYS GOES OUT: a dialog
        left open blocks the page's script for good (every evaluate on it
        times out), so whatever goes wrong in planning the pause is a warning,
        never a reason not to send. 0.46.0's first CI run found exactly that:
        the seed was read from the transport instead of the browser, the
        AttributeError swallowed the answer, three e2e tests hung for 30 s."""
        opened = self._dialogs_open.pop(params.get("dialogId"), None)
        if opened is not None:
            try:
                opened_at, ordinal, message = opened
                planned = dialogs.plan_answer_ms(self.browser.session_seed,
                                                 self.number, ordinal, message)
                wait = dialogs.remaining_ms(planned, opened_at, time.monotonic())
            except Exception as exc:  # noqa: BLE001 - the answer must go out
                warnings.warn("dialog pause not planned (%s): answering at once" % exc,
                              RuntimeWarning, stacklevel=2)
                wait = 0.0
            if wait > 0:
                time.sleep(wait / 1000.0)
        return self.send(command, params)

    # ── history ─────────────────────────────────────────────────────────────
    def _history(self, command: str, params: Dict) -> Any:
        """⛔ goBack / goForward / reload are sent to the PAGE, not the Frame.

        The first draft put them on the Frame because everything else that
        navigates lives there, and it was wrong: `_page.py` sends them on the
        page channel. Guessing which object owns an operation is exactly what
        the recorded trace exists to stop.
        """
        frame_id = self.frame.frame_id
        self._crashed = False
        clear_crashed = getattr(self.lifecycle, "clear_crashed", None)
        if clear_crashed is not None:
            clear_crashed()
        inj_clear = getattr(getattr(self, "injected", None), "clear_crashed", None)
        if inj_clear is not None:
            inj_clear()
        # ⛔ THE MARK IS TAKEN FIRST. History gives back no navigationId, so
        # the only thing to anchor the wait on is that the frame has moved -
        # and reading it after the command would sometimes read the new one.
        # The mark holds the same-document count too: going to a hash or
        # `pushState` entry starts no navigation, and until 0.35.2 `go_back`
        # to one waited out its timeout and raised where Playwright answers
        # null at once ([B290]).
        since = self.lifecycle.mark(frame_id)
        result = self.send(command, {"frameId": frame_id}
                           if command != "Page.reload" else {}) or {}
        if command != "Page.reload" and not result.get("success"):
            # ⛔ NULL, not an error: `go_back` at the start of history is a
            # normal answer in Playwright, and raising would turn an ordinary
            # "there is nothing behind" into a failed script.
            return {"response": None}
        # ⛔ THE ANCHOR IS THE ANSWER. History gives back no navigationId, so
        # the wait is what discovers which navigation this was - and it is the
        # only thing that can, since reading the frame afterwards would race a
        # navigation the page started on its own. Returning it is what lets
        # `reload` answer with a Response like `goto` does: the same [B200],
        # which would otherwise be reopened here in a month.
        navigation = self.lifecycle.wait_for_new_navigation(
            frame_id, since, params.get("waitUntil") or "load",
            timeout=_caller_timeout(params))
        return {"response": self.navigation_response(navigation)}

    def op_go_back(self, params: Dict) -> Any:
        return self._history("Page.goBack", params)

    def op_go_forward(self, params: Dict) -> Any:
        return self._history("Page.goForward", params)

    def op_reload(self, params: Dict) -> Any:
        return self._history("Page.reload", params)

    # ── pointer and keyboard ──────────────────────────────────────────
    def op_mouse_move(self, params: Dict) -> Any:
        # ⛔ AN EXPLICIT MOVE IS THE CALLER'S: it is walked only when the
        # in-process client says so (`humanise`, see `_cursor._wrap_mouse_move`),
        # which is how it has always moved its own pointer. A client that does
        # not say so - a Go, Node or stock Python Playwright - gets exactly the
        # point it named, and the server adds nothing to it.
        steps = params.get("steps") or 1
        if params.get("humanise") is True and steps <= 1 and self.pointer:
            self.pointer.move(params["x"], params["y"])
        self.actions.move(params["x"], params["y"], steps=steps)
        return None

    def op_mouse_down(self, params: Dict) -> Any:
        self.actions.mouse_down(button=_button(params.get("button")),
                                clicks=params.get("clickCount") or 1)
        return None

    def op_mouse_up(self, params: Dict) -> Any:
        self.actions.mouse_up(button=_button(params.get("button")),
                              clicks=params.get("clickCount") or 1)
        return None

    def op_mouse_click(self, params: Dict) -> Any:
        # The stroke to the point, then the click: the walk is the hand's
        # (`Pointer.click_at`), as `Mouse._click` used to make it on the client.
        def click() -> Any:
            return self.actions.click_at(
                params["x"], params["y"],
                button=_button(params.get("button")),
                clicks=params.get("clickCount") or 1)

        if self.pointer is None:
            click()
        else:
            self.pointer.click_at(params["x"], params["y"], click)
        return None

    def op_mouse_wheel(self, params: Dict) -> Any:
        if self.pointer is not None and self.pointer.wheel(
                params["deltaX"], params["deltaY"]):
            return None
        self.actions.wheel(params["deltaX"], params["deltaY"])
        return None

    def op_key_down(self, params: Dict) -> Any:
        self.keyboard.down(params["key"])
        return None

    def op_key_up(self, params: Dict) -> Any:
        self.keyboard.up(params["key"])
        return None

    def op_key_press(self, params: Dict) -> Any:
        # ⛔ `delay` IS the dwell here, not a gap: Playwright documents it as
        # the wait between keydown and keyup. It used to be dropped, which is
        # why a press had no duration at all.
        self.keyboard.press(params["key"], dwell_ms=_key_delay(params))
        return None

    def op_key_type(self, params: Dict) -> Any:
        # ⛔ And here it IS a gap, and it was dropped too. Passing it now makes
        # it an override of the session's rhythm rather than the only thing
        # standing between the caller and pipe speed.
        self.keyboard.type(params["text"],
                           delay_ms=_key_delay(params) or 0.0)
        return None

    def op_key_insert(self, params: Dict) -> Any:
        self.keyboard.insert_text(params["text"])
        return None

    # ── viewport, media, capture ────────────────────────────────────────────
    @staticmethod
    def _is_unpinned(context: "BrowserContextDispatcher", opener: Optional["PageDispatcher"]) -> bool:
        """Whether the engine did not pin this page: any page of a context made with `no_viewport=True`, or a popup whose context viewport is only the
        declared default."""
        return _context_has_no_viewport(context.options) or (opener is not None and _viewport_is_declared(context.options.get("viewport")))

    def told_viewport(self) -> Optional[Dict[str, int]]:
        """The viewport the client is told (`page.viewport_size`): none for a popup the engine did not pin."""
        return None if self.viewport_unpinned else self.viewport_size

    def planning_viewport(self) -> Dict[str, int]:
        """The size the hand plans inside and the bounds checks use, at the time of use: the window's own for a popup the engine did not
        pin (the last one read when the window cannot be read now), else the viewport the client was told."""
        if not self.viewport_unpinned:
            return self.viewport_size
        size = self._window_size()
        if size is not None:
            self._last_window_size = size
        return self._last_window_size or self.viewport_size

    def _window_size(self) -> Optional[Dict[str, int]]:
        """The content size of this page's window, as the page reads it (`innerWidth`, `innerHeight`), or None when it cannot be read."""
        try:
            box = self.injected.evaluate(
                self.main_frame_id,
                "({width: window.innerWidth, height: window.innerHeight})")
        except Exception:
            return None
        if (isinstance(box, dict) and isinstance(box.get("width"), (int, float))
                and isinstance(box.get("height"), (int, float))
                and box["width"] > 0 and box["height"] > 0):
            return {"width": int(box["width"]), "height": int(box["height"])}
        return None

    def op_set_viewport_size(self, params: Dict) -> Any:
        vp = params.get("viewportSize")
        if vp is not None:
            browser = getattr(getattr(self, "context", None), "browser", None)
            validate = getattr(browser, "_validate_viewport", None)
            if callable(validate):
                validate(vp)
        self.send("Page.setViewportSize", only_set(
            {"viewportSize": vp}))
        if vp:
            self.viewport_size = vp
            self.viewport_unpinned = False          # a size the client set pins the page
        return None

    def op_emulate_media(self, params: Dict) -> Any:
        """⛔ ONLY WHAT WAS ASKED FOR TRAVELS. Our fork turned four hardwired
        values into "no-override" precisely because a BrowsingContext override
        SHORT-CIRCUITS the pref: Gecko reads the override first and only
        consults LookAndFeel when it is None, so an override nobody requested
        turns every declaration invisible_core makes into dead code without
        raising anything.
        """
        out: Dict[str, Any] = {}
        reset = False
        for ours, theirs in (("colorScheme", "colorScheme"),
                             ("reducedMotion", "reducedMotion"),
                             ("forcedColors", "forcedColors"),
                             ("contrast", "contrast"),
                             ("media", "type")):
            value = params.get(ours)
            if value is None:
                continue
            # ⛔ "no-override" IS THE CALLER TAKING A FEATURE BACK, NOT A VALUE.
            # Playwright's `emulateMedia({colorScheme: null})` arrives so, and
            # the engine's enum has no such member: it refuses it by name. What
            # it means is "nothing imposed", which for the engine is the field
            # left out (the call replaces the page's whole emulation) or, for
            # the medium, the empty type. The scheme then goes back to what the
            # persona declared, never to the host.
            if value == NO_OVERRIDE:
                reset = True
                if ours == "media":
                    out[theirs] = ""
                continue
            out[theirs] = value
        if not out and not reset:
            return None
        self.send("Page.setEmulatedMedia", out)
        return None

    def _install_screenshot_masks(self, masks: List[Dict], mask_color: str) -> Optional[str]:
        """Paint solid overlays over every matched mask locator in document coordinates.

        Returns the overlay container id to remove in ``finally``, or ``None`` if
        none of the selectors matched a visible box. Raises ``ProtocolException``
        if a mask cannot be resolved or rendered, so unmasked content is never
        returned silently.
        """
        if not isinstance(mask_color, str) or not mask_color.strip():
            raise ProtocolException(f"Invalid screenshot maskColor: {mask_color!r}")
        scroll = self.injected.evaluate(
            self.frame.frame_id,
            "({x: window.scrollX || 0, y: window.scrollY || 0})",
        ) or {"x": 0, "y": 0}
        scroll_x = float(scroll.get("x") or 0)
        scroll_y = float(scroll.get("y") or 0)

        boxes: List[Dict[str, float]] = []
        for entry in masks:
            if not isinstance(entry, dict):
                raise ProtocolException(f"Invalid screenshot mask entry: {entry!r}")
            frame_ref = entry.get("frame")
            selector = entry.get("selector")
            guid = frame_ref.get("guid") if isinstance(frame_ref, dict) else None
            if not guid or not isinstance(selector, str):
                raise ProtocolException(f"Invalid screenshot mask entry: {entry!r}")
            try:
                target_frame = self.server.object(guid)
            except Exception as exc:
                raise ProtocolException(f"Mask frame is unavailable: {guid}") from exc
            try:
                handles = self.injected.query_selector_all(target_frame.frame_id, selector)
            except Exception as exc:
                raise ProtocolException(
                    f"Failed to query screenshot mask selector {selector!r}: {exc}"
                ) from exc
            for oid in handles:
                try:
                    box = self.injected.bounding_box(target_frame.frame_id, oid)
                finally:
                    try:
                        self.injected.dispose(target_frame.frame_id, oid)
                    except Exception:
                        pass
                if box and box["width"] > 0 and box["height"] > 0:
                    boxes.append({
                        "x": float(box["x"]) + scroll_x,
                        "y": float(box["y"]) + scroll_y,
                        "width": float(box["width"]),
                        "height": float(box["height"]),
                    })

        if not boxes:
            return None

        mask_id = f"__invpw_mask_{uuid.uuid4().hex}"
        install_fn = """(_injected, id, color, rects) => {
            const root = document.documentElement || document.body;
            if (!root) return false;
            const prev = document.getElementById(id);
            if (prev) prev.remove();
            const host = document.createElement('div');
            host.id = id;
            host.style.cssText =
                'position:absolute;left:0;top:0;width:0;height:0;overflow:visible;' +
                'pointer-events:none;z-index:2147483647;margin:0;padding:0;border:0;';
            for (const r of rects) {
                const el = document.createElement('div');
                el.style.position = 'absolute';
                el.style.left = r.x + 'px';
                el.style.top = r.y + 'px';
                el.style.width = r.width + 'px';
                el.style.height = r.height + 'px';
                el.style.backgroundColor = color;
                el.style.pointerEvents = 'none';
                el.style.margin = '0';
                el.style.padding = '0';
                el.style.border = '0';
                el.style.boxSizing = 'border-box';
                host.appendChild(el);
            }
            root.appendChild(host);
            void host.offsetHeight;
            return true;
        }"""
        try:
            applied = self.injected.call(
                self.frame.frame_id, install_fn, mask_id, mask_color, boxes
            )
        except Exception as exc:
            raise ProtocolException(f"Failed to apply screenshot mask: {exc}") from exc
        if not applied:
            raise ProtocolException("Failed to apply screenshot mask: document root unavailable")
        return mask_id

    def _remove_screenshot_masks(self, mask_id: Optional[str]) -> None:
        if not mask_id:
            return
        remove_fn = """(_injected, id) => {
            const el = document.getElementById(id);
            if (el) el.remove();
        }"""
        try:
            self.injected.call(self.frame.frame_id, remove_fn, mask_id)
        except Exception:
            pass

    def op_screenshot(self, params: Dict) -> Any:
        """⛔ The engine answers base64 and the client wants base64: it does
        NOT want bytes. Decoding here would send a str() of a bytes object."""
        if self._crashed:
            raise juggler.TargetClosedError("Page crashed")
        shot_type = params.get("type") or "png"
        quality = params.get("quality")
        if quality is not None:
            if shot_type == "png":
                raise ProtocolException(
                    "options.quality is unsupported for the png screenshots"
                )
            if (
                not isinstance(quality, (int, float))
                or isinstance(quality, bool)
                or quality < 0
                or quality > 100
            ):
                raise ProtocolException(
                    f"Expected options.quality to be between 0 and 100 (inclusive), got {quality}"
                )
        raw_clip = params.get("clip")
        if raw_clip is not None:
            cw = raw_clip.get("width", 0)
            ch = raw_clip.get("height", 0)
            if cw <= 0:
                raise ProtocolException(
                    "Expected options.clip.width to be greater than 0"
                )
            if ch <= 0:
                raise ProtocolException(
                    "Expected options.clip.height to be greater than 0"
                )
        # ⛔ `clip` IS MANDATORY, whatever it looks like. The declaration
        # does not wrap it in `Optional`, so leaving it out is rejected exactly
        # like sending it as null: `Object "<root>.clip" is undefined, but has
        # some scheme`. Reading the type declaration is what settled this -
        # both of the obvious readings of the error are wrong.
        #
        # ⛔ AND THE CLIP IS IN DOCUMENT COORDINATES, WHICH IS WHY THIS USED TO
        # PHOTOGRAPH THE WRONG THING. It was built as
        # `{x: 0, y: 0, width: innerWidth, height: innerHeight}`, which is not
        # the viewport - it is the top-left corner of the DOCUMENT, at viewport
        # size. Two promises broke on that one line, both silently:
        #
        #   * scrolling did nothing. `scrollTo(0, 3000)` then `screenshot()`
        #     returned the top of the page, and the caller has no way to see
        #     that: the image is a valid screenshot of somewhere else. For an
        #     agent that scrolls and looks, every look answered the same thing.
        #   * `full_page=True` was never read here at all, so it returned the
        #     viewport-sized top corner too. Measured on a 4000px document:
        #     800x600 where 800x4000 was asked for.
        #
        # Both are the same defect - the clip was computed from nothing - so
        # both are fixed by computing it from the page: where the viewport
        # actually is, or how big the document actually is.
        #
        # A clip the CALLER supplied is passed through untouched. Playwright
        # documents it in page coordinates, which is what the engine wants, so
        # there is nothing to translate.
        deadline = Deadline(self.frame._timeout(params))
        document_clip = bool(params.get("_document_clip"))
        if isinstance(self.injected, InjectedScript):
            try:
                self.injected.evaluate(
                    self.frame.frame_id,
                    "() => document.fonts ? document.fonts.ready.then(() => true) : true",
                    timeout=deadline.left(),
                )
            except Exception:
                pass
        clip = raw_clip
        if not clip or not document_clip:
            if deadline.passed():
                raise TimeoutError(
                    "Timeout %dms exceeded. Taking screenshot"
                    % round((deadline.seconds or 0) * 1000))
            box = self.injected.evaluate(
                self.frame.frame_id,
                "({x: window.scrollX, y: window.scrollY,"
                " width: window.innerWidth, height: window.innerHeight,"
                " fullWidth: Math.max("
                "   document.documentElement ? document.documentElement.scrollWidth : (window.innerWidth || 0),"
                "   document.body ? document.body.scrollWidth : 0),"
                " fullHeight: Math.max("
                "   document.documentElement ? document.documentElement.scrollHeight : (window.innerHeight || 0),"
                "   document.body ? document.body.scrollHeight : 0)})",
                timeout=deadline.left())
            # A page that cannot be measured still gets photographed, at the
            # size the caller most likely has. Failing here would turn an
            # unusual page into no screenshot at all.
            if not box:
                fb = self.planning_viewport() if hasattr(self, "viewport_unpinned") else None
                if not fb:
                    fallback_fn = getattr(
                        getattr(getattr(self, "context", None), "browser", None),
                        "default_viewport_fallback",
                        None,
                    )
                    fb = fallback_fn() if callable(fallback_fn) else {"width": 1280, "height": 720}
                box = {
                    "x": 0,
                    "y": 0,
                    "width": fb["width"],
                    "height": fb["height"],
                    "fullWidth": fb["width"],
                    "fullHeight": fb["height"],
                }
            if not clip:
                if params.get("fullPage"):
                    clip = {"x": 0, "y": 0,
                            "width": box["fullWidth"], "height": box["fullHeight"]}
                else:
                    clip = {"x": box["x"], "y": box["y"],
                            "width": box["width"], "height": box["height"]}
            else:
                if params.get("fullPage"):
                    has_bounds = (
                        isinstance(box, dict)
                        and "fullWidth" in box
                        and "fullHeight" in box
                    )
                    bx1, by1 = 0, 0
                    bx2 = box["fullWidth"] if has_bounds else 0
                    by2 = box["fullHeight"] if has_bounds else 0
                else:
                    has_bounds = (
                        isinstance(box, dict)
                        and "width" in box
                        and "height" in box
                    )
                    bx1 = box.get("x", 0) if has_bounds else 0
                    by1 = box.get("y", 0) if has_bounds else 0
                    bx2 = bx1 + box["width"] if has_bounds else 0
                    by2 = by1 + box["height"] if has_bounds else 0
                if has_bounds:
                    cx1 = max(bx1, clip["x"])
                    cy1 = max(by1, clip["y"])
                    cx2 = min(bx2, clip["x"] + clip["width"])
                    cy2 = min(by2, clip["y"] + clip["height"])
                    if cx2 <= cx1 or cy2 <= cy1:
                        raise ProtocolException(
                            "Clipped area is either empty or outside the resulting image"
                        )
                    clip = {
                        "x": cx1,
                        "y": cy1,
                        "width": cx2 - cx1,
                        "height": cy2 - cy1,
                    }
        masks = params.get("mask") or []
        mask_id: Optional[str] = None
        if masks:
            mask_color = params.get("maskColor") or "#FF00FF"
            mask_id = self._install_screenshot_masks(masks, mask_color)
        try:
            if deadline.passed():
                raise TimeoutError(
                    "Timeout %dms exceeded. Taking screenshot"
                    % round((deadline.seconds or 0) * 1000))
            result = self.send("Page.screenshot", only_set({
                "mimeType": "image/jpeg" if params.get("type") == "jpeg"
                            else "image/png",
                "clip": clip,
                "quality": params.get("quality"),
                "omitDeviceScaleFactor": params.get("scale") == "css",
            }), timeout=deadline.left()) or {}
        finally:
            self._remove_screenshot_masks(mask_id)
        # ⛔ BASE64 IN, BASE64 OUT. The client decodes it; decoding here and
        # handing back bytes puts a str() of a bytes object in the answer.
        return {"binary": result.get("data") or ""}

    # ── page-level odds and ends ────────────────────────────────────────────
    def op_request_gc(self, params: Dict) -> Any:
        """⛔ `Heap.collectGarbage` really does collect, and it is SLOW - it was
        once used as a "bare command" to measure transport latency and reported
        26,8 ms of browser work as if it were ours. It is the right command
        here, and the wrong one to benchmark with. Sent with this page's session
        (`self.send`): Juggler answers it from its PAGE handler, and the browser-level
        connection (`self.conn`) gets 'Handler for does not implement method'."""
        self.send("Heap.collectGarbage", {}, timeout=None)
        return None

    def op_add_script_tag(self, params: Dict) -> Any:
        return self.frame.op_add_script_tag(params)

    def op_add_style_tag(self, params: Dict) -> Any:
        return self.frame.op_add_style_tag(params)

    def _drain_conn_events(self) -> None:
        ctx = getattr(self, "context", None)
        browser = getattr(ctx, "browser", None)
        conn = getattr(browser, "conn", None)
        drain = getattr(conn, "_drain_event_barrier", None)
        if callable(drain):
            drain(timeout=2.0)

    def op_console_messages(self, params: Dict) -> Any:
        self._drain_conn_events()
        flt = params.get("filter") or "since-navigation"
        cur_gen = getattr(self, "_nav_gen", 0)
        out: List[Dict[str, Any]] = []
        for item in list(self._console_log):
            if isinstance(item, tuple) and len(item) == 2:
                gen, entry = item
            else:
                gen, entry = cur_gen, item
            if flt != "all" and gen != cur_gen:
                continue
            out.append({k: v for k, v in entry.items() if k != "page"})
        return {"messages": out}

    def op_page_errors(self, params: Dict) -> Any:
        self._drain_conn_events()
        flt = params.get("filter") or "since-navigation"
        cur_gen = getattr(self, "_nav_gen", 0)
        out: List[Any] = []
        for item in list(self._error_log):
            if isinstance(item, tuple) and len(item) == 2:
                gen, entry = item
            else:
                gen, entry = cur_gen, item
            if flt != "all" and gen != cur_gen:
                continue
            out.append(entry["error"])
        return {"errors": out}

    def op_clear_console_messages(self, params: Dict) -> Any:
        self._drain_conn_events()
        self._console_log.clear()
        return None

    def op_clear_page_errors(self, params: Dict) -> Any:
        self._drain_conn_events()
        self._error_log.clear()
        return None

    # ── web storage ───────────────────────────────────────────────
    def _storage(self, params: Dict, code: str, *args) -> Any:
        """localStorage or sessionStorage, in the PAGE's own world.

        ⛔ THE CALLER'S WORLD, and this one is not a style choice: web storage
        is keyed by ORIGIN and the utility world sandbox has an ExpandedPrincipal,
        while the caller's world has the page's principal.
        Reading it from there does not raise - it answers a DIFFERENT store,
        empty, and the caller concludes the site saved nothing.

        ⛔ AND THE KIND IS VALIDATED. `kind` arrives as a string from the
        client; interpolating it into the expression would let anything through
        and produce a JavaScript error the caller cannot read.
        """
        raw_kind = params.get("kind")
        kind = _STORAGE_KINDS.get(raw_kind)
        if kind is None:
            raise ProtocolException(
                "unknown storage kind %r: the two are localStorage and "
                "sessionStorage" % (raw_kind,))
        return self.injected.evaluate_in_caller(
            self.frame.frame_id, code % ((kind,) + args))

    def op_storage_items(self, params: Dict) -> Any:
        items = self._storage(params,
                              "(() => { const s = window.%s; const o = [];"
                              " for (let i = 0; i < s.length; i++) {"
                              "   const k = s.key(i);"
                              "   o.push({name: k ?? '', value: s.getItem(k) ?? ''}); }"
                              " return o; })()")
        return {"items": items or []}

    def op_storage_get(self, params: Dict) -> Any:
        value = self._storage(params, "window.%s.getItem(%s)",
                              _js_string(params["name"]))
        return {"value": value}

    def op_storage_set(self, params: Dict) -> Any:
        self._storage(params, "window.%s.setItem(%s, %s)",
                      _js_string(params["name"]), _js_string(params["value"]))
        return None

    def op_storage_remove(self, params: Dict) -> Any:
        self._storage(params, "window.%s.removeItem(%s)",
                      _js_string(params["name"]))
        return None

    def op_storage_clear(self, params: Dict) -> Any:
        self._storage(params, "window.%s.clear()")
        return None

    def op_add_init_script(self, params: Dict) -> Any:
        """A script the caller wants run before anything on every document.

        ⛔ IT WAS MISSING, AND THE REFUSAL LAYER SAID SO CORRECTLY: the name
        is INSIDE the perimeter, so its absence was a gap and not a decision.
        Nothing in the transport judgement reached it - none of those five
        files calls it - and it turned up the first time a REALNESS gate ran on
        this path, which is the argument for running those on both transports
        rather than on the one they were written against.

        The list itself is owned by `InjectedScript`, because the engine's
        command REPLACES the whole set and the utility world lives in it.
        """
        source = params.get("source") or ""
        self.injected.add_init_script(source)
        handle = DisposableDispatcher(
            self.server, self,
            lambda: self.injected.remove_init_script(source))
        return {"disposable": handle.channel}

    def op_update_subscription(self, params: Dict) -> Any:
        """Turn a client-side event subscription into an engine-side one.

        ⛔ IT WAS A NO-OP, AND FOR MOST EVENTS THAT IS CORRECT: console,
        requests, dialogs and the rest are emitted unconditionally, so the
        client asking to hear them changes nothing here. `fileChooser` is the
        exception, and it is the exception that makes the no-op WRONG rather
        than merely incomplete: Juggler does not report a file picker unless it
        has been told to intercept it, so the subscription is the only thing
        that arms the engine. Without this, `page.expect_file_chooser()` waits
        for an event nobody will ever send and dies on its own timeout, with
        nothing in the log saying why.
        """
        if params.get("event") == "fileChooser":
            self.conn.send(
                "Page.setInterceptFileChooserDialog",
                {"enabled": bool(params.get("enabled"))},
                session=self.session, timeout=None)
        return None

    def op_run_before_unload(self, params: Dict) -> Any:
        """⛔ `close(run_before_unload=True)` means: let the page show its
        `beforeunload` dialog. Answering it is the CALLER's job through the
        dialog event, so this must not close the page itself - doing that
        would dismiss the very dialog the option exists to raise."""
        self.send("Page.close", {"runBeforeUnload": True}, timeout=None)
        return None

    def op_touchscreen_tap(self, params: Dict) -> Any:
        """⛔ It fires whether or not touch is enabled on the context, and that
        is worth knowing: with touch off the event goes out and the page has no
        `ontouchstart` to listen with, so the call SUCCEEDS and does nothing.
        Touch is turned on at context creation with `hasTouch`."""
        _refuse_tap_if_no_touch_hardware(
            getattr(getattr(self, "context", None), "browser", None)
        )
        self.send("Page.dispatchTapEvent",
                  {"x": params["x"], "y": params["y"],
                   "modifiers": self.keyboard.modifier_mask()})
        return None

    def op_requests(self, params: Dict) -> Any:
        return {"requests": [r.channel for r in list(self._request_log) if not r.disposed]}

    # ── expose_binding / expose_function ────────────────────────────────────
    def op_expose_binding(self, params: Dict) -> Any:
        """`page.expose_binding` / `page.expose_function`: the function `name` on this page, in the page's own world
        (a site can see it, which is what the caller asked for, and nothing else: see `_bindings`). The engine installs it
        in every document of the page, present and future, in every process the frames live in."""
        name = params["name"]
        if name in self._exposed:
            raise ProtocolException(
                f'Function "{name}" has been already registered'
            )
        if name in getattr(self.context, "_exposed", {}):
            raise ProtocolException(
                f'Function "{name}" has been already registered in the browser context'
            )
        native = self.context.binding_native(name)
        self.context.require_binding_engine()
        self._exposed[name] = native
        self.send("Page.addBinding", {"name": native, "script": _bindings.install_script(native, name)})

        def undo() -> None:
            self._exposed.pop(name, None)
            self.send("Page.addBinding", {"name": native, "script": _bindings.remove_script(native, name)})
        handle = DisposableDispatcher(self.server, self, undo)
        return {"disposable": handle.channel}

    def _on_binding_called(self, params: Dict) -> None:
        """The page called an exposed function. Announced to the client from a worker, in order, and not here.

        OFF THE READER THREAD, because the announcement may need an answer from the engine (the address of the document
        that called, see `_announce_binding`), which only the reader can deliver. In order, because two calls made one
        after the other are announced one after the other: one worker per page, started by the first call and gone after
        thirty idle seconds."""
        payload = params.get("payload")
        if isinstance(payload, dict) and payload.get("bindingEnd"):
            # The page-side end of a binding, handed over by its script once, before any call: kept for the answers.
            self._binding_ends[(params.get("executionContextId"), params.get("name"))] = payload["bindingEnd"]
            return
        call = _bindings.read_call(payload)
        if call is None:
            return
        self._binding_jobs.put((params.get("executionContextId"), call))
        with self._binding_lock:
            if self._binding_running:
                return
            self._binding_running = True
        # ⛔ NOT `Thread.start` HERE: this is the reader, and the browser's thread starter does it (`ThreadStarter`).
        self.context.browser.thread_starter.start(target=self._binding_loop)

    def _binding_loop(self) -> None:
        idle_deadline = time.monotonic() + 30.0
        while True:
            if self._announced_closed or self.disposed:
                with self._binding_lock:
                    self._binding_running = False
                return
            try:
                context_id, call = self._binding_jobs.get(timeout=0.5)
            except queue.Empty:
                if self._announced_closed or self.disposed or time.monotonic() >= idle_deadline:
                    with self._binding_lock:
                        if self._announced_closed or self.disposed or self._binding_jobs.empty():
                            self._binding_running = False
                            return
                continue
            idle_deadline = time.monotonic() + 30.0
            try:
                self._announce_binding(context_id, *call)
            except Exception:
                pass

    def _announce_binding(self, context_id: str, name: str, seq: int, args: List[Any]) -> None:
        """A BindingCall to the client, or an error to the page when nobody exposed `name` here (left alone the
        page's promise would wait for ever).

        THE FRAME THE CLIENT IS TOLD OF HAS TO HAVE ITS ADDRESS. A script that calls the function in its first lines
        runs before the lifecycle has told the client the document committed, and the call would name a frame whose
        `url` is still the empty one. The address is asked of the document that called, and the call waits (a second
        at most) until the client has been told that same address."""
        if self._announced_closed or self.disposed:
            return
        injected = self.injected
        native = self._exposed.get(name) or self.context._exposed.get(name)
        if native is None:
            return          # nothing exposed under this name here: the page's promise cannot be answered, and was not offered
        frame = self.frame_for(injected.frame_of_context(context_id) or self.frame.frame_id)
        if frame.disposed:
            return
        try:
            href = injected.call_raw(context_id, "() => location.href", [], by_value=True, timeout=5.0).get("value")
        except Exception:
            href = None
        end = time.monotonic() + 1.0
        while href and frame.committed_url != href and time.monotonic() < end:
            if self._announced_closed or self.disposed or frame.disposed:
                return
            time.sleep(0.005)
        with self._close_lock:
            if self._announced_closed or self.disposed or frame.disposed:
                return
            binding = BindingCallDispatcher(self.server, self, frame, context_id, native, name, seq, args)
            if binding.disposed:
                return
            self.emit("bindingCall", {"binding": binding.channel})

    def op_bring_to_front(self, params: Dict) -> Any:
        self.send("Page.bringToFront", {})
        return None

    #: The bound a screencast frame is scaled to fit when the caller gives no
    #: `size`. The frame is the whole WINDOW, chrome included, so this is not
    #: a viewport size; it is a ceiling that keeps a JPEG of a 1920x1080 window
    #: around 100 KB. Frames are never scaled up.
    SCREENCAST_DEFAULT_SIZE = {"width": 1280, "height": 800}
    SCREENCAST_DEFAULT_QUALITY = 80

    #: Frames per second when the caller does not ask for a rate.
    #:
    #: ⛔ TEN AND NOT TWENTY-FIVE, and the caller can ask for either. Measured
    #: 2026-09-08 on the same page, interleaved arms: asking for 10 delivers
    #: 9.6-9.8 fps and 257 KB/s, asking for 25 delivers 23.8-24.0 and 629 KB/s.
    #: Raising the constant would impose two and a half times the bandwidth on
    #: every consumer to serve the one that is watching, and a batch job that
    #: never looks at a frame would pay it too. So the default stays where it
    #: is and somebody watching a window says so.
    #:
    #: The engine's own default is 25 (`fps || 25` in TargetRegistry.js); this
    #: number is the wrapper's opinion, not the engine's.
    SCREENCAST_FPS = 10

    def op_screencast_start(self, params: Dict) -> Any:
        """`page.screencast.start(on_frame=...)`: live JPEG frames of the
        browser WINDOW.

        ⛔ THE WINDOW, NOT THE PAGE, AND THAT IS THE POINT. `page.screenshot()`
        already gives the content viewport. What it can never give is the
        pointer, which is drawn in the chrome document precisely so that no
        page can see it - and a person watching an agent work wants the
        pointer, the tab strip and the address bar. So every screencast this
        server starts asks the engine for `fullWindow`, our own flag on
        `Page.startScreencast`, and the `viewportWidth`/`viewportHeight` the
        client reads on each frame are the captured window's size in device
        pixels.

        Nothing is injected into the page and no script runs in it: the engine
        captures the window through the operating system, in the parent
        process, and the content process is never told.

        ⛔ `record` (a video file) is REFUSED, not ignored. The engine has no
        encoder - the VP8/WebM half of Playwright's screencast was never
        rebuilt - and the refusal at context creation for `record_video_dir`
        is the same decision one level up.
        """
        with self._screencast_lock:
            if self._screencast_id or self._screencast_starting:
                raise ProtocolException(
                    "a screencast is already running on this page; stop it first")
        if params.get("record"):
            raise ProtocolException(
                "screencast to a video FILE is not available: the engine "
                "streams JPEG frames and has no video encoder. Pass "
                "on_frame= to receive the frames instead of path=")
        if not params.get("sendFrames"):
            raise ProtocolException(
                "screencast.start() was called with neither on_frame= nor "
                "path=, so there is nobody to deliver frames to")
        size = params.get("size") or self.SCREENCAST_DEFAULT_SIZE
        quality = params.get("quality")
        if quality is None:
            quality = self.SCREENCAST_DEFAULT_QUALITY
        # ⛔ THE CALLER'S RATE, WHERE THIS IGNORED IT. The engine takes an `fps`
        # and this passed the constant unconditionally, so `screencast.start()`
        # had no way to ask for more - a live view got ten frames a second
        # whatever it wanted, which is what made the pane feel slow after the
        # client's own pause was fixed. Same shape as `quality` and `size`
        # above: the caller decides, the constant is what happens when nobody
        # does.
        fps = params.get("fps")
        if fps is None:
            fps = self.SCREENCAST_FPS
        # ⛔ FROM HERE UNTIL THE ID IS STORED A FRAME CAN ARRIVE, and the
        # handler needs to know it is a start in progress and not a stopped
        # screencast (`_on_screencast_frame`). Claimed under the lock, so two
        # starts cannot both pass the check above either.
        with self._screencast_lock:
            if self._screencast_id or self._screencast_starting:
                raise ProtocolException(
                    "a screencast is already running on this page; stop it first")
            self._screencast_starting = True
            self._screencast_early = None
        try:
            result = self.send("Page.startScreencast", {
                "width": int(size["width"]),
                "height": int(size["height"]),
                "quality": int(quality),
                "fullWindow": True,
                "fps": int(fps),
            })
            screencast_id = result["screencastId"]
        except BaseException:
            with self._screencast_lock:
                self._screencast_starting = False
                self._screencast_early = None
            raise
        with self._screencast_lock:
            self._screencast_id = screencast_id
            self._screencast_starting = False
            early, self._screencast_early = self._screencast_early, None
        if early is not None:
            self._hand_up_screencast_frame(screencast_id, early)
        # The client's `start()` reads an optional `artifact` from the reply
        # for the video-file case, which does not exist here.
        return {}

    def op_screencast_stop(self, params: Dict) -> Any:
        with self._screencast_lock:
            running = self._screencast_id
            self._screencast_id = None
            self._screencast_early = None
        if not running:
            return None
        self.send("Page.stopScreencast", {})
        return None

    def op_noop(self, params: Dict) -> Any:
        return None

    def _effective_close_reason(self) -> Optional[str]:
        if getattr(self, "_close_reason", None):
            return self._close_reason
        ctx = getattr(self, "context", None)
        if getattr(ctx, "_close_reason", None):
            return ctx._close_reason
        browser = getattr(ctx, "browser", None)
        if getattr(browser, "_close_reason", None):
            return browser._close_reason
        return None

    def op_close(self, params: Dict) -> Any:
        """Close THIS page, and only this page.

        ⛔ `Page.close`, NOT `Browser.removeBrowserContext`. Removing the
        context is right for a page created by `browser.new_page()`, where the
        client made an implicit context that exists only for it - and wrong for
        every other page: a caller who opens three pages in one context and
        closes one would lose all three, plus its cookies and its storage. The
        earlier version did the second thing always, and it looked correct
        because the tests open one page per context.
        """
        if params.get("reason"):
            self._close_reason = str(params["reason"])
        try:
            self.conn.send(
                "Page.close", {"runBeforeUnload": False},
                session=self.session, timeout=None)
        except Exception:
            pass
        # ⛔ The session, the context's list and the browser's target map are
        # all left inside `announce_closed` (`BrowserDispatcher._page_over`),
        # not here: the engine's detach for this same target ends the page
        # too, and two places doing the bookkeeping is how one of them forgets.
        self.announce_closed()
        return None

    def announce_closed(self) -> None:
        """Tell the client this page is closed, ONCE.

        ⛔ Once, because there are four ways in: the caller closes the page,
        the caller closes the CONTEXT, which tells its pages, the engine
        detaches the target (the site called `window.close()`), and a detach
        that arrived while the page was still being adopted. They can overlap
        - `page.close()` is followed by the engine's detach for the same
        target, and by `context.close()` - and they run on different threads,
        hence the lock rather than a bare flag. A second `close`
        is not obviously harmful on today's client, which resolves a future
        that is already resolved; it is a protocol event that never happens
        against the driver, and the whole point of this exercise is that the
        two answer the same.
        """
        with self._close_lock:
            if self._announced_closed:
                return
            self._announced_closed = True
            self._end_inflight_requests()
            # ⛔ THE UNSUBSCRIBE AND THE REGISTRIES HANG OFF THE SAME ONCE-GUARD
            # AS THE EVENT, on purpose. Every way a page can end funnels
            # through here, so this is the one place that knows a page is over;
            # putting the removal anywhere else would mean two places deciding
            # it, and the one that got missed would leak a subscriber, a target
            # entry or a buffered session per page exactly as before.
            if not self._resources_released:
                self._resources_released = True
                try:
                    self.browser._page_over(self)
                except Exception:
                    pass
                self._detach_listeners()
            # ⛔ `close` and `__dispose__` are emitted atomically under `Server._lock`
            # so no sibling event can land between them.
            close_reason = "Page crashed" if self._crashed else None
            self.emit_and_dispose("close", close_reason=close_reason)

    def released(self) -> None:
        """Idempotent cleanup when disposed via an ancestor cascade (bypassing `announce_closed`)."""
        self._announced_closed = True
        self._end_inflight_requests()
        if self._resources_released:
            return
        self._resources_released = True
        try:
            self.browser._page_over(self)
        except Exception:
            pass
        try:
            self._detach_listeners()
        except Exception:
            pass

    def _end_inflight_requests(self) -> None:
        requests = getattr(self, "_requests", None)
        if not requests:
            return
        for req in list(requests.values()):
            try:
                req.mark_ended()
            except Exception:
                pass
        # ⛔ `close` FIRST, THEN `__dispose__`, which is the order the driver
        # uses and not a preference: the client resolves the close on the
        # event, and an object disposed before it is announced is one the
        # client has already dropped from its registry when the event arrives.
        #
        # ⛔ AND IT IS A REAL MESSAGE, NOT BOOKKEEPING. Without it the server's
        # guid registry grew by one object per page for the life of the browser
        # - measured 9 at page 0 and 508 at page 499 - and the client's did
        # too, because `_connection.py` only drops an object when it is told
        # to. The driver disposes Page, BrowserContext, Browser, ElementHandle
        # and APIRequestContext; the only one we were missing was Page, which
        # is why the protocol comparison that used to exist needed a fifth
        # dimension to see it: the other four compared `__create__`, initializers,
        # events and parentage, and the event comparison skips every method
        # starting with `__`.




# ── context, browser, browser type ──────────────────────────────────────────
def _normalize_http_credentials(raw: Any) -> Optional[List[Dict[str, str]]]:
    """Normalize Playwright 1.61 (single dict) or 1.66+ (list of dicts) HTTP credentials."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = [item for item in raw if isinstance(item, dict)]
    else:
        return None
    normalized: List[Dict[str, str]] = []
    for item in items:
        entry: Dict[str, str] = {
            "username": str(item.get("username") or ""),
            "password": str(item.get("password") or ""),
        }
        if item.get("origin") is not None:
            entry["origin"] = str(item["origin"])
        normalized.append(entry)
    return normalized or None


def _initializer_context_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise context options carried in `BrowserContextInitializer` so strict
    1.66+ schema validation accepts integer sizes and list-shaped credentials."""
    out = dict(options or {})
    if "httpCredentials" in out:
        creds = _normalize_http_credentials(out.get("httpCredentials"))
        if creds is None:
            out.pop("httpCredentials", None)
        else:
            out["httpCredentials"] = creds
    for key in ("viewport", "screen"):
        val = out.get(key)
        if isinstance(val, dict) and "width" in val and "height" in val:
            out[key] = {"width": int(val["width"]), "height": int(val["height"])}
    return out


def _engine_http_credentials(raw: Any, *, browser_name: str) -> Any:
    """Translate normalized HTTP credentials to the engine's wire shape."""
    normalized = _normalize_http_credentials(raw)
    if normalized is None:
        return None
    if browser_name == "chromium":
        return normalized
    return normalized[0]


def _address(context_id: Optional[str], params: Dict) -> Dict:
    """The context a `Browser.*` command is about, in the form Juggler reads.

    ⛔ `None` IS THE DEFAULT CONTEXT, AND IT IS ADDRESSED BY ABSENCE. Juggler
    keeps every context in a Map keyed by its id and registers the default one
    under `undefined`, so an omitted field resolves to it and a `null` does not:
    `Map.get(null)` finds nothing, and the command fails naming no cause. Every
    command that names a context goes through here, so the rule lives once.
    """
    out = dict(params)
    if context_id is None:
        out.pop("browserContextId", None)
    else:
        out["browserContextId"] = context_id
    return out


class StreamDispatcher(Dispatcher):
    """A file handed to the client in chunks: what `Download.save_as` reads.

    The client asks `read` until it gets an empty answer; each chunk is base64.
    """

    TYPE = "Stream"
    METHODS = {"read": "op_read", "close": "op_close"}

    def __init__(self, server, parent, path: str) -> None:
        self._file = open(path, "rb")
        super().__init__(server, parent, {})

    def op_read(self, params: Dict) -> Any:
        size = int(params.get("size") or 1024 * 1024)
        return {"binary": base64.b64encode(self._file.read(size)).decode("ascii")}

    def op_close(self, params: Dict) -> Any:
        self._file.close()
        return None

    def released(self) -> None:
        """⛔ ALSO WHEN A PARENT'S DISPOSE FORGETS IT (`Dispatcher.dispose`
        does not call `dispose` on a descendant): the file stayed open."""
        try:
            self._file.close()
        except Exception:
            pass


class WritableStreamDispatcher(Dispatcher):
    """One file a remote client copies INTO this machine: what `set_input_files` with a path does over `connect`.

    A stock client on a remote connection cannot hand the server a path (it is a path of ITS disk): `createTempFiles` made one of these per
    file, the client sends the bytes in `write` chunks (base64) and ends with `close`, and the upload then names the stream
    (`_upload_paths`, `streams`). The file is in the call's folder (`BrowserContextDispatcher.op_create_temp_files`), under the name
    the client gave, and `close` sets its mtime to the client's `lastModifiedMs`, which is what the page reads as `File.lastModified`.

    ⛔ CLOSED IS FINAL. A `write` after `close`, or a second `close`, is refused by name: the file is what the page may already be reading, and
    an `open(..., "wb")` again would empty it. The folder is NOT this object's to remove (a stream that the registry lets go of, by its
    bucket's limit, must not take the file from an input that holds it): it closes the handle, and the context removes the folder.
    """

    TYPE = "WritableStream"
    METHODS = {"write": "op_write", "close": "op_close"}

    def __init__(self, server, parent, path: str, last_modified_ms: Any) -> None:
        self.path = path
        self._last_modified_ms = last_modified_ms
        self._io = threading.Lock()
        self._state = "open"
        self._file = open(path, "wb")
        super().__init__(server, parent, {})

    @property
    def closed(self) -> bool:
        return self._state == "closed"

    def op_write(self, params: Dict) -> Any:
        try:
            chunk = base64.b64decode(params.get("binary") or "", validate=True)
        except (ValueError, TypeError) as bad:
            raise ProtocolException("a chunk of a streamed file is base64, and this one is not: %s" % bad)
        with self._io:
            if self._state != "open":
                raise ProtocolException("the stream of %r is closed: a file is written once" % os.path.basename(self.path))
            self._file.write(chunk)
        return None

    def op_close(self, params: Dict) -> Any:
        with self._io:
            if self._state != "open":
                raise ProtocolException("the stream of %r is closed already" % os.path.basename(self.path))
            self._file.close()
            self._state = "closed"
        if self._last_modified_ms is not None:
            stamp = int(self._last_modified_ms) * 1_000_000
            os.utime(self.path, ns=(stamp, stamp))
        return None

    def release_file(self) -> None:
        """Let go of the open handle, and of nothing else: a Windows folder cannot be removed while a file of it is open."""
        with self._io:
            if self._state == "open":
                self._state = "abandoned"
                try:
                    self._file.close()
                except Exception:
                    pass

    def released(self) -> None:
        """⛔ ALSO WHEN A PARENT'S DISPOSE FORGETS IT (a client that drops in the middle of the copy: its context closes and the stream goes with it)."""
        self.release_file()


class ArtifactDispatcher(Dispatcher):
    """One download, as Playwright's server has it (`server/artifact.ts`).

    ⛔ CREATED WHEN THE ENGINE SAYS `Browser.downloadCreated`, finished when it
    says `Browser.downloadFinished`. Both arrive on the reader thread; the
    methods below run on a caller's thread and wait for the finish with an
    Event, so a `save_as` asked mid-transfer returns the complete file.
    """

    TYPE = "Artifact"
    METHODS = {
        "pathAfterFinished": "op_path_after_finished",
        "saveAs": "op_save_as",
        "saveAsStream": "op_save_as_stream",
        "failure": "op_failure",
        "stream": "op_stream",
        "cancel": "op_cancel",
        "delete": "op_delete",
    }
    _LATER_METHODS = frozenset((
        "pathAfterFinished",
        "saveAs",
        "saveAsStream",
        "stream",
        "failure",
        "delete",
    ))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    def __init__(self, server, parent: "BrowserContextDispatcher", uuid: str,
                 path: str) -> None:
        self.uuid = uuid
        self.path = path
        self.finished = threading.Event()
        self.error: Optional[str] = None
        self._file_lock = threading.Lock()
        super().__init__(server, parent, {"absolutePath": path})

    def report_finished(self, error: Optional[str]) -> None:
        if self.finished.is_set():
            return
        self.error = error
        self.finished.set()

    def _unlink_files(self) -> None:
        lock = getattr(self, "_file_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            for candidate in (self.path, self.path + ".crdownload"):
                if not candidate:
                    continue
                try:
                    os.remove(candidate)
                except OSError:
                    pass

    def _is_closed_or_stopping(self) -> bool:
        shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
        return bool(
            self.disposed
            or getattr(self.parent, "is_closing_or_closed", False)
            or (shutdown_ev is not None and shutdown_ev.is_set())
        )

    def released(self) -> None:
        """⛔ THE BROWSER'S INDEX BY UUID LET GO TOO: it kept every download of
        every context for the life of the browser, the path and the Event
        with it. Any in-flight failure()/waiter is also woken with 'canceled' so
        closing a context mid-download never wedges a transport worker thread,
        and any downloaded temporary file on disk is removed."""
        browser = getattr(self.parent, "browser", None)
        if browser is not None:
            browser._artifacts.pop(self.uuid, None)
        if not self.finished.is_set():
            conn = getattr(browser, "conn", None) if browser is not None else None
            if conn is not None:
                try:
                    conn.send(
                        "Browser.cancelDownload",
                        {"uuid": self.uuid},
                        timeout=2.0,
                    )
                except Exception:
                    pass
            self.report_finished("canceled")
        self._unlink_files()

    def _wait(self) -> None:
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        while not self.finished.wait(0.2):
            if self._is_closed_or_stopping():
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        if self.error:
            raise ProtocolException(self.error)

    def op_path_after_finished(self, params: Dict) -> Any:
        self._wait()
        return {"value": self.path}

    def op_save_as(self, params: Dict) -> Any:
        self._wait()
        import shutil
        target = params["path"]
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        lock = getattr(self, "_file_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            if self._is_closed_or_stopping():
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
            shutil.copyfile(self.path, target)
        return None

    def op_save_as_stream(self, params: Dict) -> Any:
        self._wait()
        lock = getattr(self, "_file_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            if self._is_closed_or_stopping():
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
            stream = StreamDispatcher(self.server, self, self.path)
            if stream.disposed:
                stream.released()
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
            return {"stream": stream.channel}

    def op_stream(self, params: Dict) -> Any:
        return self.op_save_as_stream(params)

    def op_failure(self, params: Dict) -> Any:
        shutdown_ev = getattr(getattr(self, "server", None), "_shutdown_event", None)
        if self.disposed or (shutdown_ev is not None and shutdown_ev.is_set()):
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        while not self.finished.wait(0.2):
            if self.disposed or (shutdown_ev is not None and shutdown_ev.is_set()):
                if self.finished.is_set() and self.error is not None:
                    return {"error": self.error}
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed"
                )
        if self.error is not None:
            return {"error": self.error}
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        return {"error": self.error}

    def op_cancel(self, params: Dict) -> Any:
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        if not self.finished.is_set():
            self.parent.browser.conn.send("Browser.cancelDownload",
                                          {"uuid": self.uuid}, timeout=None)
        return None

    def op_delete(self, params: Dict) -> Any:
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        self.op_cancel(params)
        self.finished.wait(10)
        if self._is_closed_or_stopping():
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        self._unlink_files()
        return None


class BrowserContextDispatcher(Dispatcher):
    TYPE = "BrowserContext"
    METHODS = {
        "newPage": "op_new_page",
        "close": "op_close",
        "updateSubscription": "op_noop",
        "addInitScript": "op_context_init_script",
        "exposeBinding": "op_expose_binding",
        "addCookies": "op_add_cookies",
        "cookies": "op_cookies",
        "clearCookies": "op_clear_cookies",
        "grantPermissions": "op_grant_permissions",
        "clearPermissions": "op_clear_permissions",
        "setGeolocation": "op_set_geolocation",
        "setOffline": "op_set_offline",
        "setExtraHTTPHeaders": "op_set_extra_headers",
        "setHTTPCredentials": "op_set_http_credentials",
        "storageState": "op_storage_state",
        "setStorageState": "op_set_storage_state",
        "setNetworkInterceptionPatterns": "op_set_interception",
        "setWebSocketInterceptionPatterns": "op_set_ws_interception",
        "createTempFiles": "op_create_temp_files",
        "registerSelectorEngine": "op_register_selector_engine",
    }
    _LATER_METHODS = frozenset(("newPage", "storageState", "setStorageState"))

    def answers_later(self, method: str, params: Dict) -> bool:
        return method in self._LATER_METHODS

    _closing = False

    def __init__(self, server, browser: "BrowserDispatcher", options: Dict,
                 context_id: Optional[str]) -> None:
        self.browser = browser
        self._close_lock = threading.RLock()
        self._closing = False
        self._closing_thread: Optional[int] = None
        self._closed_event = threading.Event()
        self._close_reason: Optional[str] = None
        #: The folders of this context's `createTempFiles` calls, removed when it ends (`released`).
        self._upload_folders: List[str] = []
        self._upload_folders_lock = threading.Lock()
        self.options = options
        self._explicit_timezone: Optional[bool] = None
        self._explicit_locale: Optional[bool] = None
        self._explicit_geolocation: Optional[bool] = None
        self._sent_timezone_override: bool = False
        self._sent_locale_override: bool = False
        self._sent_geolocation_override: bool = False
        #: `None` is the DEFAULT context - userContextId 0, the one whose
        #: cookies and storage are the profile's. It is what a persistent
        #: launch hands back; every other context is a Juggler container.
        self.context_id = context_id
        # ⛔ THE THREE CHILDREN COME FIRST. `_browser_context.py` resolves all
        # of them with `from_channel` inside its constructor, so a context whose
        # initializer names one that does not exist yet raises before any page.
        debugger = DebuggerDispatcher(server, browser)
        debugger.emit("pausedStateChanged", {})
        tracing = TracingDispatcher(server, browser)
        request_context = APIRequestContextDispatcher(
            server, browser, {"tracing": tracing.channel})
        super().__init__(server, browser, {
            "debugger": debugger.channel,
            "requestContext": request_context.channel,
            "tracing": tracing.channel,
            "options": _initializer_context_options(options),
            # ⛔ `isChromium` was here and is gone: the vendored client never
            # reads it, and the Node driver does not send it either. An
            # initializer field nobody consumes is not free - it is a claim
            # about the protocol that the next reader has to check before
            # touching, and the protocol diff reports it forever.
        })
        if self.disposed:
            for child in (debugger, request_context, tracing):
                child.dispose()
        else:
            for child in (debugger, request_context, tracing):
                # ⛔ ADOPTED ON THE WIRE, AND ADOPTED HERE TOO. They were announced
                # under the browser (the client needs a parent it already knows) and
                # adopted by the context, and `dispose` forgets a subtree by walking
                # `parent`: left at the browser, the three outlived every context
                # that made them, three registry entries per context for the life of
                # the browser (measured at 500 contexts: 1,500). The page does the
                # same with its main frame. The wire does not change.
                self.adopt(child)
        self.pages: List[PageDispatcher] = []
        self.intercepting = False
        #: Canonical HTTP(S) origins visited or restored in this context.
        self._origins: set[str] = set()
        self._origins_lock = threading.Lock()
        init_storage = options.get("storageState") if isinstance(options, dict) else None
        if isinstance(init_storage, dict):
            for entry in init_storage.get("origins") or ():
                if isinstance(entry, dict):
                    self._record_origin(entry.get("origin"))
        #: The caller's context-level init scripts, in order. The engine's
        #: command replaces the list, so the accumulation lives here.
        self._init_scripts: List[str] = []
        self._init_scripts_lock = threading.RLock()
        self._init_scripts_suppressed = 0
        self._offline = bool(options.get("offline")) if isinstance(options, dict) else False
        self._offline_lock = threading.RLock()
        self._scratch_lock = threading.RLock()
        #: `context.expose_binding` names -> the engine's native name for each (see `binding_native`).
        self._exposed: Dict[str, str] = {}
        self._native_names: Dict[str, str] = {}
        self._transport_lock = threading.Lock()

    def _record_origin(self, url: Optional[str]) -> Optional[str]:
        origin = _origin_of(url)
        if origin is None:
            return None
        origins = getattr(self, "_origins", None)
        if origins is None:
            return origin
        lock = getattr(self, "_origins_lock", None)
        if lock is not None:
            with lock:
                origins.add(origin)
        else:
            origins.add(origin)
        return origin

    def _live_frames_by_origin(
        self,
    ) -> Dict[str, List[Tuple["PageDispatcher", "FrameDispatcher"]]]:
        browser = getattr(self, "browser", None)
        tlock = getattr(browser, "_targets_lock", None)
        if tlock is not None:
            with tlock:
                pages = list(getattr(self, "pages", ()))
        else:
            pages = list(getattr(self, "pages", ()))
        by_origin: Dict[str, List[Tuple["PageDispatcher", "FrameDispatcher"]]] = {}
        for page in pages:
            if (
                getattr(page, "disposed", False)
                or getattr(page, "_announced_closed", False)
                or getattr(page, "_crashed", False)
            ):
                continue
            frames: List[Any] = []
            main_frame = getattr(page, "frame", None)
            if main_frame is not None:
                frames.append(main_frame)
            flock = getattr(page, "_frames_lock", None)
            raw_children = getattr(page, "_frames", None) or {}
            if flock is not None:
                with flock:
                    children = list(raw_children.values())
            else:
                children = list(raw_children.values())
            for child in children:
                if child is not main_frame:
                    frames.append(child)
            lifecycle = getattr(page, "lifecycle", None)
            for frame in frames:
                if getattr(frame, "disposed", False) or getattr(frame, "detached", False):
                    continue
                url = getattr(frame, "url", "") or ""
                if not url and lifecycle is not None:
                    known = lifecycle.frame(getattr(frame, "frame_id", ""))
                    url = getattr(known, "url", "") or ""
                origin = _origin_of(url)
                if origin is not None:
                    by_origin.setdefault(origin, []).append((page, frame))
        return by_origin

    @property
    def conn(self) -> "juggler.Connection":
        return self.browser.conn

    @property
    def is_closing_or_closed(self) -> bool:
        return bool(getattr(self, "_closing", False) or self.disposed)

    def binding_native(self, name: str) -> str:
        """The name of the engine's native function for the exposed function `name`: unique to this context and this
        session, chosen here (the page never sees it: its script takes it off the window before any script of the page)."""
        with self._transport_lock:
            native = self._native_names.get(name)
            if native is None:
                native = "__%s_%d" % (self.browser.binding_token, len(self._native_names))
                self._native_names[name] = native
            return native

    def require_binding_engine(self) -> None:
        """Exposed functions need the engine that hands the page-side end of a binding over and has `Page.addBinding`.
        With an engine that does not, they REFUSE: the way around it is a global on the window that a page can list,
        and that is the tell this design exists to avoid."""
        if getattr(self.browser, "initializer", {}).get("name") == "chromium":
            return
        if not _bindings.engine_supports(self.browser.engine_dir):
            raise ProtocolException(
                "expose_function() and expose_binding() need a newer engine than this one (the one with "
                "Page.addBinding and the binding that hands its end over): this engine would have to leave a "
                "name on the page's window to answer the calls, and a page can list its globals")

    def op_expose_binding(self, params: Dict) -> Any:
        """`context.expose_binding` / `context.expose_function`: the function `name` on every page of the context,
        present and future. The engine installs it in every document of every page, in every process (see
        `_bindings`); one registration, no init script, nothing run by this server in the documents."""
        name = params["name"]
        if name in self._exposed:
            raise ProtocolException(
                f'Function "{name}" has been already registered'
            )
        for p in list(getattr(self, "pages", ())):
            if name in getattr(p, "_exposed", {}):
                raise ProtocolException(
                    f'Function "{name}" has been already registered in one of the pages'
                )
        native = self.binding_native(name)
        self.require_binding_engine()
        self._exposed[name] = native
        self._browser_send("Browser.addBinding", {"name": native, "script": _bindings.install_script(native, name)})

        def undo() -> None:
            self._exposed.pop(name, None)
            self._browser_send("Browser.addBinding", {"name": native, "script": _bindings.remove_script(native, name)})
        handle = DisposableDispatcher(self.server, self, undo)
        return {"disposable": handle.channel}

    def released(self) -> None:
        """⛔ THE BROWSER'S LIST LET GO TOO. Every way a context ends passes
        here, and `browser.contexts` kept each one - with its options, its
        owner (the connection that made it, and through it the socket) and
        its init scripts - for the life of the browser."""
        self._closing = True
        closed_ev = getattr(self, "_closed_event", None)
        if closed_ev is not None:
            closed_ev.set()
        try:
            self.browser.contexts.remove(self)
        except ValueError:
            pass
        forget = getattr(self.browser, "_forget_downloads_of", None)
        if forget is not None:
            forget(self.context_id)
        self._remove_upload_folders()
        self._remove_downloads_dir()

    def _remove_downloads_dir(self) -> None:
        root = getattr(self.browser, "_downloads_root", None)
        if not root:
            return
        import shutil
        shutil.rmtree(
            os.path.join(root, self.context_id or "default"),
            ignore_errors=True,
        )

    def op_create_temp_files(self, params: Dict) -> Any:
        """The streams a client on a remote connection copies its files into (`set_input_files` with a path, over `connect`).

        The answer is the stock server's (`BrowserContext.createTempFiles`, playwright 1.61.0): `writableStreams`, one per item and in the item's order,
        and `rootDir` only when the client named a folder - which is refused here, as `set_input_files` refuses a folder everywhere.

        ⛔ ONE NEW FOLDER PER CALL, in the session's upload area (the one `stage_upload` uses), and one file per item in it, under the name the client
        gave (the page reads it as `File.name`; a second call with the same name must not overwrite the first, which an input may still hold).
        EVERY NAME IS CHECKED BEFORE ANYTHING IS MADE: a refused call leaves no folder.

        ⛔ THE FOLDER LIVES AS LONG AS THIS CONTEXT, not as long as the call: a page reads an uploaded file when it submits it, which can be minutes
        after `set_input_files` returned. It goes in `released`, which every end of a context passes - its own `close`, and the close that
        `RemoteEndpoint._client_gone` does for a client that dropped in the middle of a copy.
        """
        if params.get("rootDirName"):
            raise _folder_refused(params["rootDirName"])
        if self.is_closing_or_closed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        items = params.get("items") or []
        names = [_upload_file_name(item.get("name")) for item in items]
        for n, name in enumerate(names):
            if name in names[:n]:
                raise ProtocolException(
                    "two files of one upload have the same name (%r): the page would read one of them twice" % name)
        folder = tempfile.mkdtemp(dir=self.server.upload_root())
        with self._upload_folders_lock:
            self._upload_folders.append(folder)
        streams: List[WritableStreamDispatcher] = []
        try:
            for name, item in zip(names, items):
                stream = WritableStreamDispatcher(self.server, self, os.path.join(folder, name), item.get("lastModifiedMs"))
                if stream.disposed:
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                streams.append(stream)
        except Exception:
            for stream in streams:
                stream.release_file()
                stream.dispose()
            self._remove_upload_folders(folders=[folder])
            raise
        return {"writableStreams": [stream.channel for stream in streams]}

    def _remove_upload_folders(self, folders: Optional[List[str]] = None) -> None:
        """Remove the folders of `createTempFiles` calls - all of them, or the ones named - after closing the files still open in them.

        ⛔ THE HANDLES FIRST: this runs before the registry lets go of the streams (`Dispatcher.dispose` calls the parent's `released` first), and a
        Windows folder with an open file in it does not go. Closing all the context's streams is for the end of the context; a call that failed
        half way closes its own (`op_create_temp_files`).
        """
        with self._upload_folders_lock:
            ending = folders is None
            folders = list(self._upload_folders) if ending else folders
            self._upload_folders = [f for f in self._upload_folders if f not in folders]
        if ending:
            for stream in self.server.descendants_of(self):
                if isinstance(stream, WritableStreamDispatcher):
                    stream.release_file()
        for folder in folders:
            remove_profile(folder)

    def op_context_init_script(self, params: Dict) -> Any:
        """The same, for every page of this context - present and future.

        ⛔ IT WAS `op_noop`, which is the worst of the three possible
        answers. Refusing would have told the caller; doing it would have been
        right; accepting and discarding meant `context.add_init_script(...)`
        returned successfully and the page never saw the script - and a caller
        who adds a stub and then tests for it concludes the SITE removed it.

        ⛔ BOTH SIDES, and that is not belt and braces. `Browser.setInitScripts`
        covers pages this context opens LATER; the pages already open have
        their own list in the engine and do not re-read the context's, so they
        are told directly. A version that did only the first works in every
        test that adds the script before opening a page, which is most of them.
        """
        source = params.get("source") or ""
        lock = getattr(self, "_init_scripts_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            self._init_scripts.append(source)
            if getattr(self, "_init_scripts_suppressed", 0) == 0:
                self._browser_send("Browser.setInitScripts",
                                   {"scripts": [{"script": s}
                                                for s in self._init_scripts]})
        handle = DisposableDispatcher(self.server, self,
                                      lambda: self._remove_init_script(source))
        return {"disposable": handle.channel}

    def _remove_init_script(self, source: str) -> None:
        """Undo one context-level init script, on both sides it was added to."""
        lock = getattr(self, "_init_scripts_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            if source in self._init_scripts:
                self._init_scripts.remove(source)
            if getattr(self, "_init_scripts_suppressed", 0) == 0:
                self._browser_send("Browser.setInitScripts",
                                   {"scripts": [{"script": s}
                                                for s in self._init_scripts]})

    def op_set_storage_state(self, params: Dict) -> Any:
        """Restore cookies and per-origin `localStorage` into this context."""
        state = params.get("storageState") or {}
        _validate_storage_state(state)
        cookies = _prepare_cookies_for_engine(
            state.get("cookies") or [],
            browser_name=self.browser.browser_name,
        )
        if cookies:
            self._browser_send("Browser.setCookies", {"cookies": cookies})
        origin_items = _normalize_storage_origins(state.get("origins"))
        if origin_items:
            live_by_origin = self._live_frames_by_origin()
            unopen: List[Tuple[str, List[Tuple[str, str]]]] = []
            for origin, items in origin_items:
                self._record_origin(origin)
                js = _write_local_storage_js(items)
                wrote = False
                for page, frame in live_by_origin.get(origin, ()):
                    try:
                        self.browser._eval_local_storage(
                            page.injected,
                            frame.frame_id, js, timeout=10.0
                        )
                        wrote = True
                        break
                    except Exception:
                        continue
                if not wrote:
                    unopen.append((origin, items))
            if unopen:
                self.browser._restore_storage_state_origins(self.context_id, unopen)
        return None

    def op_set_interception(self, params: Dict) -> Any:
        """Turn request interception on or off for this context.

        ⛔ THE PATTERNS ARE NOT SENT, and that is a real narrowing that has to
        be said out loud rather than discovered. Juggler's
        `Browser.setRequestInterception` is a BOOLEAN: it intercepts
        everything or nothing. Playwright's client filters by url on its side
        and calls `continue` on what it does not want, so behaviour is correct
        - but every request now makes a round trip through this process, which
        a narrow pattern would have avoided. It is a cost, not a defect, and it
        is the reason `route()` on a busy page is slower here than upstream.
        """
        wanted = bool(params.get("patterns"))
        if wanted:
            self.browser.require_interception("context.route()")
        self._browser_send("Browser.setRequestInterception",
                           {"enabled": wanted})
        # Keep the context's HTTP cache enabled while routing: disabling the
        # cache forces Gecko to attach `Pragma: no-cache` and
        # `Cache-Control: no-cache` to every routed page/subresource request,
        # which is an observable stealth divergence from retail Firefox.
        self.intercepting = wanted
        return None

    def op_set_ws_interception(self, params: Dict) -> Any:
        raise ProtocolException(
            perimeter.refusal("setWebSocketInterceptionPatterns")
        )

    def op_noop(self, params: Dict) -> Any:
        return None

    def op_new_page(self, params: Dict) -> Any:
        """Ask the engine for a page, then wait for its adoption.

        ⛔ THIS DOES NOT BUILD THE PAGE ITSELF, and that is the whole fix for
        popups. The engine emits `Browser.attachedToTarget` for EVERY page
        target - requested or spontaneous - and a single adoption path builds
        the `PageDispatcher` for all of them, so a target can never be built
        twice (once by this call, once by the event) and a `window.open`
        target is a page like any other, with its opener recorded.

        ⛔ AND IT DOES NOT NUMBER THE PAGE EITHER: the number arrives with the
        request (`pageNumber`, reserved by the client at the call) and is
        handed to the adoption through `BrowserDispatcher._asking`. Required,
        not defaulted: a server-side default is the second counter [B237]
        removed.
        """
        number = params.get("pageNumber")
        if type(number) is not int or number < 0:
            raise ProtocolException(
                "newPage needs the page's number in the session "
                "(pageNumber), reserved by the client at the call; got %r"
                % (number,))
        if self.is_closing_or_closed or self.browser.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        browser = self.browser
        # ⛔ NO BOUND OF ITS OWN on the engine's reply (issue #321). Playwright's
        # newPage carries no timeout, so the only bound that means anything is
        # the caller's: a navigation that opens the page, an MCP tool call. A
        # constant here was shorter than those, and on a loaded host, the
        # first page after a slow launch failed at 31 s while the navigation
        # that asked for it still had time (5 such failures in 773 page calls
        # of a real audit, each one loading normally when repeated). The
        # reply still ends in one of two ways: the engine answers, or the pipe
        # closes and the connection raises TargetClosedError at once.
        with browser._asking(self.context_id) as answered:
            if self.is_closing_or_closed:
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed")
            if isinstance(self.conn, juggler.Connection):
                # Firefox's Juggler can leave an in-flight Browser.newPage
                # promise unanswered forever when Browser.removeBrowserContext
                # tears down the container concurrently. Wait without any
                # timeout of our own while open (issue #321), but bail out
                # cleanly as soon as this context or browser begins closing.
                pending = self.conn.send_async(
                    "Browser.newPage", _address(self.context_id, {}))
                while not pending._ready.wait(0.05):
                    if self.is_closing_or_closed or self.browser.disposed:
                        with self.conn._lock:
                            self.conn._pending.pop(pending._msg_id, None)
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed")
                result, _ = pending.wait(timeout=None)
            else:
                result = self.conn.send("Browser.newPage",
                                        _address(self.context_id, {}), timeout=None)
            answered(result["targetId"], number)
        page = browser._wait_for_page(result["targetId"], timeout=60.0, context=self)
        if self.is_closing_or_closed or getattr(page, "disposed", False):
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        return {"page": page.channel}

    # ── cookies, permissions, geolocation ───────────────────────────────────
    def _browser_send(self, command: str, params: Dict) -> Any:
        """A `Browser.*` command about this context, for calls Playwright
        gives no timeout (cookies, permissions, geolocation, init scripts,
        routes): without a bound of its own, as `op_new_context` says."""
        return self.conn.send(command, _address(self.context_id, params),
                              timeout=None)

    def op_add_cookies(self, params: Dict) -> Any:
        """⛔ `expires` IS SECONDS AND -1 MEANS SESSION, not zero and not
        milliseconds. Playwright's client already speaks that convention, so
        the cookies pass through unchanged - but a translation added here
        "helpfully" would silently expire every session cookie in 1970."""
        prepared = _prepare_cookies_for_engine(
            params.get("cookies") or [],
            browser_name=self.browser.browser_name,
        )
        self._browser_send("Browser.setCookies",
                           {"cookies": prepared})
        return None

    def _normalize_cookies(self, cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        default_ss = "Lax" if self.browser.browser_name == "chromium" else "None"
        out: List[Dict[str, Any]] = []
        for c in cookies:
            if not isinstance(c, dict):
                continue
            item = dict(c)
            if item.get("sameSite") not in ("Strict", "Lax", "None"):
                item["sameSite"] = default_ss
            out.append(item)
        return out

    def op_cookies(self, params: Dict) -> Any:
        result = self._browser_send("Browser.getCookies", {}) or {}
        cookies = self._normalize_cookies(result.get("cookies") or [])
        urls = params.get("urls") or []
        if urls:
            wanted = [host_of(u) for u in urls]
            cookies = [c for c in cookies
                       if any(domain_matches(c.get("domain") or "", h)
                              for h in wanted)]
        return {"cookies": cookies}

    def op_clear_cookies(self, params: Dict) -> Any:
        filter_keys = (
            "name",
            "nameRegexSource",
            "domain",
            "domainRegexSource",
            "path",
            "pathRegexSource",
        )
        has_filter = any(k in params and params[k] is not None for k in filter_keys)
        if not has_filter:
            self._browser_send("Browser.clearCookies", {})
            return None

        def _compile_re(source: Optional[str], flags_str: Optional[str]) -> Optional[re.Pattern]:
            if source is None:
                return None
            flags = 0
            for ch in flags_str or "":
                if ch == "i":
                    flags |= re.IGNORECASE
                elif ch == "m":
                    flags |= re.MULTILINE
                elif ch == "s":
                    flags |= re.DOTALL
            return re.compile(source, flags)

        name_exact = params["name"] if "name" in params and params["name"] is not None else None
        domain_exact = params["domain"] if "domain" in params and params["domain"] is not None else None
        path_exact = params["path"] if "path" in params and params["path"] is not None else None
        name_re = _compile_re(params.get("nameRegexSource"), params.get("nameRegexFlags"))
        domain_re = _compile_re(params.get("domainRegexSource"), params.get("domainRegexFlags"))
        path_re = _compile_re(params.get("pathRegexSource"), params.get("pathRegexFlags"))

        result = self._browser_send("Browser.getCookies", {}) or {}
        cookies = result.get("cookies") or []
        browser_name = getattr(getattr(self, "browser", None), "browser_name", "firefox")
        past_expires = 1 if browser_name == "chromium" else 0
        to_expire: List[Dict[str, Any]] = []
        for c in cookies:
            if not isinstance(c, dict):
                continue
            c_name = str(c.get("name") or "")
            c_domain = str(c.get("domain") or "")
            c_path = str(c.get("path") or "/")
            if name_exact is not None and c_name != name_exact:
                continue
            if name_re is not None and not name_re.search(c_name):
                continue
            if domain_exact is not None:
                if c_domain != domain_exact and not (
                    not domain_exact.startswith(".") and c_domain == "." + domain_exact
                ):
                    continue
            if domain_re is not None and not domain_re.search(c_domain):
                continue
            if path_exact is not None and c_path != path_exact:
                continue
            if path_re is not None and not path_re.search(c_path):
                continue
            c_value = str(c.get("value") or "")
            if c_name == "" and c_value == "":
                c_value = "x"
            expired: Dict[str, Any] = {
                "name": c_name,
                "value": c_value,
                "domain": c_domain,
                "path": c_path,
                "expires": past_expires,
                "httpOnly": bool(c.get("httpOnly")),
                "secure": bool(c.get("secure")),
            }
            same_site = c.get("sameSite")
            if same_site in ("Strict", "Lax", "None"):
                if same_site != "None" or expired["secure"] or browser_name == "chromium":
                    expired["sameSite"] = same_site
            if c.get("partitionKey"):
                expired["partitionKey"] = c["partitionKey"]
            if "_crHasCrossSiteAncestor" in c:
                expired["_crHasCrossSiteAncestor"] = bool(c["_crHasCrossSiteAncestor"])
            to_expire.append(expired)
        if to_expire:
            self._browser_send(
                "Browser.setCookies",
                {"cookies": to_expire},
            )
        return None

    def op_grant_permissions(self, params: Dict) -> Any:
        self._browser_send("Browser.grantPermissions",
                           {"origin": params.get("origin") or "*",
                            "permissions": _engine_permissions(
                                params.get("permissions") or [],
                                browser_name=self.browser.browser_name)})
        return None

    def op_clear_permissions(self, params: Dict) -> Any:
        self._browser_send("Browser.resetPermissions", {})
        return None

    def op_set_geolocation(self, params: Dict) -> Any:
        """⛔ NULL clears the override, and that is not the same as sending
        zeroes: latitude 0 longitude 0 is a real place in the Atlantic, and a
        page that reads it gets a fix instead of a refusal."""
        geo = params.get("geolocation")
        if geo is not None:
            _validate_geolocation(geo)
        self._browser_send("Browser.setGeolocationOverride",
                           {"geolocation": geo})
        self._explicit_geolocation = True
        self._inherits_session_geolocation = False
        self._sent_geolocation_override = geo is not None
        if isinstance(self.options, dict):
            self.options["geolocation"] = dict(geo) if isinstance(geo, dict) else None
        conn = getattr(self.browser, "conn", None)
        if hasattr(conn, "set_context_explicit_overrides"):
            conn.set_context_explicit_overrides(self.context_id, geolocation=True)
        return None

    def op_set_offline(self, params: Dict) -> Any:
        """Juggler's `Browser.setOnlineOverride`, the command
        `new_context(offline=True)` already sends; None clears it.

        ⛔ IT WAS REFUSED until the engine honoured it. The engine's HTTP
        channel answered a stub instead of the browsing context's ForceOffline
        (fixed in firefox_antidetect_patch 3087f02c56), so an offline context
        told the page `navigator.onLine === false` and still loaded every
        request. With the engine fixed, refusing it only breaks callers."""
        offline = bool(params.get("offline"))
        lock = getattr(self, "_offline_lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        with cm:
            self._offline = offline
            self._browser_send("Browser.setOnlineOverride",
                               {"override": "offline" if offline else None})
        return None

    def op_set_extra_headers(self, params: Dict) -> Any:
        headers = list(params.get("headers") or [])
        self._browser_send("Browser.setExtraHTTPHeaders", {"headers": headers})
        if isinstance(self.options, dict):
            self.options["extraHTTPHeaders"] = headers
        return None

    def op_register_selector_engine(self, params: Dict) -> Any:
        """Refused: custom selector engines are fixed when the injected script is built."""
        raise ProtocolException(
            "selectors.register() / registerSelectorEngine is not supported by "
            "invisible-playwright: custom selector engines are fixed when the "
            "injected script is built"
        )

    def op_set_http_credentials(self, params: Dict) -> Any:
        raw = (params.get("httpCredentials") if "httpCredentials" in params
               else params.get("credentials"))
        creds = _engine_http_credentials(raw, browser_name=self.browser.browser_name)
        self._browser_send("Browser.setHTTPCredentials", {"credentials": creds})
        return None

    def op_storage_state(self, params: Dict) -> Any:
        """Export cookies and per-origin `localStorage` across live and
        previously visited/restored origins (Playwright spec: only origins
        with non-empty `localStorage` are included)."""
        _validate_storage_state(
            None,
            indexed_db=params.get("indexedDB"),
            opfs=params.get("opfs"),
            credentials=params.get("credentials"),
        )
        result = self._browser_send("Browser.getCookies", {}) or {}
        cookies = self._normalize_cookies(result.get("cookies") or [])
        live_by_origin = self._live_frames_by_origin()
        lock = getattr(self, "_origins_lock", None)
        origins_set = getattr(self, "_origins", None)
        if origins_set is not None:
            if lock is not None:
                with lock:
                    tracked = set(origins_set)
            else:
                tracked = set(origins_set)
        else:
            tracked = set()
        all_origins = sorted(tracked | set(live_by_origin.keys()))
        collected: Dict[str, List[Dict[str, str]]] = {}
        scratch_origins: List[str] = []
        for origin in all_origins:
            read_ok = False
            for page, frame in live_by_origin.get(origin, ()):
                try:
                    raw = self.browser._eval_local_storage(
                        page.injected,
                        frame.frame_id, _READ_LOCAL_STORAGE_JS, timeout=10.0
                    )
                except Exception:
                    continue
                if isinstance(raw, list):
                    items = [
                        {"name": str(it["name"]), "value": str(it["value"])}
                        for it in raw
                        if isinstance(it, dict) and "name" in it and "value" in it
                    ]
                    if items:
                        collected[origin] = items
                    read_ok = True
                    break
            if not read_ok:
                scratch_origins.append(origin)
        if scratch_origins:
            def _read_scratch(
                lifecycle: Lifecycle, injected: InjectedScript, frame_id: str
            ) -> None:
                for origin in scratch_origins:
                    raw = self.browser._eval_scratch_origin(
                        lifecycle,
                        injected,
                        frame_id,
                        origin,
                        _read_local_storage_for_origin_js(origin),
                        timeout=30.0,
                    )
                    if isinstance(raw, list):
                        items = [
                            {"name": str(it["name"]), "value": str(it["value"])}
                            for it in raw
                            if isinstance(it, dict) and "name" in it and "value" in it
                        ]
                        if items:
                            collected[origin] = items

            self.browser._with_scratch_page(self.context_id, _read_scratch)
        origins_out = [
            {"origin": origin, "localStorage": collected[origin]}
            for origin in sorted(collected)
            if collected[origin]
        ]
        return {"cookies": cookies, "origins": origins_out}

    def op_close(self, params: Dict) -> Any:
        if params.get("reason"):
            self._close_reason = str(params["reason"])
        with self._close_lock:
            if self._closing or self.disposed:
                already_closing = True
                same_thread = (self._closing_thread == threading.get_ident())
            else:
                self._closing = True
                self._closing_thread = threading.get_ident()
                already_closing = False
                same_thread = True
        if already_closing:
            if not same_thread:
                self._closed_event.wait()
            return None
        try:
            # Wake any pending adoptions / newPage / session_for waiters BEFORE
            # sending Browser.removeBrowserContext so nothing stalls for 60s.
            self.browser.end_waits_of(self)
            # Cancel unfinished downloads owned by this context before removing
            # the browser context so the engine releases file handles first.
            for artifact in list(self.browser._artifacts.values()):
                if artifact.parent is self and not artifact.finished.is_set():
                    try:
                        self.conn.send(
                            "Browser.cancelDownload",
                            {"uuid": artifact.uuid},
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                    artifact.report_finished("canceled")
            if self.context_id is not None:
                try:
                    self.conn.send("Browser.removeBrowserContext",
                                   {"browserContextId": self.context_id},
                                   timeout=None)
                except Exception:
                    pass
            # ⛔ THE PAGES ARE TOLD FIRST, in a loop until empty so a page
            # racing `_enter_announced` right as `_closing` flipped cannot slip
            # past without its `close` event.
            while True:
                with self.browser._targets_lock:
                    pages = list(self.pages)
                if not pages:
                    break
                for page in pages:
                    try:
                        page.announce_closed()
                    except Exception:
                        pass
                with self.browser._targets_lock:
                    if list(self.pages) == pages:
                        self.pages.clear()
                        break
            self.browser.end_waits_of(self)
            self.emit_and_dispose("close")
            self._closed_event.set()
            if self.context_id is None:
                # ⛔ THE DEFAULT CONTEXT IS NEVER REMOVED, and closing it closes
                # the browser: that is what upstream does for a persistent context.
                self.browser.op_close({})
            return None
        finally:
            self._closed_event.set()


# The value Playwright's client sends for "this option is not overridden".
NO_OVERRIDE = "no-override"
# The context options whose enum the engine does not extend with it.
NO_OVERRIDE_OPTIONS = ("colorScheme", "reducedMotion", "forcedColors", "contrast")


class BrowserDispatcher(Dispatcher):
    TYPE = "Browser"
    METHODS = {"newContext": "op_new_context", "close": "op_close",
               "newPage": "op_new_page", "killForTests": "op_kill_for_tests"}

    def answers_later(self, method: str, params: Dict) -> bool:
        """A context given a SOCKS5 proxy waits for the final UDP verdict of that endpoint (the core measures it before the proxy is
        declared: ~11 s for a first endpoint), so `newContext` and `newPage` with one are answered from a thread of their own (`Deferred`),
        never by the transport worker that took them. The context's guid reaches the client in the reply, so nothing can name it before
        its proxy is applied."""
        if method not in ("newContext", "newPage"):
            return False
        storage_state = params.get("storageState")
        if isinstance(storage_state, dict) and storage_state.get("origins"):
            return True
        try:
            raw_proxy = params.get("proxy")
            if isinstance(raw_proxy, ProxyEndpoint):
                return raw_proxy.type == "socks"
            return UdpExitCache.key(raw_proxy) is not None
        except ValueError:
            return False              # a proxy that cannot be read is refused at once, by the command itself

    #: How long the engine's reader waits for the gate of the events before it delivers the event anyway (see `events_gate`).
    GATE_WAIT_S = 5.0
    #: How long a page that is being built waits for the gate before it is built without it.
    PAGE_GATE_WAIT_S = 30.0

    def __init__(self, server, browser_type: "Dispatcher",
                 conn: Any, version: str, session_seed: Any = None,
                 motion_budget_s: Any = None,
                 service_workers_enabled: bool = True,
                 layout: str = "us", pointer_draws: bool = False,
                 udp_stun_servers: Optional[list] = None,
                 browser_name: str = "firefox",
                 declared_screen: Optional[Tuple[int, int]] = None,
                 declared_usable_viewport: Optional[Tuple[int, int]] = None,
                 declared_max_touch_points: Optional[int] = None,
                 persona_file: Optional[Any] = None,
                 persona_snapshot: Optional[Dict[str, Any]] = None,
                 on_persona_change: Optional[Callable[[Any], None]] = None) -> None:
        self.conn = conn
        self.browser_name = browser_name
        self.declared_screen: Optional[Tuple[int, int]] = declared_screen
        self.declared_usable_viewport: Optional[Tuple[int, int]] = declared_usable_viewport
        self.declared_max_touch_points: Optional[int] = declared_max_touch_points
        self._legacy_add_tag = False
        self._persona_lock = threading.RLock()
        self._persona_file: Optional[pathlib.Path] = (
            pathlib.Path(persona_file) if persona_file else None
        )
        self._persona_snapshot: Optional[Dict[str, Any]] = (
            dict(persona_snapshot) if isinstance(persona_snapshot, dict) else None
        )
        self._persona_on_change: Optional[Callable[[Any], None]] = on_persona_change
        self._persona_last_error: Optional[str] = None
        self._persona_stop = threading.Event()
        self._persona_thread: Optional[threading.Thread] = None
        self._persona_last_stat: Optional[Tuple[int, int, int]] = None
        self._persona_last_read_parsed: bool = False
        self._shutdown_wired: bool = False
        self._close_reason: Optional[str] = None
        # ⛔ THE EVENTS OF A SESSION GO THROUGH A GATE. A new page is handed the events it missed (`replay`) by the thread that builds it,
        # while the engine's reader goes on delivering the live ones to the same subscribers: a popup's destination committed (live) in the
        # middle of the replay of its first events, and the replay then went on with older ones (the initial about:blank, the
        # `navigationStarted` of the same navigation) - the lifecycle ended at about:blank, or with the navigation pending again. The
        # reader takes the gate for each event of a session; the page takes it for the whole of "subscribe, then replay" (`events_gate`).
        # The gate belongs to the CONNECTION (one wrapper, one gate, whoever builds a dispatcher over it).
        gate = getattr(conn, "_events_gate", None)
        if gate is None:
            gate = threading.RLock()
            try:
                conn._events_gate = gate
            except Exception:
                pass
        self._events_gate = gate
        self._gate_timeouts = 0
        if not getattr(conn, "_events_gate_installed", False):
            #: The delivery the reader would have made: an override on the instance if there is one, else the class's method looked up
            #: at each event (a patch of the class made after this dispatcher was built still applies).
            own = conn.__dict__.get("dispatch_event")
            stuck = {"until": 0.0}
            owner = self

            def raw_dispatch(method, params, session):
                if own is not None:
                    return own(method, params, session)
                return type(conn).dispatch_event(conn, method, params, session)

            def gated_dispatch(method, params, session):
                if not session:
                    return raw_dispatch(method, params, session)
                waiting = time.monotonic() >= stuck["until"]
                got = gate.acquire(timeout=owner.GATE_WAIT_S) if waiting else gate.acquire(blocking=False)
                if got:
                    try:
                        return raw_dispatch(method, params, session)
                    finally:
                        gate.release()
                # ⛔ WHOEVER HOLDS THE GATE DOES NOT LET GO: the event is delivered all the same (the old, unordered way), and the reader does
                # not wait again for a while (the bound is on the hold, not on each event). Said once per hold, where the connection records
                # what its handlers failed at.
                if waiting:
                    stuck["until"] = time.monotonic() + 30.0
                    owner._gate_timeouts += 1
                    errors = getattr(conn, "handler_errors", None)
                    if isinstance(errors, list) and len(errors) < 32:
                        errors.append("events gate: held more than %.1fs, events delivered ungated for 30s" % owner.GATE_WAIT_S)
                return raw_dispatch(method, params, session)
            conn.dispatch_event = gated_dispatch
            try:
                conn._events_gate_installed = True
            except Exception:
                pass
        #: Where this session measures a proxy's UDP exit from (the launch's `udp_stun_servers`, "ip:port"
        #: strings; None = the two public defaults): the launch and every context proxy use the same list.
        self.udp_stun_servers = udp_stun_servers
        #: The final UDP verdicts this served browser has measured, per proxy endpoint (the core's `UdpExitCache`, kept the way
        #: the core's own `Browser` keeps one): the first context given an endpoint waits for its measurement, the later ones
        #: reuse it. ONE per browser, never shared with another one, and it dies with it.
        self.udp_exit_cache = UdpExitCache()
        #: Chosen for this browser: the prefix of the native names of its exposed functions (see `_bindings`), and the
        #: directory of its engine (set by `launch`), which says whether the engine has what they need.
        self.binding_token = secrets.token_hex(6)
        self.engine_dir = ""
        #: Whether this browser's pages walk the pointer onto their targets
        #: (`pointer.py`): the launcher chose the Python generator. Off for a
        #: browser built without saying so, which acts as the caller wrote.
        self.pointer_draws = pointer_draws
        #: The keyboards the persona types on, from the session's language
        #: (`keyboard.profiles_for`, LANGID:KLID joined by semicolons): one set per
        #: session, whatever a context later says its language is.
        self.layout = layout
        #: ⛔ WHETHER `route()` CAN WORK AT ALL. Firefox asks a channel's
        #: intercept controller - the hook Juggler holds requests through -
        #: only while `dom.serviceWorkers.enabled` is true; with it false the
        #: engine accepts `setRequestInterception`, holds nothing, and every
        #: request goes out. Measured 2026-10-02: a context route set as a
        #: guard saw zero requests while two POSTs and a beacon reached the
        #: server. See `require_interception`.
        self.service_workers_enabled = service_workers_enabled
        self.browser_type = browser_type
        #: ⛔ THE SESSION'S SEED, and the reason it lives on the BROWSER rather
        #: than on this module: a process can hold two sessions with two seeds,
        #: and a module-level value would give the second one the first's hand.
        #: That is the shape of defect the personae exist to remove, so it must
        #: not be reintroduced by where it is stored.
        #:
        #: `None` means the caller turned humanising off, and every rhythm
        #: downstream reads that as "no rhythm" rather than as a default one.
        self.session_seed = session_seed
        self.motion_budget_s = motion_budget_s
        self._sessions: Dict[str, str] = {}
        self._sessions_ready = threading.Condition()
        # ⛔ THE EVENTS OF A SESSION START BEFORE ANYBODY IS LISTENING, and
        # that is not a corner case: measured on 2026-08-28 at the raw
        # protocol level, `Page.frameAttached` and the two
        # `Runtime.executionContextCreated` arrive at 0.65 s while the
        # `Browser.newPage` REPLY comes at 0.70 s. The reply is what tells this
        # server which session to build a `PageDispatcher` for, so every
        # consumer that dispatcher wires - the lifecycle, which learns the main
        # frame only from `frameAttached`, and the injected script, which
        # learns the worlds only from `executionContextCreated` - is registered
        # after its own events have already gone past.
        #
        # ⛔ IT USUALLY WORKED, WHICH IS WHY IT SHIPPED. On a quiet machine
        # the reply and the events interleave the other way often enough that
        # nothing is lost, and `wait_for_main_frame`'s own docstring predicted
        # the failure exactly: "it fails under load, on somebody else's
        # machine, once in twenty runs". What made it deterministic was an
        # unrelated command - `Browser.setTimezoneOverride` on the context -
        # which shifts the timing just enough to lose the race EVERY time. The
        # engine was innocent: the same sequence by hand answers in 0.7 s with
        # the frame announced.
        #
        # So the fix is not to stop sending that command. It is to stop
        # dropping events that arrived before their reader existed.
        self._buffered: Dict[str, List] = {}
        self._buffer_lock = threading.Lock()
        self._forgotten_sessions: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self.FORGOTTEN_CAP = 1024
        #: Sessions that already have a reader. Buffering one of these would be
        #: a leak with no purpose, and replaying into it would deliver every
        #: event twice.
        self._live: set = set()
        self._close_lock = threading.RLock()
        self._closing = False
        #: A page that never gets a `PageDispatcher` would otherwise buffer for
        #: the life of the browser. Enough to hold the burst that precedes a
        #: `newPage` reply, far too little to be a leak.
        self.BUFFER_CAP = 256
        # ⛔ EVERY PAGE TARGET, REQUESTED OR NOT, AND THESE COME FIRST -
        # before the listener below and before `Browser.enable`. The reader
        # thread can deliver `attachedToTarget` while `Browser.enable` is
        # still blocking, so anything this listener touches must exist before
        # it is installed: with the map created after, the very first event
        # died in `AttributeError` inside the listener. Measured 2026-10-03:
        # this engine reports no pre-existing tab at enable, so the window
        # never fired here - but a target arriving between `enable` and the
        # end of this constructor is a target that PREDATES every context, and
        # adopting it would mint a phantom page (in a persistent launch the
        # default context would catch it). Those are recorded for their
        # session and never adopted: `_adopt_enabled` flips only once this
        # constructor has fully run.
        self._targets_lock = threading.Lock()
        self._page_targets: Dict[str, PageDispatcher] = {}
        #: Every target between its attach and its announcement, by id, ONE record each (`_Adoption`): where it is (attached, building,
        #: waiting for its ready, announced), whether the engine took it away, its page, its opener. `op_new_page` waits on these
        #: instead of building a second dispatcher; a download of a tab not announced yet is attributed through it.
        self._adoptions: Dict[str, _Adoption] = {}
        #: The last 16 targets that were NOT announced (dropped with their context, or failed), with their trace: for whoever looks.
        self._dropped: "collections.deque" = collections.deque(maxlen=16)
        #: The opener of the targets whose adoption ended WITHOUT announcing them while the engine still had the target (at most the last
        #: 16): a download that comes after the record is gone is still said on the opener (it is never lost, whichever step of the
        #: adoption it falls between). The entry lives until the engine detaches the target (`_handle_detach`), and none is made for a
        #: target already detached: no download can come from it any more.
        self._gone_openers: "collections.OrderedDict" = collections.OrderedDict()
        #: Adoption failures, by target. The `newPage` waiter re-raises (and
        #: pops) them; capped because a spontaneous popup nobody waits for
        #: must not grow this for the life of the browser.
        self._adopt_errors: Dict[str, Exception] = {}
        #: Ending the page - registries, session, listeners - is `announce_closed`'s job alone: see `_page_over`.
        #: ⛔ HOW A NEW TARGET LEARNS ITS PAGE NUMBER (see `_spawn_adoption`).
        #: `Browser.newPage` requests sent and not yet answered, by context;
        #: and the number each answered request named for its target, until
        #: that target's adoption takes it. Juggler emits `attachedToTarget`
        #: BEFORE it answers `newPage` (`TargetRegistry.newPage` waits for the
        #: target to exist), so an adoption cannot know its number at attach
        #: and waits for the answer - but only while an answer is pending.
        self._unanswered: Dict[Optional[str], int] = {}
        self._answered_numbers: Dict[str, int] = {}
        #: Internal scratch targets (e.g. localStorage read/restore) that must
        #: never be adopted, announced, or counted as strays.
        self._internal_targets: set[str] = set()
        self._internal_targets_need_close: set[str] = set()
        self._pending_internal_contexts: Dict[Optional[str], int] = {}
        #: Pages the site opened whose opener is not a page we know (a
        #: `noopener` window has no opener in the engine either): the rank of
        #: the last one, in a space of their own (`_behaviour.popup_number`).
        self._strays = 0
        self._pages_ready = threading.Condition(self._targets_lock)
        self._internal_new_page_cv = self._pages_ready
        self._adopt_enabled = False
        # ⛔ THIS ONE RUNS FIRST NOW, WHERE THE CHAIN RAN IT LAST, and the
        # change is deliberate rather than incidental. A chain calls the most
        # recently installed link first, so the browser's recorder - installed
        # before any page existed - was the last thing every event reached; a
        # list registered in order calls it first. Nothing depends on a page's
        # subscriber seeing an event before this one records the session, and
        # recording earlier can only shorten the window in which `session_for`
        # is waiting for something that has already arrived.
        # ⛔ NOT A STARTER OF ITS OWN: the connection's server owns the one (`Server.thread_starter`), and this is the browser's lease on
        # it, ended by the browser's connection.
        self._starter = ThreadStarterLease(lambda: server.thread_starter)
        conn.add_close_listener(self._starter.stop)
        conn.add_listener(self._route_browser_event)
        # The last step of starting the browser, under what is left of the
        # caller's `launch(timeout=)` (`Connection.startup_send`), not a
        # bound of its own: until 0.34.0 it had 30 s whatever the caller said.
        conn.startup_send("Browser.enable", {"attachToDefaultContext": True})
        super().__init__(server, browser_type,
                         {"version": version, "name": browser_name,
                          "browserName": browser_name})
        self.contexts: List[BrowserContextDispatcher] = []
        self._artifacts: Dict[str, "ArtifactDispatcher"] = {}
        self._finished_early: Dict[str, Optional[str]] = {}
        # ⛔ EVERY DOWNLOAD THE ENGINE ANNOUNCED, WITH ITS CONTEXT, UNTIL IT FINISHES OR ITS CONTEXT ENDS. A finish whose
        # artifact is gone (its context was already closed when it was announced, or the client released the artifact)
        # is told apart from a finish that came before its announcement by this, and writes nothing: the early entry is
        # only for a download not announced yet. Emptied by the finish and by the end of the context, so it holds at
        # most the downloads in flight.
        self._download_contexts: Dict[str, Optional[str]] = {}
        self._downloads_root: Optional[str] = None
        # ⛔ Adoptions start HERE, not at `add_listener` above. Anything the
        # engine attached in between predates every context (see the note on
        # the target map): recorded for its session, never built into a page.
        self._adopt_enabled = True
        if self._persona_file is not None:
            self._start_persona_watcher()

    def default_viewport_fallback(self) -> Dict[str, int]:
        """Declared usable viewport for this persona, falling back to 1280x720 only when undeclared."""
        usable = getattr(self, "declared_usable_viewport", None)
        if usable is not None:
            return {"width": int(usable[0]), "height": int(usable[1])}
        screen = getattr(self, "declared_screen", None)
        if screen is not None:
            return {"width": int(screen[0]), "height": int(screen[1])}
        return {"width": 1280, "height": 720}

    def _validate_viewport(self, viewport: Any) -> Tuple[int, int]:
        """Validate a context or page viewport against the declared persona screen."""
        try:
            usable = getattr(self, "declared_usable_viewport", None)
            screen = getattr(self, "declared_screen", None)
            if usable is not None:
                return validate_viewport_for_screen(viewport, usable, screen or usable)
            return validate_viewport_dict(viewport)
        except ValueError as exc:
            raise ProtocolException(str(exc)) from exc

    def apply_session_drift(
        self,
        *,
        timezone_id: Optional[str] = None,
        geolocation: Optional[Dict[str, float]] = None,
        has_geolocation: bool = False,
        old_timezone: Optional[str] = None,
        old_geolocation: Optional[Dict[str, float]] = None,
    ) -> int:
        """Push updated session timezone and/or geolocation to live contexts inheriting defaults."""
        if getattr(self, "_closing", False) or self.disposed:
            return 0
        updated = 0
        for ctx in list(self.contexts):
            if getattr(ctx, "is_closing_or_closed", getattr(ctx, "disposed", False)):
                continue
            touched = False
            if timezone_id is not None:
                if getattr(ctx, "_explicit_timezone", None) is True:
                    inherits_tz = False
                else:
                    inherits_tz = getattr(ctx, "_inherits_session_timezone", None)
                if inherits_tz is None:
                    cur_tz = ctx.options.get("timezoneId") if isinstance(ctx.options, dict) else None
                    inherits_tz = cur_tz in (None, "", old_timezone)
                if inherits_tz:
                    if isinstance(ctx.options, dict):
                        ctx.options["timezoneId"] = timezone_id
                    try:
                        self._context_send(
                            "Browser.setTimezoneOverride",
                            {"browserContextId": ctx.context_id, "timezoneId": timezone_id},
                        )
                        ctx._sent_timezone_override = True
                        touched = True
                    except Exception:
                        pass
            if has_geolocation:
                if getattr(ctx, "_explicit_geolocation", None) is True:
                    inherits_geo = False
                else:
                    inherits_geo = getattr(ctx, "_inherits_session_geolocation", None)
                if inherits_geo is None:
                    cur_geo = ctx.options.get("geolocation") if isinstance(ctx.options, dict) else None
                    inherits_geo = cur_geo is None or cur_geo == old_geolocation
                if inherits_geo:
                    geo_copy = dict(geolocation) if geolocation is not None else None
                    if isinstance(ctx.options, dict):
                        ctx.options["geolocation"] = geo_copy
                    try:
                        self._context_send(
                            "Browser.setGeolocationOverride",
                            {"browserContextId": ctx.context_id, "geolocation": geo_copy},
                        )
                        ctx._sent_geolocation_override = geo_copy is not None
                        touched = True
                    except Exception:
                        pass
            if touched:
                updated += 1
        return updated

    def set_on_persona_change(self, callback: Optional[Callable[[Any], None]]) -> None:
        with self._persona_lock:
            self._persona_on_change = callback

    def _persona_stat(self) -> Optional[Tuple[int, int, int]]:
        if self._persona_file is None:
            return None
        try:
            st = os.stat(self._persona_file)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _start_persona_watcher(self) -> None:
        if self._persona_file is None:
            return
        self._persona_last_stat = self._persona_stat()
        if self._persona_snapshot is None and self._persona_last_stat is not None:
            try:
                parsed = json.loads(self._persona_file.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    self._persona_snapshot = parsed
            except Exception:
                self._persona_snapshot = {}
        elif self._persona_snapshot is None:
            self._persona_snapshot = {}
        try:
            self.conn.add_close_listener(self._persona_stop.set)
        except Exception:
            pass
        try:
            self.server.on_shutdown(self._signal_persona_stop)
            self.server.after_shutdown(self._join_persona_watcher)
        except Exception:
            pass
        thread = threading.Thread(
            target=self._watch_persona_loop,
            name="invpw-persona-watch",
            daemon=True,
        )
        self._persona_thread = thread
        thread.start()

    def _signal_persona_stop(self) -> None:
        stop = getattr(self, "_persona_stop", None)
        if stop is not None:
            stop.set()

    def _join_persona_watcher(self, timeout: float = 5.0) -> None:
        self._signal_persona_stop()
        thread = getattr(self, "_persona_thread", None)
        self._persona_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _stop_persona_watcher(self) -> None:
        self._join_persona_watcher()

    def _watch_persona_loop(self) -> None:
        while not self._persona_stop.is_set() and not self._closing and not self.disposed:
            if self._persona_stop.wait(0.15):
                return
            if self._closing or self.disposed:
                return
            sig = self._persona_stat()
            if sig is None or sig == self._persona_last_stat:
                continue
            try:
                self._reload_persona_file()
            except Exception as exc:  # noqa: BLE001
                self._persona_last_error = str(exc)
            else:
                if self._persona_last_read_parsed:
                    self._persona_last_stat = sig

    @staticmethod
    def _ctx_has_explicit(ctx: Any, field: str) -> bool:
        val = getattr(ctx, f"_explicit_{field}", None)
        return bool(val) if val is not None else False

    def _reload_persona_file(self) -> Any:
        """Read, validate, and atomically apply an updated persona JSON file."""
        if self._persona_file is None or self._closing or self.disposed:
            return None
        with self._persona_lock:
            self._persona_last_read_parsed = False
            try:
                raw = self._persona_file.read_bytes()
            except OSError as exc:
                self._persona_last_error = str(exc)
                warnings.warn(
                    "invisible_playwright: could not read live persona file %s: %s"
                    % (self._persona_file, exc),
                    RuntimeWarning,
                    stacklevel=2,
                )
                return None
            if not raw.strip():
                self._persona_last_error = "empty persona file"
                return None
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._persona_last_error = str(exc)
                warnings.warn(
                    "invisible_playwright: ignoring invalid live persona update: %s" % exc,
                    RuntimeWarning,
                    stacklevel=2,
                )
                return None
            self._persona_last_read_parsed = True
            current = self._persona_snapshot if self._persona_snapshot is not None else {}
            try:
                patch = validate_live_persona_update(current, parsed)
            except ValueError as exc:
                self._persona_last_error = str(exc)
                warnings.warn(
                    "invisible_playwright: ignoring invalid live persona update: %s" % exc,
                    RuntimeWarning,
                    stacklevel=2,
                )
                return None
            if not patch.changed_fields:
                self._persona_last_error = None
                self._persona_snapshot = dict(patch.snapshot)
                return patch
            if patch.juggler_payload:
                if self.browser_name == "chromium" and hasattr(
                    self.conn, "set_context_explicit_overrides"
                ):
                    for ctx in list(self.contexts):
                        if getattr(ctx, "is_closing_or_closed", getattr(ctx, "disposed", False)):
                            continue
                        self.conn.set_context_explicit_overrides(
                            ctx.context_id,
                            timezone=self._ctx_has_explicit(ctx, "timezone"),
                            locale=self._ctx_has_explicit(ctx, "locale"),
                            geolocation=self._ctx_has_explicit(ctx, "geolocation"),
                        )
                try:
                    self.conn.send(
                        "Browser.applyLivePersona",
                        patch.juggler_payload,
                        timeout=10.0,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._persona_last_error = str(exc)
                    if not (self._closing or self.disposed or self._persona_stop.is_set()):
                        warnings.warn(
                            "invisible_playwright: engine rejected live persona update: %s" % exc,
                            RuntimeWarning,
                            stacklevel=2,
                        )
                    return None
            if patch.keyboard_layout is not None:
                self.layout = patch.keyboard_layout
                for ctx in list(self.contexts):
                    with self._targets_lock:
                        pages = list(ctx.pages)
                    for page in pages:
                        kb = getattr(page, "keyboard", None)
                        if kb is not None and hasattr(kb, "set_layout"):
                            try:
                                kb.set_layout(patch.keyboard_layout)
                            except Exception:
                                pass
            for ctx in list(self.contexts):
                if getattr(ctx, "is_closing_or_closed", getattr(ctx, "disposed", False)):
                    continue
                opts = getattr(ctx, "options", None)
                opts_dict = opts if isinstance(opts, dict) else None
                if patch.timezone is not None and not self._ctx_has_explicit(ctx, "timezone"):
                    if self.browser_name != "chromium" and getattr(
                        ctx, "_sent_timezone_override", False
                    ):
                        try:
                            self.conn.send(
                                "Browser.setTimezoneOverride",
                                _address(ctx.context_id, {"timezoneId": patch.timezone}),
                                timeout=10.0,
                            )
                        except Exception:
                            pass
                    if opts_dict is not None:
                        opts_dict["timezoneId"] = patch.timezone
                if patch.locale is not None and not self._ctx_has_explicit(ctx, "locale"):
                    if self.browser_name != "chromium" and getattr(
                        ctx, "_sent_locale_override", False
                    ):
                        try:
                            self.conn.send(
                                "Browser.setLocaleOverride",
                                _address(ctx.context_id, {"locale": patch.locale}),
                                timeout=10.0,
                            )
                        except Exception:
                            pass
                    primary_tag = patch.locale.split(",")[0].strip()
                    if primary_tag and opts_dict is not None:
                        opts_dict["locale"] = primary_tag
                if patch.has_geolocation and not self._ctx_has_explicit(ctx, "geolocation"):
                    geo_copy = dict(patch.geolocation) if patch.geolocation is not None else None
                    if self.browser_name != "chromium" and getattr(
                        ctx, "_sent_geolocation_override", False
                    ):
                        try:
                            self.conn.send(
                                "Browser.setGeolocationOverride",
                                _address(ctx.context_id, {"geolocation": geo_copy}),
                                timeout=10.0,
                            )
                            ctx._sent_geolocation_override = geo_copy is not None
                        except Exception:
                            pass
                    if opts_dict is not None:
                        opts_dict["geolocation"] = geo_copy
            self._persona_snapshot = dict(patch.snapshot)
            self._persona_last_error = None
            callback = self._persona_on_change
        if callback is not None:
            try:
                callback(patch)
            except Exception:
                pass
        return patch

    def released(self) -> None:
        self._stop_persona_watcher()

    @property
    def thread_starter(self) -> "ThreadStarterLease":
        """What starts threads on behalf of the engine's reader: the connection's one starter (`Server.thread_starter`), while this browser lives."""
        return self._starter

    def require_interception(self, what: str) -> None:
        """Refuse a route this browser cannot honour, instead of ignoring it.

        ⛔ FAIL CLOSED. A route is often a guard - "abort every POST" - and a
        guard that is accepted and never runs is worse than none: the caller
        believes it is protected. The check is Firefox's own:
        `HttpBaseChannel::ShouldIntercept` returns false before asking any
        intercept controller while the pref is off.
        """
        if not self.service_workers_enabled:
            raise ProtocolException(
                "%s cannot intercept anything in this browser: it was launched "
                "with dom.serviceWorkers.enabled=false, and Firefox only offers "
                "a request to the interception hook while that pref is true, "
                "so every request would go out unseen. Drop the pref: routes "
                "work with service workers enabled" % what)

    def actions_for_page(self, session: str, lifecycle, injected,
                         number: int) -> Actions:
        """The hands of a new page: the session's seed and motion budget, and
        the page's number in the session, which goes into the nonce of every
        act it performs. The number is the page's own (`PageDispatcher.
        number`); nothing here counts pages."""
        return Actions(self.conn, session, lifecycle, injected,
                       acts=PageActs(number),
                       session_seed=self.session_seed,
                       motion_budget_s=self.motion_budget_s,
                       layout=self.layout)

    @contextlib.contextmanager
    def _asking(self, context_id: Optional[str]):
        """One `Browser.newPage` request in flight for `context_id`, for the
        span of the block. The block calls the yielded function with the
        target the engine answered and the number the client gave; leaving
        the block without it (the request failed) still ends the request, so
        an adoption waiting on it learns it was not this one."""
        with self._pages_ready:
            pending_internal = getattr(self, "_pending_internal_contexts", None)
            while pending_internal and pending_internal.get(context_id):
                if self._is_context_closing_or_closed(context_id):
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                self._pages_ready.wait(0.2)
            self._unanswered[context_id] = self._unanswered.get(context_id, 0) + 1
        answer: List = []
        try:
            yield lambda target_id, number: answer.append((target_id, number))
        finally:
            with self._targets_lock:
                left = self._unanswered.get(context_id, 1) - 1
                if left:
                    self._unanswered[context_id] = left
                else:
                    self._unanswered.pop(context_id, None)
                for target_id, number in answer:
                    self._answered_numbers[target_id] = number
                self._pages_ready.notify_all()

    def _number_of_requested(self, target_id: str,
                             browser_context_id: Optional[str],
                             timeout: float) -> Tuple[int, bool]:
        """The number of a target that attached while a `newPage` of its
        context was unanswered: returns `(number, is_requested)` so a stray
        popup arriving alongside an in-flight `newPage` is never mistaken for
        the requested page."""
        deadline = time.monotonic() + timeout
        with self._pages_ready:
            while True:
                number = self._answered_numbers.pop(target_id, None)
                if number is not None:
                    return number, True
                if self._is_context_closing_or_closed(browser_context_id):
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                if not self._unanswered.get(browser_context_id):
                    self._strays += 1
                    return popup_number(None, self._strays), False
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ProtocolException(
                        "target %s attached while a newPage was in flight, "
                        "and no answer named it in %.0fs" % (target_id, timeout))
                self._pages_ready.wait(left)

    def _is_context_closing_or_closed(self, browser_context_id: Optional[str]) -> bool:
        if getattr(self, "_closing", False) or self.disposed:
            return True
        return self._context_for_popup(browser_context_id) is None

    def _route_browser_event(self, method: str, params: Dict, session) -> None:
        if session and method in _Adoption.TRACED:
            with self._targets_lock:
                for adoption in self._adoptions.values():
                    if adoption.session == session:
                        adoption.note(method.split(".", 1)[1])
                        break
        if method == "Browser.attachedToTarget":
            info = params.get("targetInfo") or {}
            attached_sid = params.get("sessionId")
            if attached_sid:
                with self._buffer_lock:
                    self._forgotten_sessions.pop(attached_sid, None)
            with self._sessions_ready:
                self._sessions[info.get("targetId")] = attached_sid
                self._sessions_ready.notify_all()
            # ⛔ EVERY page target is adopted, not just requested ones. This
            # listener runs on the connection's reader thread, so it only
            # CLAIMS the target here; the building happens on a daemon thread
            # (`PageDispatcher` blocks waiting for its main frame, and the
            # reader must never block).
            # `type` is required by the protocol (`Protocol.js`: an enum of one,
            # "page"); a targetInfo without it is not a page to adopt.
            if info.get("type") == "page" and info.get("targetId"):
                self._spawn_adoption(info.get("targetId"),
                                     params.get("sessionId"),
                                     info.get("browserContextId"),
                                     info.get("openerId"))
        elif method == "Browser.downloadCreated":
            self._on_download_created(params)
        elif method == "Browser.downloadFinished":
            self._on_download_finished(params)
        elif method == "Browser.detachedFromTarget":
            self._handle_detach(params.get("targetId"),
                                params.get("sessionId"))
        if session:
            with self._buffer_lock:
                if session not in self._live and session not in self._forgotten_sessions:
                    held = self._buffered.setdefault(session, [])
                    if len(held) < self.BUFFER_CAP:
                        held.append((method, params))

    @contextlib.contextmanager
    def events_gate(self):
        """Hold the delivery of the events of every session: the engine's reader waits (at most `GATE_WAIT_S`) at its next event of a
        session. For a short step that waits for no event and no reply: a page subscribes its readers and is handed the events it missed."""
        got = self._events_gate.acquire(timeout=self.PAGE_GATE_WAIT_S)
        if not got:
            # the reader is stuck inside a handler: the page is built all the same (the old, unordered way), and it is said
            warnings.warn("invisible_playwright: the engine's events were held for more than %.0f s by a handler; a page is built without "
                          "the gate of the events (its replay may be overtaken by a live event)" % self.PAGE_GATE_WAIT_S,
                          RuntimeWarning, stacklevel=3)
        try:
            yield
        finally:
            if got:
                self._events_gate.release()

    def replay(self, session: str, deliver) -> int:
        """Hand a new consumer the events of its session that it missed.

        ⛔ DELIVERED IN ORDER AND EXACTLY ONCE. The buffer is dropped as it is
        replayed, under the same lock that fills it, so an event arriving
        during the replay is either in the list or goes to the live path -
        never both, which would announce a frame twice, and never neither,
        which is the bug this exists for.
        """
        with self._buffer_lock:
            self._live.add(session)
            held = self._buffered.pop(session, None) or []
        for method, params in held:
            deliver(method, params, session)
        return len(held)

    def forget(self, session: str) -> None:
        """Stop holding events for a session nobody is going to read."""
        with self._buffer_lock:
            self._buffered.pop(session, None)
            self._live.discard(session)
            self._forgotten_sessions.pop(session, None)
            self._forgotten_sessions[session] = None
            while len(self._forgotten_sessions) > self.FORGOTTEN_CAP:
                self._forgotten_sessions.popitem(last=False)

    def session_for(self, target_id: str, timeout: float,
                    context: Optional["BrowserContextDispatcher"] = None) -> str:
        """⛔ The session arrives as an EVENT, not in the reply to `newPage`.
        Polling the dict without waiting on the condition is a race that passes
        on a fast machine and fails on a loaded one."""
        import time
        deadline = time.monotonic() + timeout
        with self._sessions_ready:
            while target_id not in self._sessions:
                if ((context is not None and context.is_closing_or_closed)
                        or getattr(self, "_closing", False)
                        or self.disposed):
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ProtocolException(
                        "no session was attached for target %s in %.0fs"
                        % (target_id, timeout))
                self._sessions_ready.wait(left)
            return self._sessions[target_id]

    # ── popup adoption: window.open / target=_blank become real Pages ─────────
    def _spawn_adoption(self, target_id: str, session_id: Optional[str],
                        browser_context_id: Optional[str],
                        opener_id: Optional[str]) -> None:
        """Claim a fresh engine target and build its page off the reader thread.

        ⛔ AND DECIDE HOW IT IS NUMBERED HERE, ON THE READER THREAD, because
        this is the only place that sees the targets in the engine's order;
        each adoption then builds on a thread of its own, in no order at all.
        A target with a known opener is that opener's next popup; one that
        some `newPage` answer named, or may still name, takes the number that
        request carried (`_number_of_requested`); anything else is a page the
        site opened with no opener we know, the session's next stray. The
        popups' numbers live in a space of their own (`_behaviour.
        popup_number`), so a popup landing between two `new_page()` calls
        does not shift the second one's number.
        """
        drop_spontaneous = False
        close_leaked_sid: Optional[str] = None
        is_internal_target = False
        with self._targets_lock:
            if not self._adopt_enabled:
                return
            internal_targets = getattr(self, "_internal_targets", None)
            if internal_targets is not None and target_id in internal_targets:
                is_internal_target = True
                need_close = getattr(self, "_internal_targets_need_close", None)
                if need_close is not None and target_id in need_close and session_id:
                    close_leaked_sid = session_id
            else:
                if target_id in self._page_targets or target_id in self._adoptions:
                    return
                opener = self._page_targets.get(opener_id) if opener_id else None
                pending_internal = getattr(self, "_pending_internal_contexts", None)
                maybe_internal = (
                    opener is None
                    and bool(pending_internal and pending_internal.get(browser_context_id))
                )
                maybe_requested = (
                    opener is None
                    and (target_id in self._answered_numbers
                         or bool(self._unanswered.get(browser_context_id)))
                )
                if (
                    not maybe_requested
                    and not maybe_internal
                    and self._context_for_popup(browser_context_id) is None
                ):
                    drop_spontaneous = True
                else:
                    self._adoptions[target_id] = _Adoption(target_id, opener, browser_context_id, session_id)
                    if opener is not None:
                        opener.popups_opened += 1
                        number: Optional[int] = popup_number(opener.number,
                                                             opener.popups_opened)
                    elif maybe_requested or maybe_internal:
                        number = None
                    else:
                        self._strays += 1
                        number = popup_number(None, self._strays)
        if is_internal_target:
            if close_leaked_sid is not None:
                self._starter.start(
                    target=self._close_leaked_internal_target,
                    args=(target_id, close_leaked_sid),
                    name="invpw-close-scratch-%s" % target_id[:8],
                )
            return
        if drop_spontaneous:
            with self._sessions_ready:
                if session_id is None or self._sessions.get(target_id) == session_id:
                    self._sessions.pop(target_id, None)
            if session_id:
                self.forget(session_id)
            return
        self._starter.start(
            target=self._adopt_target,
            args=(target_id, session_id, browser_context_id, opener, number),
            name="invpw-adopt-%s" % target_id[:8])

    # ── the states of an adoption: the ONLY places a record changes state. Each is one method so that a test can stop the adoption thread
    #    between any two of them and deliver an event of the engine there.
    def _enter_building(self, adoption: "_Adoption", requested: bool) -> None:
        with self._targets_lock:
            adoption.requested = requested
            adoption.state = "building"
            adoption.note("building")

    def _enter_waiting(self, adoption: "_Adoption", page: "PageDispatcher") -> bool:
        """The page is built and is registered as waiting for its ready. Returns whether the engine took the target away meanwhile - the
        detach that came before this line found no page to tell, and a wait now would be for ever."""
        with self._targets_lock:
            adoption.page = page
            adoption.state = "waiting"
            adoption.note("waiting" + (" (gone while building)" if page.gone_while_building else ""))
            return (adoption.gone or page.gone_while_building
                    or getattr(page, "_announced_closed", False)
                    or getattr(page, "disposed", False))

    def _enter_announced(self, adoption: "_Adoption", page: "PageDispatcher", context: "BrowserContextDispatcher") -> Tuple[bool, bool, List]:
        """The client is told of the page, and the page is registered. Returns `(announced, gone, pending)`."""
        close_lock = getattr(page, "_close_lock", None)
        cm = close_lock if close_lock is not None else contextlib.nullcontext()
        with cm:
            with self._targets_lock:
                if (context.is_closing_or_closed
                        or getattr(page, "_announced_closed", False)
                        or getattr(page, "disposed", False)):
                    adoption.note("dropped: closed before announce")
                    self._dropped.append((adoption.target_id, adoption.trace_text()))
                    self._adoptions.pop(adoption.target_id, None)
                    self._remember_opener(adoption)
                    pending = self._take_downloads(adoption)
                    if adoption.requested:
                        self._adopt_errors[adoption.target_id] = juggler.TargetClosedError(
                            "Target page, context or browser has been closed")
                    self._pages_ready.notify_all()
                    return False, True, pending
                context.pages.append(page)
            page.announce(context, replay=not adoption.requested)
            with self._targets_lock:
                adoption.state = "announced"
                adoption.note("announced" + (" (gone)" if adoption.gone else ""))
                gone = adoption.gone
                self._adoptions.pop(adoption.target_id, None)
                pending = self._take_downloads(adoption)
                self._page_targets[adoption.target_id] = page
                self._pages_ready.notify_all()
        return True, gone, pending

    def _drop_spontaneous(
        self,
        adoption: Optional["_Adoption"],
        target_id: str,
        session_id: Optional[str],
        page: Optional["PageDispatcher"] = None,
        reason: str = "dropped: its context closed",
    ) -> None:
        if page is not None:
            try:
                page.announce_closed()
            except Exception:
                pass
        with self._targets_lock:
            if adoption is not None:
                adoption.note(reason)
                trace = adoption.trace_text()
            else:
                trace = reason
            self._dropped.append((target_id, trace))
            self._adoptions.pop(target_id, None)
            self._remember_opener(adoption)
            pending = self._take_downloads(adoption)
            self._pages_ready.notify_all()
        with self._sessions_ready:
            if session_id is None or self._sessions.get(target_id) == session_id:
                self._sessions.pop(target_id, None)
        if session_id:
            try:
                self.forget(session_id)
            except Exception:
                pass
        self._say_downloads(pending)

    def _remember_opener(self, adoption: Optional["_Adoption"]) -> None:
        """Under `_targets_lock`, in the step that removes the record of a target that is NOT announced."""
        if adoption is not None and adoption.opener is not None and not adoption.gone:
            self._gone_openers[adoption.target_id] = adoption.opener
            while len(self._gone_openers) > 16:
                self._gone_openers.popitem(last=False)

    @staticmethod
    def _take_downloads(adoption: Optional["_Adoption"]) -> List:
        """The downloads that waited for the tab to be announced, taken IN THE SAME STEP (under `_targets_lock`) as the removal of the record: a
        download that arrives after that step finds no record and is said at once, one that arrived before is in this list - none can fall
        between the two and be queued for nobody."""
        if adoption is None:
            return []
        pending, adoption.downloads = adoption.downloads, []
        return pending

    @staticmethod
    def _say_downloads(pending: List) -> None:
        """Say them on the opener, in order (never lost: also when the tab is dropped or its adoption fails)."""
        for origin, payload in pending:
            try:
                origin.emit("download", payload)
            except Exception:
                pass

    def _adopt_target(self, target_id: str, session_id: Optional[str],
                      browser_context_id: Optional[str],
                      opener: Optional[PageDispatcher],
                      number: Optional[int]) -> None:
        """Build the `PageDispatcher` for one engine target, then announce it, along the states of its `_Adoption`.

        A popup goes through EXACTLY the same construction as a `newPage`
        page - lifecycle, injected script, buffered-event replay, cursor acts -
        so it behaves like any other page and carries no observable marker of
        how it was opened. Stealth is preserved by doing nothing special.

        ⛔ A PAGE A CALLER ASKED FOR (`Browser.newPage`) WAITS AT MOST 20 s FOR ITS Page.ready, AND FAILS LOUDLY; A POPUP WAITS AS LONG AS
        THE ENGINE TAKES, AND SAYS NOTHING. That is Playwright's own: its popup is reported on Page.ready and not before, with no limit - a
        destination that answers 204 or never answers gives no `page` event at all (measured, stock Playwright 1.62 and its Firefox: none in
        30 s), one that answers after 25 s gives it at 25 s. The wait ends when the target goes away or its context closes.
        """
        with self._targets_lock:
            adoption = self._adoptions.get(target_id)
        if number is None:
            internal_cv = getattr(self, "_internal_new_page_cv", self._pages_ready)
            pending_internal = getattr(self, "_pending_internal_contexts", None)
            internal_targets = getattr(self, "_internal_targets", None)
            deadline = time.monotonic() + 35.0
            with internal_cv:
                while (
                    pending_internal
                    and pending_internal.get(browser_context_id)
                    and (internal_targets is None or target_id not in internal_targets)
                    and not getattr(adoption, "internal", False)
                    and not getattr(self, "_closing", False)
                    and not self.disposed
                ):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    internal_cv.wait(min(0.2, left))
                if (
                    adoption is None
                    or getattr(adoption, "internal", False)
                    or (internal_targets is not None and target_id in internal_targets)
                    or self._adoptions.get(target_id) is not adoption
                ):
                    if self._adoptions.get(target_id) is adoption:
                        self._adoptions.pop(target_id, None)
                    return
        page = None
        context = None
        session = session_id
        requested = number is None
        try:
            self._enter_building(adoption, requested)
            if number is None:
                number, requested = self._number_of_requested(
                    target_id, browser_context_id, timeout=60.0)
                if adoption is not None:
                    with self._targets_lock:
                        adoption.requested = requested
            context = self._context_for_popup(browser_context_id)
            if context is None:
                if requested:
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                self._drop_spontaneous(adoption, target_id, session,
                                       reason="dropped: its context closed")
                return
            session = session or self.session_for(
                target_id, timeout=20.0, context=context)
            if context.is_closing_or_closed:
                if requested:
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                self._drop_spontaneous(adoption, target_id, session,
                                       reason="dropped: its context closed")
                return
            page = PageDispatcher(self.server, context, session, target_id,
                                  number, opener=opener, is_gone=lambda: adoption.gone)
            gone = self._enter_waiting(adoption, page)
            try:
                if not gone:
                    page.wait_until_ready(timeout=20.0 if requested else None)
            except TimeoutError as late:
                raise TimeoutError("%s [%s]" % (late, adoption.trace_text())) from None
            except juggler.TargetClosedError:
                # Gone before it was ready (a download's empty tab, a popup the site closed at once): announced and closed right
                # after, as Playwright's is.
                gone = True
            if requested and (gone or context.is_closing_or_closed or getattr(page, "disposed", False)):
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed")
            if not requested and context.is_closing_or_closed:
                # Its context closed while it waited for a ready that never came: it was never announced and is not now.
                self._drop_spontaneous(adoption, target_id, session, page=page,
                                       reason="dropped: its context closed")
                return
            # ⛔ THE EVENTS THAT COME WITH THE READY ARE APPLIED FIRST. The engine says Page.ready and, in the same turn, the commit of
            # the document that made the page ready: announced between the two, the page tells its client `about:blank` (3 of 4 popups
            # to a slow destination, measured) where Playwright's says the destination. A round trip to the engine comes back after
            # everything it sent before it.
            page.settle_events()
            # ⛔ `page` BEFORE the registration, on purpose: the client always sees the page before its close, never a close for a page it
            # has not met.
            announced, gone_at_announce, pending = self._enter_announced(adoption, page, context)
            self._say_downloads(pending)
            if not announced:
                try:
                    page.announce_closed()
                except Exception:
                    pass
                with self._sessions_ready:
                    if session is None or self._sessions.get(target_id) == session:
                        self._sessions.pop(target_id, None)
                if session:
                    try:
                        self.forget(session)
                    except Exception:
                        pass
                return
            if gone_at_announce:
                page.announce_closed()
        except juggler.TargetClosedError as closed_err:
            if not requested:
                self._drop_spontaneous(adoption, target_id, session, page=page,
                                       reason="dropped: target or context closed")
                return
            if page is not None:
                try:
                    page.announce_closed()
                except Exception:
                    pass
            with self._targets_lock:
                trace = adoption.trace_text() if adoption is not None else "no record of the target"
                self._dropped.append((target_id, trace))
                self._adoptions.pop(target_id, None)
                self._remember_opener(adoption)
                pending = self._take_downloads(adoption)
                self._adopt_errors[target_id] = closed_err
                while len(self._adopt_errors) > 64:
                    self._adopt_errors.pop(next(iter(self._adopt_errors)))
                self._pages_ready.notify_all()
            with self._sessions_ready:
                if session is None or self._sessions.get(target_id) == session:
                    self._sessions.pop(target_id, None)
            if session:
                try:
                    self.forget(session)
                except Exception:
                    pass
            self._say_downloads(pending)
        except Exception as failure:
            if (not requested and _target_is_gone(failure)
                    and (context is None or context.is_closing_or_closed
                         or getattr(self, "_closing", False) or self.disposed)):
                self._drop_spontaneous(adoption, target_id, session, page=page,
                                       reason="dropped: target or context closed")
                return
            if page is not None:
                # Built and never announced (not ready in time): its listeners and its object on the client go.
                try:
                    page.announce_closed()
                except Exception:
                    pass
            with self._targets_lock:
                trace = adoption.trace_text() if adoption is not None else "no record of the target"
                self._dropped.append((target_id, trace))
                self._adoptions.pop(target_id, None)
                self._remember_opener(adoption)
                pending = self._take_downloads(adoption)
                failure = _with_trace(failure, trace)
                self._adopt_errors[target_id] = failure
                while len(self._adopt_errors) > 64:
                    self._adopt_errors.pop(next(iter(self._adopt_errors)))
                # ⛔ LOUD, before the waiter is woken: a failed adoption that
                # only lives in `handler_errors` is found by nobody. The warn
                # precedes the notify so that whoever the waiter wakes (it
                # re-raises this failure) has necessarily already been told.
                try:
                    warnings.warn(
                        "invisible_playwright: adoption of target %s failed: %s"
                        % (target_id, failure), RuntimeWarning, stacklevel=2)
                except Exception:
                    pass
                self._pages_ready.notify_all()
            self._say_downloads(pending)
            with self._sessions_ready:
                if session is None or self._sessions.get(target_id) == session:
                    self._sessions.pop(target_id, None)
            try:
                if session:
                    self.forget(session)
            except Exception:
                pass
            try:
                if len(self.conn.handler_errors) < 32:
                    self.conn.handler_errors.append(
                        "Browser.attachedToTarget: adoption of target %s "
                        "failed: %s" % (target_id, failure))
            except Exception:
                pass

    def _context_for_popup(self, browser_context_id: Optional[str]
                           ) -> Optional["BrowserContextDispatcher"]:
        """The context an engine target belongs to. The DEFAULT context (a
        persistent launch) is addressed by ABSENCE - `context_id None` - which
        is also what the event omits, so the two Nones meet here. Returns None
        when unknown, closing, or disposed."""
        for context in list(self.contexts):
            if (context.context_id == browser_context_id
                    and not getattr(context, "is_closing_or_closed", context.disposed)):
                return context
        return None

    def _wait_for_page(self, target_id: str, timeout: float,
                       context: Optional["BrowserContextDispatcher"] = None) -> PageDispatcher:
        """The `newPage` half of the single creation path: the adoption thread
        owns the build, this only waits for it (or re-raises its failure)."""
        deadline = time.monotonic() + timeout
        with self._pages_ready:
            while True:
                failure = self._adopt_errors.pop(target_id, None)
                if failure is not None:
                    raise failure
                page = self._page_targets.get(target_id)
                if page is not None:
                    if (getattr(page, "disposed", False)
                            or (context is not None and context.is_closing_or_closed)):
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed")
                    return page
                if ((context is not None and context.is_closing_or_closed)
                        or getattr(self, "_closing", False)
                        or self.disposed):
                    raise juggler.TargetClosedError(
                        "Target page, context or browser has been closed")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ProtocolException(
                        "no page was attached for target %s in %.0fs: the "
                        "engine answered Browser.newPage but never emitted "
                        "Browser.attachedToTarget for it" % (target_id, timeout))
                self._pages_ready.wait(left)

    def end_waits_of(self, context: "BrowserContextDispatcher") -> None:
        """A context is closing: every target of it still on its way to the client is taken away (`gone`, in whichever state it is) and
        the pages that already wait for a Page.ready that never came stop waiting."""
        with self._targets_lock:
            waiting = []
            for a in self._adoptions.values():
                if a.context_id == context.context_id:
                    a.gone = True
                    if a.state == "waiting" and a.page is not None:
                        waiting.append(a.page)
            self._pages_ready.notify_all()
        with self._sessions_ready:
            self._sessions_ready.notify_all()
        for page in waiting:
            try:
                page.lifecycle.detach()
            except Exception:
                pass

    def _fail_session_pending(self, session_id: Optional[str]) -> None:
        if not session_id:
            return
        fn = getattr(self.conn, "fail_session_pending", None)
        if callable(fn):
            fn(session_id)

    def _handle_detach(self, target_id: Optional[str],
                       session_id: Optional[str]) -> None:
        """The engine reports a target gone: an engine-side close (or a popup that died before it finished attaching). Never blocks the
        reader.

        A target still on its way to the client (attached, building or waiting for its ready) only gets `gone` set on its record, and a
        page that is already waiting is told: its wait ends. The adoption thread does the rest, in whichever state it is - there is no
        state in which this event is lost."""
        if not target_id:
            return
        waiting = None
        is_internal = False
        with self._targets_lock:
            internal_targets = getattr(self, "_internal_targets", None)
            need_close = getattr(self, "_internal_targets_need_close", None)
            if need_close is not None:
                need_close.discard(target_id)
            if internal_targets is not None and target_id in internal_targets:
                internal_targets.discard(target_id)
                is_internal = True
            if not is_internal:
                # The target is gone: nothing comes from it any more, so the opener kept for its downloads goes too.
                self._gone_openers.pop(target_id, None)
                adoption = self._adoptions.get(target_id)
                if adoption is not None:
                    adoption.gone = True
                    adoption.note("detach seen in state " + adoption.state)
                    if adoption.state == "waiting":
                        waiting = adoption.page
                page = self._page_targets.get(target_id)
            else:
                adoption = None
                page = None
        if is_internal:
            with self._sessions_ready:
                if session_id is None or self._sessions.get(target_id) == session_id:
                    old_sid = self._sessions.pop(target_id, None)
                else:
                    old_sid = None
            fail_sid = session_id or old_sid
            if fail_sid:
                self.forget(fail_sid)
                self._fail_session_pending(fail_sid)
            return
        if adoption is not None:
            if waiting is not None:
                # Built and waiting for its Page.ready: the wait ends now (TargetClosedError) and the adoption announces the page closed.
                waiting.lifecycle.detach()
            self._fail_session_pending(session_id or (waiting.session if waiting is not None else None))
            return
        if page is None:
            # A target that never became a page: only its buffered events
            # and its session entry are left to drop.
            with self._sessions_ready:
                old_sid = self._sessions.pop(target_id, None)
            fail_sid = session_id or old_sid
            if fail_sid:
                self.forget(fail_sid)
                self._fail_session_pending(fail_sid)
            return
        try:
            page.announce_closed()
        except Exception:
            pass
        self._fail_session_pending(session_id or page.session)

    def _page_over(self, page: PageDispatcher) -> None:
        """Forget a page everywhere this browser keeps it.

        ⛔ CALLED FROM ONE PLACE, `PageDispatcher.announce_closed`, and that
        is the point. A page ends four ways - `page.close()`, `context.close()`,
        the engine's detach, and a detach that beat its own adoption - and each
        of them used to repeat this bookkeeping next to its call to
        `announce_closed`, so a fifth way would have had to remember both. The
        once-guard there already knows when a page is over; the registries
        hang off it like the listeners do.
        """
        with self._targets_lock:
            if self._page_targets.get(page.target_id) is page:
                del self._page_targets[page.target_id]
            try:
                page.context.pages.remove(page)
            except ValueError:
                pass
        with self._sessions_ready:
            if self._sessions.get(page.target_id) == page.session:
                del self._sessions[page.target_id]
        self.forget(page.session)

    def _with_scratch_page(
        self,
        context_id: Optional[str],
        fn: Callable[[Lifecycle, InjectedScript, str], Any],
    ) -> Any:
        """Run `fn(lifecycle, injected, frame_id)` on a hidden internal page in
        `context_id` whose intercepted requests are answered locally with an
        empty 200 OK HTML document (offline & HTTPS safe, zero client events)."""
        # Fail closed when Firefox cannot intercept requests (dom.serviceWorkers.enabled=false):
        # never open an unintercepted scratch page that would leak real network traffic.
        self.require_interception("storage_state() closed-origin localStorage access")
        if getattr(self, "_closing", False) or self.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        ctx = self._context_for_popup(context_id)
        scratch_lock = getattr(ctx, "_scratch_lock", None) if ctx is not None else None
        scratch_cm = scratch_lock if scratch_lock is not None else contextlib.nullcontext()
        with scratch_cm:
            return self._run_with_scratch_page_locked(context_id, ctx, fn)

    def _close_leaked_internal_target(self, target_id: str, session_id: str) -> None:
        closed_ok = False
        try:
            self.conn.send(
                "Page.close",
                {"runBeforeUnload": False},
                session=session_id,
                timeout=10.0,
            )
            closed_ok = True
        except Exception:
            pass
        if closed_ok:
            with self._targets_lock:
                self._internal_targets.discard(target_id)
                self._internal_targets_need_close.discard(target_id)
            with self._sessions_ready:
                if self._sessions.get(target_id) == session_id:
                    self._sessions.pop(target_id, None)
            try:
                self.forget(session_id)
            except Exception:
                pass

    def _run_with_scratch_page_locked(
        self,
        context_id: Optional[str],
        ctx: Optional["BrowserContextDispatcher"],
        fn: Callable[[Lifecycle, InjectedScript, str], Any],
    ) -> Any:
        if getattr(self, "_closing", False) or self.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed"
            )
        suppressed_init_scripts = False
        temporarily_online = False
        if ctx is not None:
            init_lock = getattr(ctx, "_init_scripts_lock", None)
            init_cm = init_lock if init_lock is not None else contextlib.nullcontext()
            with init_cm:
                if getattr(ctx, "_init_scripts", None):
                    ctx._init_scripts_suppressed = getattr(ctx, "_init_scripts_suppressed", 0) + 1
                    suppressed_init_scripts = True
                    self.conn.send(
                        "Browser.setInitScripts",
                        _address(context_id, {"scripts": []}),
                        timeout=20.0,
                    )
            off_lock = getattr(ctx, "_offline_lock", None)
            off_cm = off_lock if off_lock is not None else contextlib.nullcontext()
            with off_cm:
                if getattr(ctx, "_offline", False):
                    self.conn.send(
                        "Browser.setOnlineOverride",
                        _address(context_id, {"override": None}),
                        timeout=20.0,
                    )
                    temporarily_online = True
        target_id: Optional[str] = None
        session: Optional[str] = None
        lifecycle: Optional[Lifecycle] = None
        injected: Optional[InjectedScript] = None
        listener_added = False
        closed_ok = False
        try:
            with self._internal_new_page_cv:
                while self._unanswered.get(context_id):
                    if getattr(self, "_closing", False) or self.disposed:
                        raise juggler.TargetClosedError(
                            "Target page, context or browser has been closed"
                        )
                    self._internal_new_page_cv.wait(0.2)
                self._pending_internal_contexts[context_id] = (
                    self._pending_internal_contexts.get(context_id, 0) + 1
                )
            try:
                result = self.conn.send(
                    "Browser.newPage", _address(context_id, {}), timeout=30.0
                )
                target_id = result["targetId"]
            finally:
                with self._targets_lock:
                    if target_id is not None:
                        self._internal_targets.add(target_id)
                        ad = self._adoptions.pop(target_id, None)
                        if ad is not None:
                            ad.internal = True  # type: ignore[attr-defined]
                    left = self._pending_internal_contexts.get(context_id, 1) - 1
                    if left > 0:
                        self._pending_internal_contexts[context_id] = left
                    else:
                        self._pending_internal_contexts.pop(context_id, None)
                    self._internal_new_page_cv.notify_all()

            def _on_scratch_event(method: str, params: Dict, ev_session: Any) -> None:
                if ev_session != session:
                    return
                if method == "Network.requestWillBeSent" and params.get("isIntercepted"):
                    rid = params.get("requestId")
                    if rid:
                        self.conn.post(
                            "Network.fulfillInterceptedRequest",
                            {
                                "requestId": rid,
                                "status": 200,
                                "statusText": "OK",
                                "headers": [{"name": "content-type", "value": "text/html"}],
                                "base64body": "",
                            },
                            session=session,
                        )

            session = self.session_for(target_id, timeout=20.0)
            with self.events_gate():
                lifecycle = Lifecycle(self.conn, session)
                injected = InjectedScript(self.conn, session)
                self.conn.add_listener(_on_scratch_event)
                listener_added = True
                self.replay(session, self.conn.dispatch_event)
            injected.install()
            frame_id = lifecycle.wait_for_main_frame(timeout=20.0)
            lifecycle.wait_for_page_ready(timeout=20.0)
            self.conn.send(
                "Network.setRequestInterception",
                {"enabled": True},
                session=session,
                timeout=20.0,
            )
            return fn(lifecycle, injected, frame_id)
        finally:
            if listener_added:
                try:
                    self.conn.remove_listener(_on_scratch_event)
                except Exception:
                    pass
            if lifecycle is not None:
                try:
                    lifecycle.detach()
                except Exception:
                    pass
            if injected is not None:
                try:
                    injected.detach()
                except Exception:
                    pass
            if session is not None:
                try:
                    self.conn.send(
                        "Page.close",
                        {"runBeforeUnload": False},
                        session=session,
                        timeout=10.0,
                    )
                    closed_ok = True
                except Exception:
                    pass
            if target_id is not None:
                if closed_ok:
                    with self._targets_lock:
                        self._internal_targets.discard(target_id)
                        self._internal_targets_need_close.discard(target_id)
                    with self._sessions_ready:
                        if session is None or self._sessions.get(target_id) == session:
                            self._sessions.pop(target_id, None)
                else:
                    # Page.close could not run (e.g. session_for failed): keep target_id
                    # marked internal so a late attach never adopts it as a stray page,
                    # and close it as soon as a session exists.
                    late_sid: Optional[str] = None
                    with self._targets_lock:
                        self._internal_targets.add(target_id)
                        self._internal_targets_need_close.add(target_id)
                    with self._sessions_ready:
                        late_sid = self._sessions.get(target_id)
                    if late_sid and late_sid != session:
                        self._close_leaked_internal_target(target_id, late_sid)
            if session is not None and closed_ok:
                try:
                    self.forget(session)
                except Exception:
                    pass
            if temporarily_online and ctx is not None:
                off_lock = getattr(ctx, "_offline_lock", None)
                off_cm = off_lock if off_lock is not None else contextlib.nullcontext()
                with off_cm:
                    if getattr(ctx, "_offline", False) and not ctx.is_closing_or_closed and not self.disposed:
                        try:
                            self.conn.send(
                                "Browser.setOnlineOverride",
                                _address(context_id, {"override": "offline"}),
                                timeout=20.0,
                            )
                        except Exception:
                            pass
            if suppressed_init_scripts and ctx is not None:
                init_lock = getattr(ctx, "_init_scripts_lock", None)
                init_cm = init_lock if init_lock is not None else contextlib.nullcontext()
                with init_cm:
                    ctx._init_scripts_suppressed = max(
                        0, getattr(ctx, "_init_scripts_suppressed", 1) - 1
                    )
                    if (
                        ctx._init_scripts_suppressed == 0
                        and not ctx.is_closing_or_closed
                        and not self.disposed
                    ):
                        try:
                            self.conn.send(
                                "Browser.setInitScripts",
                                _address(
                                    context_id,
                                    {
                                        "scripts": [
                                            {"script": s}
                                            for s in getattr(ctx, "_init_scripts", ())
                                        ]
                                    },
                                ),
                                timeout=20.0,
                            )
                        except Exception:
                            pass

    def _eval_local_storage(
        self,
        injected: Any,
        frame_id: str,
        expression: str,
        *,
        timeout: float = 20.0,
        repeatable: bool = False,
    ) -> Any:
        """Evaluate a `localStorage` expression in the safest world for the engine.

        On Chromium, the isolated `UTILITY_WORLD` shares DOM `localStorage` with
        the main world without exposing calls to main-world `Storage.prototype`
        hooks. On Firefox, the utility world runs under Gecko's
        `ExpandedPrincipal` which throws `SecurityError` on `window.localStorage`,
        so Firefox must stay in `CALLER_WORLD` (`evaluate_in_caller`).
        """
        if self.browser_name == "chromium":
            eval_util = getattr(injected, "evaluate_in_utility", None)
            if callable(eval_util):
                return eval_util(frame_id, expression, timeout=timeout)
            eval_plain = getattr(injected, "evaluate", None)
            if callable(eval_plain):
                return eval_plain(frame_id, expression, timeout=timeout)
        try:
            return injected.evaluate_in_caller(
                frame_id, expression, timeout=timeout, repeatable=repeatable
            )
        except TypeError:
            return injected.evaluate_in_caller(
                frame_id, expression, timeout=timeout
            )

    def _eval_scratch_origin(
        self,
        lifecycle: Lifecycle,
        injected: InjectedScript,
        frame_id: str,
        origin: str,
        expression: str,
        *,
        timeout: float = 30.0,
    ) -> Any:
        """Navigate the scratch page to `origin + "/"` and evaluate `expression`
        once the execution context for `origin` is active (retrying across
        cross-process `ContextDestroyed` or pre-navigation stale contexts)."""
        deadline = time.monotonic() + timeout
        lifecycle.goto(
            origin + "/__pw_storage_state__",
            frame_id=frame_id,
            until="domcontentloaded",
            timeout=timeout,
        )
        cv = getattr(injected, "_contexts_changed", None)
        while True:
            rem = max(0.5, deadline - time.monotonic())
            raw = self._eval_local_storage(
                injected, frame_id, expression, timeout=rem, repeatable=True
            )
            if raw != "__WRONG_ORIGIN__":
                return raw
            left = deadline - time.monotonic()
            if left <= 0:
                raise ProtocolException(
                    f"scratch page did not reach origin {origin!r} within {timeout:.0f}s"
                )
            if cv is not None:
                with cv:
                    cv.wait(min(0.05, left))
            else:
                time.sleep(min(0.02, left))

    def _restore_storage_state_origins(
        self,
        context_id: Optional[str],
        origin_items: List[Tuple[str, List[Tuple[str, str]]]],
    ) -> None:
        if not origin_items:
            return

        def _write_all(
            lifecycle: Lifecycle, injected: InjectedScript, frame_id: str
        ) -> None:
            for origin, items in origin_items:
                self._eval_scratch_origin(
                    lifecycle,
                    injected,
                    frame_id,
                    origin,
                    _write_local_storage_js(items, expected_origin=origin),
                    timeout=30.0,
                )

        self._with_scratch_page(context_id, _write_all)

    #: Context options that are ENGINE state, with the Juggler command and the
    #: field name each one travels in.
    #:
    #: ⛔ RECEIVING AN OPTION IS NOT APPLYING IT. These arrived in `params`,
    #: were stored on the dispatcher, and were handed back to the client in the
    #: initializer - so everything looked wired, and the client believed the
    #: context had them. Nothing ever reached the browser. The measurable
    #: consequence is a session that declares `timezone_id="America/New_York"`
    #: and whose pages report the host's zone, which is the
    #: `timezone_mismatch` signal this project exists to avoid, produced by the
    #: automation rather than by the proxy.
    #:
    #: ⛔ AND THE TIMEZONE IS NOT A DUPLICATE OF THE PREF. It looks like one -
    #: the profile already carries a zone - and the wrapper's own comment says
    #: why it is not: `juggler.timezone.override` goes through
    #: `JS::SetTimeZoneOverride`, which on Windows ICU silently falls back to
    #: the host zone for no-DST IANA names (America/Phoenix, Pacific/Honolulu).
    #: The per-realm path here works for every zone, which is why the wrapper
    #: passes it, and why dropping it would be a silent regression on exactly
    #: the zones nobody tests.
    ENGINE_OPTIONS = (
        ("locale", "Browser.setLocaleOverride", "locale"),
        # ⛔ KEPT, after being measured twice and nearly dropped once. Sending
        # it made every page creation time out, and the first reading was that
        # the command was the problem: the profile already carries the zone -
        # `build_launch_plan` writes `juggler.timezone.override` and calls it
        # the sole source - and a page with NO override reported
        # America/Phoenix and Pacific/Honolulu correctly, the two no-DST zones
        # whose breakage is the recorded reason the wrapper passes this option
        # at all. So the case for deleting it looked complete.
        #
        # ⛔ IT WAS THE WRONG CULPRIT. Driven by hand at the protocol level the
        # same command answers and the page announces its frame in 0.7 s. What
        # it actually did was shift the timing enough to lose a race this
        # server already had - see the event buffer in `BrowserDispatcher`.
        # Deleting it would have "fixed" the symptom, left the race for the
        # next unlucky machine, and quietly dropped a documented Playwright
        # option: a caller asking ONE context for a different zone would have
        # been ignored. That is not a smaller promise than the engine's, it is
        # a broken one.
        ("timezoneId", "Browser.setTimezoneOverride", "timezoneId"),
        ("colorScheme", "Browser.setColorScheme", "colorScheme"),
        ("reducedMotion", "Browser.setReducedMotion", "reducedMotion"),
        ("forcedColors", "Browser.setForcedColors", "forcedColors"),
        ("contrast", "Browser.setContrast", "contrast"),
        ("userAgent", "Browser.setUserAgentOverride", "userAgent"),
    )

    def op_new_context(self, params: Dict) -> Any:
        if getattr(self, "_closing", False) or self.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        params = dict(params)
        explicit_meta = params.pop("_invpw_explicit_overrides", None)
        # ⛔ NO BOUND OF ITS OWN, on this or on any option below, for the
        # reason `op_new_page` gives (#321): Playwright's newContext carries no
        # timeout, and the first context of a session is created in the same
        # seconds after the launch when a loaded host answers slowest. Every
        # reply still ends: the engine answers, or the pipe closes and the
        # connection raises TargetClosedError at once.
        result = self.conn.send("Browser.createBrowserContext",
                                {"removeOnDetach": True}, timeout=None)
        context_id = result["browserContextId"]
        try:
            self._apply_context_options(context_id, params)
        except BaseException:
            self.conn.send("Browser.removeBrowserContext",
                           {"browserContextId": context_id}, timeout=None)
            raise
        context = BrowserContextDispatcher(self.server, self, params,
                                           context_id)
        self._record_context_override_flags(context, params, explicit_meta)
        if context.disposed:
            try:
                self.conn.send("Browser.removeBrowserContext",
                               {"browserContextId": context_id}, timeout=None)
            except Exception:
                pass
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        self.contexts.append(context)
        self.emit("context", {"context": context.channel})
        return {"context": context.channel}

    def _record_context_override_flags(
        self,
        context: "BrowserContextDispatcher",
        params: Dict[str, Any],
        explicit_meta: Any = None,
    ) -> None:
        context._sent_timezone_override = bool(params.get("timezoneId"))
        context._sent_locale_override = bool(params.get("locale"))
        context._sent_geolocation_override = bool(params.get("geolocation"))
        if isinstance(explicit_meta, dict):
            context._explicit_timezone = bool(explicit_meta.get("timezone", False))
            context._explicit_locale = bool(explicit_meta.get("locale", False))
            context._explicit_geolocation = bool(explicit_meta.get("geolocation", False))
            context._inherits_session_timezone = not context._explicit_timezone
            context._inherits_session_locale = not context._explicit_locale
            context._inherits_session_geolocation = not context._explicit_geolocation
            if self.browser_name == "chromium" and hasattr(
                self.conn, "set_context_explicit_overrides"
            ):
                self.conn.set_context_explicit_overrides(
                    context.context_id,
                    timezone=context._explicit_timezone,
                    locale=context._explicit_locale,
                    geolocation=context._explicit_geolocation,
                )

    def _apply_context_options(self, context_id: Optional[str], params: Dict) -> None:
        """Push the options the caller asked for into the engine.

        ⛔ BEFORE THE FIRST PAGE EXISTS, and that ordering is the whole point:
        these are defaults a new page INHERITS, so applying them after
        `newPage` would leave the first page - the only one most sessions ever
        open - without them.

        ⛔ AND `no-preference` IS SENT, NOT SKIPPED. It looks like an "unset"
        value and it is not: the client omits the field entirely when the
        caller said nothing, so the string only ever arrives because somebody
        asked for it by name. Treating it as absent would mean a context that
        explicitly asks to express no preference silently keeps whatever the
        profile declared - the one case where the caller was most explicit.
        """
        # `service_workers="block"` is the ENGINE's switch for this context
        # (`Browser.setServiceWorkersBlocked`, firefox-37). Playwright's own
        # server honours it with an init script that replaces
        # `navigator.serviceWorker.register` by a page function whose source
        # reads "blocked by Playwright", which any page can read back; the
        # engine-wide `dom.serviceWorkers.enabled=false` switches off request
        # interception with it. The engine blocks the worker's script load,
        # removes the context's saved registrations before replying, and keeps
        # every page request in front of `route()`.
        #
        # ⛔ NO PROBE OF THE ENGINE. The package pins one engine through the
        # core's seal, and that engine has the command; a build without it is
        # an engine mismatch, refused at launch, not a case to detect here by
        # reading the text of an error.
        storage_state = params.get("storageState")
        if isinstance(storage_state, dict):
            _validate_storage_state(storage_state)
        if _context_has_no_viewport(params):
            if params.get("deviceScaleFactor"):
                raise ProtocolException(
                    '"deviceScaleFactor" option is not supported with null "viewport"'
                )
            if params.get("isMobile"):
                raise ProtocolException(
                    '"isMobile" option is not supported with null "viewport"'
                )
        rec_video = params.get("recordVideo")
        if isinstance(rec_video, dict) and rec_video.get("fps") is not None:
            fps = rec_video["fps"]
            if (
                not isinstance(fps, (int, float))
                or isinstance(fps, bool)
                or fps <= 0
            ):
                raise ProtocolException(
                    f'"recordVideo.fps" must be a positive number, got {fps}'
                )
        if params.get("selectorEngines"):
            raise ProtocolException(
                "selectors.register() / custom selectorEngines are not supported by "
                "invisible-playwright: custom selector engines are fixed when the "
                "injected script is built"
            )
        screen_param = params.get("screen")
        if screen_param is not None:
            try:
                req_sw, req_sh = validate_viewport_dict(screen_param)
            except ValueError as exc:
                raise ProtocolException(
                    "invalid context screen option: %s" % exc
                ) from exc
            declared_scr = getattr(self, "declared_screen", None)
            if declared_scr is not None and (req_sw, req_sh) != declared_scr:
                raise ProtocolException(
                    "context screen %dx%d does not match the browser's declared "
                    "persona screen %dx%d: screen dimensions are fixed at launch"
                    % (req_sw, req_sh, declared_scr[0], declared_scr[1])
                )
        if params.get("serviceWorkers") == "block":
            self._context_send("Browser.setServiceWorkersBlocked", {
                "browserContextId": context_id, "blocked": True})
        for name, command, field in self.ENGINE_OPTIONS:
            value = params.get(name)
            if value in (None, ""):
                continue
            # ⛔ "no-override" IS NOT A SCHEME, A MOTION OR A COLOUR MODE. The Go
            # client (and `new_context(color_scheme=None)` in the Python one)
            # sends it for a context that asks for nothing, and Playwright's own
            # server reads it as "no override". Passing it on made the engine
            # refuse the whole context (`Expected <root>.colorScheme to be one
            # of [dark, light, no-preference]`). Nothing is sent: the context
            # keeps the persona's declaration (`ui.systemUsesDarkTheme`), which
            # is what a context with no override is for. An explicit "dark",
            # "light" or "no-preference" still goes out, as before.
            if name in NO_OVERRIDE_OPTIONS and value == NO_OVERRIDE:
                continue
            if name == "locale":
                # ⛔ THE ENGINE TAKES A LANGUAGE LIST, NOT A TAG. The context's
                # locale becomes the BrowsingContext's LanguageOverride, which
                # is what navigator.languages is split from and what the
                # Accept-Language header is prepared from - the same field the
                # launch locale seeds with `juggler.locale.override`, the full
                # list invisible_core writes to `intl.accept_languages`. Sent
                # as the bare tag, a context asking for "de-DE" would report
                # navigator.languages == ["de-DE"], where a German Firefox
                # reports de-DE, de, en-US, en; and the default context, which
                # gets the launch locale through these same defaults, would
                # drop from the four-entry list the profile declared to one.
                # The list is the core's decision for that tag, and nothing
                # here derives it: `SessionLocale.of` applies the same table the
                # launch decision did, so the default context, which carries
                # that decision's primary, gets back the list the profile
                # declared. It refuses "auto": that is decided once, at launch,
                # from the egress, and this side does not know the proxy.
                if not (isinstance(value, str) and "," in value):
                    value = SessionLocale.of(value).accept_languages
            if name == "timezoneId":
                try:
                    value = validate_windows_timezone(value)
                except ValueError as exc:
                    raise ProtocolException(str(exc)) from exc
            self._context_send(command,
                           {"browserContextId": context_id, field: value})
        # ⛔ The rest of the option set, each one a lever that was arriving
        # and going nowhere. They are grouped here rather than spread through
        # the dispatcher because they share one property: the client sends them
        # ONCE, as context options, and never again - so a place that forgets
        # one is a feature that silently does not exist rather than one that
        # fails.
        # Dispatch ignoreHTTPSErrors BEFORE setContextProxy so that when
        # Firefox's TRRService::MaybeWarmStealthDoHConnections() immediately
        # warms DoH for the new userContextId, certificate overrides are
        # already active on that context.
        if params.get("ignoreHTTPSErrors"):
            self._context_send("Browser.setIgnoreHTTPSErrors",
                           {"browserContextId": context_id,
                            "ignoreHTTPSErrors": True})
        # A context may carry its OWN proxy, and Playwright documents it as
        # overriding the browser-level one. Same refusal as the launch path:
        # a context whose proxy cannot be expressed must not come back usable.
        if params.get("proxy"):
            try:
                proxy_dict, cbn, p80 = _proxy_dict_and_caps(params["proxy"])
                if self.browser_name == "chromium":
                    proxy = parse_proxy(proxy_dict).as_engine_command()
                else:
                    # ⛔ MEASURED BEFORE IT IS SENT. The proxy's UDP exit (does its UDP leave from the address of its TCP?)
                    # travels in this very command, as `udp`, and without it the engine drops the UDP of every SOCKS5
                    # proxy. The core discovers the TCP exit through the proxy and measures the UDP beside it, once per
                    # proxy (cached by endpoint, a hash of the credentials and the servers), from the STUN servers the
                    # SESSION was launched with: this is the ONE place a context's proxy is applied, for the sync and
                    # async clients and for a remote one alike. A `udp` key in what the caller wrote is not read. The core WAITS for
                    # the final verdict before it returns, and this browser's cache keeps it: only the first context given an
                    # endpoint pays the wait.
                    proxy = context_proxy_command(
                        proxy_dict,
                        self.udp_stun_servers,
                        self.udp_exit_cache,
                        connect_by_name=cbn,
                        port80_connect=p80,
                    )
            except ValueError as exc:
                raise ProtocolException(
                    "new_context(proxy=...) cannot be applied: %s" % exc)
            self._context_send("Browser.setContextProxy",
                           dict(proxy, browserContextId=context_id))
        headers = params.get("extraHTTPHeaders")
        if headers:
            self._context_send("Browser.setExtraHTTPHeaders",
                           {"browserContextId": context_id,
                            "headers": headers})
        geolocation = params.get("geolocation")
        if geolocation:
            _validate_geolocation(geolocation)
            self._context_send("Browser.setGeolocationOverride",
                           {"browserContextId": context_id,
                            "geolocation": geolocation})
        credentials = params.get("httpCredentials")
        if credentials:
            normalized_creds = _engine_http_credentials(
                credentials, browser_name=self.browser_name)
            if normalized_creds is not None:
                self._context_send("Browser.setHTTPCredentials",
                               {"browserContextId": context_id,
                                "credentials": normalized_creds})
        if params.get("bypassCSP"):
            self._context_send("Browser.setBypassCSP",
                           {"browserContextId": context_id,
                            "bypassCSP": True})
        if params.get("hasTouch"):
            if getattr(self, "declared_max_touch_points", None) == 0:
                raise ProtocolException(
                    "new_context(has_touch=True) is not allowed on a persona with "
                    "max_touch_points == 0: pin hardware.max_touch_points > 0 at launch "
                    "if you need a touchscreen persona"
                )
            self._context_send("Browser.setTouchOverride",
                           {"browserContextId": context_id,
                            "hasTouch": True})
        permissions = params.get("permissions")
        if permissions:
            # ⛔ `"*"` is the wildcard Juggler tests for by name
            # (`origin === '*' || page._url.startsWith(origin)` in
            # `TargetRegistry.js`). An empty string would ALSO match every url
            # through the `startsWith` half, which is exactly the kind of
            # accident that works until somebody tightens that condition.
            self._context_send("Browser.grantPermissions",
                           {"browserContextId": context_id, "origin": "*",
                            "permissions": _engine_permissions(
                                permissions, browser_name=self.browser_name)})
        viewport = None if _context_has_no_viewport(params) else params.get("viewport")
        if (
            viewport is None
            and not _context_has_no_viewport(params)
            and (params.get("deviceScaleFactor") or params.get("isMobile"))
        ):
            fallback_fn = getattr(self, "default_viewport_fallback", None)
            viewport = (
                fallback_fn()
                if callable(fallback_fn)
                else {"width": 1280, "height": 720}
            )
        if viewport:
            self._validate_viewport(viewport)
            # ⛔ `screen` is a SEPARATE option from `viewport` and rides in
            # the same command. Without it the page reports a screen the size
            # of its own window, which no real desktop has ever done and which
            # this project spends a pref on getting right.
            wanted: Dict[str, Any] = {"viewportSize": {
                "width": viewport["width"], "height": viewport["height"]}}
            # ⛔ ONE BIT: the size is the core's declaration for the main window, not the user's. The engine pins a tab to it either way;
            # a popup that names no size is pinned only to a size the user chose, as upstream does.
            if _viewport_is_declared(viewport):
                wanted["isDeclaredDefault"] = True
            screen = params.get("screen")
            if screen:
                wanted["screenSize"] = {"width": screen["width"],
                                        "height": screen["height"]}
            if params.get("deviceScaleFactor"):
                wanted["deviceScaleFactor"] = params["deviceScaleFactor"]
            if params.get("isMobile"):
                wanted["isMobile"] = True
            self._context_send("Browser.setDefaultViewport",
                           {"browserContextId": context_id,
                            "viewport": wanted})

        # ⛔ DOWNLOADS ARE OPT-IN IN THE ENGINE: Juggler intercepts one only
        # when the context has download options, so without this command a
        # click on a download link saved nothing, raised no `download` event
        # and left a `goto` to a file waiting for a navigation that never ends.
        # Upstream sets them at context creation (ffBrowser.ts): `accept` (the
        # default) saves to the browser's directory, `deny` cancels.
        self._context_send("Browser.setDownloadOptions", {
            "browserContextId": context_id,
            "downloadOptions": {
                "behavior": ("cancel" if params.get("acceptDownloads") == "deny"
                             else "saveToDisk"),
                "downloadsDir": self._downloads_dir(context_id)}})
        if isinstance(storage_state, dict):
            cookies = _prepare_cookies_for_engine(
                storage_state.get("cookies") or [],
                browser_name=self.browser_name,
            )
            if cookies:
                self._context_send(
                    "Browser.setCookies",
                    {"browserContextId": context_id, "cookies": cookies},
                )
            origin_items = _normalize_storage_origins(storage_state.get("origins"))
            if origin_items:
                self._restore_storage_state_origins(context_id, origin_items)
        if params.get("offline"):
            self._context_send("Browser.setOnlineOverride",
                           {"browserContextId": context_id,
                            "override": "offline"})
        # ⛔ Inverted on purpose: Playwright says `javaScriptEnabled=False`,
        # Juggler says `javaScriptDisabled=True`. Passing one straight into the
        # other would turn scripting OFF for every default context, which is
        # the kind of inversion that looks like the site being broken.
        if params.get("javaScriptEnabled") is False:
            self._context_send("Browser.setJavaScriptDisabled",
                           {"browserContextId": context_id,
                            "javaScriptDisabled": True})

    def _downloads_dir(self, context_id: Optional[str]) -> str:
        """The directory this context's downloads land in, under one root that
        is the session's own and goes with it (as the profile's temp does)."""
        root = self._downloads_root
        if root is None:
            import shutil
            root = self._downloads_root = tempfile.mkdtemp(prefix="invpw-downloads-")
            self.server.after_reapers(
                lambda: shutil.rmtree(root, ignore_errors=True))
        path = os.path.join(root, context_id or "default")
        os.makedirs(path, exist_ok=True)
        return path

    def _on_download_created(self, params: Dict) -> None:
        context = next(
            (c for c in list(self.contexts)
             if c.context_id == params.get("browserContextId")
             and not getattr(c, "is_closing_or_closed", getattr(c, "disposed", False))),
            None,
        )
        target = params.get("pageTargetId")
        with self._targets_lock:
            announced = self._page_targets.get(target)
            adoption = self._adoptions.get(target)
            # The page whose frame the download came from: announced, or built and waiting for its Page.ready.
            page = announced or (adoption.page if adoption is not None else None)
            # ⛔ THE PAGE THE DOWNLOAD IS REPORTED ON. A download that starts in a new tab (a `target=_blank` link or a `window.open` to a
            # `Content-Disposition: attachment`) comes from a tab the client has not been told of: the tab waits for a Page.ready that never
            # comes and is closed by the engine at once. Playwright reports it on the OPENER in that case (ffBrowser._onDownloadCreated:
            # "if it's a new window download, report it on the pop-up's opener"); looking only among the announced pages, as this did,
            # lost the download altogether.
            origin = announced or (adoption.opener if adoption is not None else self._gone_openers.get(target))
        # Popped BEFORE the context check: a download of a context that is gone leaves no artifact to finish, and its
        # early entry would stay in the dict for the life of the browser.
        early = self._finished_early.pop(params["uuid"], _NOT_FINISHED_EARLY)
        if early is _NOT_FINISHED_EARLY:
            self._download_contexts[params["uuid"]] = params.get("browserContextId")
        if context is None:
            return
        directory = self._downloads_dir(params.get("browserContextId"))
        artifact = ArtifactDispatcher(self.server, context, params["uuid"],
                                      os.path.join(directory, params["uuid"]))
        if getattr(artifact, "disposed", False):
            return
        self._artifacts[params["uuid"]] = artifact
        if page is not None or origin is not None:
            # ⛔ THE ENGINE ENDS A NAVIGATION THAT BECAME A DOWNLOAD WITH NO
            # EVENT AT ALL (no navigationCommitted, no navigationAborted), so
            # a `goto` or a click waiting on it waited out its timeout.
            # Upstream's server ends it here, on the download announcement
            # (ffBrowser.ts: frameAbortedNavigation(frameId, 'Download is
            # starting')); the lifecycle is fed the same abort. A frame whose
            # current navigation already committed is left alone: the
            # download came from a click or a script, not from a load.
            frame = page.lifecycle.frame(params.get("frameId")) if page is not None else None
            if (frame is not None and frame.navigation
                    and frame.navigation not in frame.aborted
                    and not any(c[1] == frame.navigation
                                for c in frame._commits)):
                page.lifecycle._on_event("Page.navigationAborted", {
                    "frameId": frame.id, "navigationId": frame.navigation,
                    "errorText": "Download is starting"})
            if origin is not None and not getattr(origin, "disposed", False):
                payload = {"url": params.get("url") or "",
                           "suggestedFilename": params.get("suggestedFileName") or "",
                           "artifact": artifact.channel}
                deferred = False
                with self._targets_lock:
                    # ⛔ AFTER THE `page` EVENT OF THE TAB, NOT BEFORE IT. The download of a tab that is not announced yet is said on its
                    # opener, and the tab is announced a few milliseconds after the engine says the download (the adoption thread announces
                    # it when the tab goes away): said at once, the client got the download first and the popup after, the order the
                    # other way round from Playwright's, and a client that reads the popup the moment the download arrives found none
                    # on a loaded machine.
                    if announced is None and adoption is not None and self._adoptions.get(target) is adoption:
                        adoption.downloads.append((origin, payload))
                        deferred = True
                if not deferred:
                    origin.emit("download", payload)
        if early is not _NOT_FINISHED_EARLY:
            artifact.report_finished(early)

    def _on_download_finished(self, params: Dict) -> None:
        uuid = params.get("uuid")
        error = params.get("error") or ("canceled" if params.get("canceled") else None)
        announced = uuid in self._download_contexts
        self._download_contexts.pop(uuid, None)
        artifact = self._artifacts.get(uuid)
        if artifact is not None:
            artifact.report_finished(error)
        elif not announced:
            # Not announced yet: kept for its announcement. ⛔ BOUNDED: the engine says a download's creation before its
            # end on one connection, so an entry can only wait for the handling of the event before it; one whose
            # announcement never comes (a uuid the engine never announced) is dropped once newer ones push it out,
            # instead of staying for the life of the browser.
            self._finished_early[uuid] = error
            while len(self._finished_early) > _EARLY_FINISHES_KEPT:
                self._finished_early.pop(next(iter(self._finished_early)))
        # else: announced, and its artifact is gone (its context was already closed, or the client released it):
        # nobody can read this finish, so nothing is kept.

    def _forget_downloads_of(self, context_id: Optional[str]) -> None:
        """The end of a context: the downloads it announced and that never finished are forgotten with it."""
        for uuid in [u for u, c in self._download_contexts.items() if c == context_id]:
            self._download_contexts.pop(uuid, None)

    def _context_send(self, command: str, params: Dict) -> Any:
        """A `Browser.*` command about one context. The literal dicts above
        carry `browserContextId` with the id, or with None for the default
        context; `_address` turns None into the absence Juggler reads.

        Without a bound of its own, as `op_new_context` says: until 0.34.0 each
        option had 10 s, shorter than anything the caller of newContext
        waits."""
        return self.conn.send(command,
                              _address(params.get("browserContextId"), params),
                              timeout=None)

    def op_default_context(self, params: Dict) -> Any:
        """The context whose state IS the profile's: userContextId 0, the one
        `launchPersistentContext` promises.

        ⛔ UNTIL 0.12.0 THE PERSISTENT PATH HANDED BACK `op_new_context`, AND A
        `profile_dir=` KEPT NOTHING. `Browser.createBrowserContext` makes a
        container, a fresh userContextId, and Juggler's `destroy()` calls
        `ContextualIdentityService.remove` on it, which deletes the container's
        cookies and storage together with the identity. Every cookie and every
        localStorage entry a session wrote lived in a container that died with
        the session: `cookies.sqlite` in the profile stayed at zero rows, and
        the second session of the same profile started logged out. Measured
        2026-09-05 against the published 0.12.0, cookies and localStorage both,
        while the docs promised "logging in once instead of every run".

        Upstream's persistent context is the DEFAULT one, addressed by omitting
        `browserContextId`. That is what this returns, with the same options
        applied the same way.
        """
        if getattr(self, "_closing", False) or self.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        params = dict(params)
        explicit_meta = params.pop("_invpw_explicit_overrides", None)
        self._apply_context_options(None, params)
        context = BrowserContextDispatcher(self.server, self, params, None)
        self._record_context_override_flags(context, params, explicit_meta)
        if context.disposed:
            raise juggler.TargetClosedError(
                "Target page, context or browser has been closed")
        self.contexts.append(context)
        self.emit("context", {"context": context.channel})
        return {"context": context.channel}

    def op_new_page(self, params: Dict) -> Any:
        params = dict(params)
        number = params.pop("pageNumber", None)
        context = self.op_new_context(params)
        guid = context["context"]["guid"]
        return self.server.object(guid).op_new_page({"pageNumber": number})

    def op_close(self, params: Dict) -> Any:
        if params.get("reason"):
            self._close_reason = str(params["reason"])
        with self._close_lock:
            if self.disposed:
                return None
            self._closing = True
            self._signal_persona_stop()
            for ctx in list(self.contexts):
                ctx._closing = True
                try:
                    self.end_waits_of(ctx)
                except Exception:
                    pass
            with self._targets_lock:
                waiting = []
                for a in self._adoptions.values():
                    a.gone = True
                    if a.state == "waiting" and a.page is not None:
                        waiting.append(a.page)
                self._pages_ready.notify_all()
            with self._sessions_ready:
                self._sessions_ready.notify_all()
            for page in waiting:
                try:
                    page.lifecycle.detach()
                except Exception:
                    pass
            try:
                self.conn.remove_listener(self._route_browser_event)
            except Exception:
                pass
            try:
                self._starter.stop()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass
            self._join_persona_watcher()
            # ⛔ STRICT EVENT ORDER: every page of every context emits "close"
            # before its context emits "close", and every context emits "close"
            # before the browser emits "close" (client "disconnected").
            for ctx in list(self.contexts):
                while True:
                    with self._targets_lock:
                        pages = list(ctx.pages)
                    if not pages:
                        break
                    for page in pages:
                        try:
                            page.announce_closed()
                        except Exception:
                            pass
                    with self._targets_lock:
                        if list(ctx.pages) == pages:
                            ctx.pages.clear()
                            break
                try:
                    ctx.emit_and_dispose("close")
                except Exception:
                    pass
                closed_ev = getattr(ctx, "_closed_event", None)
                if closed_ev is not None:
                    closed_ev.set()
            self.emit_and_dispose("close")
            return None

    def op_kill_for_tests(self, params: Dict) -> Any:
        proc = getattr(self.conn, "process", None) or getattr(self.conn, "_process", None)
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        return self.op_close({})


class BrowserTypeDispatcher(Dispatcher):
    TYPE = "BrowserType"
    #: The class `launch` builds; None means `BrowserDispatcher`. A subclass
    #: names its own: `remote.py` serves ONE browser to many clients, and its
    #: `close` must not end the browser.
    browser_class: Any = None
    METHODS = {"launch": "op_launch",
        "launchPersistentContext": "op_launch_persistent",
               }

    def __init__(self, server, executable_path: str = "") -> None:
        super().__init__(server, None,
                         {"executablePath": executable_path,
                          "name": "firefox"})

    def op_launch_persistent(self, params: Dict) -> Any:
        """A browser whose profile SURVIVES the session, plus its context.

        ⛔ THE PROFILE IS THE CALLER'S AND IS NOT WIPED. `launch()` makes a
        throwaway directory; here the caller names one they intend to reuse, so
        writing `user.js` into it on every launch is correct - the prefs must be
        re-applied - but deleting anything in it is not.

        ⛔ BOTH COME BACK, AND THE LINE THAT USED TO BE HERE SAID OTHERWISE.
        It read "the CONTEXT comes back, NOT the browser ... `_browser_type.py`
        reads `context` from the answer". The client reads BOTH: `result
        ["browser"]` first, to attach it to the browser type, and then
        `result["context"]`. Returning only the context raised `KeyError:
        'browser'` on every `profile_dir=` session - measured 2026-08-30
        against the published 0.8.0, so it shipped.

        It is this project's most repeated defect, in its purest form: the
        assertion was written against the COMMENT rather than against the code
        it describes, and no test opened a persistent context to find out.
        """
        directory = params.get("userDataDir")
        if not directory:
            raise ProtocolException(
                "launch_persistent_context() needs a userDataDir: without one "
                "it is just launch(), and the profile it is supposed to keep "
                "would be a temporary directory")
        try:
            validate_profile_dir(directory)
        except ValueError as exc:
            raise ProtocolException(
                "launch_persistent_context() invalid userDataDir: %s" % exc
            ) from exc
        browser_channel = self.op_launch(dict(params, userDataDir=directory))
        browser = self.server.object(browser_channel["browser"]["guid"])
        try:
            context = browser.op_default_context(params)["context"]
            ctx_obj = self.server.object(context["guid"])
            ctx_obj.op_new_page({"pageNumber": 0})
        except BaseException:
            browser.op_close({})
            raise
        return {"browser": browser_channel["browser"],
                "context": context}

    def op_launch(self, params: Dict) -> Any:
        executable = params.get("executablePath")
        if not executable:
            raise ProtocolException(
                "launch needs an executablePath: invisible_playwright pins its "
                "own engine and never downloads one at launch time")
        for raw_arg in params.get("args") or ():
            low_arg = str(raw_arg).lower()
            if (
                low_arg in ("--user-data-dir", "-profile", "--profile")
                or low_arg.startswith(("--user-data-dir=", "-profile=", "--profile="))
            ):
                raise ProtocolException(
                    "Pass user_data_dir parameter to 'browser_type.launch_persistent_context' "
                    "instead of specifying '--user-data-dir' argument"
                )
        raw_proxy = params.get("proxy")
        if (
            isinstance(raw_proxy, dict)
            and str(raw_proxy.get("server") or "").strip().lower()
            in ("per-context", "http://per-context")
        ):
            params = dict(params, proxy=None)
        # ⛔ A NAMED ENVIRONMENT IS THE WHOLE ENVIRONMENT; NAMING NOTHING MEANS
        # INHERIT. Two facts, one per half, and each was learned the hard way.
        #
        # Naming nothing: a bare `pw.firefox.launch()` names no variables (the
        # client sends no `env`, or an empty list). Taking that literally once
        # meant launching Firefox with an environment of exactly nothing: no
        # `SYSTEMROOT`, no `PATH`, no `TEMP`. The browser starts, the protocol
        # works, `about:blank` and `data:` URLs load - and every HTTP
        # navigation comes back `Page.navigationAborted` with
        # `NS_ERROR_OUT_OF_MEMORY`, an error that names neither the cause nor
        # the environment. Invisible to everything on the product path, which
        # always names a full environment; it surfaced the first time a gate
        # ran on this transport with a bare launch.
        #
        # Naming something: until 0.25.1 the named variables were ADDED onto
        # this process's environment, so a variable the caller had REMOVED
        # came back from `os.environ`. `_session.build_env` composes the full
        # environment and drops what the session's hidden surface names with
        # `None` (the Wayland variables an Xvfb session must not carry); with
        # the merge, the hidden Firefox was born with `WAYLAND_DISPLAY` anyway
        # (measured 2026-09-21, 0.25.0 from the index, `/proc/<pid>/environ`).
        # Only `GDK_BACKEND=x11` kept it off the real desktop. The driver's
        # semantics are the same as this: a given `env` is the environment the
        # browser gets, not a patch on top of the driver's own.
        # ⛔ WHO MAKES THE PROFILE TAKES IT AWAY - AND ONLY THAT ONE. The
        # caller's `userDataDir` is theirs and survives the session by
        # definition; a directory we invented is ours and must not. The
        # browser's temporary directory is always ours. Both are
        # `SessionFiles`, the core's one account of a session's directories,
        # whose `remove()` ends the browser's children first (B223, B267).
        #
        # ⛔ REGISTERED THE MOMENT THEY EXIST, and after the hooks, not as one:
        # a launch that fails, or a proxy the engine refuses, returns through a
        # raise, and until B223 the removal was registered only after both, so
        # those sessions kept their profile. `after_shutdown` runs once
        # `conn.close` has waited for the browser to exit.
        launch_prefs, session_env = session_for_launch(
            params.get("firefoxUserPrefs") or {},
            executable,
            params.get("proxy"),
            timezone=params.get("timezoneId") or "",
            locale=params.get("locale") or "auto",
            ignore_https_errors=bool(params.get("ignoreHTTPSErrors")),
        )
        # Read BEFORE `take_session_motion` takes it out: it never reaches the profile.
        udp_stun_servers = session_udp_stun_servers(launch_prefs)
        udp_exit = session_udp_exit(launch_prefs)
        persona_file, persona_snapshot = session_persona_config(launch_prefs)
        environment = _launch_environment(params.get("env"))
        named = {e["name"] for e in params.get("env") or []}
        environment.update({k: v for k, v in session_env.items() if k not in named})
        files = SessionFiles(params.get("userDataDir"), environment)
        # ⛔ WITH A CORE THAT GIVES THE LAUNCH A REAPER the removal is handed to it once `conn.close` has returned (see
        # `_reaped`); without one it runs here, after the hooks, as before.
        session_token = getattr(getattr(files, "token", None), "value", "")
        removal = SessionRemoval(files.remove, session_token)
        self.server.note_session_token(session_token)
        self.server.after_shutdown(removal.after_shutdown)
        env, profile = files.env, files.profile
        # ⛔ THE TYPING SEED TRAVELS IN THE PREFS AND IS TAKEN OUT AGAIN HERE,
        # before a single byte reaches the profile.
        #
        # It rides here because the launcher already composes this dict in full
        # and this method already receives it, so nothing new has to be
        # plumbed. It comes back OUT because it is not a browser preference:
        # the engine never reads it, and leaving it in `user.js` would write a
        # session identifier onto disk for no reader at all.
        #
        # ⛔ And the namespace is deliberately NOT `stealthfox.*`. That prefix
        # means "the patched binary reads this", and a reader who found a
        # typing key under it would go looking in C++ for something that is
        # answered in Python.
        pointer_draws = session_draws_pointer(launch_prefs)
        prefs, session_seed, motion_budget_s = take_session_motion(launch_prefs)
        declared_screen, declared_usable_viewport, declared_max_touch_points = (
            _extract_declared_persona_geometry(prefs)
        )
        # The keyboard the session decided, out of the prefs before the
        # profile sees them; without it, the language alone decides.
        keyboard_layout = prefs.pop(KEYBOARD_LAYOUT_PREF, None) or profiles_pref(
            prefs.get("intl.accept_languages") or "")
        # The security state is placed in the profile by this one call, FOR THE ENGINE THIS LAUNCH RUNS: a generation is tied to its
        # build id, so the core is told which binary it is (`engine=`). `engine_argv` is NOT passed: the line this launch runs is
        # headed or headless, with `-juggler-pipe` and the caller's `args`, none of which a generation may use (it is its own
        # headless run on a work profile); the core's default line for the engine is the right one.
        write_user_js(profile, prefs, engine=executable)
        # ⛔ THE CALLER'S TIMEOUT, not ours. `launch(timeout=)` is a
        # documented option and this server ignored it, so a caller who
        # shortened it waited the full built-in 60 s anyway - and one who
        # LENGTHENED it, on a slow machine or a cold disk, was cut off at 60
        # regardless. Milliseconds on the wire, seconds here; `0` means "no
        # limit" in Playwright, which is the one value that must not become a
        # zero-second deadline: it is no deadline (until 0.34.0 it became the
        # built-in 60 s).
        #
        # ⛔ AND IT BOUNDS THE WHOLE STARTUP, readiness, proxy and
        # `Browser.enable` alike: the core's `launch` keeps the deadline and
        # `Connection.startup_send` spends what is left of it. Until 0.34.0
        # only the readiness wait had it, and the two commands after it had
        # 10 s and 30 s of their own: on the firefox-41 gate, Linux under
        # load, the proxy command went unanswered for 10 s and the launch
        # failed with "the engine refused the proxy" while the caller's 60 s
        # still had time. A startup past the deadline is a `ReplyTimeout`,
        # which is a TimeoutError and reaches the client as Playwright's.
        ready = _caller_timeout(params, default_ms=60000)
        # ⛔ PARSED BEFORE THE BROWSER STARTS, so a proxy we cannot express
        # refuses the launch instead of leaving a process running without one.
        proxy = None
        if params.get("proxy"):
            try:
                if isinstance(params["proxy"], ProxyEndpoint):
                    proxy_dict, cbn, p80 = _proxy_dict_and_caps(params["proxy"])
                    eff_udp = udp_exit if udp_exit is not None else params["proxy"].udp
                    proxy = launch_proxy_command(
                        proxy_dict,
                        udp_exit=eff_udp,
                        connect_by_name=cbn,
                        port80_connect=p80,
                    )
                else:
                    # The measure is the one the launch's geo step made for this proxy, handed here in the prefs (nothing is
                    # asked of the network here, and nothing is remembered): `unmeasured` when there is none, never a claimed
                    # `coherent`.
                    proxy = launch_proxy_command(params["proxy"], udp_exit=udp_exit)
            except ValueError as exc:
                raise ProtocolException("launch(proxy=...) cannot be applied: "
                                        "%s" % exc)
        # ⛔ THE PROXY IS SET BY THE CORE'S `launch`, before any page exists,
        # and a proxy the engine refuses closes the browser there: the driver
        # once accepted `proxy=` and dropped it, and a page went out on the
        # host address while the session's timezone and locale
        # had been resolved THROUGH the proxy (2026-08-30). Until
        # 0.34.0 this method sent the command itself, as Selenium's and
        # Puppeteer's launch did, each with the same fixed 10 s.
        conn = juggler.launch(executable, profile,
                              headless=bool(params.get("headless", True)),
                              env=env, argv_extra=params.get("args") or [],
                              ready_timeout=ready, proxy=proxy)
        browser_holder: List[Any] = []

        def _shutdown_browser() -> None:
            if browser_holder:
                browser_holder[0]._signal_persona_stop()
            removal.close(conn)
            if browser_holder:
                browser_holder[0]._join_persona_watcher()

        self.server.on_shutdown(_shutdown_browser)
        # ⛔ A LAUNCH THAT FAILS FROM HERE ON CLOSES THE BROWSER IT STARTED.
        # A browser that is running and was never handed to the caller is one
        # nobody will close before the server shuts down.
        try:
            version = read_version(executable)
            browser = (self.browser_class or BrowserDispatcher)(
                self.server, self, conn, version, session_seed=session_seed,
                motion_budget_s=motion_budget_s,
                service_workers_enabled=prefs.get(
                    "dom.serviceWorkers.enabled") is not False,
                # The persona's keyboard: the one a Windows install gives the
                # session's language in its country (German in Switzerland
                # types on the Swiss keyboard).
                layout=keyboard_layout, pointer_draws=pointer_draws,
                udp_stun_servers=udp_stun_servers,
                declared_screen=declared_screen,
                declared_usable_viewport=declared_usable_viewport,
                declared_max_touch_points=declared_max_touch_points,
                persona_file=persona_file,
                persona_snapshot=persona_snapshot)
            browser._shutdown_wired = True
            browser_holder.append(browser)
        except BaseException:
            conn.close()
            raise
        # The verdict the launch's geo step measured for the session's proxy is the browser's first one, as the core's `launch`
        # keeps it: a context given the same endpoint does not measure it again.
        if params.get("proxy"):
            if isinstance(params["proxy"], ProxyEndpoint):
                proxy_dict, _, _ = _proxy_dict_and_caps(params["proxy"])
                browser.udp_exit_cache.remember(proxy_dict, udp_exit)
            else:
                browser.udp_exit_cache.remember(params["proxy"], udp_exit)
        browser.engine_dir = os.path.dirname(str(executable))
        return {"browser": browser.channel}








# ── the root ────────────────────────────────────────────────────────────────
class PlaywrightDispatcher(Dispatcher):
    TYPE = "Playwright"
    METHODS = {}


class LocalUtilsDispatcher(Dispatcher):
    TYPE = "LocalUtils"
    METHODS = {"addStackToTracingNoReply": "op_noop",
               "traceDiscarded": "op_noop"}

    def __init__(self, server) -> None:
        super().__init__(server, None, {"deviceDescriptors": []},
                         guid="localUtils")

    def op_noop(self, params: Dict) -> Any:
        return None


class _UnservedBrowserType(RefusingDispatcher):
    """Stub for removed browser types (WebKit) required by PlaywrightInitializer."""
    TYPE = "BrowserType"
    REASON = "invisible_playwright drives Firefox and Chromium only"

    def __init__(self, server, name: str) -> None:
        super().__init__(server, None, {"executablePath": "", "name": name})


class _UnservedAndroid(RefusingDispatcher):
    """Stub for Android required by PlaywrightInitializer."""
    TYPE = "Android"
    REASON = "Android devices are not served"

    def __init__(self, server) -> None:
        super().__init__(server, None, {})


class _UnservedElectron(RefusingDispatcher):
    """Stub for Electron required by PlaywrightInitializer."""
    TYPE = "Electron"
    REASON = "Electron is not served"

    def __init__(self, server) -> None:
        super().__init__(server, None, {})


class JugglerServer(Server):
    """The whole Playwright protocol, answered in this process."""

    def object(self, guid: str) -> Dispatcher:
        with self._lock:
            obj = self._objects.get(guid)
            gone = guid in self._disposed if obj is None else False
        if obj is None:
            if gone:
                raise juggler.TargetClosedError(
                    "Target page, context or browser has been closed")
            raise ProtocolException("no object %r" % guid)
        return obj

    #: ⛔ DECLARED like every other table, so the inventory that reads this
    #: file can SEE it. `initialize` is the only method the root answers and it
    #: was implemented from the first day, but it lived in an `if` inside
    #: `handle_root` - so the tool that derives coverage from the METHODS
    #: tables reported it as missing, and the count was wrong by one in the
    #: direction that makes you write code twice.
    METHODS = {"initialize": "op_initialize"}

    def stage_upload(self, payload: Dict) -> str:
        """A `setInputFiles` payload written to a file, and that file's path.

        Each payload gets a folder of its own, so the file keeps exactly the
        name the caller gave it - that is the `File.name` the page reads -
        and two payloads with the same name do not overwrite each other. The
        name is reduced to its last component: a payload is content, and its
        name must not choose where on this machine the content is written.

        ⛔ THE FILES LIVE AS LONG AS THE SESSION, not as long as the call. A
        page reads an uploaded file when it SUBMITS it, which can be minutes
        after `set_input_files` returned; removing it at the end of the call
        would leave the input holding a file that no longer exists.
        """
        name = os.path.basename((payload.get("name") or "").replace("\\", "/"))
        if not name:
            raise ProtocolException(
                "a file payload needs a name: the page reads it as File.name")
        path = os.path.join(tempfile.mkdtemp(dir=self.upload_root()), name)
        with open(path, "wb") as out:
            out.write(base64.b64decode(payload.get("buffer") or ""))
        return path

    #: Guards the making of the upload area: two uploads that arrive together on a new session must find ONE folder.
    _upload_lock = threading.Lock()

    def upload_root(self) -> str:
        """The folder this session stages every uploaded file in (a payload, a stream of `createTempFiles`), made on first use and removed with the session.

        ONE AREA, ONE OWNER OF ITS END: `after_reapers` removes it when the session ends. What a context made inside it (the folder of a
        `createTempFiles` call) it removes itself, when it closes (`BrowserContextDispatcher.released`).
        """
        with self._upload_lock:
            root = getattr(self, "_upload_root", None)
            if root is None:
                root = tempfile.mkdtemp(prefix="invisible_upload_")
                self._upload_root = root
                self.after_reapers(lambda: self._remove_upload_root(root))
            return root

    def _remove_upload_root(self, root: str) -> None:
        """The end of the session: the files a client was still copying are closed first (a Windows folder with an open file in it does not go)."""
        with self._lock:
            streams = [o for o in self._objects.values() if isinstance(o, WritableStreamDispatcher)]
        for stream in streams:
            stream.release_file()
        remove_profile(root)

    def handle_root(self, method: str, params: Dict) -> Any:
        name = self.METHODS.get(method)
        if name is None:
            raise ProtocolException(
                "the root only answers %s, not %r"
                % (", ".join(sorted(self.METHODS)), method))
        return getattr(self, name)(params)

    def op_initialize(self, params: Dict) -> Any:
        # ⛔ The order below is the recorded one: BrowserTypes, then LocalUtils,
        # then Playwright naming them. Announcing Playwright first would name
        # guids the client has never seen.
        from .._cdp.dispatcher import ChromiumBrowserTypeDispatcher

        browser_type = BrowserTypeDispatcher(self)
        chromium_type = ChromiumBrowserTypeDispatcher(self)
        webkit_type = _UnservedBrowserType(self, "webkit")
        android = _UnservedAndroid(self)
        electron = _UnservedElectron(self)
        utils = LocalUtilsDispatcher(self)
        playwright = PlaywrightDispatcher(
            self, None, {"firefox": browser_type.channel,
                         "chromium": chromium_type.channel,
                         "webkit": webkit_type.channel,
                         "android": android.channel,
                         "electron": electron.channel,
                         "utils": utils.channel},
            guid="Playwright")
        return {"playwright": playwright.channel}
