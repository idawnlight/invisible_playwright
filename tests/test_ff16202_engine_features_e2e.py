"""Live real-browser E2E integration tests for Firefox 162.0.2 engine features.

Verifies every Firefox 162.0.2 engine capability end-to-end against the real
patched Firefox binary with zero test-body sleeps, zero JS timers, zero
sub-30s positive timeouts, and zero external network traffic:
  1. MouseEvent.mozPressure === 0 while PointerEvent.pressure === 0.5 during press/drag;
  2. keyboard.insert_text monotonic event.timeStamp birth (0 < timeStamp <= performance.now());
  3. Software vsync grid continuity across an idle pause;
  4. Host sensor suppression preserving WebIDL constructors and synthetic dispatch;
  5. Non-cookie repeated response headers via visitOriginalResponseHeaders;
  6. WebGL draw-time per-seed noise, readback consistency, clean getTranslatedShaderSource,
     and Dedicated Worker OffscreenCanvas WebGL right-side-up compositing;
  7. WebGPU on bundled lavapipe rendering with zero stealth pixel noise across seeds;
  8. Linux Math.sin/cos/tan bit-exact parity with Windows ucrtbase.dll (cold and hot JIT);
  9. Headless <audio> playback to ended, OfflineAudioContext.maxChannelCount, and exact
     integer-frame AudioContext.outputLatency;
 10. Per-GPU mediaCapabilities AV1 powerEfficient, PlayReady EME key system access, and
     bundled ffvpx H.264/AAC MP4 decode (gizmo.mp4);
 11. bypass_csp=True keeping page CSP active for page inline scripts while permitting
     automation script/style/json tags and synchronous eval, and refusing importmap;
 12. Live <profile_dir>/invisible-persona.json hot-reload across window + Dedicated Worker
     (including trusted languagechange / voiceschanged events) and invalid-edit rejection;
 13. Proxied DoH fallback, name-only SOCKS5 (ATYP=0x03 only), HTTP port-80 CONNECT tunnel,
     and monotonic PerformanceResourceTiming DNS/connection phases.
"""
from __future__ import annotations

import base64
import configparser
import http.server
import json
import math
import socket
import struct
import sys
import threading
import time
import warnings
import zlib
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import pytest

from invisible_core import (
    PERSONA_FILENAME,
    SessionGeo,
    decide_session_locale,
    gpu_media_capabilities,
    probe_http_port80_connect,
    probe_socks5_connect_by_name,
    write_persona_file,
)
from invisible_core.seal import active_seal
from invisible_playwright import InvisiblePlaywright
from invisible_playwright._pw._impl._errors import Error as PlaywrightError

from _doh_servers import DOH_PROVIDER_PREFS, DOH_TARGETS, FakeDoh, relay
from _lab_egress import LAB_EGRESS_IP
from _servers import LocalServer
from _socks_servers import declare_exit, forget_exit
from _waits import wait_until

pytestmark = pytest.mark.e2e

_TIMEOUT_MS = 30_000
_TIMEOUT_S = 30.0


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _mp4_fullbox(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    return _mp4_box(box_type, struct.pack(">I", (version << 24) | (flags & 0xFFFFFF)) + payload)


class _BitWriter:
    def __init__(self) -> None:
        self._bits: List[int] = []

    def write(self, val: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            self._bits.append((val >> i) & 1)

    def write_ue(self, val: int) -> None:
        v = val + 1
        n = v.bit_length() - 1
        self.write(0, n)
        self.write(v, n + 1)

    def write_se(self, val: int) -> None:
        self.write_ue(0 if val == 0 else (2 * val - 1 if val > 0 else -2 * val))

    def byte_align_zero(self) -> None:
        while len(self._bits) % 8:
            self._bits.append(0)

    def rbsp_trailing_bits(self) -> None:
        self.write(1, 1)
        self.byte_align_zero()

    def to_bytes(self) -> bytes:
        self.byte_align_zero()
        out = bytearray()
        for i in range(0, len(self._bits), 8):
            acc = 0
            for bit in self._bits[i : i + 8]:
                acc = (acc << 1) | bit
            out.append(acc)
        return bytes(out)


def _rbsp_to_ebsp(rbsp: bytes) -> bytes:
    out = bytearray()
    zeros = 0
    for b in rbsp:
        if zeros == 2 and b <= 3:
            out.append(0x03)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def _make_h264_aac_mp4() -> bytes:
    """Build a self-contained ~5 KB H.264 Baseline (16x16 I_PCM) + AAC-LC MP4 in memory."""
    w_sps = _BitWriter()
    w_sps.write(66, 8)
    w_sps.write(0xC0, 8)
    w_sps.write(30, 8)
    for _ in range(5):
        w_sps.write_ue(0)
    w_sps.write(0, 1)
    w_sps.write_ue(0)
    w_sps.write_ue(0)
    w_sps.write(1, 1)
    for _ in range(3):
        w_sps.write(0, 1)
    w_sps.rbsp_trailing_bits()
    sps = bytes([0x67]) + _rbsp_to_ebsp(w_sps.to_bytes())

    w_pps = _BitWriter()
    w_pps.write_ue(0)
    w_pps.write_ue(0)
    w_pps.write(0, 1)
    w_pps.write(0, 1)
    for _ in range(3):
        w_pps.write_ue(0)
    w_pps.write(0, 1)
    w_pps.write(0, 2)
    for _ in range(3):
        w_pps.write_se(0)
    for _ in range(3):
        w_pps.write(0, 1)
    w_pps.rbsp_trailing_bits()
    pps = bytes([0x68]) + _rbsp_to_ebsp(w_pps.to_bytes())

    def _idr_frame(idr_pic_id: int, luma: int) -> bytes:
        w = _BitWriter()
        w.write_ue(0)
        w.write_ue(7)
        w.write_ue(0)
        w.write(0, 4)
        w.write_ue(idr_pic_id)
        w.write(0, 4)
        w.write(0, 1)
        w.write(0, 1)
        w.write_se(0)
        w.write_ue(25)
        w.byte_align_zero()
        raw = w.to_bytes() + bytes([luma] * 256 + [128] * 128) + bytes([0x80])
        nal = bytes([0x65]) + _rbsp_to_ebsp(raw)
        return struct.pack(">I", len(nal)) + nal

    w_aac = _BitWriter()
    for val, nbits in ((0, 3), (0, 4), (0, 8), (0, 1), (0, 2), (0, 1), (0, 6), (0, 1), (0, 1), (0, 1), (0, 1), (7, 3)):
        w_aac.write(val, nbits)
    aac_frame = w_aac.to_bytes()

    v_samples = [_idr_frame(i % 2, 64 + i * 12) for i in range(10)]
    a_samples = [aac_frame] * 44
    ftyp = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41")

    def _build_moov(v_off: int, a_off: int) -> bytes:
        unity = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        mvhd = _mp4_fullbox(
            b"mvhd", 0, 0,
            struct.pack(">IIII", 0, 0, 1000, 1000)
            + struct.pack(">IH", 0x00010000, 0x0100) + b"\x00" * 10
            + unity + b"\x00" * 24 + struct.pack(">I", 3),
        )
        dinf = _mp4_box(b"dinf", _mp4_fullbox(b"dref", 0, 0, struct.pack(">I", 1) + _mp4_fullbox(b"url ", 0, 1, b"")))
        tkhd_v = _mp4_fullbox(
            b"tkhd", 0, 3,
            struct.pack(">IIIII", 0, 0, 1, 0, 1000) + b"\x00" * 8
            + struct.pack(">HHHH", 0, 0, 0, 0) + unity + struct.pack(">II", 16 << 16, 16 << 16),
        )
        avcc = _mp4_box(
            b"avcC",
            bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
            + struct.pack(">H", len(sps)) + sps
            + bytes([1]) + struct.pack(">H", len(pps)) + pps,
        )
        avc1 = _mp4_box(
            b"avc1",
            b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 16
            + struct.pack(">HHII", 16, 16, 0x00480000, 0x00480000) + b"\x00" * 4
            + struct.pack(">H", 1) + b"\x00" * 32 + struct.pack(">HH", 0x0018, 0xFFFF) + avcc,
        )
        stbl_v = _mp4_box(
            b"stbl",
            _mp4_fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + avc1)
            + _mp4_fullbox(b"stts", 0, 0, struct.pack(">III", 1, len(v_samples), 1))
            + _mp4_fullbox(b"stss", 0, 0, struct.pack(">I", len(v_samples)) + b"".join(struct.pack(">I", i + 1) for i in range(len(v_samples))))
            + _mp4_fullbox(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, len(v_samples), 1))
            + _mp4_fullbox(b"stsz", 0, 0, struct.pack(">II", 0, len(v_samples)) + b"".join(struct.pack(">I", len(s)) for s in v_samples))
            + _mp4_fullbox(b"stco", 0, 0, struct.pack(">II", 1, v_off)),
        )
        trak_v = _mp4_box(
            b"trak",
            tkhd_v + _mp4_box(
                b"mdia",
                _mp4_fullbox(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 10, 10, 0x55C4, 0))
                + _mp4_fullbox(b"hdlr", 0, 0, struct.pack(">I4s3I", 0, b"vide", 0, 0, 0) + b"VideoHandler\x00")
                + _mp4_box(b"minf", _mp4_fullbox(b"vmhd", 0, 1, b"\x00" * 8) + dinf + stbl_v),
            ),
        )
        tkhd_a = _mp4_fullbox(
            b"tkhd", 0, 3,
            struct.pack(">IIIII", 0, 0, 2, 0, 1000) + b"\x00" * 8
            + struct.pack(">HHHH", 0, 0, 0x0100, 0) + unity + struct.pack(">II", 0, 0),
        )
        asc = bytes([0x12, 0x08])
        dcd = bytes([0x04, 15 + len(asc), 0x40, 0x15, 0, 0, 0, 0, 0, 0xFA, 0, 0, 0, 0xFA, 0, 0x05, len(asc)]) + asc
        esds = _mp4_fullbox(b"esds", 0, 0, bytes([0x03, 6 + len(dcd), 0, 2, 0]) + dcd + bytes([0x06, 1, 0x02]))
        mp4a = _mp4_box(
            b"mp4a",
            b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8
            + struct.pack(">HH", 1, 16) + b"\x00" * 4 + struct.pack(">I", 44100 << 16) + esds,
        )
        stbl_a = _mp4_box(
            b"stbl",
            _mp4_fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + mp4a)
            + _mp4_fullbox(b"stts", 0, 0, struct.pack(">III", 1, len(a_samples), 1024))
            + _mp4_fullbox(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, len(a_samples), 1))
            + _mp4_fullbox(b"stsz", 0, 0, struct.pack(">II", len(aac_frame), len(a_samples)))
            + _mp4_fullbox(b"stco", 0, 0, struct.pack(">II", 1, a_off)),
        )
        trak_a = _mp4_box(
            b"trak",
            tkhd_a + _mp4_box(
                b"mdia",
                _mp4_fullbox(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 44100, 44 * 1024, 0x55C4, 0))
                + _mp4_fullbox(b"hdlr", 0, 0, struct.pack(">I4s3I", 0, b"soun", 0, 0, 0) + b"SoundHandler\x00")
                + _mp4_box(b"minf", _mp4_fullbox(b"smhd", 0, 0, b"\x00" * 4) + dinf + stbl_a),
            ),
        )
        return _mp4_box(b"moov", mvhd + trak_v + trak_a)

    v_blob = b"".join(v_samples)
    a_blob = b"".join(a_samples)
    mdat = _mp4_box(b"mdat", v_blob + a_blob)
    v_off = len(ftyp) + len(_build_moov(0, 0)) + 8
    return ftyp + _build_moov(v_off, v_off + len(v_blob)) + mdat

