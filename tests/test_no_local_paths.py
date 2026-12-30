"""Permanent guard: no local developer filesystem path may ever be committed."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Placeholders legitimately used in docs and synthetic unit tests.
_ALLOWED_HOME_USERS = frozenset(
    {
        "you",
        "user",
        "u",
        "foo",
        "bar",
        "alice",
        "bob",
        "runner",
        "desktop",
        "app",
        "nonexistent",
        "me",
        "example",
        "test",
        "ci",
    }
)

_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/(?:home|Users)/([A-Za-z0-9_.-]+)/")
_FORBIDDEN_ABSOLUTE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Data|playground)/[A-Za-z0-9_.-]+/"
)

_SKIP_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mmdb", ".gz", ".xz", ".zip", ".mp4"}
)


def _iter_repo_files() -> list[Path]:
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "-z"], cwd=ROOT, stderr=subprocess.DEVNULL
        )
        return [ROOT / p for p in out.decode("utf-8", "replace").split(chr(0)) if p]  # git -z NUL delimiter
    except Exception:  # noqa: BLE001
        files: list[Path] = []
        for sub in ("src", "scripts", "tests", "docs"):
            base = ROOT / sub
            if base.is_dir():
                files.extend(p for p in base.rglob("*") if p.is_file())
        return files


@pytest.mark.unit
def test_repository_contains_no_local_developer_paths() -> None:
    offenders: list[str] = []
    for path in _iter_repo_files():
        if path.suffix.lower() in _SKIP_SUFFIXES or not path.is_file():
            continue
        if "playwright-upstream" in path.parts or "vendor" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in _HOME_PATH_RE.finditer(line):
                # Ignore URLs like https://.../news/home/2020...
                prefix = line[max(0, m.start() - 12) : m.start()]
                if "://" in line[: m.start()] and not prefix.endswith((" ", '"', "'", "(", "=")):
                    continue
                user = m.group(1)
                if user.lower() not in _ALLOWED_HOME_USERS and not user.isdigit():
                    offenders.append(f"{rel}:{lineno}: {m.group(0)}")
            for m in _FORBIDDEN_ABSOLUTE_RE.finditer(line):
                offenders.append(f"{rel}:{lineno}: {m.group(0)}")
    assert not offenders, (
        "Local developer paths found in repository files (must never be committed):\n  "
        + "\n  ".join(offenders[:20])
    )
