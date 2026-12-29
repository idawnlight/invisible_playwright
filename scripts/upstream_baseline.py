"""Run Playwright's official v1.66.1 TCK against invisible_playwright (Firefox & Chromium).

⛔ THE REFERENCE COPY IS NEVER EDITED. A pytest plugin generated at runtime and
loaded with ``-p`` before the suite's ``conftest.py`` binds every ``playwright.*``
module name to the matching ``invisible_playwright._pw.*`` module object and
injects our pinned Firefox and Chromium executables into both
``BrowserType.launch`` and ``BrowserType.launch_persistent_context``.

⛔ ALIASES ARE PRE-REGISTERED, ONE OBJECT PER MODULE. Setting only
``sys.modules["playwright"]`` would let Python's import machinery create a
second module object for submodules through ``_pw/``'s ``__path__``, breaking
``isinstance(x, playwright.sync_api.Page)`` checks across the suite.

Examples:
    python scripts/upstream_baseline.py --browser all --mode curated --workers 8 --check-regressions
    python scripts/upstream_baseline.py --browser firefox --mode full --junit-xml out.xml
    python scripts/upstream_baseline.py /path/to/firefox --mode curated
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SUITE = ROOT / "tests" / "playwright-upstream"
EXCLUSIONS_PATH = ROOT / "tests" / "gates" / "tck_exclusions.json"

# Ensure sibling scripts are importable whether invoked directly or as `scripts.upstream_baseline`.
_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import upstream_regressions  # noqa: E402


def wanted_modules(suite_dir: pathlib.Path | None = None) -> list[str]:
    """Scan every ``playwright.*`` module imported by the upstream suite."""
    root = (suite_dir or SUITE).resolve()
    found: set[str] = set()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in re.findall(r"(?:from|import)\s+(playwright[\w.]*)", text):
            parts = match.split(".")
            for idx in range(1, len(parts) + 1):
                found.add(".".join(parts[:idx]))
    return sorted(found)


PLUGIN = '''"""Loaded with -p before the suite's conftest to alias playwright -> invisible_playwright._pw."""
import os
import pathlib
import sys

_SRC = __SRC_DIR__
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import invisible_playwright._pw as _pw

_NAMES = __NAMES__


class _Absent:
    """A module our client deliberately removed, explaining why when called."""

    def __init__(self, name, why):
        self.__name__ = name
        self._why = why

    def __getattr__(self, attr):
        why = self._why
        name = self.__name__

        def gone(*args, **kwargs):
            raise RuntimeError(
                "%s.%s does not exist in invisible_playwright: %s. This suite "
                "is Playwright's own and tests components this package removed "
                "(such as the Node driver), so reaching this name is an "
                "expected perimeter refusal rather than a defect."
                % (name, attr, why)
            )

        gone.__name__ = attr
        return gone


sys.modules["playwright"] = _pw
for _name in _NAMES:
    if _name == "playwright":
        continue
    _tail = _name.split(".", 1)[1]
    try:
        _mod = __import__("invisible_playwright._pw." + _tail, fromlist=["_"])
    except ImportError as _failure:
        _mod = _Absent(_name, str(_failure))
    sys.modules[_name] = _mod


def pytest_sessionstart(session):
    """Pin Firefox and Chromium launches to the configured engine binaries."""
    ff_binary = os.environ.get("INVPW_BINARY_PATH") or ""
    cr_binary = os.environ.get("INVPW_CHROMIUM_BINARY_PATH") or ""
    if not ff_binary and not cr_binary:
        return

    from invisible_playwright._pw._impl import browser_type as _bt

    if getattr(_bt.BrowserType, "_invpw_tck_patched", False):
        return

    orig_launch = _bt.BrowserType.launch
    orig_launch_persistent = _bt.BrowserType.launch_persistent_context

    def _binary_for(bt_self):
        name = getattr(bt_self, "name", "")
        if name == "chromium":
            return cr_binary
        if name == "firefox":
            return ff_binary
        return ff_binary or cr_binary

    async def launch(self, *args, **kwargs):
        binary = _binary_for(self)
        if binary:
            if args:
                if not args[0]:
                    args = (binary, *args[1:])
            elif not kwargs.get("executable_path"):
                kwargs["executable_path"] = binary
        return await orig_launch(self, *args, **kwargs)

    async def launch_persistent_context(self, *args, **kwargs):
        binary = _binary_for(self)
        if binary:
            if len(args) >= 3:
                if not args[2]:
                    args = (*args[:2], binary, *args[3:])
            elif not kwargs.get("executable_path"):
                kwargs["executable_path"] = binary
        return await orig_launch_persistent(self, *args, **kwargs)

    _bt.BrowserType.launch = launch
    _bt.BrowserType.launch_persistent_context = launch_persistent_context
    _bt.BrowserType._invpw_tck_patched = True