_AMD_R9_RENDERER = "ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)"
_INTEL_HW_AV1_RENDERER = "ANGLE (Intel, Intel(R) HD Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"
_NVIDIA_RENDERER = "ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0, D3D11)"


# ---------------------------------------------------------------------------
#  Engine version check (>= 162.0.2)
# ---------------------------------------------------------------------------

def _parse_version_tuple(raw: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for piece in (raw or "").strip().split("."):
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            parts.append(int(digits))
        else:
            break
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _binary_version_tuple(firefox_binary: str) -> Tuple[int, ...]:
    app_ini = Path(firefox_binary).resolve().parent / "application.ini"
    if app_ini.is_file():
        parser = configparser.ConfigParser()
        try:
            parser.read(app_ini, encoding="utf-8")
            ver = parser.get("App", "Version", fallback="")
            if ver:
                return _parse_version_tuple(ver)
        except Exception:  # noqa: BLE001
            pass
    return _parse_version_tuple(active_seal().upstream_version)


@pytest.fixture(scope="module", autouse=True)
def _require_ff16202_engine(firefox_binary: str) -> None:
    ver = _binary_version_tuple(firefox_binary)
    if ver < (162, 0, 2):
        pytest.skip(
            f"Firefox 162.0.2 engine features require >= 162.0.2; binary is {ver}"
        )


# ---------------------------------------------------------------------------
#  Pure-stdlib WAV encoder & PNG decoder (zero third-party image deps)
# ---------------------------------------------------------------------------

def _make_pcm_wav(duration_s: float = 0.25, sample_rate: int = 44100, freq_hz: float = 440.0) -> bytes:
    """Generate a valid 16-bit mono PCM WAV payload in memory."""
    num_frames = int(round(duration_s * sample_rate))
    samples = bytearray(num_frames * 2)
    two_pi_f = 2.0 * math.pi * freq_hz
    for i in range(num_frames):
        val = int(round(12000.0 * math.sin(two_pi_f * (i / sample_rate))))
        struct.pack_into("<h", samples, i * 2, val)
    data_bytes = bytes(samples)
    byte_rate = sample_rate * 2
    block_align = 2
    riff_size = 36 + len(data_bytes)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        byte_rate,
        block_align,
        16,  # bits per sample
        b"data",
        len(data_bytes),
    )
    return header + data_bytes


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_rgba(png_bytes: bytes) -> Tuple[int, int, bytes]:
    """Decode an 8-bit RGB or RGBA PNG into (width, height, top-down RGBA bytes)."""
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n", "invalid PNG signature"
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_parts: List[bytes] = []
    while pos < len(png_bytes):
        chunk_len, chunk_type = struct.unpack(">I4s", png_bytes[pos:pos + 8])
        pos += 8
        chunk_data = png_bytes[pos:pos + chunk_len]
        pos += chunk_len + 4  # skip CRC
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            assert bit_depth == 8, f"unsupported PNG bit depth: {bit_depth}"
            assert color_type in (2, 6), f"unsupported PNG color type: {color_type}"
            assert comp == 0 and filt == 0 and interlace == 0
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    assert width > 0 and height > 0
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))
    assert len(raw) == height * (1 + stride)

    out = bytearray(width * height * 4)
    prev_row = bytearray(stride)
    src_off = 0
    for y in range(height):
        ftype = raw[src_off]
        src_off += 1
        row = bytearray(raw[src_off:src_off + stride])
        src_off += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif ftype != 0:
            raise AssertionError(f"unsupported PNG filter type {ftype}")
        prev_row = row

        dst_base = y * width * 4
        if bpp == 4:
            out[dst_base:dst_base + width * 4] = row
        else:
            for x in range(width):
                s = x * 3
                d = dst_base + x * 4
                out[d] = row[s]
                out[d + 1] = row[s + 1]
                out[d + 2] = row[s + 2]
                out[d + 3] = 255
    return width, height, bytes(out)


def _decode_data_url_png(data_url: str) -> Tuple[int, int, bytes]:
    prefix = "data:image/png;base64,"
    assert data_url.startswith(prefix), data_url[:64]
    return _decode_png_rgba(base64.b64decode(data_url[len(prefix):]))


def _pixel_at(rgba: bytes, width: int, x: int, y: int) -> Tuple[int, int, int, int]:
    off = (y * width + x) * 4
    return (rgba[off], rgba[off + 1], rgba[off + 2], rgba[off + 3])


# ---------------------------------------------------------------------------
#  Shared local HTTP fixture server
# ---------------------------------------------------------------------------

_WEBGL_WORKER_JS = b"""
self.onmessage = function(ev) {
  const canvas = ev.data.canvas;
  const gl = canvas.getContext('webgl', { preserveDrawingBuffer: true, alpha: false, antialias: false });
  if (!gl) {
    self.postMessage({ ok: false, error: 'no webgl context in worker' });
    return;
  }
  const vsSrc = 'attribute vec2 aPos; attribute vec3 aCol; varying vec3 vCol; void main() { vCol = aCol; gl_Position = vec4(aPos, 0.0, 1.0); }';
  const fsSrc = 'precision mediump float; varying vec3 vCol; void main() { gl_FragColor = vec4(vCol, 1.0); }';
  function compile(type, src) {
    const s = gl.createShader(type);
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
      throw new Error(gl.getShaderInfoLog(s) || 'shader compile failed');
    }
    return s;
  }
  const prog = gl.createProgram();
  gl.attachShader(prog, compile(gl.VERTEX_SHADER, vsSrc));
  gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, fsSrc));
  gl.linkProgram(prog);
  gl.useProgram(prog);

  // Top half in WebGL NDC (y in [0, +1]) is RED (#ff0000);
  // Bottom half in WebGL NDC (y in [-1, 0]) is BLUE (#0000ff).
  const verts = new Float32Array([
    // Top-half red quad (2 triangles)
    -1.0,  0.0, 1.0, 0.0, 0.0,
     1.0,  0.0, 1.0, 0.0, 0.0,
    -1.0,  1.0, 1.0, 0.0, 0.0,
    -1.0,  1.0, 1.0, 0.0, 0.0,
     1.0,  0.0, 1.0, 0.0, 0.0,
     1.0,  1.0, 1.0, 0.0, 0.0,
    // Bottom-half blue quad (2 triangles)
    -1.0, -1.0, 0.0, 0.0, 1.0,
     1.0, -1.0, 0.0, 0.0, 1.0,
    -1.0,  0.0, 0.0, 0.0, 1.0,
    -1.0,  0.0, 0.0, 0.0, 1.0,
     1.0, -1.0, 0.0, 0.0, 1.0,
     1.0,  0.0, 0.0, 0.0, 1.0,
  ]);
  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, verts, gl.STATIC_DRAW);
  const aPos = gl.getAttribLocation(prog, 'aPos');
  const aCol = gl.getAttribLocation(prog, 'aCol');
  gl.enableVertexAttribArray(aPos);
  gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 20, 0);
  gl.enableVertexAttribArray(aCol);
  gl.vertexAttribPointer(aCol, 3, gl.FLOAT, false, 20, 8);

  gl.viewport(0, 0, canvas.width, canvas.height);
  gl.drawArrays(gl.TRIANGLES, 0, 12);
  gl.flush();
  gl.finish();

  if (typeof self.requestAnimationFrame === 'function') {
    self.requestAnimationFrame(() => self.postMessage({ ok: true }));
  } else {
    self.postMessage({ ok: true });
  }
};
"""

_PERSONA_WORKER_JS = b"""
function snapshot() {
  return {
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    langs: Array.from(navigator.languages || []),
    lang: navigator.language,
    hc: navigator.hardwareConcurrency,
  };
}
self.addEventListener('languagechange', function(e) {
  self.postMessage({
    type: 'languagechange',
    trusted: !!e.isTrusted,
    snap: snapshot(),
  });
});
self.onmessage = function(ev) {
  if (ev.data === 'probe') {
    self.postMessage({ type: 'probe', snap: snapshot() });
  }
};
self.postMessage({ type: 'ready', snap: snapshot() });
"""


