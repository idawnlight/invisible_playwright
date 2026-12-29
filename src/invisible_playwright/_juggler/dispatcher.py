"""Protocol objects: guids, parentage, `__create__`, and method routing.

This is the other half of `transport.py`. The transport moves messages; this
decides what answers them.

**THE MODEL, WHICH IS SMALLER THAN IT LOOKS.** The Playwright protocol is not
RPC on a flat namespace: every message names a `guid`, and that guid is an
OBJECT with a type, a parent and an initializer. The client mirrors that tree
locally - `Connection._objects` - and builds a `ChannelOwner` for each one the
moment it sees a `__create__`. So a server that answers correctly has to do
three things and only three:

1. Hand out guids and remember what each one is.
2. Announce every new object with `__create__` BEFORE anything names it,
   parented to an object the client already knows.
3. Route `{guid, method, params}` to the object that owns it.

⛔ **ORDER IS PART OF THE PROTOCOL, NOT AN OPTIMISATION.** `__create__` for a
child must reach the client before the reply that returns a channel to it, and
before any event fired on it. `Connection.dispatch` looks the guid up in a plain
dict and raises `Cannot find object` if it is not there yet - so an out-of-order
create is not a race that usually works, it is a hard failure. Everything that
creates an object therefore emits the create first and returns the channel
after, in that order, from the same thread.

⛔ **AND A CHANNEL IS `{"guid": ...}`, NOT THE OBJECT.** `_connection.py`
replaces guids with channels on the way in and channels with guids on the way
out. A server that returns a bare guid string where a channel is expected does
not fail at the seam: the client stores a string where a `ChannelOwner` should
be, and the failure surfaces later, in a property access far from the cause.
"""
from __future__ import annotations

from collections import OrderedDict
import contextvars
import itertools
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from . import perimeter, variants
from ._reaped import after_the_reapers
from ._threads import ThreadStarter
# One class for a target that is gone, raised here for a disposed object and
# by the connection for a closed pipe. Defined there, the lower layer.
from invisible_core.juggler.connection import TargetClosedError  # noqa: F401 - re-exported on purpose


