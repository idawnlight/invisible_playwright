"""A screenshot photographs where the page IS, and `full_page` means the page.

⛔ NEITHER WAS TRUE UNTIL 2026-09-03, and both failed the same way: silently,
with a valid image of the wrong place.

`op_screenshot` built its clip as `{x: 0, y: 0, width: innerWidth,
height: innerHeight}`. The engine reads a clip in DOCUMENT coordinates, so that
is not the viewport - it is the document's top-left corner, at viewport size.
Two promises broke on that one line:

  * scrolling did nothing. `scrollTo(0, 3000)` then `screenshot()` returned the
    top of the page. Measured on a 4000px document with a red band at y=1000:
    after scrolling to 1000 the image was still all white. For an agent that
    scrolls and looks - which is what browser_take_screenshot is for - every
    look answered the same picture, and nothing in the image says so.
  * `full_page=True` was never read by the driver at all. On the same document
    it returned 800x600 where 800x4000 was asked for.

⛔ AND THE VENDORED UPSTREAM SUITE COULD NOT HAVE CAUGHT IT. It is excluded from
collection by `norecursedirs`, but that is the smaller half: its
`test_screenshot.py` carries three tests - mask, inferring the type from the
path, and the type argument - and neither `full_page` nor scrolling is among
them. A subset of somebody else's suite is not coverage of the part they left
out.

The assertions here read PIXELS, not sizes. A size proves the crop was the right
shape; only a pixel proves it was taken from the right place, and the defect was
a right-shaped crop of the wrong place.
"""
from __future__ import annotations

import http.server
import socket
import struct
import threading
import zlib

import pytest

from _servers import LocalServer
from _waits import wait_until

# White down to 1000, one RED band 1000..1200, black to 4000, and a GREEN
# column at x=1400 so the same trick works sideways. Reading the colour at a
# known place in the image says which part of the document it came from.
RED = (204, 0, 0)
GREEN = (0, 170, 0)
PAGE = b"""<!doctype html><html><body style="margin:0">
<div style="height:1000px;background:#fff"></div>
<div id="band" style="height:200px;background:#c00"></div>
<div style="height:2800px;background:#000"></div>
<div id="column" style="position:absolute;top:0;left:1400px;width:200px;height:600px;background:#0a0"></div>
</body></html>"""


def _serve():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = LocalServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/" % port


# ── reading a PNG without adding a dependency ───────────────────────────────
#
# Pillow would do this in one line and is not in this package's dev extras.
# Adding it so a single test can read one pixel is a heavier change than the
# thirty lines below, which decode exactly as much as the assertions need: the
# header, and the first few rows.

def _px(dpr, *css) -> tuple:
    """CSS pixels as image pixels at the page's devicePixelRatio."""
    return tuple(int(round(v * dpr)) for v in css)


def _size(path) -> tuple:
    with open(path, "rb") as fh:
        head = fh.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG: %r" % head[:8]
    return struct.unpack(">II", head[16:24])


def _first_rows(path, rows: int = 4) -> list:
    """The first `rows` scanlines as lists of (r, g, b).

    Un-filtering needs every row up to the one you want, so this stops as early
    as it can: the assertions only look near the top.
    """
    raw = open(path, "rb").read()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, colour = struct.unpack(">IIBB", raw[16:26])
    assert depth == 8, "expected 8 bits per channel, got %d" % depth
    channels = {2: 3, 6: 4, 0: 1}.get(colour)
    assert channels, "unsupported PNG colour type %d" % colour

    data, i = b"", 8
    while i < len(raw):
        length, kind = struct.unpack(">I4s", raw[i:i + 8])
        if kind == b"IDAT":
            data += raw[i + 8:i + 8 + length]
        elif kind == b"IEND":
            break
        i += 12 + length
    unpacked = zlib.decompress(data)

    stride = width * channels
    prior = bytearray(stride)
    out = []
    for r in range(min(rows, height)):
        base = r * (stride + 1)
        filt = unpacked[base]
        row = bytearray(unpacked[base + 1:base + 1 + stride])
        for x in range(stride):
            a = row[x - channels] if x >= channels else 0
            b = prior[x]
            c = prior[x - channels] if x >= channels else 0
            if filt == 1:
                row[x] = (row[x] + a) & 0xFF
            elif filt == 2:
                row[x] = (row[x] + b) & 0xFF
            elif filt == 3:
                row[x] = (row[x] + (a + b) // 2) & 0xFF
            elif filt == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (row[x] + pr) & 0xFF
        prior = row
        out.append([tuple(row[x:x + 3]) for x in range(0, stride, channels)])
    return out


def test_the_png_reader_reads(tmp_path):
    """Everything below is worthless if the decoder is. Known-bad on purpose:
    a PNG this package produced, whose colour at a known place is known."""
    import base64

    # 2x1, left pixel red, right pixel black, written by hand
    data = zlib.compress(bytes([0, 204, 0, 0, 0, 0, 0]))
    png = (b"\x89PNG\r\n\x1a\n"
           + _chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0))
           + _chunk(b"IDAT", data) + _chunk(b"IEND", b""))
    f = tmp_path / "two.png"
    f.write_bytes(png)
    assert _size(f) == (2, 1)
    assert _first_rows(f, 1)[0] == [RED, (0, 0, 0)]


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