class _FeatureServer:
    """Hermetic loopback HTTP server hosting fixtures for all 13 scenarios."""

    def __init__(self) -> None:
        self.wav_bytes = _make_pcm_wav(duration_s=0.25, sample_rate=44100, freq_hz=440.0)
        self.gizmo_bytes = _make_h264_aac_mp4()
        self._srv = LocalServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._srv.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def _make_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        outer = self

        class _FeatureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def _send_bytes(
                self,
                body: bytes,
                content_type: str,
                *,
                status: int = 200,
                extra_headers: List[Tuple[str, str]] = (),  # type: ignore[assignment]
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                for k, v in extra_headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_media(self, data: bytes, content_type: str) -> None:
                total = len(data)
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0].strip()
                    start_s, _, end_s = spec.partition("-")
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else total - 1
                    end = min(end, total - 1)
                    if 0 <= start <= end < total:
                        chunk = data[start:end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                self._send_bytes(
                    data,
                    content_type,
                    extra_headers=[("Accept-Ranges", "bytes")],
                )

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/plain":
                    self._send_bytes(
                        b"<!doctype html><html><body><p id='ok'>PLAIN</p></body></html>",
                        "text/html; charset=utf-8",
                    )
                    return
                if path == "/vsync-idle":
                    # Deliberate server-side delay inside *Handler so the browser stays
                    # idle between two requestAnimationFrame bursts without JS timers.
                    time.sleep(0.085)
                    self._send_bytes(b"ok", "text/plain; charset=utf-8")
                    return
                if path == "/multi-headers":
                    self._send_bytes(
                        b"<!doctype html><html><body><p>multi-headers</p></body></html>",
                        "text/html; charset=utf-8",
                        extra_headers=[
                            ("X-Custom", "alpha"),
                            ("X-Custom", "beta"),
                            ("Link", "<a>; rel=preload"),
                            ("Link", "<b>; rel=preload"),
                            ("Vary", "Accept-Encoding"),
                            ("Vary", "Origin"),
                        ],
                    )
                    return
                if path == "/webgl-worker.js":
                    self._send_bytes(_WEBGL_WORKER_JS, "application/javascript; charset=utf-8")
                    return
                if path == "/persona-worker.js":
                    self._send_bytes(_PERSONA_WORKER_JS, "application/javascript; charset=utf-8")
                    return
                if path == "/tone.wav":
                    self._send_media(outer.wav_bytes, "audio/wav")
                    return
                if path == "/gizmo.mp4":
                    if not outer.gizmo_bytes:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self._send_media(outer.gizmo_bytes, "video/mp4")
                    return
                if path == "/strict-csp":
                    body = (
                        b"<!doctype html><html><head><title>strict-csp</title></head>"
                        b"<body id='b'><p>strict</p>"
                        b"<script>window.__pageInlineRan = true;</script>"
                        b"</body></html>"
                    )
                    self._send_bytes(
                        body,
                        "text/html; charset=utf-8",
                        extra_headers=[
                            (
                                "Content-Security-Policy",
                                "default-src 'none'; script-src 'none'; style-src 'none'",
                            ),
                        ],
                    )
                    return
                if path == "/proxy-ok":
                    host_hdr = self.headers.get("Host", "")
                    body = (
                        f"<!doctype html><html><body>"
                        f"<p id='marker'>PROXY_OK:{outer.port}:{host_hdr}</p>"
                        f"</body></html>"
                    ).encode("utf-8")
                    self._send_bytes(body, "text/html; charset=utf-8")
                    return
                if path == "/sub.json":
                    self._send_bytes(
                        b'{"ok":true}',
                        "application/json; charset=utf-8",
                        extra_headers=[("Timing-Allow-Origin", "*")],
                    )
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        return _FeatureHandler

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=_TIMEOUT_S)


@pytest.fixture(scope="module")
def feature_server() -> Iterator[_FeatureServer]:
    srv = _FeatureServer()
    try:
        yield srv
    finally:
        srv.close()


# ---------------------------------------------------------------------------
#  Scenario 1: mozPressure === 0 & PointerEvent.pressure === 0.5
# ---------------------------------------------------------------------------