def _iter_channel_guids(value: Any) -> Iterator[str]:
    """Yield every channel guid (`{"guid": str}`) inside nested protocol data."""
    if isinstance(value, dict):
        if len(value) == 1 and isinstance(value.get("guid"), str):
            yield value["guid"]
            return
        for item in value.values():
            yield from _iter_channel_guids(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_channel_guids(item)




#: HOW MANY DISPATCHERS OF ONE BUCKET THE REGISTRY KEEPS, AS PLAYWRIGHT'S SERVER DOES
#: (1.62, `dispatchers/dispatcher.ts` `maxDispatchersForBucket`): a bucket is the object's
#: type - a Frame is 'MainFrame' or 'Frame' - and past its limit the oldest tenth of the
#: bucket is disposed with `__dispose__` {reason: "gc"}, which a client reads as "collected
#: to prevent unbounded heap growth". ONE VALUE PER TYPE, here, so it can be lowered in one
#: place; `INVPW_GC_LIMITS="Request=1000,Response=1000"` lowers some without editing code
#: ("default=N" changes the default).
#:
#: TWO DIFFERENCES FROM PLAYWRIGHT, and the only two. (1) Request, Response and Route are
#: 2000, not 10000: a context that lives through a hundred navigations of real pages
#: (~100 subresources each, ~200 objects per navigation) held 18,000 of them, and with real
#: headers that is 190 MB of process (measured on a real browser, 95 navigations, one
#: context, objects already light) against 70 MB with 2000. A client reads a request in the
#: callback of its event (the Go client keeps none beyond it) and 2000 is ten navigations.
#: (2) An object younger than GC_MIN_AGE_S is never collected, so what a client was just
#: handed is valid for the length of any callback however fast the bucket fills: Playwright
#: collects the oldest tenth whatever its age.
GC_LIMIT_DEFAULT = 10000
GC_LIMITS: Dict[str, int] = {"JSHandle": 100000, "ElementHandle": 100000,
                             "Request": 2000, "Response": 2000, "Route": 2000}
GC_MIN_AGE_S = 10.0


def gc_limits_from_env(environ: Optional[Dict[str, str]] = None) -> Dict[str, int]:
    """`GC_LIMITS` with the default under "default", and what `INVPW_GC_LIMITS` overrides."""
    environ = os.environ if environ is None else environ
    limits = dict(GC_LIMITS)
    limits["default"] = GC_LIMIT_DEFAULT
    for item in (environ.get("INVPW_GC_LIMITS") or "").split(","):
        name, _, value = item.partition("=")
        try:
            limits[name.strip()] = max(1, int(value))
        except ValueError:
            continue
    return limits


class ProtocolException(Exception):
    """A failure the client should see as a protocol error, with its reason.

    ⛔ Prefer this over a bare `Exception` for anything the caller could have
    caused: the message travels all the way to the user, and "Element is not
    visible" is a different day than "TypeError".
    """


class ExpectNotMet(ProtocolException):
    """An `expect()` whose condition did not hold within its timeout.

    `details` travels as the reply's `errorDetails`, which is what the client
    reads (`_frame.py` `_expect`) to build its AssertionError: `received` is
    the last value seen, serialized, and `timedOut` says the wait ran out."""

    def __init__(self, message: str, details: Dict,
                 log: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.details = details
        #: The call's log, which the reply carries as `log` ([B341]).
        self.log = list(log or [])


class Deferred:
    """An answer that comes LATER: what a command returns when it has to wait for something long and must not hold the worker that
    took it.

    ⛔ THE TRANSPORT'S WORKERS ARE FEW (`InProcessTransport.WORKERS` is 4, the remote server's 8) and shared by every command of a
    client. A command that waits (a proxied `newContext` waits for the final UDP verdict of its proxy: ~11 s for a first endpoint)
    held one for the whole wait, and four of them left no worker for a `page.evaluate`. A command that answers LATER hands its work to a
    thread of its own (started by the server's one starter, like the engine reader's adoptions) and returns this object at once; the
    worker is free, and the transport posts the reply when the work ends, the way a worker posts it (`begin`). Nothing else changes:
    the object that answers is still the one the client addressed, and the reply is still the one with the client's id.

    The work runs in the context the call had (`contextvars`: the call's log, the remote server's client), and the thread ends with
    the work. It is counted by the server, and `Server.shutdown` waits for it (bounded) after the engine's connection is closed, so
    a session that ends leaves none behind."""

    def __init__(self, server: "Server", work: Callable[[], Any]) -> None:
        self._server = server
        self._work = work
        self._context = contextvars.copy_context()
        #: Set when the work has ended and its answer has been handed over (or when it could never begin).
        self.finished = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def begin(self, done: Callable[[Any, Optional[BaseException]], None]) -> None:
        """Run the work on its own thread and hand `done(result, failure)` its end. Called by the worker that took the command: it
        returns at once (the thread is only queued to the starter)."""
        server = self._server

        def run() -> None:
            def invoke() -> Any:
                token = _ALLOW_DEFERRED.set(False)
                try:
                    return self._work()
                finally:
                    _ALLOW_DEFERRED.reset(token)

            try:
                try:
                    result = self._context.run(invoke)
                except Exception as failure:  # noqa: BLE001 - the client is told, as for a command answered at once
                    done(None, failure)
                else:
                    done(result, None)
            finally:
                server._deferred_ended(self)

        def could_not_begin(why: str) -> None:
            try:
                done(None, ProtocolException("the answer could not be started: %s" % why))
            finally:
                server._deferred_ended(self)

        if not server._deferred_begun(self):
            self.finished.set()        # the session is ending: there is nobody to answer
            return
        thread = threading.Thread(target=run, name="invpw-answer-later", daemon=True)
        self._thread = thread
        if not server.thread_starter.start_built(thread, could_not_begin):
            server._deferred_ended(self)


class CallLog:
    """What one call did, line by line: the log Playwright's server keeps per
    call (its progress, `metadata.log`) and sends with a failure, where the
    client prints it under "Call log:" ([B341]). `title` is the one the
    client sent in the call's metadata, as Playwright's `renderTitleForCall`
    reads it, or the method's name."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.lines: List[str] = []

    def log(self, line: str) -> None:
        self.lines.append(line)


#: The call this thread is answering. Set by `Server.handle` around the
#: dispatch; each worker thread answers one call at a time.
_CURRENT_CALL: "contextvars.ContextVar[CallLog]" = contextvars.ContextVar("call")

#: Whether the caller of `Server.handle` (a transport worker) knows how to drive
#: a `Deferred` return value. False for direct synchronous `handle()`/`call()`
#: invocations outside a transport worker.
_ALLOW_DEFERRED: "contextvars.ContextVar[bool]" = contextvars.ContextVar("allow_deferred", default=False)


def current_call() -> CallLog:
    """The log of the call being answered, or a fresh one outside a call."""
    return _CURRENT_CALL.get(None) or CallLog("")


class Dispatcher:
    """One protocol object.

    A subclass declares its type and the methods it answers. Methods are looked
    up by name in `METHODS`, which is explicit on purpose: routing by
    `getattr(self, method)` would expose every attribute of the object to
    anything that can put a string in a message.
    """

    #: The protocol type name, e.g. "Page". Must match what `_connection.py`'s
    #: object factory knows, or the client raises on `__create__`.
    TYPE = "Unknown"

    #: name -> bound-method-name. ⛔ EXPLICIT. See the class docstring.
    METHODS: Dict[str, str] = {}

    def __init__(self, server: "Server", parent: Optional["Dispatcher"],
                 initializer: Optional[Dict] = None,
                 guid: Optional[str] = None, *,
                 optional_channels: Iterable[str] = ()) -> None:
        self.server = server
        self.parent = parent
        self.initializer = initializer or {}
        self.guid = guid or server.new_guid(self.TYPE)
        self.disposed = False
        if isinstance(server, Server):
            if server.create_object(self, optional_channels=optional_channels):
                self.announced()
                # And only then, as Playwright does: past the limit of its bucket the oldest are let go.
                server.collect_stale(self._gc_bucket)
        else:
            server.register(self)
            # ⛔ Announced BEFORE anyone can name it. See the module docstring.
            server.announce(self)
            self.announced()
            # And only then, as Playwright does: past the limit of its bucket the oldest are let go.
            server.collect_stale(self._gc_bucket)

    def announced(self) -> None:
        """The `__create__` has gone: where an object lets go of what only the
        announcement needed (a leaf's headers, a POST body). Runs once, from
        the constructor."""

    def gc_bucket(self) -> str:
        """The bucket this object is counted in (`GC_LIMITS`): its type."""
        return self.TYPE

    # ── what the protocol needs ─────────────────────────────────────────────
    @property
    def channel(self) -> Dict[str, str]:
        """How this object is referred to inside a result or an initializer."""
        return {"guid": self.guid}

    def adopt(self, child: "Dispatcher") -> bool:
        """Reparent `child` under this dispatcher and announce `__adopt__`."""
        if isinstance(self.server, Server):
            return self.server.adopt(self, child)
        if self.disposed or child.disposed:
            return False
        child.parent = self
        self.emit("__adopt__", {"guid": child.guid})
        return True

    def emit(self, method: str, params: Optional[Dict] = None) -> None:
        """Fire a protocol event on this object. One that is already disposed says
        nothing: the client has dropped the guid, and naming it is an error there
        (Playwright's server ignores it too, outside its own tests)."""
        if isinstance(self.server, Server):
            self.server.emit_event(self, method, params)
            return
        if self.disposed:
            return
        self.server.send_up({"guid": self.guid, "method": method,
                             "params": params or {}})

    def emit_and_dispose(self, method: str, reason: Optional[str] = None, *,
                         close_reason: Optional[str] = None) -> None:
        """Atomically emit a final event on this object and dispose its subtree."""
        if isinstance(self.server, Server):
            self.server.dispose_object(self, reason, emit_before=method,
                                       close_reason=close_reason)
            return
        if self.disposed:
            return
        self.emit(method)
        self.dispose(reason, close_reason=close_reason)

    def dispose(self, reason: Optional[str] = None, *,
                close_reason: Optional[str] = None) -> None:
        """Tell the client this object is gone, and forget its whole subtree.

        ⛔ ONE MESSAGE, MANY OBJECTS, AND THAT ASYMMETRY IS THE PROTOCOL. The
        client drops the children of a disposed object by itself - a
        `__dispose__` per child would be traffic saying what the guid tree
        already says, and the driver does not send it either: measured
        2026-08-28, it disposes Page, BrowserContext, Browser, ElementHandle
        and APIRequestContext, and never a Frame. So the children are dropped
        HERE, silently, and the wire stays identical.

        ⛔ FORGETTING THEM IS NOT OPTIONAL. Without the cascade this server's
        guid registry kept every frame of every closed page: measured at one
        `FrameDispatcher` per page, for the life of the browser. Nothing
        crashed, which is why it outlived the subscriber leak it was found
        beside - and why `test_a_long_session_does_not_accumulate_subscribers`
        now asserts on both registries rather than the noisy one.
        """
        if isinstance(self.server, Server):
            self.server.dispose_object(self, reason, close_reason=close_reason)
            return
        if self.disposed:
            return
        self.disposed = True
        params = {"reason": reason} if reason else {}
        self.server.send_up({"guid": self.guid, "method": "__dispose__",
                             "params": params})
        self.server.unregister(self)
        self.released()
        for child in self.server.descendants_of(self):
            child.disposed = True
            self.server.unregister(child)
            child.released()

    def released(self) -> None:
        """The object has left the registry, by its own `dispose` or by an
        ancestor's cascade (which does not call `dispose` on a descendant):
        where it lets go of what OTHER objects hold of it - an index, a list,
        a file. Runs once."""

    # ── routing ─────────────────────────────────────────────────────────────
    def call(self, method: str, params: Dict) -> Any:
        name = self.METHODS.get(method)
        if name is not None and _ALLOW_DEFERRED.get() and self.answers_later(method, params):
            return self.server.later(lambda: getattr(self, name)(params))
        if name is None:
            # ⛔ NAME THE FEATURE, not just the missing method. "Page has no
            # method X" reads like a bug in this package; "X is part of HAR,
            # which is outside the perimeter by decision" is something the
            # caller can act on. The two cases are genuinely different and the
            # message has to say which one this is.
            outside = perimeter.refusal(method)
            raise ProtocolException(
                outside or
                ("%s has no method %r, and %r is INSIDE the perimeter this "
                 "package covers - so this is a gap, not a decision. See "
                 "32-stacco-da-playwright.md section 6.5."
                 % (self.TYPE, method, method)))
        return getattr(self, name)(params)


    def answers_later(self, method: str, params: Dict) -> bool:
        """Whether this call waits for something long and must be answered from a thread of its own (`Deferred`), not by the worker
        that took it. Nothing does, unless an object says so."""
        return False


class Server:
    """The guid registry, and the entry point the transport calls."""

    def __init__(self) -> None:
        self._objects: Dict[str, Dispatcher] = {}
        #: The guids this server has disposed, newest last.
        #:
        #: ⛔ REMEMBERED, BECAUSE FORGETTING THEM LOSES THE DIFFERENCE BETWEEN
        #: TWO ERRORS THAT ARE NOT THE SAME. A call naming a guid that was
        #: disposed is a race the client is built to swallow; a call naming a
        #: guid that never existed is a defect here, and answering both with
        #: the same message either hides the second or breaks the first.
        #:
        #: Bounded: past the cap the oldest are dropped and a very old guid
        #: reads as "never created" again. That is the right way round - the
        #: window that matters is the one between a dispose and the calls
        #: already in flight behind it.
        self._disposed: "OrderedDict[str, Optional[str]]" = OrderedDict()
        self._counters: Dict[str, itertools.count] = {}
        #: bucket -> the guids of its live objects, oldest first (a dict keeps the order).
        self._buckets: Dict[str, Dict[str, None]] = {}
        self.gc_limits = gc_limits_from_env()
        self.gc_min_age = GC_MIN_AGE_S
        self._lock = threading.RLock()
        self._transport: Any = None
        #: Guid "" is the Root the client creates on its own side. Nothing is
        #: registered for it here: it is only ever a PARENT.
        self.root_guid = ""
        self._on_shutdown: list = []
        #: What `shutdown` runs after every hook. See `after_shutdown`.
        self._after_shutdown: list = []
        #: The session tokens of the launches this server made, in order: what `after_reapers` waits for.
        self._session_tokens: list = []
        self._starter: Optional[ThreadStarter] = None
        self._starter_lock = threading.Lock()
        self._is_shut_down = False
        self._shutdown_event = threading.Event()
        #: The answers that are being worked out on a thread of their own (`later`), until each ends.
        self._deferred: set = set()
        #: Why a thread the starter was handed could not be started (the last few).
        self.start_errors: list = []

    # ── plumbing ────────────────────────────────────────────────────────────
    @property
    def thread_starter(self) -> ThreadStarter:
        """The ONE thread that starts threads for this connection: the transport's workers and every browser's reader hand theirs to it.

        Built on first use, ended by `shutdown`. Served by several clients (`remote._SharedServer`) it is the same one: the server
        is the connection's owner there too, and its browser's contexts come and go under it."""
        with self._starter_lock:
            if self._starter is None:
                self._starter = ThreadStarter(self._start_failed)
                if self._is_shut_down:
                    self._starter.stop()
            return self._starter

    def _start_failed(self, why: str) -> None:
        if len(self.start_errors) < 32:
            self.start_errors.append(why)

    #: How long `shutdown` waits for the answers still being worked out (`later`) once the engine's connection is closed: the longest wait of
    #: a command (a proxy's UDP verdict ends at nICEr's schedule, ~11 s after the TCP exit is known) with a margin. Their threads are daemons:
    #: past this the process is not held.
    DEFERRED_WAIT_S = 15.0

    def later(self, work: Callable[[], Any]) -> Deferred:
        """The answer of a command whose `work` takes long: a call returns this instead of its result and the transport posts the reply
        when `work` ends (see `Deferred`). Called from the worker that took the command."""
        return Deferred(self, work)

    def _deferred_begun(self, deferred: Deferred) -> bool:
        with self._starter_lock:
            if self._is_shut_down:
                return False
            self._deferred.add(deferred)
            return True

    def _deferred_ended(self, deferred: Deferred) -> None:
        with self._starter_lock:
            self._deferred.discard(deferred)
        deferred.finished.set()

    def _wait_for_deferred(self) -> None:
        deadline = time.monotonic() + self.DEFERRED_WAIT_S
        with self._starter_lock:
            pending = list(self._deferred)
        for deferred in pending:
            deferred.finished.wait(max(0.0, deadline - time.monotonic()))
            thread = deferred._thread
            if thread is not None and thread is not threading.current_thread() and thread.is_alive():
                thread.join(max(0.0, deadline - time.monotonic()))

    def attach(self, transport: Any) -> None:
        self._transport = transport

    def send_up(self, message: Dict) -> None:
        with self._lock:
            if self._transport is not None:
                self._transport.emit_message(message)

    def new_guid(self, type_name: str) -> str:
        with self._lock:
            counter = self._counters.setdefault(type_name, itertools.count(1))
            return "%s@%d" % (type_name.lower(), next(counter))

    def register(self, obj: Dispatcher) -> None:
        obj._born = time.monotonic()
        bucket = obj._gc_bucket = getattr(obj, "TYPE", "Unknown")
        if hasattr(obj, "gc_bucket"):
            bucket = obj._gc_bucket = obj.gc_bucket()
        with self._lock:
            self._objects[obj.guid] = obj
            self._buckets.setdefault(bucket, {})[obj.guid] = None

    #: How many disposed guids are remembered. Large enough for any burst of
    #: in-flight calls, small enough to be free.
    DISPOSED_MEMORY = 4096

    def _record_disposed_locked(self, guid: str,
                                close_reason: Optional[str] = None) -> None:
        self._disposed.pop(guid, None)
        self._disposed[guid] = close_reason
        while len(self._disposed) > self.DISPOSED_MEMORY:
            self._disposed.popitem(last=False)

    def _after_context_disposed(self) -> None:
        """Hook run outside `_lock` after any BrowserContext leaves the registry."""

    def create_object(self, obj: Dispatcher,
                      optional_channels: Iterable[str] = ()) -> bool:
        """Atomically validate parentage and channel references, register `obj`,
        and emit `__create__` under `_lock`. When invalid, marks `obj` disposed
        and runs `released()` outside `_lock` without sending `__create__`."""
        with self._lock:
            parent = obj.parent
            valid = (parent is None
                     or (not getattr(parent, "disposed", False)
                         and parent.guid in self._objects))
            init = dict(obj.initializer or {})
            if valid and optional_channels:
                for key in optional_channels:
                    if key in init and any(
                        g not in self._objects
                        for g in _iter_channel_guids(init[key])
                    ):
                        init.pop(key, None)
            if valid and any(
                g not in self._objects for g in _iter_channel_guids(init)
            ):
                valid = False
            if valid:
                obj.initializer = init
                self.register(obj)
                self.announce(obj)
                return True
            obj.disposed = True
            self._record_disposed_locked(obj.guid)
        obj.released()
        return False

    def adopt(self, parent: Dispatcher, child: Dispatcher) -> bool:
        """Atomically verify both objects are live, update parentage, and emit `__adopt__`."""
        with self._lock:
            if (parent.disposed or child.disposed
                    or parent.guid not in self._objects
                    or child.guid not in self._objects):
                return False
            child.parent = parent
            self.send_up({"guid": parent.guid, "method": "__adopt__",
                          "params": {"guid": child.guid}})
            return True

    def emit_event(self, obj: Dispatcher, method: str,
                   params: Optional[Dict] = None) -> bool:
        """Atomically emit an event only while `obj` and all channel guids in `params` are live."""
        payload = params or {}
        with self._lock:
            if obj.disposed or obj.guid not in self._objects:
                return False
            for guid in _iter_channel_guids(payload):
                if guid not in self._objects:
                    return False
            self.send_up({"guid": obj.guid, "method": method,
                          "params": payload})
            return True

    def _collect_subtree_locked(self, root: Dispatcher) -> List[Tuple[int, Dispatcher]]:
        members: List[Tuple[int, Dispatcher]] = [(0, root)]
        for candidate in self._objects.values():
            if candidate is root:
                continue
            walker = candidate.parent
            seen = {id(candidate)}
            depth = 1
            while walker is not None and id(walker) not in seen:
                if walker is root:
                    members.append((depth, candidate))
                    break
                seen.add(id(walker))
                walker = walker.parent
                depth += 1
        return members

    def _remove_members_locked(self, members: List[Tuple[int, Dispatcher]],
                               close_reason: Optional[str] = None) -> None:
        for _depth, member in members:
            member.disposed = True
            self._objects.pop(member.guid, None)
            bucket = self._buckets.get(getattr(member, "_gc_bucket", None))
            if bucket is not None:
                bucket.pop(member.guid, None)
            self._record_disposed_locked(member.guid, close_reason)

    def _release_members(self, members: List[Tuple[int, Dispatcher]]) -> None:
        context_disposed = False
        for _depth, member in sorted(members, key=lambda item: item[0], reverse=True):
            if getattr(member, "TYPE", None) == "BrowserContext":
                context_disposed = True
            try:
                member.released()
            except Exception:
                pass
        if context_disposed:
            try:
                self._after_context_disposed()
            except Exception:
                pass

    def dispose_object(self, obj: Dispatcher, reason: Optional[str] = None, *,
                       emit_before: Optional[Any] = None,
                       close_reason: Optional[str] = None) -> None:
        """Atomically emit an optional final event and `__dispose__`, remove the
        entire cycle-safe subtree from the registry, and invoke `released()`
        outside `_lock` in descending depth order (children before parent)."""
        with self._lock:
            if obj.disposed or obj.guid not in self._objects:
                return
            members = self._collect_subtree_locked(obj)
            if emit_before is not None:
                if isinstance(emit_before, tuple):
                    obj.emit(emit_before[0], emit_before[1])
                else:
                    obj.emit(emit_before)
            params = {"reason": reason} if reason else {}
            self.send_up({"guid": obj.guid, "method": "__dispose__",
                          "params": params})
            self._remove_members_locked(members, close_reason=close_reason)
        self._release_members(members)

    def unregister(self, obj: Dispatcher,
                   close_reason: Optional[str] = None) -> None:
        with self._lock:
            self._objects.pop(obj.guid, None)
            members = self._buckets.get(getattr(obj, "_gc_bucket", None))
            if members is not None:
                members.pop(obj.guid, None)
            self._record_disposed_locked(obj.guid, close_reason)

    def descendants_of(self, obj: Dispatcher) -> list:
        """Everything registered whose parent chain reaches `obj`.

        ⛔ WALKED RATHER THAN INDEXED, on purpose. A children list on every
        dispatcher is a second place that knows the tree, and the tree already
        lives in `parent`; keeping the two in step is precisely the kind of
        duplication that lets one of them go stale. The walk is over the live
        registry, which this cascade is what keeps small.
        """
        with self._lock:
            out = []
            for candidate in self._objects.values():
                walker = candidate.parent
                seen = {id(candidate)}
                while walker is not None and id(walker) not in seen:
                    if walker is obj:
                        out.append(candidate)
                        break
                    seen.add(id(walker))
                    walker = walker.parent
            return out

    def gc_limit(self, bucket: str) -> int:
        return self.gc_limits.get(bucket, self.gc_limits["default"])

    def collect_stale(self, bucket: str) -> None:
        """Playwright's `maybeDisposeStaleDispatchers`: a bucket past its limit loses its
        oldest tenth, each with `__dispose__` {reason: "gc"} and the whole subtree silently
        (a client drops the children of a disposed object by itself)."""
        limit = self.gc_limit(bucket)
        with self._lock:
            members = self._buckets.get(bucket)
            if not members or len(members) <= limit:
                return
            oldest = list(itertools.islice(members, max(1, limit // 10)))
            young = time.monotonic() - self.gc_min_age
            victims = []
            for guid in oldest:
                obj = self._objects.get(guid)
                if obj is None:
                    continue
                if obj._born > young:
                    break  # the bucket is in birth order: the rest are younger
                victims.append(obj)
        self.dispose_many(victims, "gc")

    def dispose_many(self, victims: list, reason: Optional[str] = None) -> None:
        """Dispose objects and their subtrees with ONE walk of the registry (a walk per
        object would be quadratic in a bucket of thousands). A victim under another victim
        is dropped by the cascade and says nothing of its own: the client would have no
        guid for it."""
        with self._lock:
            live_victims: List[Dispatcher] = []
            seen_victim_ids = set()
            for victim in victims:
                if victim is None or id(victim) in seen_victim_ids:
                    continue
                if victim.disposed or victim.guid not in self._objects:
                    continue
                seen_victim_ids.add(id(victim))
                live_victims.append(victim)
            if not live_victims:
                return
            top_victims: List[Dispatcher] = []
            top_ids = set()
            for victim in live_victims:
                walker = victim.parent
                visited = {id(victim)}
                covered = False
                while walker is not None and id(walker) not in visited:
                    if id(walker) in seen_victim_ids:
                        covered = True
                        break
                    visited.add(id(walker))
                    walker = walker.parent
                if not covered:
                    top_victims.append(victim)
                    top_ids.add(id(victim))
            members: List[Tuple[int, Dispatcher]] = [(0, v) for v in top_victims]
            collected_ids = set(top_ids)
            for candidate in self._objects.values():
                if id(candidate) in collected_ids:
                    continue
                walker = candidate.parent
                visited = {id(candidate)}
                depth = 1
                while walker is not None and id(walker) not in visited:
                    if id(walker) in top_ids:
                        members.append((depth, candidate))
                        collected_ids.add(id(candidate))
                        break
                    visited.add(id(walker))
                    walker = walker.parent
                    depth += 1
            for victim in live_victims:
                if id(victim) not in collected_ids:
                    top_victims.append(victim)
                    members.append((0, victim))
                    collected_ids.add(id(victim))
            params = {"reason": reason} if reason else {}
            for victim in top_victims:
                self.send_up({"guid": victim.guid, "method": "__dispose__",
                              "params": params})
            self._remove_members_locked(members)
        self._release_members(members)

    def commit_reply(
        self,
        result: Any,
        emit_ok: Callable[[Any], None],
        emit_error: Callable[[BaseException], None],
        *,
        allow_unregistered_guids: Iterable[str] = (),
    ) -> None:
        """Atomically verify all returned channel guids are live before enqueueing the RPC reply."""
        allowed = set(allow_unregistered_guids) if allow_unregistered_guids else ()
        with self._lock:
            if result is not None:
                for guid in _iter_channel_guids(result):
                    if guid not in self._objects and guid not in allowed:
                        reason = self._disposed.get(guid)
                        emit_error(TargetClosedError(
                            reason or "Target page, context or browser has been closed"))
                        return
            emit_ok(result)

    def announce(self, obj: Dispatcher) -> None:
        """Emit `__create__` for a new object, parented where the client can
        already find it."""
        parent_guid = obj.parent.guid if obj.parent is not None else self.root_guid
        self.send_up({
            "guid": parent_guid,
            "method": "__create__",
            "params": {"type": obj.TYPE, "guid": obj.guid,
                       "initializer": obj.initializer},
        })

    def on_shutdown(self, hook: Callable[[], None]) -> None:
        self._on_shutdown.append(hook)

    def after_shutdown(self, step: Callable[[], None]) -> None:
        """Run ``step`` when the session ends, after every hook, in the order
        registered.

        ⛔ FOR WHAT THE BROWSER READS, and that is why it is not a hook: the
        hooks run in reverse, and the browser is the reader of the session's
        files. The profile is made BEFORE the browser starts and the upload
        directory after it, so as hooks the profile went while the browser
        still ran - and the comment beside it said the opposite (B223,
        measured on Windows: 6,091 profiles left in one %TEMP%). A step here
        runs once nothing registered as a hook is running any more, whenever
        it was registered.
        """
        self._after_shutdown.append(step)

    def note_session_token(self, token: Any) -> None:
        """A launch was made under ``token`` (a `SessionToken` or its value): its reaper is one of those `after_reapers` waits for."""
        value = getattr(token, "value", token)
        if value and value not in self._session_tokens:
            self._session_tokens.append(value)

    def after_reapers(self, step: Callable[[], None]) -> None:
        """Like `after_shutdown`, for a step that is slow or waits for something (a folder's removal): it is run once the
        session's reapers are done with the launches (`_reaped.after_the_reapers`), never on the shutdown thread that the user's
        stop waits for. With no reaper it runs there, as `after_shutdown` runs it.

        ⛔ THE TOKENS ARE READ WHEN THE SHUTDOWN RUNS THE STEP, not now: the folders are made by a context, after the launch
        that gives the reaper its token, and the reaper itself exists only once the hooks have closed the connection."""
        self.after_shutdown(lambda: after_the_reapers(step, *self._session_tokens))

    def shutdown(self) -> None:
        for hook in reversed(self._on_shutdown):
            try:
                hook()
            except Exception:
                # ⛔ One failing hook must not stop the others: this runs while
                # the session is already going away, and a browser left alive
                # here is a process nobody will ever kill.
                pass
        self._on_shutdown.clear()
        self._shutdown_event.set()
        with self._starter_lock:
            self._is_shut_down = True
        for step in self._after_shutdown:
            try:
                step()
            except Exception:
                pass
        self._after_shutdown.clear()
        # The engine's connection is closed (the hooks above): an answer still being worked out fails at its next command, and the wait
        # of its own (a measurement) is the only thing left to wait for.
        self._wait_for_deferred()
        with self._starter_lock:
            starter = self._starter
        if starter is not None:
            starter.stop()

    # ── the entry point ─────────────────────────────────────────────────────
    def handle(self, message: Dict) -> Any:
        guid = message.get("guid")
        method = message.get("method")
        params = message.get("params") or {}
        if method == "__abort__":
            return {}
        if guid == self.root_guid:
            return self.handle_root(method, params)
        with self._lock:
            obj = self._objects.get(guid)
            gone = guid in self._disposed if obj is None else False
            close_reason = self._disposed.get(guid) if gone else None
        if obj is None:
            if method == "__waitInfo__":
                return {}
            if gone:
                raise TargetClosedError(
                    close_reason or "Target page, context or browser has been closed")
            # ⛔ THE PERIMETER IS CHECKED FIRST, and this is the case the
            # refusal layer exists for. An out-of-perimeter call lands on a
            # guid that was never created, so without this the answer is `no
            # object 'artifact@3' to answer 'read'` - true, unreadable, and
            # indistinguishable from a bug here.
            outside = perimeter.refusal(method)
            if outside:
                raise ProtocolException(outside)
            raise ProtocolException(
                "no object %r to answer %r: it was never created"
                % (guid, method))
        if method == "__waitInfo__":
            return {}
        metadata = message.get("metadata") or {}
        # ⛔ THE VERSIONS OF THE PROTOCOL ARE FOLDED HERE, once, before any
        # operation reads a parameter: see `variants.py`. A refusal of a
        # command this server does not serve is raised from there.
        params = variants.to_internal(method, params, metadata)
        token = _CURRENT_CALL.set(CallLog(metadata.get("title") or method or ""))
        try:
            return obj.call(method, params)
        finally:
            _CURRENT_CALL.reset(token)

    def handle_root(self, method: str, params: Dict) -> Any:
        raise ProtocolException("the root has no method %r" % method)
