"""Fetch and verify the pinned upstream microsoft/playwright-python TCK suite.

Stdlib-only helper so CI caches and local developers materialize the exact
pinned Playwright test suite into ``tests/playwright-upstream`` (gitignored,
excluded from pytest discovery and hatch sdist) without ever mutating it.

Examples:
    python scripts/fetch_upstream_tck.py
    python scripts/fetch_upstream_tck.py --dest /tmp/pw-tck
    python scripts/fetch_upstream_tck.py --from-local /path/to/playwright-python-1.66.1
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PIN_FILE = ROOT / "scripts" / "playwright_pin.txt"
DEFAULT_DEST = ROOT / "tests" / "playwright-upstream"
UPSTREAM_REPO = "https://github.com/microsoft/playwright-python.git"

# Explicit version -> commit SHA lock table so every pin bump is reviewed.
PINNED_COMMITS: dict[str, str] = {
    "1.66.1": "fd003768bd6f407ff2a9b9625df072d759031af7",
}


def pinned_version(pin_file: pathlib.Path = PIN_FILE) -> str:
    """Read the pinned Playwright version from ``scripts/playwright_pin.txt``."""
    raw = pin_file.read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError(f"Empty Playwright version pin in {pin_file}")
    return raw


def expected_commit(
    version: str | None = None,
    *,
    pin_file: pathlib.Path = PIN_FILE,
) -> tuple[str, str, str]:
    """Return ``(version, tag, commit_sha)`` for the pinned Playwright release."""
    ver = version if version is not None else pinned_version(pin_file)
    sha = PINNED_COMMITS.get(ver)
    if not sha:
        known = ", ".join(sorted(PINNED_COMMITS))
        raise ValueError(
            f"Playwright version {ver!r} has no locked commit SHA in "
            f"PINNED_COMMITS (known: {known}). Update PINNED_COMMITS explicitly."
        )
    return ver, f"v{ver}", sha


def git_head(repo_dir: pathlib.Path) -> str | None:
    """Return the resolved ``HEAD`` commit SHA of ``repo_dir``, or None."""
    if not repo_dir.exists():
        return None
    resolved = repo_dir.resolve()
    try:
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    return sha or None


def _remove_dest(dest: pathlib.Path) -> None:
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)


def fetch_tck(
    *,
    dest: pathlib.Path = DEFAULT_DEST,
    from_local: pathlib.Path | None = None,
    copy_local: bool = False,
    force: bool = False,
    repo_url: str = UPSTREAM_REPO,
    pin_file: pathlib.Path = PIN_FILE,
) -> tuple[str, str]:
    """Ensure ``dest`` points to the exact pinned upstream TCK commit.

    Returns ``(status, sha)`` where ``status`` is ``"UP_TO_DATE"``,
    ``"LINKED"``, ``"COPIED"``, or ``"CLONED"``.
    """
    ver, tag, expected_sha = expected_commit(pin_file=pin_file)

    if dest.exists() or dest.is_symlink():
        current = git_head(dest)
        if current == expected_sha:
            return "UP_TO_DATE", expected_sha
        if not force:
            raise RuntimeError(
                f"Destination {dest} already exists at commit {current!r}, "
                f"expected {expected_sha} ({tag}). Pass --force to replace it."
            )
        _remove_dest(dest)

    dest.parent.mkdir(parents=True, exist_ok=True)

    if from_local is not None:
        src = from_local.resolve()
        if not src.exists():
            raise FileNotFoundError(f"Local TCK source does not exist: {src}")
        src_sha = git_head(src)
        if src_sha != expected_sha:
            raise RuntimeError(
                f"Local TCK source {src} is at commit {src_sha!r}, "
                f"expected {expected_sha} ({tag})."
            )
        if copy_local:
            shutil.copytree(src, dest, symlinks=True)
            actual = git_head(dest)
            if actual != expected_sha:
                raise RuntimeError(
                    f"Copied TCK at {dest} resolved to {actual!r}, "
                    f"expected {expected_sha}."
                )
            return "COPIED", expected_sha
        os.symlink(str(src), str(dest), target_is_directory=True)
        actual = git_head(dest)
        if actual != expected_sha:
            _remove_dest(dest)
            raise RuntimeError(
                f"Linked TCK at {dest} resolved to {actual!r}, "
                f"expected {expected_sha}."
            )
        return "LINKED", expected_sha

    cmd = [
        "git",
        "clone",
        "--depth",
        "1",
        "--branch",
        tag,
        "--single-branch",
        repo_url,
        str(dest),
    ]
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git clone of {repo_url} at {tag} failed with exit code {proc.returncode}"
        )
    actual = git_head(dest)
    if actual != expected_sha:
        raise RuntimeError(
            f"Cloned {tag} commit mismatch at {dest}: got {actual!r}, "
            f"expected {expected_sha} (Playwright {ver})."
        )
    return "CLONED", expected_sha


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and verify the pinned upstream Playwright Python TCK."
    )
    parser.add_argument(
        "--dest",
        type=pathlib.Path,
        default=DEFAULT_DEST,
        help="Destination directory (default: tests/playwright-upstream).",
    )
    parser.add_argument(
        "--from-local",
        type=pathlib.Path,
        default=None,
        help="Reuse an existing local playwright-python checkout (symlink by default).",
    )
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy instead of symlinking when --from-local is provided.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace --dest if it exists at a different commit.",
    )
    args = parser.parse_args(argv)

    try:
        ver, tag, _ = expected_commit()
        status, sha = fetch_tck(
            dest=args.dest,
            from_local=args.from_local,
            copy_local=args.copy,
            force=args.force,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"{status} {args.dest} (playwright {ver}, {tag}, {sha})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
