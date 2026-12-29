"""Unit tests for symmetrical Chromium pre-launch seal enforcement and CLI fetch --backend."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from invisible_playwright import cli
from invisible_playwright._cdp import engine as cdp_engine
from invisible_playwright._cdp.engine import EngineMismatch, resolve_chromium_executable


def _make_exe(path: Path, body: bytes) -> tuple[Path, str, int]:
    path.write_bytes(body)
    path.chmod(0o755)
    return path, hashlib.sha256(body).hexdigest(), len(body)


def test_resolve_chromium_executable_enforces_seal_for_binary_path_and_env(
    tmp_path: Path, monkeypatch
) -> None:
    good, sha, size = _make_exe(
        tmp_path / "chrome",
        b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\nexit 0\n",
    )
    bad, _, _ = _make_exe(
        tmp_path / "wrong-chrome",
        b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\n# mismatch\nexit 0\n",
    )
    stock, stock_sha, stock_size = _make_exe(
        tmp_path / "stock-chrome",
        b"#!/bin/sh\necho stock\n",
    )

    seal_path = tmp_path / "chromium-seal.json"
    seal_path.write_text(
        json.dumps(
            {
                "schema": 2,
                "engine": "chromium",
                "tag": "chromium-local-r2",
                "version": "159.0.8154.112",
                "binary_sha256": sha,
                "binary_size": size,
                "assets": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("INVISIBLE_CHROMIUM_SEAL_FILE", str(seal_path))

    # 1. Explicit binary_path matching seal passes.
    assert resolve_chromium_executable(good) == good.resolve()

    # 2. Explicit binary_path with mismatched binary_sha256 is refused.
    with pytest.raises(EngineMismatch, match="binary sha256 mismatch"):
        resolve_chromium_executable(bad)

    # 3. Env override (INVPW_CHROMIUM_BINARY_PATH) also enforces seal.
    monkeypatch.setenv("INVPW_CHROMIUM_BINARY_PATH", str(good))
    assert resolve_chromium_executable(None) == good.resolve()
    monkeypatch.setenv("INVPW_CHROMIUM_BINARY_PATH", str(bad))
    with pytest.raises(EngineMismatch, match="binary sha256 mismatch"):
        resolve_chromium_executable(None)
    monkeypatch.delenv("INVPW_CHROMIUM_BINARY_PATH", raising=False)

    # 4. Stock Chrome without provenance marker is refused even if sha matches.
    stock_seal = tmp_path / "stock-seal.json"
    stock_seal.write_text(
        json.dumps(
            {
                "schema": 2,
                "engine": "chromium",
                "tag": "chromium-stock-r1",
                "version": "159.0.8154.112",
                "binary_sha256": stock_sha,
                "binary_size": stock_size,
                "assets": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(EngineMismatch, match="provenance"):
        resolve_chromium_executable(stock, seal_path=stock_seal)


def test_cli_fetch_backend_flag_selects_firefox_chromium_or_all(
    monkeypatch, capsys
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cli, "_fetch_firefox", lambda: (calls.append("firefox"), Path("/tmp/ff"))[1])
    monkeypatch.setattr(cli, "_fetch_chromium", lambda: (calls.append("chromium"), Path("/tmp/cr"))[1])
    monkeypatch.setattr(cli, "_prefetch_geoip", lambda: calls.append("geoip"))

    assert cli.main(["fetch", "--backend", "chromium"]) == 0
    assert calls == ["chromium", "geoip"]
    assert capsys.readouterr().out.strip() == str(Path("/tmp/cr"))

    calls.clear()
    assert cli.main(["fetch", "--backend", "all"]) == 0
    assert calls == ["firefox", "chromium", "geoip"]
    assert capsys.readouterr().out.strip().splitlines() == [str(Path("/tmp/ff")), str(Path("/tmp/cr"))]


def test_cli_version_prints_chromium_seal_digest_and_origin(capsys) -> None:
    assert cli.main(["version"]) == 0
    out = capsys.readouterr().out
    assert "chromium_engine" in out
    assert "chromium_seal" in out
    assert cdp_engine.active_chromium_seal().digest[:12] in out