@pytest.fixture(scope="module")
def shots(tmp_path_factory, firefox_binary):
    """One browser, four photographs, so the assertions cost nothing after."""
    from invisible_playwright import InvisiblePlaywright

    out = tmp_path_factory.mktemp("shots")
    srv, url = _serve()
    try:
        with InvisiblePlaywright(seed=4242, binary_path=firefox_binary,
                                 headless=True, locale="en-US", timezone="UTC") as browser:
            page = browser.new_context(
                viewport={"width": 800, "height": 600}).new_page()
            page.goto(url, wait_until="load", timeout=30_000)
            tall = page.evaluate("() => document.documentElement.scrollHeight")
            # A screenshot is in DEVICE pixels, as on a real Windows machine:
            # at the persona's 125% an 800x600 viewport is a 1000x750 image.
            dpr = page.evaluate("() => window.devicePixelRatio")

            page.screenshot(path=str(out / "top.png"))
            page.screenshot(path=str(out / "whole.png"), full_page=True)
            page.evaluate("() => window.scrollTo(0, 1000)")
            # until the page IS at 1000 (the condition that makes the photograph below a photograph of where it
            # scrolled to), not 300 ms; if it never lands the image is the wrong place and the pixel test says so
            wait_until(lambda: page.evaluate("() => Math.round(window.scrollY)") == 1000, 30,
                       lambda: page.wait_for_timeout(50))
            page.screenshot(path=str(out / "scrolled.png"))
            page.screenshot(path=str(out / "clipped.png"),
                            clip={"x": 0, "y": 1000, "width": 400, "height": 200})
            # ⛔ scrollTo is CLAMPED to the maximum: asking for 1400 on a
            # 1600px document in an 800px viewport lands on 800. The test
            # reads back where it actually went rather than assuming, which
            # is the same mistake in miniature as the defect it covers.
            page.evaluate("() => window.scrollTo(1400, 0)")
            # until the page IS where the clamp puts it (the scrollable width, at most 1400), not 300 ms; if it never lands, `landed` below is
            # read at the deadline and the assertions on it say so
            wait_until(lambda: page.evaluate(
                "() => Math.round(window.scrollX) === Math.round(Math.min(1400, document.documentElement.scrollWidth"
                " - document.documentElement.clientWidth))"), 30, lambda: page.wait_for_timeout(50))
            landed = page.evaluate("() => Math.round(window.scrollX)")
            page.screenshot(path=str(out / "sideways.png"))
            wide = page.evaluate(
                "() => document.documentElement.scrollWidth")
            yield out, tall, wide, landed, dpr
    finally:
        srv.shutdown()


@pytest.fixture(scope="module")
def scale_shots(tmp_path_factory, firefox_binary):
    from invisible_playwright import InvisiblePlaywright

    out = tmp_path_factory.mktemp("scale-shots")
    clip = {"x": 40, "y": 30, "width": 408, "height": 342}
    srv, url = _serve()
    try:
        with InvisiblePlaywright(seed=42,
                                 pin={"screen.width": 3840, "screen.height": 2160, "screen.dpr": 1.5},
                                 viewport={"width": 800, "height": 600},
                                 binary_path=firefox_binary, headless=True,
                                 locale="en-US", timezone="UTC") as browser:
            page = browser.new_context(
                viewport={"width": 800, "height": 600}).new_page()
            page.goto(url, wait_until="load", timeout=30_000)
            assert page.evaluate("() => window.devicePixelRatio") == 1.5
            page.evaluate("""clip => {
                for (const [left, color] of [[clip.x, '#c00'],
                        [clip.x + clip.width - 16, '#0a0']]) {
                    const marker = document.createElement('div');
                    Object.assign(marker.style, {
                        position: 'absolute', left: `${left}px`, top: `${clip.y}px`,
                        width: '16px', height: '16px', background: color,
                    });
                    document.body.appendChild(marker);
                }
            }""", clip)
            for name, options in (("css", {"scale": "css"}),
                                  ("device", {"scale": "device"}),
                                  ("omitted", {})):
                page.screenshot(path=str(out / (name + ".png")), clip=clip, **options)
        return out
    finally:
        srv.shutdown()