'''


def render_plugin(
    names: list[str],
    *,
    src_dir: pathlib.Path | None = None,
) -> str:
    """Render the alias pytest plugin source for the given module list."""
    src = str((src_dir or (ROOT / "src")).resolve())
    return (
        PLUGIN.replace("__NAMES__", repr(names))
        .replace("__SRC_DIR__", repr(src))
    )


def write_plugin(
    suite_dir: pathlib.Path | None = None,
    out_path: pathlib.Path | None = None,
) -> pathlib.Path:
    """Generate the runtime alias pytest plugin and return its path."""
    out = out_path if out_path is not None else (ROOT / "scripts" / "_upstream_alias.py")
    names = wanted_modules(suite_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(render_plugin(names).encode("utf-8"))
    return out


def choose_temp_root() -> pathlib.Path:
    """Use /dev/shm on Linux when writable, else fall back to system temp."""
    if sys.platform.startswith("linux"):
        shm = pathlib.Path("/dev/shm")
        if shm.is_dir() and os.access(shm, os.W_OK):
            return shm
    return pathlib.Path(tempfile.gettempdir())


def load_curated_files(
    exclusions_path: pathlib.Path = EXCLUSIONS_PATH,
) -> list[str]:
    """Load the curated dual-engine zero-failure sync file list."""
    data = json.loads(exclusions_path.read_text(encoding="utf-8"))
    files = data.get("curated_sync_files")
    if not isinstance(files, list) or not files:
        raise ValueError(f"Invalid or empty curated_sync_files in {exclusions_path}")
    return [str(item) for item in files]


def select_files(
    suite_dir: pathlib.Path,
    *,
    mode: str,
    which: str = "sync",
    exclusions_path: pathlib.Path = EXCLUSIONS_PATH,
) -> list[str]:
    """Return sorted relative paths of upstream test files to execute."""
    resolved_suite = suite_dir.resolve()
    if mode == "curated":
        rel_files = load_curated_files(exclusions_path)
        missing = [rel for rel in rel_files if not (resolved_suite / rel).is_file()]
        if missing:
            raise FileNotFoundError(
                f"Curated TCK file(s) missing under {suite_dir}: {missing[:5]}"
            )
        return rel_files

    target_rel = {"sync": "tests/sync", "async": "tests/async", "all": "tests"}[which]
    base = resolved_suite / target_rel
    if not base.is_dir():
        raise FileNotFoundError(f"Upstream test directory not found: {base}")
    return sorted(
        str(p.relative_to(resolved_suite)).replace("\\", "/")
        for p in base.rglob("test_*.py")
    )


def merge_junit_xmls(
    xml_paths: list[pathlib.Path],
    out_path: pathlib.Path,
    *,
    suite_name: str = "upstream-tck",
) -> dict[str, int]:
    """Merge per-file JUnit XML reports into one clean JUnit XML file."""
    merged_root = ET.Element("testsuites", {"name": suite_name})
    merged_suite = ET.SubElement(merged_root, "testsuite", {"name": suite_name})

    total_tests = 0
    total_failures = 0
    total_errors = 0
    total_skipped = 0
    total_time = 0.0

    for xml_path in sorted(xml_paths):
        if not xml_path.is_file():
            continue
        text = xml_path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            continue
        for case in root.iter("testcase"):
            merged_suite.append(case)
            total_tests += 1
            try:
                total_time += float(case.get("time") or 0.0)
            except ValueError:
                pass
            for child in case:
                if child.tag == "failure":
                    total_failures += 1
                    break
                if child.tag == "error":
                    total_errors += 1
                    break
                if child.tag == "skipped":
                    total_skipped += 1
                    break

    merged_suite.set("tests", str(total_tests))
    merged_suite.set("failures", str(total_failures))
    merged_suite.set("errors", str(total_errors))
    merged_suite.set("skipped", str(total_skipped))
    merged_suite.set("time", f"{total_time:.3f}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tree = ET.ElementTree(merged_root)
    tree.write(out_path, encoding="utf-8", xml_declaration=True)
    return {
        "tests": total_tests,
        "passed": max(0, total_tests - total_failures - total_errors - total_skipped),
        "failed": total_failures,
        "error": total_errors,
        "skipped": total_skipped,
    }


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Terminate an entire subprocess session cleanly with SIGKILL on POSIX."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            proc.kill()
        except OSError:
            pass


def _count(text: str) -> dict[str, int]:
    """Parse counts from pytest's summary line, or return {} when absent."""
    last = None
    for line in text.splitlines():
        if re.search(r"\d+ (passed|failed|error|skipped)", line):
            last = line
    if not last:
        return {}
    out: dict[str, int] = {}
    for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped)", last):
        out["error" if word.startswith("error") else word] = int(number)
    return out


def _summarise(counts: dict[str, int]) -> str:
    return " ".join("%s=%d" % (k, v) for k, v in sorted(counts.items()) if v)


def _xml_counts(xml_path: pathlib.Path) -> dict[str, int] | None:
    """Extract per-file counts from its JUnit XML, or None if unreadable."""
    if not xml_path.is_file():
        return None
    text = xml_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        file_outcomes = upstream_regressions.outcomes(text)
    except ET.ParseError:
        return None
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    for status in file_outcomes.values():
        if status in counts:
            counts[status] += 1
    return counts


def _resolve_junit_target(
    junit_arg: str | None,
    browser: str,
    *,
    multi_browser: bool,
    fallback_dir: pathlib.Path,
) -> pathlib.Path:
    """Determine the merged JUnit XML output path for one browser."""
    if not junit_arg:
        return fallback_dir / f"merged-{browser}.xml"
    path = pathlib.Path(junit_arg).resolve()
    if not multi_browser:
        return path
    if path.is_dir() or not path.suffix:
        return path / f"tck-{browser}.xml"
    return path.with_name(f"{path.stem}-{browser}{path.suffix}")


def _run_one_file(
    *,
    rel_file: str,
    index: int,
    browser: str,
    suite_dir: pathlib.Path,
    plugin_module: str,
    base_env: dict[str, str],
    per_test_timeout: str,
    file_timeout: float,
    selection: str | None,
    run_tmp: pathlib.Path,
    slot_pool: "queue.Queue[int]",
    use_xvfb: bool,
) -> dict:
    slot = slot_pool.get()
    worker_tmp = run_tmp / f"{browser}-w{index:04d}"
    worker_tmp.mkdir(parents=True, exist_ok=True)
    xml_out = run_tmp / f"{browser}-xml" / (
        f"{index:04d}__{rel_file.replace('/', '__').removesuffix('.py')}.xml"
    )
    xml_out.parent.mkdir(parents=True, exist_ok=True)

    argv = [
        sys.executable,
        "-m",
        "pytest",
        rel_file,
        "-o",
        "addopts=",
        "-p",
        plugin_module,
        "--browser",
        browser,
        "-p",
        "no:cacheprovider",
        "--timeout",
        per_test_timeout,
        "--timeout-method",
        "thread",
        "-q",
        "--no-header",
        "-rN",
        "--junitxml",
        str(xml_out),
    ]
    if selection:
        argv += ["-k", selection]

    if use_xvfb:
        display_base = 100 + (os.getpid() % 40) * 20 + slot * 2
        auth_file = worker_tmp / "Xauthority"
        argv = [
            "xvfb-run",
            "-a",
            "-n",
            str(display_base),
            "-f",
            str(auth_file),
            "-s",
            "-screen 0 1920x1080x24",
            *argv,
        ]

    env = dict(base_env)
    env["TMPDIR"] = str(worker_tmp)
    env["TEMP"] = str(worker_tmp)
    env["TMP"] = str(worker_tmp)

    started = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    returncode = -1
    proc: subprocess.Popen | None = None
    try:
        popen_kwargs: dict = {
            "cwd": str(suite_dir),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **popen_kwargs)
        try:
            stdout, stderr = proc.communicate(timeout=file_timeout)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            returncode = -9
    finally:
        if proc is not None:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(worker_tmp, ignore_errors=True)
        slot_pool.put(slot)

    elapsed = time.monotonic() - started
    output = (stdout or "") + "\n" + (stderr or "")
    counts = _xml_counts(xml_out)
    text_counts = _count(output)
    if counts is None:
        counts = text_counts

    # Exit code 5 is pytest's "no tests collected" (valid only with -k filtering).
    deselected_empty = bool(selection) and returncode == 5
    has_cases = bool(counts) and sum(counts.values()) > 0
    died = timed_out or (
        not deselected_empty
        and (
            not has_cases
            or (
                returncode not in (0, 1)
                and counts.get("failed", 0) == 0
                and counts.get("error", 0) == 0
            )
        )
    )
    return {
        "file": rel_file,
        "counts": counts or {},
        "xml": xml_out,
        "returncode": returncode,
        "timed_out": timed_out,
        "died": died,
        "elapsed": elapsed,
        "tail": "\n".join(output.strip().splitlines()[-12:]),
    }


def _run_browser(
    *,
    browser: str,
    files: list[str],
    suite_dir: pathlib.Path,
    plugin_dir: pathlib.Path,
    plugin_module: str,
    firefox_binary: str | None,
    chromium_binary: str | None,
    mode: str,
    workers: int,
    timeout: str,
    selection: str | None,
    junit_out: pathlib.Path,
    check_regressions: bool,
    run_tmp: pathlib.Path,
) -> int:
    env = dict(os.environ)
    if firefox_binary:
        env["INVPW_BINARY_PATH"] = firefox_binary
    if chromium_binary:
        env["INVPW_CHROMIUM_BINARY_PATH"] = chromium_binary
    # Prepend generated plugin dir, repo root, and THIS checkout's src/.
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [str(plugin_dir), str(ROOT), str(ROOT / "src")]
    if existing_pp:
        pp_parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    use_xvfb = (
        sys.platform.startswith("linux")
        and not env.get("DISPLAY")
        and shutil.which("xvfb-run") is not None
    )
    per_test_s = float(timeout)
    file_timeout = max(300.0, per_test_s * 8.0)
    max_workers = max(1, min(workers, len(files)))
    slot_pool: "queue.Queue[int]" = queue.Queue()
    for slot in range(max_workers):
        slot_pool.put(slot)

    print(
        f"=== TCK [{browser}] mode={mode} files={len(files)} "
        f"workers={max_workers} timeout={timeout}s xvfb={use_xvfb} ===",
        flush=True,
    )

    totals = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    died: list[str] = []
    xml_paths: list[pathlib.Path] = []
    started = time.monotonic()

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                _run_one_file,
                rel_file=rel,
                index=idx,
                browser=browser,
                suite_dir=suite_dir,
                plugin_module=plugin_module,
                base_env=env,
                per_test_timeout=timeout,
                file_timeout=file_timeout,
                selection=selection,
                run_tmp=run_tmp,
                slot_pool=slot_pool,
                use_xvfb=use_xvfb,
            ): (idx, rel)
            for idx, rel in enumerate(files, 1)
        }
        completed = 0
        for future in concurrent.futures.as_completed(future_map):
            res = future.result()
            completed += 1
            rel = res["file"]
            counts = res["counts"]
            for key in totals:
                totals[key] += counts.get(key, 0)
            if res["xml"].is_file():
                xml_paths.append(res["xml"])
            if res["died"]:
                died.append(rel)
                tag = "TIMEOUT" if res["timed_out"] else f"DIED (rc={res['returncode']})"
                print(
                    f"  {completed:3d}/{len(files)}  {rel:<60s} {tag} ({res['elapsed']:.1f}s)",
                    flush=True,
                )
                if res["tail"]:
                    for line in res["tail"].splitlines()[-6:]:
                        print(f"      | {line}", flush=True)
            else:
                summary = _summarise(counts) or "deselected"
                print(
                    f"  {completed:3d}/{len(files)}  {rel:<60s} {summary} ({res['elapsed']:.1f}s)",
                    flush=True,
                )
                if mode == "curated" and (
                    counts.get("failed", 0) > 0 or counts.get("error", 0) > 0
                ):
                    if res["xml"].is_file():
                        f_out = upstream_regressions.outcomes(
                            res["xml"].read_text(encoding="utf-8", errors="replace")
                        )
                        for tid, st in sorted(f_out.items()):
                            if st in ("failed", "error"):
                                print(f"      FAIL [{st}] {tid}", flush=True)

    merge_junit_xmls(xml_paths, junit_out, suite_name=f"upstream-tck-{browser}")
    elapsed_total = time.monotonic() - started
    print(
        f"TOTAL [{browser}]  passed={totals['passed']} failed={totals['failed']} "
        f"error={totals['error']} skipped={totals['skipped']} died={len(died)} "
        f"elapsed={elapsed_total:.1f}s junit={junit_out}",
        flush=True,
    )
    if died:
        print(f"DIED [{browser}] ({len(died)} file(s)):", flush=True)
        for item in sorted(died):
            print(f"  - {item}", flush=True)

    rc = 0
    if mode == "curated":
        if totals["failed"] > 0 or totals["error"] > 0 or died:
            rc = 1
    elif died:
        rc = 1

    if check_regressions:
        ref_path = upstream_regressions.reference_path(browser=browser)
        if not ref_path.is_file():
            print(f"ERROR: baseline reference not found: {ref_path}", flush=True)
            return 2
        before = json.loads(ref_path.read_text(encoding="utf-8"))
        after = upstream_regressions.outcomes_from_path(junit_out)
        regressions, repairs, _gone = upstream_regressions.compare(before, after)
        for test_id, was, is_now in regressions:
            print(f"REGRESSION [{browser}]  {test_id}: {was} -> {is_now}", flush=True)
        if repairs:
            print(
                f"REPAIRS [{browser}]: {len(repairs)} previously non-passing test(s) now pass.",
                flush=True,
            )
        if regressions:
            print(
                f"UPSTREAM REGRESSIONS [{browser}]: {len(regressions)} regression(s) detected!",
                flush=True,
            )
            rc = 1
        else:
            print(
                f"UPSTREAM REGRESSIONS [{browser}]: none "
                f"(checked {len(after)} tests against {ref_path.name}).",
                flush=True,
            )

    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "binary",
        nargs="?",
        default=None,
        help="Optional positional Firefox binary (backward compatibility; alias for --firefox-binary).",
    )
    parser.add_argument(
        "--browser",
        default="firefox",
        choices=("firefox", "chromium", "all"),
        help="Browser engine(s) to test (default: firefox).",
    )
    parser.add_argument(
        "--firefox-binary",
        default=None,
        help="Path to patched Firefox binary (defaults to INVPW_BINARY_PATH).",
    )
    parser.add_argument(
        "--chromium-binary",
        default=None,
        help="Path to patched Chromium binary (defaults to INVPW_CHROMIUM_BINARY_PATH).",
    )
    parser.add_argument(
        "--suite-dir",
        default=None,
        help="Path to upstream playwright-python checkout "
             "(defaults to INVPW_UPSTREAM_TCK_DIR or tests/playwright-upstream).",
    )
    parser.add_argument(
        "--mode",
        default="curated",
        choices=("curated", "full"),
        help="curated = zero-failure green gate; full = entire upstream arm (default: curated).",
    )
    parser.add_argument(
        "--which",
        default="sync",
        choices=("sync", "async", "all"),
        help="Upstream test arm for --mode full (default: sync).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Parallel per-file worker processes (default: 8).",
    )
    parser.add_argument(
        "-k",
        dest="selection",
        default=None,
        help="Optional pytest -k expression.",
    )
    parser.add_argument(
        "--timeout",
        default="50",
        help="Per-test pytest-timeout in seconds (default: 50).",
    )
    parser.add_argument(
        "--junit-xml",
        dest="junit",
        default=None,
        help="Write a merged JUnit XML report (per browser when --browser all).",
    )
    parser.add_argument(
        "--check-regressions",
        action="store_true",
        help="Compare outcomes against tests/gates/tck_baseline_<browser>.json.",
    )
    parser.add_argument(
        "--per-file",
        action="store_true",
        help="Accepted for backward compatibility (per-file process pool is always active).",
    )
    args = parser.parse_args(argv)

    suite_raw = args.suite_dir or os.environ.get("INVPW_UPSTREAM_TCK_DIR") or str(SUITE)
    suite_dir = pathlib.Path(suite_raw).resolve()
    if not suite_dir.is_dir():
        print(
            f"ERROR: upstream TCK suite directory not found: {suite_dir}\n"
            f"Run `python scripts/fetch_upstream_tck.py` first or pass --suite-dir.",
            file=sys.stderr,
        )
        return 2

    ff_binary = args.firefox_binary or args.binary or os.environ.get("INVPW_BINARY_PATH")
    cr_binary = args.chromium_binary or os.environ.get("INVPW_CHROMIUM_BINARY_PATH")
    browsers = ["firefox", "chromium"] if args.browser == "all" else [args.browser]

    if "firefox" in browsers and (not ff_binary or not pathlib.Path(ff_binary).exists()):
        print(
            f"ERROR: Firefox binary not found ({ff_binary!r}). "
            "Pass --firefox-binary or set INVPW_BINARY_PATH.",
            file=sys.stderr,
        )
        return 2
    if "chromium" in browsers and (not cr_binary or not pathlib.Path(cr_binary).exists()):
        print(
            f"ERROR: Chromium binary not found ({cr_binary!r}). "
            "Pass --chromium-binary or set INVPW_CHROMIUM_BINARY_PATH.",
            file=sys.stderr,
        )
        return 2

    files = select_files(suite_dir, mode=args.mode, which=args.which)
    if not files:
        print("ERROR: zero upstream test files selected.", file=sys.stderr)
        return 2

    temp_root = choose_temp_root()
    run_tmp = pathlib.Path(tempfile.mkdtemp(prefix="invpw-tck-", dir=str(temp_root)))
    try:
        plugin_module = "_invpw_upstream_alias"
        plugin_path = write_plugin(
            suite_dir=suite_dir,
            out_path=run_tmp / f"{plugin_module}.py",
        )
        print(f"suite: {suite_dir}", flush=True)
        print(f"plugin: {plugin_path} (temp root: {temp_root})", flush=True)

        overall_rc = 0
        for browser in browsers:
            junit_out = _resolve_junit_target(
                args.junit,
                browser,
                multi_browser=len(browsers) > 1,
                fallback_dir=run_tmp,
            )
            rc = _run_browser(
                browser=browser,
                files=files,
                suite_dir=suite_dir,
                plugin_dir=run_tmp,
                plugin_module=plugin_module,
                firefox_binary=ff_binary,
                chromium_binary=cr_binary,
                mode=args.mode,
                workers=args.workers,
                timeout=str(args.timeout),
                selection=args.selection,
                junit_out=junit_out,
                check_regressions=args.check_regressions,
                run_tmp=run_tmp,
            )
            if rc != 0:
                overall_rc = rc
        return overall_rc
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