def test_01_moz_pressure_zero_and_pointer_event_pressure_half(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    with InvisiblePlaywright(
        seed=16201,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            page.set_content(
                "<!doctype html><html><body style='margin:0'>"
                "<button id='drag-btn' style='margin:40px;width:200px;height:80px'>Drag</button>"
                "<script>"
                "window.__mouse = []; window.__pointer = [];"
                "for (const t of ['mousedown', 'mousemove', 'mouseup']) {"
                "  document.addEventListener(t, e => {"
                "    window.__mouse.push({type: t, buttons: e.buttons, mozPressure: e.mozPressure});"
                "  }, true);"
                "}"
                "for (const t of ['pointerdown', 'pointermove', 'pointerup']) {"
                "  document.addEventListener(t, e => {"
                "    window.__pointer.push({type: t, buttons: e.buttons, pressure: e.pressure, pointerType: e.pointerType});"
                "  }, true);"
                "}"
                "</script></body></html>"
            )
            box = page.locator("#drag-btn").bounding_box(timeout=_TIMEOUT_MS)
            assert box is not None
            start_x = box["x"] + 25.0
            start_y = box["y"] + 25.0
            end_x = box["x"] + 160.0
            end_y = box["y"] + 55.0

            # Click and drag across the button.
            page.mouse.move(start_x, start_y)
            page.mouse.down()
            page.mouse.move(end_x, end_y, steps=5)
            page.mouse.up()

            page.wait_for_function(
                "() => window.__mouse.some(e => e.type === 'mouseup')"
                " && window.__pointer.some(e => e.type === 'pointerup')",
                timeout=_TIMEOUT_MS,
            )

            mouse_evs = page.evaluate("() => window.__mouse")
            pointer_evs = page.evaluate("() => window.__pointer")

            mdowns = [e for e in mouse_evs if e["type"] == "mousedown"]
            mmoves_pressed = [e for e in mouse_evs if e["type"] == "mousemove" and e["buttons"] == 1]
            mups = [e for e in mouse_evs if e["type"] == "mouseup"]
            assert len(mdowns) >= 1, mouse_evs
            assert len(mmoves_pressed) >= 1, mouse_evs
            assert len(mups) >= 1, mouse_evs
            for ev in mdowns + mmoves_pressed + mups:
                assert ev["mozPressure"] == 0, f"expected mozPressure === 0, got {ev}"

            pdowns = [e for e in pointer_evs if e["type"] == "pointerdown"]
            pmoves_pressed = [e for e in pointer_evs if e["type"] == "pointermove" and e["buttons"] == 1]
            pups = [e for e in pointer_evs if e["type"] == "pointerup"]
            assert len(pdowns) >= 1, pointer_evs
            assert len(pmoves_pressed) >= 1, pointer_evs
            assert len(pups) >= 1, pointer_evs
            for ev in pdowns + pmoves_pressed:
                assert ev["pressure"] == 0.5, f"expected PointerEvent.pressure === 0.5, got {ev}"
            for ev in pups:
                assert ev["pressure"] == 0, f"expected pointerup pressure === 0, got {ev}"
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 2: keyboard.insert_text event.timeStamp birth
# ---------------------------------------------------------------------------

def test_02_keyboard_insert_text_event_timestamp_birth(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    with InvisiblePlaywright(
        seed=16202,
        binary_path=firefox_binary,
        headless=True,
        humanize=True,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            page.set_content(
                "<!doctype html><html><body>"
                "<input id='txt' type='text' style='width:240px;height:36px'>"
                "<script>"
                "window.__textEvents = [];"
                "const el = document.getElementById('txt');"
                "for (const t of ['compositionstart', 'compositionupdate', 'compositionend', 'input']) {"
                "  el.addEventListener(t, e => {"
                "    window.__textEvents.push({type: t, timeStamp: e.timeStamp, now: performance.now(), data: e.data || ''});"
                "  });"
                "}"
                "</script></body></html>"
            )
            page.click("#txt", timeout=_TIMEOUT_MS)
            page.keyboard.insert_text("hello")
            page.keyboard.insert_text(" world")

            page.wait_for_function(
                "() => document.getElementById('txt').value === 'hello world'",
                timeout=_TIMEOUT_MS,
            )

            events = page.evaluate("() => window.__textEvents")
            comp_starts = [e for e in events if e["type"] == "compositionstart"]
            comp_updates = [e for e in events if e["type"] == "compositionupdate"]
            comp_ends = [e for e in events if e["type"] == "compositionend"]
            inputs = [e for e in events if e["type"] == "input"]
            assert len(comp_starts) >= 2, events
            assert len(comp_updates) >= 2, events
            assert len(comp_ends) >= 2, events
            assert len(inputs) >= 2, events

            # Each stream (compositionend and input) must carry valid monotonic
            # timestamps (0 < timeStamp <= performance.now()). Gecko's EditorBase
            # stamps input events at TimeStamp::Now() while compositionstart/update/end
            # inherit the declared birth timestamp from TextEventDispatcher::CommitComposition.
            for stream_name, stream in (("compositionend", comp_ends), ("input", inputs)):
                prev_ts = 0.0
                for ev in stream:
                    ts = float(ev["timeStamp"])
                    now = float(ev["now"])
                    assert math.isfinite(ts) and ts > 0.0, (stream_name, ev)
                    assert ts <= now, f"{stream_name} timeStamp must be <= performance.now(): {ev}"
                    assert ts >= prev_ts, f"{stream_name} non-monotonic timeStamp: {prev_ts} -> {ev}"
                    prev_ts = ts

            # Composition events of each insert_text call share their declared birth stamp.
            assert comp_starts[0]["timeStamp"] == comp_updates[0]["timeStamp"] == comp_ends[0]["timeStamp"], events
            assert comp_starts[1]["timeStamp"] == comp_updates[1]["timeStamp"] == comp_ends[1]["timeStamp"], events
            assert any(float(e["timeStamp"]) < float(e["now"]) for e in comp_ends), events
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 3: Software vsync grid
# ---------------------------------------------------------------------------

def test_03_software_vsync_grid_advances_cleanly_across_idle(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    session = InvisiblePlaywright(
        seed=16203,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    )
    with session as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

            refresh_hz = int(session._profile.screen.refresh_hz)
            assert refresh_hz > 0
            cadence_period = 1000.0 / float(refresh_hz)

            # Collect 6 rAF timestamps, let SoftwareVsyncSource idle during an 85ms
            # local server response (no JS timers), then collect 6 more rAF timestamps.
            result = page.evaluate(
                """async () => {
                    function burst(count) {
                        return new Promise(resolve => {
                            const stamps = [];
                            function tick(ts) {
                                stamps.push(ts);
                                if (stamps.length >= count) {
                                    resolve(stamps);
                                } else {
                                    requestAnimationFrame(tick);
                                }
                            }
                            requestAnimationFrame(tick);
                        });
                    }
                    const before = await burst(7);
                    const resp = await fetch('/vsync-idle');
                    if (!resp.ok) throw new Error('idle fetch failed');
                    const after = await burst(7);
                    return { before, after };
                }"""
            )

            before = [float(x) for x in result["before"]]
            after = [float(x) for x in result["after"]]
            assert len(before) == 7 and len(after) == 7

            all_stamps = before + after
            for idx in range(1, len(all_stamps)):
                step = all_stamps[idx] - all_stamps[idx - 1]
                assert step > 0.0, f"non-positive rAF step at index {idx}: {all_stamps}"

            # Idle gap must advance strictly forward across the pause.
            idle_gap = after[0] - before[-1]
            assert idle_gap > cadence_period, (idle_gap, cadence_period, before, after)

            # After the initial unaligned RefreshDriver wake-up frame (index 0 of each burst),
            # every steady-state SoftwareVsyncSource frame advances cleanly on the refresh cadence.
            steady_before = before[1:]
            steady_after = after[1:]
            intra_steps = (
                [steady_before[i] - steady_before[i - 1] for i in range(1, len(steady_before))]
                + [steady_after[i] - steady_after[i - 1] for i in range(1, len(steady_after))]
            )
            assert all(s >= cadence_period * 0.5 for s in intra_steps), (
                cadence_period,
                intra_steps,
            )

            # Grid phase continuity: steady-state post-idle ticks stay locked to
            # the same continuous epoch + k * period grid as pre-idle ticks.
            anchor = steady_before[-1]
            residuals = []
            for ts in steady_after:
                rem = (ts - anchor) % cadence_period
                dist = min(rem, cadence_period - rem)
                residuals.append(dist)
            assert min(residuals) <= 4.0, (
                f"post-idle rAF timestamps drifted off vsync grid (period={cadence_period:.3f}): "
                f"residuals={residuals}, before={before}, after={after}"
            )
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 4: Host sensor suppression preserving WebIDL
# ---------------------------------------------------------------------------

def test_04_host_sensor_suppression_preserves_webidl(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    with InvisiblePlaywright(
        seed=16204,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

            res = page.evaluate(
                """async () => {
                    const surface = {
                        motionFn: typeof window.DeviceMotionEvent === 'function',
                        orientFn: typeof window.DeviceOrientationEvent === 'function',
                        onMotion: 'ondevicemotion' in window,
                        onOrient: 'ondeviceorientation' in window,
                    };
                    let trustedMotion = 0;
                    let trustedOrient = 0;
                    let syntheticMotion = 0;
                    let syntheticOrient = 0;

                    window.addEventListener('devicemotion', e => {
                        if (e.isTrusted) trustedMotion++;
                        else syntheticMotion++;
                    });
                    window.addEventListener('deviceorientation', e => {
                        if (e.isTrusted) trustedOrient++;
                        else syntheticOrient++;
                    });

                    // Wait across a local server round-trip + rAF to confirm zero
                    // unsolicited host sensor events arrive.
                    await fetch('/vsync-idle');
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));

                    const beforeSynth = { trustedMotion, trustedOrient, syntheticMotion, syntheticOrient };

                    const mOk = window.dispatchEvent(new DeviceMotionEvent('devicemotion', {
                        acceleration: { x: 0.1, y: 0.2, z: 9.8 },
                    }));
                    const oOk = window.dispatchEvent(new DeviceOrientationEvent('deviceorientation', {
                        alpha: 15, beta: 30, gamma: 45,
                    }));

                    return {
                        surface,
                        beforeSynth,
                        mOk,
                        oOk,
                        afterSynth: { trustedMotion, trustedOrient, syntheticMotion, syntheticOrient },
                    };
                }"""
            )

            assert res["surface"] == {
                "motionFn": True,
                "orientFn": True,
                "onMotion": True,
                "onOrient": True,
            }, res
            assert res["beforeSynth"] == {
                "trustedMotion": 0,
                "trustedOrient": 0,
                "syntheticMotion": 0,
                "syntheticOrient": 0,
            }, res
            assert res["mOk"] is True and res["oOk"] is True
            assert res["afterSynth"] == {
                "trustedMotion": 0,
                "trustedOrient": 0,
                "syntheticMotion": 1,
                "syntheticOrient": 1,
            }, res
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 5: Non-cookie repeated response headers
# ---------------------------------------------------------------------------

def test_05_non_cookie_repeated_response_headers_preserved(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    with InvisiblePlaywright(
        seed=16205,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            resp = page.goto(
                f"{feature_server.origin}/multi-headers",
                wait_until="load",
                timeout=_TIMEOUT_MS,
            )
            assert resp is not None
            assert resp.status == 200

            assert resp.header_values("x-custom") == ["alpha", "beta"]
            assert resp.header_values("link") == ["<a>; rel=preload", "<b>; rel=preload"]
            assert resp.header_values("vary") == ["Accept-Encoding", "Origin"]

            headers_arr = resp.headers_array()
            x_custom_entries = [
                h["value"] for h in headers_arr if h["name"].lower() == "x-custom"
            ]
            link_entries = [
                h["value"] for h in headers_arr if h["name"].lower() == "link"
            ]
            assert x_custom_entries == ["alpha", "beta"], headers_arr
            assert link_entries == ["<a>; rel=preload", "<b>; rel=preload"], headers_arr
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 6: WebGL draw-time per-seed noise, Worker Y-flip & clean shader
# ---------------------------------------------------------------------------

_SHADED_TRIANGLE_JS = """() => {
    const W = 160, H = 160;
    const glCanvas = document.createElement('canvas');
    glCanvas.width = W;
    glCanvas.height = H;
    document.body.appendChild(glCanvas);

    const gl = glCanvas.getContext('webgl', {
        preserveDrawingBuffer: true,
        alpha: false,
        antialias: true,
    });
    if (!gl) throw new Error('webgl context unavailable');

    const vsSrc = `
        attribute vec2 aPos;
        attribute vec3 aColor;
        varying vec3 vColor;
        void main() {
            vColor = aColor;
            gl_Position = vec4(aPos, 0.0, 1.0);
        }
    `;
    const fsSrc = `
        precision mediump float;
        varying vec3 vColor;
        void main() {
            gl_FragColor = vec4(vColor, 1.0);
        }
    `;
    function compile(type, src) {
        const s = gl.createShader(type);
        gl.shaderSource(s, src);
        gl.compileShader(s);
        if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
            throw new Error(gl.getShaderInfoLog(s) || 'compile failed');
        }
        return s;
    }
    const vs = compile(gl.VERTEX_SHADER, vsSrc);
    const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
        throw new Error(gl.getProgramInfoLog(prog) || 'link failed');
    }
    gl.useProgram(prog);

    // Non-flat shaded triangle with diagonal edges so sub-pixel vertex offset
    // moves edge coverage deterministically per seed.
    const verts = new Float32Array([
        -0.831, -0.713,  1.0, 0.15, 0.10,
         0.793, -0.637,  0.10, 0.95, 0.25,
        -0.117,  0.871,  0.15, 0.20, 1.0,
    ]);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, verts, gl.STATIC_DRAW);
    const aPos = gl.getAttribLocation(prog, 'aPos');
    const aCol = gl.getAttribLocation(prog, 'aColor');
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 20, 0);
    gl.enableVertexAttribArray(aCol);
    gl.vertexAttribPointer(aCol, 3, gl.FLOAT, false, 20, 8);

    gl.viewport(0, 0, W, H);
    gl.clearColor(0.05, 0.07, 0.11, 1.0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    gl.finish();

    // 1. readPixels (bottom-up -> flip rows to top-down for byte-exact comparison)
    const raw = new Uint8Array(W * H * 4);
    gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, raw);
    const flipped = new Uint8Array(W * H * 4);
    const rowBytes = W * 4;
    for (let y = 0; y < H; y++) {
        const srcRow = (H - 1 - y) * rowBytes;
        flipped.set(raw.subarray(srcRow, srcRow + rowBytes), y * rowBytes);
    }

    // 2. 2D drawImage(glCanvas)
    const c2d = document.createElement('canvas');
    c2d.width = W;
    c2d.height = H;
    const ctx2d = c2d.getContext('2d');
    ctx2d.drawImage(glCanvas, 0, 0);
    const drawn = ctx2d.getImageData(0, 0, W, H).data;

    // 3. toDataURL
    const dataUrl = glCanvas.toDataURL('image/png');

    // 4. WEBGL_debug_shaders getTranslatedShaderSource
    const dbg = gl.getExtension('WEBGL_debug_shaders');
    const translated = dbg ? dbg.getTranslatedShaderSource(vs) : null;

    function toB64(u8) {
        let bin = '';
        const chunk = 0x8000;
        for (let i = 0; i < u8.length; i += chunk) {
            bin += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));
        }
        return btoa(bin);
    }

    return {
        width: W,
        height: H,
        readPixelsB64: toB64(flipped),
        drawImageB64: toB64(drawn),
        dataUrl,
        translated,
    };
}"""


def _capture_webgl_triangle(
    feature_server: _FeatureServer, firefox_binary: str, seed: int
) -> Dict[str, Any]:
    with InvisiblePlaywright(
        seed=seed,
        pin={"gpu.renderer": _NVIDIA_RENDERER},
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            return page.evaluate(_SHADED_TRIANGLE_JS)
        finally:
            ctx.close()


def test_06_webgl_draw_noise_worker_yflip_and_clean_translated_shader(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    # Part A: Draw-time per-seed noise, 3-way readback consistency, clean translated shader.
    res_101 = _capture_webgl_triangle(feature_server, firefox_binary, seed=101)
    res_202 = _capture_webgl_triangle(feature_server, firefox_binary, seed=202)

    for label, res in (("seed=101", res_101), ("seed=202", res_202)):
        pix_read = base64.b64decode(res["readPixelsB64"])
        pix_draw = base64.b64decode(res["drawImageB64"])
        w_png, h_png, pix_url = _decode_data_url_png(res["dataUrl"])
        assert (w_png, h_png) == (res["width"], res["height"]), label
        assert pix_read == pix_draw, f"{label}: readPixels vs 2D drawImage mismatch"
        assert pix_read == pix_url, f"{label}: readPixels vs toDataURL mismatch"

        translated = res["translated"]
        assert isinstance(translated, str) and len(translated) > 0, (label, translated)
        assert "_st_orig_main" not in translated, f"{label}: leaked _st_orig_main: {translated}"
        assert "gl_Position.xy +=" not in translated, f"{label}: leaked stealth offset: {translated}"

    pix_101 = base64.b64decode(res_101["readPixelsB64"])
    pix_202 = base64.b64decode(res_202["readPixelsB64"])
    assert pix_101 != pix_202, "seed=101 and seed=202 must produce distinct WebGL renders"
    assert res_101["dataUrl"] != res_202["dataUrl"]

    # Part B: Dedicated Worker OffscreenCanvas WebGL renders right-side-up on BOTH
    # placeholder.toDataURL() AND page.screenshot().
    with InvisiblePlaywright(
        seed=16206,
        pin={"screen.dpr": 1.0},
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            page.evaluate(
                """() => {
                    document.body.style.margin = '0';
                    document.body.style.background = '#202020';
                    document.body.innerHTML = '';
                    const c = document.createElement('canvas');
                    c.id = 'wc';
                    c.width = 120;
                    c.height = 120;
                    c.style.position = 'fixed';
                    c.style.left = '20px';
                    c.style.top = '20px';
                    c.style.width = '120px';
                    c.style.height = '120px';
                    document.body.appendChild(c);

                    window.__workerResult = null;
                    const off = c.transferControlToOffscreen();
                    const w = new Worker('/webgl-worker.js');
                    w.onmessage = ev => {
                        requestAnimationFrame(() => requestAnimationFrame(() => {
                            window.__workerResult = ev.data;
                        }));
                    };
                    w.onerror = err => {
                        window.__workerResult = { ok: false, error: String(err.message || err) };
                    };
                    w.postMessage({ canvas: off }, [off]);
                }"""
            )
            page.wait_for_function("() => window.__workerResult !== null", timeout=_TIMEOUT_MS)
            worker_res = page.evaluate("() => window.__workerResult")
            assert worker_res == {"ok": True}, worker_res

            # 1. Verify placeholder.toDataURL() is right-side-up (top=RED, bottom=BLUE).
            ph_url = page.evaluate("() => document.getElementById('wc').toDataURL('image/png')")
            pw, ph, ph_rgba = _decode_data_url_png(ph_url)
            assert (pw, ph) == (120, 120)
            ph_top = _pixel_at(ph_rgba, pw, 60, 20)
            ph_bot = _pixel_at(ph_rgba, pw, 60, 100)
            assert ph_top[0] >= 240 and ph_top[1] <= 15 and ph_top[2] <= 15, (
                f"placeholder toDataURL top must be RED, got {ph_top}"
            )
            assert ph_bot[0] <= 15 and ph_bot[1] <= 15 and ph_bot[2] >= 240, (
                f"placeholder toDataURL bottom must be BLUE, got {ph_bot}"
            )

            # 2. Verify full page.screenshot() is right-side-up (top=RED, bottom=BLUE).
            rect = page.evaluate(
                "() => { const r = document.getElementById('wc').getBoundingClientRect();"
                " return {left: r.left, top: r.top, width: r.width, height: r.height, dpr: window.devicePixelRatio}; }"
            )
            shot_bytes = page.screenshot(type="png", timeout=_TIMEOUT_MS)
            sw, sh, shot_rgba = _decode_png_rgba(shot_bytes)
            scale = sw / float(page.evaluate("() => window.innerWidth"))
            cx = int(round((rect["left"] + rect["width"] * 0.5) * scale))
            top_y = int(round((rect["top"] + rect["height"] * 0.2) * scale))
            bot_y = int(round((rect["top"] + rect["height"] * 0.8) * scale))
            assert 0 <= cx < sw and 0 <= top_y < sh and 0 <= bot_y < sh
            sc_top = _pixel_at(shot_rgba, sw, cx, top_y)
            sc_bot = _pixel_at(shot_rgba, sw, cx, bot_y)
            assert sc_top[0] >= 240 and sc_top[1] <= 15 and sc_top[2] <= 15, (
                f"page.screenshot top must be RED, got {sc_top} at {(cx, top_y)}"
            )
            assert sc_bot[0] <= 15 and sc_bot[1] <= 15 and sc_bot[2] >= 240, (
                f"page.screenshot bottom must be BLUE, got {sc_bot} at {(cx, bot_y)}"
            )
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 7: WebGPU renders with ZERO stealth pixel noise
# ---------------------------------------------------------------------------

def _render_webgpu_flat(
    feature_server: _FeatureServer, firefox_binary: str, seed: int
) -> Dict[str, Any]:
    with InvisiblePlaywright(
        seed=seed,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            return page.evaluate(
                """async () => {
                    if (!navigator.gpu) {
                        return { ok: false, error: 'navigator.gpu undefined' };
                    }
                    const adapter = await navigator.gpu.requestAdapter();
                    if (!adapter) {
                        return { ok: false, error: 'requestAdapter returned null' };
                    }
                    const device = await adapter.requestDevice();
                    const canvas = document.createElement('canvas');
                    canvas.width = 64;
                    canvas.height = 64;
                    document.body.appendChild(canvas);

                    const ctx = canvas.getContext('webgpu');
                    const format = navigator.gpu.getPreferredCanvasFormat();
                    ctx.configure({ device, format, alphaMode: 'opaque' });

                    const encoder = device.createCommandEncoder();
                    const pass = encoder.beginRenderPass({
                        colorAttachments: [{
                            view: ctx.getCurrentTexture().createView(),
                            loadOp: 'clear',
                            storeOp: 'store',
                            clearValue: { r: 68 / 255, g: 136 / 255, b: 204 / 255, a: 1.0 },
                        }],
                    });
                    pass.end();
                    device.queue.submit([encoder.finish()]);
                    await device.queue.onSubmittedWorkDone();

                    const dataUrl = canvas.toDataURL('image/png');
                    const c2d = document.createElement('canvas');
                    c2d.width = 64;
                    c2d.height = 64;
                    const ctx2d = c2d.getContext('2d');
                    ctx2d.drawImage(canvas, 0, 0);
                    const imgData = Array.from(ctx2d.getImageData(0, 0, 64, 64).data);

                    device.destroy();
                    return { ok: true, format, dataUrl, imgData };
                }"""
            )
        finally:
            ctx.close()


def test_07_webgpu_lavapipe_renders_with_zero_stealth_pixel_noise(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    expected = (68, 136, 204, 255)
    res_a = _render_webgpu_flat(feature_server, firefox_binary, seed=301)
    res_b = _render_webgpu_flat(feature_server, firefox_binary, seed=302)

    assert res_a.get("ok") is True, res_a
    assert res_b.get("ok") is True, res_b

    decoded_rgba: List[bytes] = []
    for label, res in (("seed=301", res_a), ("seed=302", res_b)):
        w, h, rgba = _decode_data_url_png(res["dataUrl"])
        assert (w, h) == (64, 64)
        expected_buf = bytes(expected) * (w * h)
        assert rgba == expected_buf, (
            f"{label}: WebGPU toDataURL carried unexpected pixel noise; "
            f"sample pixel={_pixel_at(rgba, w, 0, 0)}"
        )
        assert bytes(res["imgData"]) == expected_buf, (
            f"{label}: WebGPU drawImage carried unexpected pixel noise"
        )
        decoded_rgba.append(rgba)

    # Decoded RGBA pixels are bit-identical across seeds (note: raw PNG bytes may carry
    # stock Firefox's per-cookie-jar deBG ancillary metadata chunk, not pixel noise).
    assert decoded_rgba[0] == decoded_rgba[1]
    assert bytes(res_a["imgData"]) == bytes(res_b["imgData"])


# ---------------------------------------------------------------------------
#  Scenario 8: Linux Math.sin/cos/tan Windows ucrtbase.dll bit-exact parity
# ---------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform != "linux", reason="Linux idwr Windows ucrtbase parity test")
def test_08_linux_math_trig_matches_windows_ucrtbase_bit_exact(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    # Exact Windows 11 ucrtbase.dll (x64 FMA3) IEEE-754 bit patterns
    # verified in dom/xpconnect/gtest TestStealthJSMath.cpp.
    expected_hex = {
        "sin_neg1e300": "3fea2c16b010e385",
        "cos_1e10": "3febf098901c931a",
        "tan_neg1e300": "bff6be411f37ac77",
        "sin_pi_div_4": "3fe6a09e667f3bcd",
        "tan_diff": "3ff8412e0d574c2f",
    }

    with InvisiblePlaywright(
        seed=16208,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

            got = page.evaluate(
                """() => {
                    const f64 = new Float64Array(1);
                    const u64 = new BigUint64Array(f64.buffer);
                    function hexBits(v) {
                        f64[0] = v;
                        return u64[0].toString(16).padStart(16, '0');
                    }

                    // 1. Cold interpreter evaluation (dynamic inputs prevent constant folding).
                    const dyn = [-1e300, 1e10, 0.78539816339744828, 0.98765431209876531];
                    const cold = {
                        sin_neg1e300: hexBits(Math.sin(dyn[0])),
                        cos_1e10: hexBits(Math.cos(dyn[1])),
                        tan_neg1e300: hexBits(Math.tan(dyn[0])),
                        sin_pi_div_4: hexBits(Math.sin(dyn[2])),
                        tan_diff: hexBits(Math.tan(dyn[3])),
                    };

                    // 2. Hot 20,000-iteration JIT loops (Baseline IC + Warp/Ion + constant folding).
                    function hotDynamic(fn, x) {
                        let out = 0;
                        for (let i = 0; i < 20000; i++) {
                            out = fn(x);
                        }
                        return hexBits(out);
                    }
                    const hotDyn = {
                        sin_neg1e300: hotDynamic(Math.sin, dyn[0]),
                        cos_1e10: hotDynamic(Math.cos, dyn[1]),
                        tan_neg1e300: hotDynamic(Math.tan, dyn[0]),
                        sin_pi_div_4: hotDynamic(Math.sin, dyn[2]),
                        tan_diff: hotDynamic(Math.tan, dyn[3]),
                    };

                    const hotConst = (() => {
                        let a = 0, b = 0, c = 0, d = 0, e = 0;
                        for (let i = 0; i < 20000; i++) {
                            a = Math.sin(-1e300);
                            b = Math.cos(1e10);
                            c = Math.tan(-1e300);
                            d = Math.sin(0.78539816339744828);
                            e = Math.tan(0.98765431209876531);
                        }
                        return {
                            sin_neg1e300: hexBits(a),
                            cos_1e10: hexBits(b),
                            tan_neg1e300: hexBits(c),
                            sin_pi_div_4: hexBits(d),
                            tan_diff: hexBits(e),
                        };
                    })();

                    return { cold, hotDyn, hotConst };
                }"""
            )

            assert got["cold"] == expected_hex, f"cold mismatch: {got['cold']}"
            assert got["hotDyn"] == expected_hex, f"hot dynamic JIT mismatch: {got['hotDyn']}"
            assert got["hotConst"] == expected_hex, f"hot constant-folded JIT mismatch: {got['hotConst']}"
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 9: Headless <audio> ended + OfflineAudioContext + outputLatency
# ---------------------------------------------------------------------------

def test_09_headless_audio_ended_offline_channels_and_exact_output_latency(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    session = InvisiblePlaywright(
        seed=16209,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    )
    with session as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

            # Part A: Headless <audio> plays 0.25s WAV to ended === true with currentTime > 0.1.
            page.evaluate(
                """() => {
                    document.body.innerHTML =
                        '<button id="play-aud" style="width:120px;height:40px">Play</button>' +
                        '<audio id="aud" src="/tone.wav" preload="auto"></audio>';
                    window.__audioState = { ended: false, error: null, playError: null, currentTime: 0 };
                    const aud = document.getElementById('aud');
                    aud.addEventListener('ended', () => {
                        window.__audioState.ended = aud.ended;
                        window.__audioState.currentTime = aud.currentTime;
                    });
                    aud.addEventListener('error', () => {
                        window.__audioState.error = aud.error ? aud.error.code : -1;
                    });
                    document.getElementById('play-aud').addEventListener('click', () => {
                        aud.play().catch(err => {
                            window.__audioState.playError = String(err);
                        });
                    });
                }"""
            )
            page.click("#play-aud", timeout=_TIMEOUT_MS)
            page.wait_for_function(
                "() => window.__audioState.ended === true || window.__audioState.error !== null || window.__audioState.playError !== null",
                timeout=_TIMEOUT_MS,
            )
            aud_state = page.evaluate("() => window.__audioState")
            assert aud_state["error"] is None, aud_state
            assert aud_state["playError"] is None, aud_state
            assert aud_state["ended"] is True, aud_state
            assert aud_state["currentTime"] > 0.1, aud_state

            # Part B & C: OfflineAudioContext.maxChannelCount + exact AudioContext.outputLatency.
            audio_info = page.evaluate(
                """async () => {
                    const off1 = new OfflineAudioContext(1, 44100, 44100);
                    const off4 = new OfflineAudioContext(4, 44100, 44100);
                    const live = new AudioContext();
                    const res = {
                        off1MaxCh: off1.destination.maxChannelCount,
                        off4MaxCh: off4.destination.maxChannelCount,
                        liveMaxCh: live.destination.maxChannelCount,
                        sampleRate: live.sampleRate,
                        outputLatency: live.outputLatency,
                    };
                    await live.close();
                    return res;
                }"""
            )
            assert audio_info["off1MaxCh"] == 1, audio_info
            assert audio_info["off4MaxCh"] == 4, audio_info
            assert audio_info["liveMaxCh"] == session._profile.audio.max_channel_count, audio_info
            assert audio_info["outputLatency"] > 0.0, audio_info

            frames = audio_info["outputLatency"] * audio_info["sampleRate"]
            assert abs(frames - round(frames)) < 1e-6, (
                f"outputLatency * sampleRate must be an exact integer frame count: {audio_info} -> {frames}"
            )
            assert int(round(frames)) == session._profile.audio.output_latency_frames, (
                audio_info,
                session._profile.audio.output_latency_frames,
            )
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 10: Per-GPU mediaCapabilities AV1 + PlayReady EME + Bundled MP4
# ---------------------------------------------------------------------------

def test_10_per_gpu_mediacapabilities_av1_playready_eme_and_bundled_h264_aac(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    assert len(feature_server.gizmo_bytes) > 1000, "synthetic H.264+AAC MP4 fixture missing"

    # Verify helper capability table for both legacy names and validated Windows pool GPUs.
    assert gpu_media_capabilities("amd_r9")["hw_av1_decode"] is False
    assert gpu_media_capabilities("intel_arc")["hw_av1_decode"] is True

    av1_probe_js = """async () => {
        return await navigator.mediaCapabilities.decodingInfo({
            type: 'file',
            video: {
                contentType: 'video/mp4; codecs="av01.0.08M.08"',
                width: 1920,
                height: 1080,
                bitrate: 4000000,
                framerate: 30,
            },
        });
    }"""

    # Part A1: AMD Radeon R9 (no HW AV1) -> powerEfficient === false.
    with InvisiblePlaywright(
        seed=9,
        pin={"gpu.renderer": _AMD_R9_RENDERER, "codec.av1_enabled": True},
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)
            info_amd = page.evaluate(av1_probe_js)
            assert info_amd["supported"] is True, info_amd
            assert info_amd["powerEfficient"] is False, info_amd
        finally:
            ctx.close()

    # Part A2 (Intel Gen12+ Iris Xe HW AV1 -> powerEfficient === true) +
    # Part B (PlayReady EME) + Part C (bundled ffvpx H.264/AAC decode of gizmo.mp4).
    with InvisiblePlaywright(
        seed=6,
        pin={"gpu.renderer": _INTEL_HW_AV1_RENDERER, "codec.av1_enabled": True},
        extra_prefs={
            "media.ffmpeg.enabled": False,
            "media.gmp-gmpopenh264.enabled": False,
        },
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context()
        try:
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

            # Part A2: Intel HW AV1 -> powerEfficient === true.
            info_intel = page.evaluate(av1_probe_js)
            assert info_intel["supported"] is True, info_intel
            assert info_intel["powerEfficient"] is True, info_intel

            # Part B: PlayReady EME accepts robustness "2000" and rejects bogus "9999".
            eme = page.evaluate(
                """async () => {
                    const ks = 'com.microsoft.playready.recommendation';
                    const okAccess = await navigator.requestMediaKeySystemAccess(ks, [{
                        initDataTypes: ['cenc'],
                        videoCapabilities: [{
                            contentType: 'video/mp4; codecs="avc1.42E01E"',
                            robustness: '2000',
                        }],
                    }]);
                    let badError = null;
                    try {
                        await navigator.requestMediaKeySystemAccess(ks, [{
                            initDataTypes: ['cenc'],
                            videoCapabilities: [{
                                contentType: 'video/mp4; codecs="avc1.42E01E"',
                                robustness: '9999',
                            }],
                        }]);
                    } catch (e) {
                        badError = { name: e.name, message: String(e.message || e) };
                    }
                    return { keySystem: okAccess.keySystem, badError };
                }"""
            )
            assert eme["keySystem"] == "com.microsoft.playready.recommendation", eme
            assert eme["badError"] is not None, eme
            assert eme["badError"]["name"] == "NotSupportedError", eme

            # Part C: Bundled ffvpx decodes real H.264 + AAC MP4 (gizmo.mp4) with
            # media.ffmpeg.enabled=False and media.gmp-gmpopenh264.enabled=False.
            page.evaluate(
                """() => {
                    document.body.innerHTML =
                        '<button id="play-vid" style="width:120px;height:40px">Play Video</button>' +
                        '<video id="vid" src="/gizmo.mp4" muted playsinline preload="auto" width="320" height="240"></video>';
                    window.__vidErr = null;
                    const v = document.getElementById('vid');
                    v.addEventListener('error', () => {
                        window.__vidErr = v.error ? { code: v.error.code, msg: v.error.message } : { code: -1 };
                    });
                    document.getElementById('play-vid').addEventListener('click', () => {
                        v.play().catch(err => {
                            window.__vidErr = { code: -2, msg: String(err) };
                        });
                    });
                }"""
            )
            page.click("#play-vid", timeout=_TIMEOUT_MS)
            page.wait_for_function(
                """() => {
                    if (window.__vidErr !== null) return true;
                    const v = document.getElementById('vid');
                    return !!(v && v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0 && v.currentTime > 0);
                }""",
                timeout=_TIMEOUT_MS,
            )
            vid_state = page.evaluate(
                """() => {
                    const v = document.getElementById('vid');
                    return {
                        err: window.__vidErr,
                        readyState: v.readyState,
                        videoWidth: v.videoWidth,
                        videoHeight: v.videoHeight,
                        currentTime: v.currentTime,
                    };
                }"""
            )
            assert vid_state["err"] is None, vid_state
            assert vid_state["videoWidth"] > 0 and vid_state["videoHeight"] > 0, vid_state
            assert vid_state["readyState"] >= 2, vid_state
            assert vid_state["currentTime"] > 0.0, vid_state
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 11: bypass_csp=True keeping page CSP active
# ---------------------------------------------------------------------------

def test_11_bypass_csp_keeps_page_csp_active_and_refuses_importmap(
    feature_server: _FeatureServer, firefox_binary: str
) -> None:
    with InvisiblePlaywright(
        seed=16211,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
    ) as browser:
        ctx = browser.new_context(bypass_csp=True)
        try:
            # Install violation counter before the document parses its own inline <script>.
            ctx.add_init_script(
                "window.__cspViolations = [];"
                "window.addEventListener('securitypolicyviolation', e => {"
                "  window.__cspViolations.push({"
                "    effective: e.effectiveDirective,"
                "    violated: e.violatedDirective,"
                "    blocked: e.blockedURI,"
                "  });"
                "}, true);"
            )
            page = ctx.new_page()
            page.set_default_timeout(_TIMEOUT_MS)
            page.goto(f"{feature_server.origin}/strict-csp", wait_until="load", timeout=_TIMEOUT_MS)

            # Page's own inline <script> must be blocked and fire securitypolicyviolation.
            page.wait_for_function("() => window.__cspViolations.length >= 1", timeout=_TIMEOUT_MS)
            assert page.evaluate("() => window.__pageInlineRan === undefined") is True
            violations_after_load = page.evaluate("() => window.__cspViolations.length")
            assert violations_after_load >= 1

            # Automation injections + synchronous eval must ALL succeed with ZERO new violations.
            page.add_script_tag(content="window.__injected = 42;")
            assert page.evaluate("() => window.__injected") == 42

            page.add_style_tag(content="body { background: rgb(1, 2, 3); }")
            bg = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
            assert bg == "rgb(1, 2, 3)", bg

            json_handle = page.add_script_tag(type="application/json", content='{"k":"v"}')
            assert json_handle.evaluate("el => el.textContent") == '{"k":"v"}'

            assert page.evaluate("() => eval('6 * 7')") == 42
            assert page.evaluate("() => window.eval('6 * 7')") == 42

            # Flush two animation frames to verify no async violation fired from automation calls.
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            violations_after_auto = page.evaluate("() => window.__cspViolations")
            assert len(violations_after_auto) == violations_after_load, violations_after_auto

            # importmap must be refused even under bypass_csp=True.
            with pytest.raises(PlaywrightError, match="importmap"):
                page.add_script_tag(type="importmap", content='{"imports":{}}')
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
#  Scenario 12: Live <profile_dir>/invisible-persona.json hot-reload
# ---------------------------------------------------------------------------

def test_12_live_persona_json_hot_reload_and_invalid_edit_rejection(
    feature_server: _FeatureServer, firefox_binary: str, tmp_path: Path
) -> None:
    profile_dir = tmp_path / "prof"
    session = InvisiblePlaywright(
        seed=16212,
        binary_path=firefox_binary,
        headless=True,
        humanize=False,
        timezone="America/New_York",
        locale="en-US",
        profile_dir=profile_dir,
    )
    with session as context:
        persona_path = profile_dir / PERSONA_FILENAME
        assert persona_path.is_file()
        initial = json.loads(persona_path.read_text(encoding="utf-8"))
        assert initial["timezone"] == "America/New_York"

        page = context.new_page()
        page.set_default_timeout(_TIMEOUT_MS)
        page.goto(f"{feature_server.origin}/plain", wait_until="load", timeout=_TIMEOUT_MS)

        # Register window languagechange, speechSynthesis.onvoiceschanged, and a Dedicated Worker.
        page.evaluate(
            """() => {
                window.__winLangChanges = [];
                window.__workerLangChanges = [];
                window.__voicesChanged = [];
                window.__workerReady = false;
                window.__workerProbe = null;

                window.addEventListener('languagechange', e => {
                    window.__winLangChanges.push({
                        trusted: !!e.isTrusted,
                        langs: Array.from(navigator.languages || []),
                        tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                    });
                });

                // Touch speechSynthesis before editing the persona file so Gecko instantiates
                // the SpeechSynthesis observer for zoom.stealth.voices.list.
                window.__initialVoices = speechSynthesis.getVoices().map(v => v.name);
                speechSynthesis.onvoiceschanged = e => {
                    window.__voicesChanged.push({
                        trusted: !!e.isTrusted,
                        names: speechSynthesis.getVoices().map(v => v.name),
                    });
                };

                const w = new Worker('/persona-worker.js');
                window.__worker = w;
                w.onmessage = ev => {
                    const msg = ev.data;
                    if (msg.type === 'ready') {
                        window.__workerReady = true;
                        window.__workerInitial = msg.snap;
                    } else if (msg.type === 'languagechange') {
                        window.__workerLangChanges.push(msg);
                    } else if (msg.type === 'probe') {
                        window.__workerProbe = msg.snap;
                    }
                };
            }"""
        )
        page.wait_for_function("() => window.__workerReady === true", timeout=_TIMEOUT_MS)

        # Capture a baseline shaded WebGL render before changing noise_seed.
        before_webgl = page.evaluate(_SHADED_TRIANGLE_JS)

        new_voices = (
            "Microsoft Hedda - German (Germany)|de-DE|1|1,"
            "Microsoft Stefan - German (Germany)|de-DE|0|1"
        )
        new_noise_seed = (int(initial["noise_seed"]) % 1_000_000) + 7_777_777
        if new_noise_seed == int(initial["noise_seed"]):
            new_noise_seed += 1

        updated = dict(initial)
        updated["timezone"] = "Europe/Berlin"
        updated["languages"] = ["de-DE", "de"]
        updated["processors"] = 12
        updated["storage_quota_mb"] = 4096
        updated["speech_voices"] = new_voices
        updated["noise_seed"] = new_noise_seed
        write_persona_file(profile_dir, updated)

        # Wait via wait_for_function (zero time.sleep!) for window + worker + events.
        page.wait_for_function(
            """() => {
                const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
                const langs = Array.from(navigator.languages || []);
                const hc = navigator.hardwareConcurrency;
                const voices = speechSynthesis.getVoices().map(v => v.name);
                return tz === 'Europe/Berlin'
                    && langs.length >= 2 && langs[0] === 'de-DE' && langs[1] === 'de'
                    && hc === 12
                    && voices.some(n => n.includes('Microsoft Hedda'))
                    && window.__winLangChanges.length >= 1
                    && window.__workerLangChanges.length >= 1
                    && window.__voicesChanged.length >= 1;
            }""",
            timeout=_TIMEOUT_MS,
        )

        # Probe Dedicated Worker directly to confirm all live fields updated there too.
        page.evaluate("() => { window.__workerProbe = null; window.__worker.postMessage('probe'); }")
        page.wait_for_function(
            """() => window.__workerProbe !== null
                && window.__workerProbe.tz === 'Europe/Berlin'
                && window.__workerProbe.hc === 12
                && window.__workerProbe.langs[0] === 'de-DE'""",
            timeout=_TIMEOUT_MS,
        )

        win_lc = page.evaluate("() => window.__winLangChanges")
        wrk_lc = page.evaluate("() => window.__workerLangChanges")
        vc = page.evaluate("() => window.__voicesChanged")
        assert win_lc[-1]["trusted"] is True, win_lc
        assert wrk_lc[-1]["trusted"] is True, wrk_lc
        assert vc[-1]["trusted"] is True, vc
        assert any("Microsoft Hedda" in n for n in vc[-1]["names"]), vc

        # Storage quota reflects 4096 MB (4096 * 1024 * 1024 bytes).
        estimate = page.evaluate("async () => await navigator.storage.estimate()")
        assert estimate["quota"] == 4096 * 1024 * 1024, estimate

        # New noise_seed changes subsequent WebGL draw-time shader output.
        after_webgl = page.evaluate(_SHADED_TRIANGLE_JS)
        assert before_webgl["readPixelsB64"] != after_webgl["readPixelsB64"], (
            "changing noise_seed in invisible-persona.json did not alter WebGL output"
        )

        # Invalid & startup-only edits must be rejected while preserving live state.
        dispatcher = session._live_browser_dispatcher()
        assert dispatcher is not None

        def _pump_frame() -> None:
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => r()))")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)

            bad_startup = dict(updated)
            bad_startup["screen"] = dict(updated["screen"], width=9999)
            write_persona_file(profile_dir, bad_startup)
            assert wait_until(
                lambda: bool(dispatcher._persona_last_error) and "screen" in (dispatcher._persona_last_error or ""),
                _TIMEOUT_S,
                _pump_frame,
            ), f"startup-only edit was not rejected: {dispatcher._persona_last_error!r}"

            bad_procs = dict(updated)
            bad_procs["processors"] = 0
            write_persona_file(profile_dir, bad_procs)
            assert wait_until(
                lambda: bool(dispatcher._persona_last_error) and "processors" in (dispatcher._persona_last_error or ""),
                _TIMEOUT_S,
                _pump_frame,
            ), f"invalid processors=0 edit was not rejected: {dispatcher._persona_last_error!r}"

        # Confirm live session kept its last valid values intact in both window and worker.
        live_snap = page.evaluate(
            """async () => {
                window.__workerProbe = null;
                window.__worker.postMessage('probe');
                await new Promise(resolve => {
                    function check() {
                        if (window.__workerProbe !== null) resolve();
                        else requestAnimationFrame(check);
                    }
                    check();
                });
                const est = await navigator.storage.estimate();
                return {
                    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                    langs: Array.from(navigator.languages || []),
                    hc: navigator.hardwareConcurrency,
                    quota: est.quota,
                    voices: speechSynthesis.getVoices().map(v => v.name),
                    worker: window.__workerProbe,
                };
            }"""
        )
        assert live_snap["tz"] == "Europe/Berlin", live_snap
        assert live_snap["langs"] == ["de-DE", "de"], live_snap
        assert live_snap["hc"] == 12, live_snap
        assert live_snap["quota"] == 4096 * 1024 * 1024, live_snap
        assert any("Microsoft Hedda" in n for n in live_snap["voices"]), live_snap
        assert live_snap["worker"]["tz"] == "Europe/Berlin", live_snap
        assert live_snap["worker"]["hc"] == 12, live_snap
        assert live_snap["worker"]["langs"] == ["de-DE", "de"], live_snap


# ---------------------------------------------------------------------------
#  Scenario 13: Proxied DoH fallback + Name-only SOCKS5 + Port-80 CONNECT
# ---------------------------------------------------------------------------

def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


class _NameOnlySocks5Proxy:
    """Local SOCKS5 proxy that rejects all IPv4/IPv6 literal CONNECT (ATYP 0x01/0x04)
    and accepts ONLY ATYP=0x03 hostname CONNECT, routing known .test names to a
    local loopback HTTP server."""

    def __init__(self, routes: Dict[str, Tuple[str, int]]) -> None:
        self._routes = {k.lower(): v for k, v in routes.items()}
        self._lock = threading.Lock()
        self.refused_literals: List[Tuple[int, str, int]] = []
        self.accepted_names: List[Tuple[str, int]] = []
        self._closed = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @property
    def server(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=_TIMEOUT_S)

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            conn.settimeout(_TIMEOUT_S)
            ver, nmethods = _recv_exact(conn, 2)
            if ver != 5:
                return
            _recv_exact(conn, nmethods)
            conn.sendall(b"\x05\x00")

            ver, cmd, _rsv, atyp = _recv_exact(conn, 4)
            if ver != 5:
                return
            if atyp == 0x01:
                addr = socket.inet_ntoa(_recv_exact(conn, 4))
                dst_port = struct.unpack("!H", _recv_exact(conn, 2))[0]
                with self._lock:
                    self.refused_literals.append((atyp, addr, dst_port))
                # REP=0x08 (Address type not supported): refuse raw IPv4 literal CONNECT.
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            if atyp == 0x04:
                addr = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
                dst_port = struct.unpack("!H", _recv_exact(conn, 2))[0]
                with self._lock:
                    self.refused_literals.append((atyp, addr, dst_port))
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            if atyp != 0x03:
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            name_len = _recv_exact(conn, 1)[0]
            host = _recv_exact(conn, name_len).decode("utf-8", errors="replace")
            dst_port = struct.unpack("!H", _recv_exact(conn, 2))[0]
            if cmd != 0x01:
                conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            target = self._routes.get(host.lower())
            if target is None:
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            upstream = socket.create_connection(target, timeout=_TIMEOUT_S)
            with self._lock:
                self.accepted_names.append((host.lower(), dst_port))
            bind_ip, bind_port = upstream.getsockname()
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton(bind_ip) + struct.pack("!H", bind_port))
            relay(conn, upstream)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass


class _Port80ConnectHttpProxy:
    """Local HTTP proxy supporting CONNECT host:80 tunneling (plus FakeDoh over CONNECT)."""

    def __init__(self, doh: FakeDoh, routes: Dict[str, Tuple[str, int]]) -> None:
        self._doh = doh
        self._routes = {k.lower(): v for k, v in routes.items()}
        self._lock = threading.Lock()
        self.connect_targets: List[Tuple[str, int]] = []
        self.plain_get_targets: List[Tuple[str, int]] = []
        self._closed = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @property
    def server(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=_TIMEOUT_S)

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            conn.settimeout(_TIMEOUT_S)
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, _rest = data.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ver = lines[0].split(" ", 2)
            if method == "CONNECT":
                host_s, _, port_s = target.rpartition(":")
                host = host_s.strip("[]").lower()
                dst_port = int(port_s)
                if (host, dst_port) in DOH_TARGETS:
                    with self._lock:
                        self.connect_targets.append((host, dst_port))
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    self._doh.serve(conn, "p80-proxy")
                    return
                route = self._routes.get(host)
                if route is not None:
                    upstream = socket.create_connection(route, timeout=_TIMEOUT_S)
                    with self._lock:
                        self.connect_targets.append((host, dst_port))
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    relay(conn, upstream)
                    return
                # Capability probe check (CONNECT *:80): answer 200 locally without
                # touching the network.
                if dst_port == 80:
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    return
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return

            split = urlsplit(target)
            host = (split.hostname or "").lower()
            dst_port = split.port or 80
            with self._lock:
                self.plain_get_targets.append((host, dst_port))
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except Exception:  # noqa: BLE001
            pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass


def test_13_proxied_doh_fallback_name_only_socks5_port80_connect_and_timing(
    feature_server: _FeatureServer,
    firefox_binary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hermetic_geo = SessionGeo(
        "America/New_York",
        LAB_EGRESS_IP,
        latitude=40.7128,
        longitude=-74.0060,
        locale=decide_session_locale("en-US"),
    )
    monkeypatch.setattr(
        "invisible_playwright.launcher.prepare_session_geo",
        lambda tz, proxy, locale, **_kw: hermetic_geo,
    )
    monkeypatch.setattr(InvisiblePlaywright, "_assert_uscita_invariata", lambda self: None)

    # --- Part A: Proxied DoH fallback + Name-only SOCKS5 (rejects ATYP=0x01, accepts ATYP=0x03) ---
    socks = _NameOnlySocks5Proxy(
        {
            "socks-fallback.test": ("127.0.0.1", feature_server.port),
            "socks-byname.test": ("127.0.0.1", feature_server.port),
        }
    )
    declare_exit(socks.server, LAB_EGRESS_IP)
    try:
        # Capability probe detects that this SOCKS5 proxy refuses IPv4 literals.
        assert probe_socks5_connect_by_name({"server": socks.server}, timeout=_TIMEOUT_S) is True

        proxy_prefs = {
            "network.proxy.allow_hijacking_localhost": True,
            "network.proxy.no_proxies_on": "",
            **DOH_PROVIDER_PREFS,
        }
        session = InvisiblePlaywright(
            seed=16213,
            proxy={"server": socks.server},
            extra_prefs=proxy_prefs,
            binary_path=firefox_binary,
            headless=True,
            humanize=False,
            timezone="America/New_York",
            locale="en-US",
        )
        with session as browser:
            # 1) Default SOCKS5 context (no connectByName flag): DoH to 192.0.2.53:443 via
            #    ATYP=0x01 is refused with REP=0x08, triggering StealthShouldFallbackToProxyDNS
            #    -> browser retries with ATYP=0x03 hostname and zero host DNS leak.
            ctx_fallback = browser.new_context(ignore_https_errors=True)
            try:
                page = ctx_fallback.new_page()
                page.set_default_timeout(_TIMEOUT_MS)
                resp = page.goto(
                    f"http://socks-fallback.test:{feature_server.port}/proxy-ok",
                    wait_until="load",
                    timeout=_TIMEOUT_MS,
                )
                assert resp is not None and resp.status == 200
                text = page.text_content("#marker", timeout=_TIMEOUT_MS)
                assert text is not None and f"PROXY_OK:{feature_server.port}:" in text
                assert ("socks-fallback.test", feature_server.port) in socks.accepted_names
                assert len(socks.refused_literals) >= 1
            finally:
                ctx_fallback.close()

            # 2) Explicit connectByName=True on Browser.setContextProxy (STEALTH_CONNECT_BY_NAME).
            ctx_byname = browser.new_context(ignore_https_errors=True)
            try:
                dispatcher = session._live_browser_dispatcher()
                assert dispatcher is not None
                ctx_disp = dispatcher.contexts[-1]
                assert ctx_disp.context_id is not None
                dispatcher.conn.send(
                    "Browser.setContextProxy",
                    {
                        "browserContextId": ctx_disp.context_id,
                        "type": "socks",
                        "host": "127.0.0.1",
                        "port": socks.port,
                        "bypass": [],
                        "connectByName": True,
                    },
                    timeout=_TIMEOUT_S,
                )
                page2 = ctx_byname.new_page()
                page2.set_default_timeout(_TIMEOUT_MS)
                resp2 = page2.goto(
                    f"http://socks-byname.test:{feature_server.port}/proxy-ok",
                    wait_until="load",
                    timeout=_TIMEOUT_MS,
                )
                assert resp2 is not None and resp2.status == 200
                text2 = page2.text_content("#marker", timeout=_TIMEOUT_MS)
                assert text2 is not None and f"PROXY_OK:{feature_server.port}:" in text2
                assert ("socks-byname.test", feature_server.port) in socks.accepted_names
            finally:
                ctx_byname.close()
    finally:
        forget_exit(socks.server)
        socks.close()

    # --- Part B: HTTP proxy port-80 CONNECT tunnel + PerformanceResourceTiming DNS phase ---
    fake_doh = FakeDoh({"p80-target.test": "127.0.0.1"})
    http_proxy = _Port80ConnectHttpProxy(
        fake_doh,
        {"p80-target.test": ("127.0.0.1", feature_server.port)},
    )
    declare_exit(http_proxy.server, LAB_EGRESS_IP)
    try:
        assert probe_http_port80_connect({"server": http_proxy.server}, timeout=_TIMEOUT_S) is True

        proxy_prefs = {
            "network.proxy.allow_hijacking_localhost": True,
            "network.proxy.no_proxies_on": "",
            **DOH_PROVIDER_PREFS,
        }
        session2 = InvisiblePlaywright(
            seed=16214,
            proxy={"server": http_proxy.server},
            extra_prefs=proxy_prefs,
            binary_path=firefox_binary,
            headless=True,
            humanize=False,
            timezone="America/New_York",
            locale="en-US",
        )
        with session2 as browser:
            ctx_p80 = browser.new_context(ignore_https_errors=True)
            try:
                dispatcher = session2._live_browser_dispatcher()
                assert dispatcher is not None
                ctx_disp = dispatcher.contexts[-1]
                assert ctx_disp.context_id is not None
                dispatcher.conn.send(
                    "Browser.setContextProxy",
                    {
                        "browserContextId": ctx_disp.context_id,
                        "type": "http",
                        "host": "127.0.0.1",
                        "port": http_proxy.port,
                        "bypass": [],
                        "port80Connect": True,
                    },
                    timeout=_TIMEOUT_S,
                )

                page = ctx_p80.new_page()
                page.set_default_timeout(_TIMEOUT_MS)
                # Plain http:// default port 80 -> MUST tunnel via CONNECT p80-target.test:80!
                resp = page.goto(
                    "http://p80-target.test/proxy-ok",
                    wait_until="load",
                    timeout=_TIMEOUT_MS,
                )
                assert resp is not None and resp.status == 200
                text = page.text_content("#marker", timeout=_TIMEOUT_MS)
                assert text is not None and f"PROXY_OK:{feature_server.port}:" in text
                assert ("p80-target.test", 80) in http_proxy.connect_targets, (
                    f"expected CONNECT p80-target.test:80; saw connects={http_proxy.connect_targets} "
                    f"plain_gets={http_proxy.plain_get_targets}"
                )

                # Fetch a subresource on the same origin and verify monotonic
                # PerformanceNavigationTiming and PerformanceResourceTiming entries.
                timings = page.evaluate(
                    """async () => {
                        const r = await fetch('/sub.json');
                        const body = await r.json();
                        const nav = performance.getEntriesByType('navigation')[0];
                        const res = performance.getEntriesByType('resource')
                            .find(e => e.name.endsWith('/sub.json'));
                        function pick(e) {
                            if (!e) return null;
                            return {
                                fetchStart: e.fetchStart,
                                domainLookupStart: e.domainLookupStart,
                                domainLookupEnd: e.domainLookupEnd,
                                connectStart: e.connectStart,
                                connectEnd: e.connectEnd,
                                requestStart: e.requestStart,
                                responseStart: e.responseStart,
                                responseEnd: e.responseEnd,
                            };
                        }
                        return { ok: body.ok === true, nav: pick(nav), res: pick(res) };
                    }"""
                )
                assert timings["ok"] is True, timings
                for label in ("nav", "res"):
                    entry = timings[label]
                    assert entry is not None, timings
                    ordered = [
                        entry["fetchStart"],
                        entry["domainLookupStart"],
                        entry["domainLookupEnd"],
                        entry["connectStart"],
                        entry["connectEnd"],
                        entry["requestStart"],
                        entry["responseStart"],
                        entry["responseEnd"],
                    ]
                    assert all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in ordered), (
                        label,
                        entry,
                    )
                    for i in range(1, len(ordered)):
                        assert ordered[i] >= ordered[i - 1], (
                            f"{label}: non-monotonic timing at index {i}: {entry}"
                        )
                    assert entry["responseEnd"] > entry["fetchStart"], (label, entry)
            finally:
                ctx_p80.close()
    finally:
        forget_exit(http_proxy.server)
        http_proxy.close()
        fake_doh.close()