@pytest.mark.e2e
@pytest.mark.parametrize("scale,image_scale", [
    pytest.param("css", 1, id="css"),
    pytest.param("device", 1.5, id="device"),
    pytest.param("omitted", 1.5, id="omitted"),
])
def test_screenshot_scale_respects_css_clip(scale_shots, scale, image_scale):
    path = scale_shots / (scale + ".png")
    assert _size(path) == _px(image_scale, 408, 342)
    left, right, y = _px(image_scale, 8, 400, 8)
    row = _first_rows(path, y + 1)[y]
    assert row[left] == RED
    assert row[right] == GREEN
    assert row[_px(image_scale, 204)[0]] == (255, 255, 255)


@pytest.mark.e2e
def test_the_page_is_the_shape_the_test_believes(shots):
    """Otherwise every assertion below is about a document of another shape."""
    _, tall, wide, _, _ = shots
    assert (wide, tall) == (1600, 4000), (
        "the fixture page is %dx%d, not 1600x4000" % (wide, tall))


@pytest.mark.e2e
def test_an_unscrolled_screenshot_is_the_top_of_the_page(shots):
    out, dpr = shots[0], shots[4]
    assert _size(out / "top.png") == _px(dpr, 800, 600)
    assert _first_rows(out / "top.png", 1)[0][_px(dpr, 400)[0]] == (255, 255, 255)


@pytest.mark.e2e
def test_after_scrolling_it_photographs_where_you_scrolled_to(shots):
    """The one that was broken, and the only test here that a size cannot pass.

    At scrollY 1000 the viewport starts exactly on the red band, so the top row
    is red. Before the fix this image was white: a correctly sized picture of
    the wrong place.
    """
    out, dpr = shots[0], shots[4]
    assert _size(out / "scrolled.png") == _px(dpr, 800, 600)
    row = _first_rows(out / "scrolled.png", 1)[0]
    assert row[_px(dpr, 400)[0]] == RED, (
        "the top of the image is %s, not the red band the viewport is sitting "
        "on - the screenshot ignored the scroll" % (row[_px(dpr, 400)[0]],))


@pytest.mark.e2e
def test_full_page_means_the_whole_page(shots):
    """It was never read by the driver, so it returned the viewport."""
    out, dpr = shots[0], shots[4]
    # 1600 and not 800: the document is wider than the viewport, and taking
    # the viewport width here would be the same defect on the other axis.
    assert _size(out / "whole.png") == _px(dpr, 1600, 4000), (
        "full_page returned %s; the document is 1600x4000 at dpr %s" % (
            _size(out / "whole.png"), dpr))
    assert _first_rows(out / "whole.png", 1)[0][_px(dpr, 400)[0]] == (255, 255, 255)


@pytest.mark.e2e
def test_a_clip_the_caller_gave_is_left_alone(shots):
    """Playwright documents `clip` in page coordinates, which is what the engine
    wants, so there is nothing to translate - and the fix must not start
    translating it. Known-bad: adding the scroll offset to a caller's clip,
    which would move this crop 1000px down onto the black."""
    out, dpr = shots[0], shots[4]
    assert _size(out / "clipped.png") == _px(dpr, 400, 200)
    assert _first_rows(out / "clipped.png", 1)[0][_px(dpr, 200)[0]] == RED


@pytest.mark.e2e
def test_it_follows_a_sideways_scroll_too(shots):
    """The fix reads `window.scrollX` as well, and nothing was checking it.

    Found by mutation: replacing `x: box["x"]` with `x: 0` left every other
    test in this file green, because none of them scrolled sideways. A green
    suite that cannot see half of a two-line fix is measuring one line.
    """
    out, _, _, landed, dpr = shots
    assert landed > 0, "the page did not scroll sideways at all"
    assert _size(out / "sideways.png") == _px(dpr, 800, 600)
    # The green column lives at document x 1400..1600, so in an image taken
    # at scrollX `landed` it starts at 1400 - landed. Computed, not guessed.
    x = 1400 - landed + 100
    assert 0 <= x < 800, "the column is not in this viewport (scrollX=%d)" % landed
    row = _first_rows(out / "sideways.png", 1)[0]
    assert row[_px(dpr, x)[0]] == GREEN, (
        "at image x=%d the colour is %s, not the green column that sits there "
        "when the viewport is at scrollX=%d - the screenshot ignored the "
        "horizontal scroll" % (x, row[_px(dpr, x)[0]], landed))
