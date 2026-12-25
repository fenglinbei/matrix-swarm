#!/usr/bin/env python3
"""Generate Matrix Monitor PWA SVG & PNG icon assets using Python stdlib only.

Outputs (under web/public/):
  - favicon.svg             (vector 3x3 precision telemetry dot matrix)
  - apple-touch-icon.png    (180x180, opaque #0B0E14 full-bleed for iOS/macOS)
  - pwa-192.png             (192x192, rounded telemetry badge)
  - pwa-512.png             (512x512, rounded telemetry badge)
  - pwa-maskable-512.png    (512x512, opaque #0B0E14 full-bleed with maskable safe zone)
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib

ColorRGBA = tuple[int, int, int, int]

# Precision Telemetry palette aligned with web/src/styles/tokens.css & manifest
BG_DARK: ColorRGBA = (11, 14, 20, 255)          # #0B0E14
SURFACE_PANEL: ColorRGBA = (18, 23, 32, 255)    # #121720
BORDER_SUBTLE: ColorRGBA = (38, 49, 66, 255)    # #263142
GRID_LINE: ColorRGBA = (28, 37, 50, 140)        # subtle reticle grid
CYAN: ColorRGBA = (45, 212, 230, 255)           # #2DD4E6 (--mx-accent)
CYAN_BRIGHT: ColorRGBA = (74, 234, 248, 255)    # center hub highlight
EMERALD: ColorRGBA = (61, 214, 140, 255)        # #3DD68C (--mx-ok)
INDIGO: ColorRGBA = (139, 140, 248, 255)        # #8B8CF8 (--mx-sleep)
ANCHOR_DIM: ColorRGBA = (44, 55, 72, 255)       # #2C3748 (inactive anchor slots)

# Matches TopBar.tsx LOGO_SLOT_NODE_IDX = [0, 1, 2, 3, 4, 5, -1, 6, -1]
MATRIX_DOT_COLORS: list[list[tuple[ColorRGBA, bool]]] = [
    [(CYAN, True), (EMERALD, True), (CYAN, True)],
    [(EMERALD, True), (CYAN_BRIGHT, True), (INDIGO, True)],
    [(ANCHOR_DIM, False), (CYAN, True), (ANCHOR_DIM, False)],
]


def _clamp01(v: float) -> float:
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return v


def _blend_pixel(buf: bytearray, idx: int, r: int, g: int, b: int, alpha: float) -> None:
    if alpha <= 0.0:
        return
    if alpha >= 1.0:
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = 255
        return

    da = buf[idx + 3] / 255.0
    out_a = alpha + da * (1.0 - alpha)
    if out_a <= 0.0:
        return
    inv = (1.0 - alpha) * da
    buf[idx] = int(round((r * alpha + buf[idx] * inv) / out_a))
    buf[idx + 1] = int(round((g * alpha + buf[idx + 1] * inv) / out_a))
    buf[idx + 2] = int(round((b * alpha + buf[idx + 2] * inv) / out_a))
    buf[idx + 3] = int(round(out_a * 255.0))


def _draw_rounded_rect(
    buf: bytearray,
    width: int,
    height: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    radius: float,
    color: ColorRGBA,
) -> None:
    r, g, b, a = color
    base_a = a / 255.0
    if base_a <= 0.0:
        return

    cx = (x0 + x1) * 0.5
    cy = (y0 + y1) * 0.5
    hx = (x1 - x0) * 0.5
    hy = (y1 - y0) * 0.5
    rad = min(radius, hx, hy)
    inner_x = max(0.0, hx - rad)
    inner_y = max(0.0, hy - rad)

    ix0 = max(0, int(math.floor(x0 - 1.5)))
    iy0 = max(0, int(math.floor(y0 - 1.5)))
    ix1 = min(width, int(math.ceil(x1 + 1.5)))
    iy1 = min(height, int(math.ceil(y1 + 1.5)))

    for py in range(iy0, iy1):
        dy = abs((py + 0.5) - cy) - inner_y
        qy = dy if dy > 0.0 else 0.0
        row_off = py * width * 4
        for px in range(ix0, ix1):
            dx = abs((px + 0.5) - cx) - inner_x
            qx = dx if dx > 0.0 else 0.0
            if qx > 0.0 and qy > 0.0:
                dist = math.hypot(qx, qy) - rad
            else:
                dist = (dx if dx > dy else dy) - rad
            cov = _clamp01(0.5 - dist)
            if cov > 0.0:
                _blend_pixel(buf, row_off + px * 4, r, g, b, cov * base_a)


def _draw_rounded_border(
    buf: bytearray,
    width: int,
    height: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    radius: float,
    thickness: float,
    color: ColorRGBA,
) -> None:
    r, g, b, a = color
    base_a = a / 255.0
    if base_a <= 0.0:
        return

    cx = (x0 + x1) * 0.5
    cy = (y0 + y1) * 0.5
    hx = (x1 - x0) * 0.5
    hy = (y1 - y0) * 0.5
    rad = min(radius, hx, hy)
    inner_x = max(0.0, hx - rad)
    inner_y = max(0.0, hy - rad)
    half_t = thickness * 0.5

    ix0 = max(0, int(math.floor(x0 - thickness - 1.5)))
    iy0 = max(0, int(math.floor(y0 - thickness - 1.5)))
    ix1 = min(width, int(math.ceil(x1 + thickness + 1.5)))
    iy1 = min(height, int(math.ceil(y1 + thickness + 1.5)))

    for py in range(iy0, iy1):
        dy = abs((py + 0.5) - cy) - inner_y
        qy = dy if dy > 0.0 else 0.0
        row_off = py * width * 4
        for px in range(ix0, ix1):
            dx = abs((px + 0.5) - cx) - inner_x
            qx = dx if dx > 0.0 else 0.0
            if qx > 0.0 and qy > 0.0:
                dist = math.hypot(qx, qy) - rad
            else:
                dist = (dx if dx > dy else dy) - rad
            ring_dist = abs(dist) - half_t
            cov = _clamp01(0.5 - ring_dist)
            if cov > 0.0:
                _blend_pixel(buf, row_off + px * 4, r, g, b, cov * base_a)


def _draw_radial_glow(
    buf: bytearray,
    width: int,
    height: int,
    cx: float,
    cy: float,
    radius: float,
    color: ColorRGBA,
    peak_alpha: float,
) -> None:
    r, g, b, _ = color
    ix0 = max(0, int(math.floor(cx - radius)))
    iy0 = max(0, int(math.floor(cy - radius)))
    ix1 = min(width, int(math.ceil(cx + radius)))
    iy1 = min(height, int(math.ceil(cy + radius)))
    inv_r = 1.0 / max(radius, 1.0)

    for py in range(iy0, iy1):
        dy = (py + 0.5) - cy
        dy2 = dy * dy
        row_off = py * width * 4
        for px in range(ix0, ix1):
            dx = (px + 0.5) - cx
            d = math.sqrt(dx * dx + dy2) * inv_r
            if d < 1.0:
                falloff = (1.0 - d) * (1.0 - d)
                _blend_pixel(buf, row_off + px * 4, r, g, b, peak_alpha * falloff)


def _draw_calibration_corners(
    buf: bytearray,
    width: int,
    height: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    arm: float,
    stroke: float,
    color: ColorRGBA,
) -> None:
    # Top-left
    _draw_rounded_rect(buf, width, height, x0, y0, x0 + arm, y0 + stroke, stroke * 0.35, color)
    _draw_rounded_rect(buf, width, height, x0, y0, x0 + stroke, y0 + arm, stroke * 0.35, color)
    # Top-right
    _draw_rounded_rect(buf, width, height, x1 - arm, y0, x1, y0 + stroke, stroke * 0.35, color)
    _draw_rounded_rect(buf, width, height, x1 - stroke, y0, x1, y0 + arm, stroke * 0.35, color)
    # Bottom-left
    _draw_rounded_rect(buf, width, height, x0, y1 - stroke, x0 + arm, y1, stroke * 0.35, color)
    _draw_rounded_rect(buf, width, height, x0, y1 - arm, x0 + stroke, y1, stroke * 0.35, color)
    # Bottom-right
    _draw_rounded_rect(buf, width, height, x1 - arm, y1 - stroke, x1, y1, stroke * 0.35, color)
    _draw_rounded_rect(buf, width, height, x1 - stroke, y1 - arm, x1, y1, stroke * 0.35, color)


def render_icon_rgba(size: int, *, full_bleed: bool, maskable: bool) -> bytearray:
    buf = bytearray(size * size * 4)
    if full_bleed:
        # Fill opaque #0B0E14 across the entire canvas
        row = bytes(BG_DARK) * size
        for y in range(size):
            off = y * size * 4
            buf[off : off + size * 4] = row
    else:
        # Crisp rounded telemetry tile
        pad = size * 0.035
        _draw_rounded_rect(
            buf,
            size,
            size,
            pad,
            pad,
            size - pad,
            size - pad,
            size * 0.21,
            BG_DARK,
        )

    # Core content scale: maskable keeps entire symbol & inner frame corners (<191px < 204.8px) inside 80% safe circle
    content_scale = 0.56 if maskable else 0.78
    frame_size = size * content_scale
    fx0 = (size - frame_size) * 0.5
    fy0 = (size - frame_size) * 0.5
    fx1 = fx0 + frame_size
    fy1 = fy0 + frame_size

    # Inner elevated telemetry surface
    frame_r = frame_size * 0.14
    _draw_rounded_rect(buf, size, size, fx0, fy0, fx1, fy1, frame_r, SURFACE_PANEL)
    _draw_rounded_border(
        buf,
        size,
        size,
        fx0,
        fy0,
        fx1,
        fy1,
        frame_r,
        max(1.5, size * 0.008),
        BORDER_SUBTLE,
    )

    # Subtle reticle crosshair lines behind the 3x3 matrix
    line_t = max(1.0, size * 0.0045)
    grid_inset = frame_size * 0.12
    for frac in (1 / 3, 2 / 3):
        gx = fx0 + grid_inset + (frame_size - 2 * grid_inset) * frac
        gy = fy0 + grid_inset + (frame_size - 2 * grid_inset) * frac
        _draw_rounded_rect(
            buf,
            size,
            size,
            gx - line_t * 0.5,
            fy0 + grid_inset * 0.7,
            gx + line_t * 0.5,
            fy1 - grid_inset * 0.7,
            0.0,
            GRID_LINE,
        )
        _draw_rounded_rect(
            buf,
            size,
            size,
            fx0 + grid_inset * 0.7,
            gy - line_t * 0.5,
            fx1 - grid_inset * 0.7,
            gy + line_t * 0.5,
            0.0,
            GRID_LINE,
        )

    # Ambient cyan glow centered on hub node
    _draw_radial_glow(
        buf,
        size,
        size,
        size * 0.5,
        size * 0.5,
        frame_size * 0.52,
        CYAN,
        0.14,
    )

    # Signature 4 L-shaped calibration corners
    corner_inset = frame_size * 0.06
    corner_arm = frame_size * 0.14
    corner_stroke = max(2.0, frame_size * 0.026)
    _draw_calibration_corners(
        buf,
        size,
        size,
        fx0 + corner_inset,
        fy0 + corner_inset,
        fx1 - corner_inset,
        fy1 - corner_inset,
        corner_arm,
        corner_stroke,
        CYAN,
    )

    # 3x3 Matrix 7-node dot pattern
    grid_area = frame_size * 0.66
    gap = grid_area * 0.115
    dot_size = (grid_area - 2.0 * gap) / 3.0
    dot_radius = dot_size * 0.24
    start_x = (size - grid_area) * 0.5
    start_y = (size - grid_area) * 0.5

    for row_idx in range(3):
        for col_idx in range(3):
            color, is_active = MATRIX_DOT_COLORS[row_idx][col_idx]
            dx0 = start_x + col_idx * (dot_size + gap)
            dy0 = start_y + row_idx * (dot_size + gap)
            dx1 = dx0 + dot_size
            dy1 = dy0 + dot_size

            if is_active:
                _draw_radial_glow(
                    buf,
                    size,
                    size,
                    (dx0 + dx1) * 0.5,
                    (dy0 + dy1) * 0.5,
                    dot_size * 0.95,
                    color,
                    0.24 if (row_idx == 1 and col_idx == 1) else 0.14,
                )

            _draw_rounded_rect(buf, size, size, dx0, dy0, dx1, dy1, dot_radius, color)

            if is_active:
                # Subtle top highlight bevel for instrument crispness
                hi_pad = dot_size * 0.14
                hi_h = max(1.0, dot_size * 0.11)
                _draw_rounded_rect(
                    buf,
                    size,
                    size,
                    dx0 + hi_pad,
                    dy0 + hi_pad * 0.8,
                    dx1 - hi_pad,
                    dy0 + hi_pad * 0.8 + hi_h,
                    hi_h * 0.5,
                    (255, 255, 255, 72),
                )

    # Outer crisp hairline on non-full-bleed desktop icons
    if not full_bleed:
        pad = size * 0.035
        _draw_rounded_border(
            buf,
            size,
            size,
            pad,
            pad,
            size - pad,
            size - pad,
            size * 0.21,
            max(1.2, size * 0.008),
            (45, 212, 230, 64),
        )

    return buf


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_rgba(width: int, height: int, rgba: bytearray) -> bytes:
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        off = y * stride
        raw.extend(rgba[off : off + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def build_favicon_svg() -> str:
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" fill="none">
  <defs>
    <radialGradient id="mx-glow" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#2DD4E6" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#2DD4E6" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="2" y="2" width="60" height="60" rx="13" fill="#0B0E14" stroke="#2DD4E6" stroke-opacity="0.28" stroke-width="1.2"/>
  <rect x="7" y="7" width="50" height="50" rx="7" fill="#121720" stroke="#263142" stroke-width="1"/>
  <circle cx="32" cy="32" r="24" fill="url(#mx-glow)"/>
  <!-- Calibration L-corners -->
  <path d="M10.5 17V10.5H17M47 10.5H53.5V17M10.5 47V53.5H17M47 53.5H53.5V47" stroke="#2DD4E6" stroke-width="1.8" stroke-linecap="square"/>
  <!-- 3x3 Matrix 7-node precision telemetry dot matrix -->
  <rect x="15.5" y="15.5" width="9" height="9" rx="2.2" fill="#2DD4E6"/>
  <rect x="27.5" y="15.5" width="9" height="9" rx="2.2" fill="#3DD68C"/>
  <rect x="39.5" y="15.5" width="9" height="9" rx="2.2" fill="#2DD4E6"/>
  <rect x="15.5" y="27.5" width="9" height="9" rx="2.2" fill="#3DD68C"/>
  <rect x="27.5" y="27.5" width="9" height="9" rx="2.2" fill="#4AEAF8"/>
  <rect x="39.5" y="27.5" width="9" height="9" rx="2.2" fill="#8B8CF8"/>
  <rect x="15.5" y="39.5" width="9" height="9" rx="2.2" fill="#2C3748"/>
  <rect x="27.5" y="39.5" width="9" height="9" rx="2.2" fill="#2DD4E6"/>
  <rect x="39.5" y="39.5" width="9" height="9" rx="2.2" fill="#2C3748"/>
</svg>
"""


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    out_dir = repo_root / "web" / "public"
    out_dir.mkdir(parents=True, exist_ok=True)

    svg_path = out_dir / "favicon.svg"
    svg_path.write_text(build_favicon_svg(), encoding="utf-8")
    print(f"Generated {svg_path.relative_to(repo_root)} ({svg_path.stat().st_size} bytes)")

    specs = [
        ("apple-touch-icon.png", 180, True, False),
        ("pwa-192.png", 192, False, False),
        ("pwa-512.png", 512, False, False),
        ("pwa-maskable-512.png", 512, True, True),
    ]
    for filename, size, full_bleed, maskable in specs:
        rgba = render_icon_rgba(size, full_bleed=full_bleed, maskable=maskable)
        png_bytes = encode_png_rgba(size, size, rgba)
        target = out_dir / filename
        target.write_bytes(png_bytes)
        print(f"Generated {target.relative_to(repo_root)} ({size}x{size}, {len(png_bytes)} bytes)")


if __name__ == "__main__":
    main()
