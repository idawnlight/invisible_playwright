"""Dual-backend real-browser E2E tests for screenshot masking and mid-download context close."""
from __future__ import annotations

import asyncio
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler

import pytest

from _servers import LocalServer
from invisible_playwright import InvisiblePlaywright
from invisible_playwright.async_api import InvisiblePlaywright as AsyncInvisiblePlaywright

pytestmark = pytest.mark.e2e


def _decode_png_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Minimal stdlib PNG decoder returning (width, height, rgb_bytes) for 8-bit RGB/RGBA PNGs."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = height = bit_depth = color_type = 0
    idat = bytearray()
    while pos < len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    assert bit_depth == 8 and color_type in (2, 6), (bit_depth, color_type)
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    raw = zlib.decompress(bytes(idat))
    out = bytearray(width * height * 3)
    prev = bytearray(stride)
    for y in range(height):
        row_start = y * (stride + 1)
        ftype = raw[row_start]
        cur = bytearray(raw[row_start + 1:row_start + 1 + stride])
        if ftype == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 0xFF
        prev = cur
        dst = y * width * 3
        if bpp == 3:
            out[dst:dst + width * 3] = cur
        else:
            for x in range(width):
                out[dst + x * 3:dst + x * 3 + 3] = cur[x * 4:x * 4 + 3]
    return width, height, bytes(out)


def _pixel_at(png_bytes: bytes, x: int, y: int) -> tuple[int, int, int]:
    w, h, rgb = _decode_png_rgb(png_bytes)
    assert 0 <= x < w and 0 <= y < h, (x, y, w, h)
    idx = (y * w + x) * 3
    return rgb[idx], rgb[idx + 1], rgb[idx + 2]


@pytest.mark.parametrize("backend", ["firefox", "chromium"])
def test_screenshot_mask_covers_elements_with_default_custom_multi_clip_and_element(
    backend: str, firefox_binary
):
    html = b"""<!doctype html><html><head><style>
      html, body { margin: 0; padding: 0; background: #ffffff; }
      #red { position: absolute; left: 40px; top: 40px; width: 80px; height: 80px; background: #ff0000; }
      #blue { position: absolute; left: 160px; top: 40px; width: 80px; height: 80px; background: #0000ff; }
    </style></head><body>
      <div id="red"></div>
      <div id="blue"></div>
    </body></html>"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = LocalServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/"
        binary_path = firefox_binary if backend == "firefox" else None
        with InvisiblePlaywright(
            seed=42,
            backend=backend,
            headless=True,
            humanize=False,
            locale="en-US",
            timezone="UTC",
            binary_path=binary_path,
        ) as browser:
            ctx = browser.new_context(viewport={"width": 400, "height": 300})
            page = ctx.new_page()
            page.goto(url, wait_until="load", timeout=30_000)

            # 1. Baseline unmasked pixels
            plain = page.screenshot(type="png", scale="css")
            assert _pixel_at(plain, 80, 80) == (255, 0, 0)
            assert _pixel_at(plain, 200, 80) == (0, 0, 255)

            # 2. Default mask color (#FF00FF) on single element leaves unmasked sibling untouched
            default_masked = page.screenshot(type="png", scale="css", mask=[page.locator("#red")])
            assert default_masked != plain
            assert _pixel_at(default_masked, 80, 80) == (255, 0, 255)
            assert _pixel_at(default_masked, 200, 80) == (0, 0, 255)

            # 3. Custom mask_color (#00FF00) on multiple elements
            multi_masked = page.screenshot(
                type="png",
                scale="css",
                mask=[page.locator("#red"), page.locator("#blue")],
                mask_color="#00FF00",
            )
            assert _pixel_at(multi_masked, 80, 80) == (0, 255, 0)
            assert _pixel_at(multi_masked, 200, 80) == (0, 255, 0)

            # 4. Clipped screenshot with mask
            clipped = page.screenshot(
                type="png",
                scale="css",
                clip={"x": 20, "y": 20, "width": 120, "height": 120},
                mask=[page.locator("#red")],
                mask_color="#00FF00",
            )
            assert _pixel_at(clipped, 60, 60) == (0, 255, 0)

            # 5. Element screenshot with mask
            el_png = page.locator("#red").screenshot(
                type="png",
                scale="css",
                mask=[page.locator("#red")],
                mask_color="#00FF00",
            )
            assert _pixel_at(el_png, 40, 40) == (0, 255, 0)

            # 6. No leftover mask elements in DOM
            leftover = page.evaluate("() => document.querySelectorAll('[id^=\"__invpw_mask_\"]').length")
            assert leftover == 0
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_async_download_failure_resolves_when_context_closes_mid_download(firefox_binary):
    half_sent = threading.Event()
    release_rest = threading.Event()
    total = 64 * 1024
    half = b"A" * (total // 2)
    rest = b"B" * (total - len(half))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/file.bin":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="part.bin"')
                self.send_header("Content-Length", str(total))
                self.end_headers()
                try:
                    self.wfile.write(half)
                    self.wfile.flush()
                    half_sent.set()
                    release_rest.wait(timeout=30.0)
                    self.wfile.write(rest)
                    self.wfile.flush()
                except OSError:
                    pass
                return
            body = b'<!doctype html><body><a id="dl" href="/file.bin">download</a></body>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def _run() -> None:
        srv = LocalServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}/"
            async with AsyncInvisiblePlaywright(
                seed=42,
                backend="firefox",
                headless=True,
                humanize=False,
                locale="en-US",
                timezone="UTC",
                binary_path=firefox_binary,
            ) as browser:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()
                await page.goto(base, wait_until="load", timeout=30_000)
                async with page.expect_download(timeout=30_000) as dl_info:
                    await page.click("#dl")
                dl = await dl_info.value
                assert half_sent.wait(timeout=30.0)
                failure_task = asyncio.create_task(dl.failure())
                await asyncio.sleep(0)
                # One protocol round-trip ensures Artifact.failure is already
                # received and running on the server before ctx.close() is sent.
                assert await page.evaluate("1") == 1
                await ctx.close()
                release_rest.set()
                outcome = await failure_task
                assert outcome == "canceled"
        finally:
            release_rest.set()
            srv.shutdown()
            srv.server_close()

    asyncio.run(_run())
