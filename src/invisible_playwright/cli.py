"""Command-line interface for invisible_playwright.

TWO COMMANDS, and that is the whole surface.

It was six: fetch, fetch --force, path, version, clear-cache, doctor. Every one
of them was a step somebody had to know to take, in a package whose entire
promise is that the browser handles itself. The ones that are gone did not lose
their behaviour, they lost their command:

  doctor       every cached engine is checked against the seal by `fetch`, on
               every run. It was the thing most worth doing and the thing least
               likely to be typed, which is the worst combination a subcommand
               can have.
  --force      unnecessary once `fetch` verifies: a tree that does not match the
               seal is replaced because it does not match, not because a flag was
               passed.
  path         `fetch` prints the resolved path as its last line, so
               `$(invisible-playwright fetch)` is the scripting form and it also
               guarantees the thing it names actually exists. `path` promised a
               path and could hand back one to a tree that was wrong.
  clear-cache  deliberately NOT folded in. The cache root belongs to
               invisible_core and not to this package, so pruning "trees no
               seal points at" would delete an engine this package did not put
               there. It was written for invisible_firefox, whose repository
               was deleted on 2026-08-18 while the package stayed on the index,
               so an installed copy still shares that root - and the reason
               holds for anything else built on the core.
               `version` prints the cache location; removing a directory is a
               thing a person can do without a subcommand for it.

The `tag` argument went with them. The seal decides which engine this build runs
and `verify_engine` refuses anything else, so a tag on the command line could
only ever name something that would then be rejected.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from . import __version__
from invisible_core import (
    BINARY_VERSION,
    FIREFOX_UPSTREAM_VERSION,
    ensure_geoip_mmdb,
    update_security_state,
)
from invisible_core.download import cache_root, engine_root, ensure_binary  # noqa: F401

from ._pin import (
    declared_core_pin as _declared_core_pin,
    installed_core_version as _installed_core_version,
    recorded_core_version as _recorded_core_version,
)


def _prefetch_geoip() -> None:
    """Pre-download the GeoIP database during `fetch`, warning without failing.

    A launch in an offline container or behind a proxy expects the database to
    already be cached (issue #635). Mirrors `update_security_state`: a failure
    prints a warning to stderr without changing the exit code or last stdout line.
    """
    try:
        ensure_geoip_mmdb()
    except Exception as e:
        print(f"warning: the GeoIP database could not be fetched: {e}", file=sys.stderr)


def _fetch_chromium() -> Path:
    """Check cached Chromium trees against the active seal, then fetch if needed."""
    from invisible_core.chromium_seal import (
        chromium_engine_problems,
        iter_cached_chromium_engines,
    )
    from ._cdp.engine import active_chromium_seal, chromium_cache_root, ensure_chromium_binary

    c_seal = active_chromium_seal()
    bad = []
    for directory, ident in iter_cached_chromium_engines(chromium_cache_root()):
        if ident is None:
            bad.append((directory.name, ["no readable chrome executable (incomplete tree?)"]))
            continue
        problems = chromium_engine_problems(ident, c_seal)
        if problems:
            bad.append((directory.name, list(problems)))

    for name, problems in bad:
        print(f"cached chromium engine does not match the seal: {name}", file=sys.stderr)
        for problem in problems:
            print(f"    {problem}", file=sys.stderr)
    if bad:
        print(
            f"{len(bad)} cached chromium tree(s) will not be used; the sealed engine is "
            f"{c_seal.tag}",
            file=sys.stderr,
        )
    return ensure_chromium_binary()


def _fetch_firefox() -> Path:
    from invisible_core.download import iter_cached_engines
    from invisible_core.seal import active_seal, engine_problems

    seal = active_seal()
    bad = []
    for directory, ident in iter_cached_engines():
        if ident is None:
            bad.append((directory.name, ["no readable engine (incomplete tree?)"]))
            continue
        problems = engine_problems(ident, seal)
        if problems:
            bad.append((directory.name, list(problems)))

    for name, problems in bad:
        print(f"cached engine does not match the seal: {name}", file=sys.stderr)
        for problem in problems:
            print(f"    {problem}", file=sys.stderr)
    if bad:
        # Not fatal, and not something to ask about. ensure_binary refuses a
        # mismatching tree by construction and fetches the sealed one, so
        # reporting it and carrying on IS the repair. A tree left over from an
        # older seal is the ordinary case here, not a fault.
        print(f"{len(bad)} cached tree(s) will not be used; the sealed engine is "
              f"{seal.tag}", file=sys.stderr)

    path = ensure_binary()
    # The security state the core copies into every profile (the intermediates, OneCRL and the CRLite filters a retail Firefox has from its first second): `fetch` is
    # where the user asks for what is current, so it looks for newer data EVERY time (a small request to the changes feed; a collection is downloaded only when it
    # changed), has THIS engine generate the state from it and puts the result in the cache. A launch only copies from the cache. A failure here is a warning and
    # nothing more: it changes neither the exit code nor the last line (`update_security_state` itself does not raise).
    try:
        update_security_state(engine=path)
    except Exception as e:
        print(f"warning: the security state could not be fetched: {e}", file=sys.stderr)
    return path


def _cmd_fetch(args: argparse.Namespace) -> int:
    """Make the selected engine(s) present and verified against their seal, then print the path."""
    from ._session import resolve_backend

    requested = getattr(args, "backend", None)
    if requested == "all":
        targets = ("firefox", "chromium")
    elif requested in ("firefox", "chromium"):
        targets = (requested,)
    else:
        targets = (resolve_backend(None),)

    paths: list[Path] = []
    for target in targets:
        try:
            paths.append(_fetch_chromium() if target == "chromium" else _fetch_firefox())
        except Exception as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

    _prefetch_geoip()
    for p in paths:
        # Last line, alone, so `$(invisible-playwright fetch)` is a path.
        print(p)
    return 0


def _cmd_version(_args: argparse.Namespace) -> int:
    # Printing tag + base version + BuildID + seal digest is what makes a core
    # that lags behind the newest binary release visible on any machine.
    from invisible_core.seal import active_seal
    s = active_seal()
    # The core's version is read live from its seal, not from the installer's
    # record: an editable install freezes its dist-info at install time, so the
    # record is the one number guaranteed to be wrong on a developer machine.
    # This is the command users are asked to paste into a bug report, so the
    # declared pin is printed beside it and a disagreeing record is called out.
    core_v = _installed_core_version() or "unknown"
    recorded = _recorded_core_version()
    want = _declared_core_pin()
    print(f"invisible_playwright {__version__}")
    print(f"invisible_core       {core_v}" + (f"   (declared: =={want})" if want else ""))
    if recorded and recorded != core_v:
        print(f"                     install record says {recorded}  (STALE RECORD)")
    from ._cdp.engine import active_chromium_seal, chromium_cache_root

    c_seal = active_chromium_seal()
    print(f"engine               {s.tag}  Firefox {s.upstream_version}  build {s.build_id}")
    print(f"seal                 {s.digest[:12]}  [{s.origin}]")
    print(f"chromium_engine      {c_seal.tag}  Chromium {c_seal.version}")
    print(f"chromium_seal        {c_seal.digest[:12]}  [{c_seal.origin}]")
    # Where the engine lives, because `clear-cache` is gone and "how do I get
    # the disk space back" needs an answer that is not a subcommand. Two
    # roots: the engines (engine_root) and this machine's state (cache_root).
    print(f"engines              {engine_root()}")
    print(f"chromium_engines     {chromium_cache_root()}")
    print(f"state                {cache_root()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="invisible-playwright", description="invisible_playwright CLI")
    # Top-level `--version` / `-V` flag so `python -m invisible_playwright --version`
    # works (Python convention), in addition to the existing `version` subcommand.
    p.add_argument(
        "-V", "--version", action="version",
        version=f"invisible_playwright {__version__} (BINARY_VERSION={BINARY_VERSION}, Firefox {FIREFOX_UPSTREAM_VERSION})",
    )
    sub = p.add_subparsers(dest="cmd")
    fetch_p = sub.add_parser(
        "fetch",
        help="download the engine if missing, check every cached one against the seal, print the path",
    )
    fetch_p.add_argument(
        "--backend",
        choices=("firefox", "chromium", "all"),
        default=None,
        help="which engine(s) to fetch (defaults to INVPW_BACKEND or firefox)",
    )
    sub.add_parser("version", help="print wrapper, core and engine versions")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        # argparse-conventional: print usage + error message to stderr, exit 2.
        # We can't keep `required=True` on the subparsers because that breaks
        # the top-level `--version` flag (argparse demands a subcommand even
        # when --version is the only token). parser.error() preserves the
        # original "no subcommand" exit semantics tests expect.
        parser.error("a subcommand is required (try --help, --version, or one of: fetch, version)")
    dispatch = {
        "fetch": _cmd_fetch,
        "version": _cmd_version,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
