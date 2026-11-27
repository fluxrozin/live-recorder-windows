"""共通SVG原本・パレットから全Web SVG・高DPI PNG（12サイズ）・マルチサイズICO（11サイズ）を生成する（UI§17.2.3）。

標準ライブラリのみで動作し、外部依存を増やさずに再現可能に生成・検証する。
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PALETTE_PATH = ROOT / "assets" / "icons" / "palette.json"
ASSETS_DIR = ROOT / "assets" / "icons"
WEB_ICONS_DIR = ROOT / "src" / "live_recorder_windows" / "webui" / "static" / "icons"
QT_ICONS_DIR = ROOT / "windows" / "client" / "icons"


def _hex_to_rgb(code: str) -> tuple[int, int, int]:
    h = code.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _svg_circle(spec: dict, geom: dict) -> str:
    r = geom["outer_radius"]
    rr = geom["ring_radius"]
    rw = geom["ring_width"]
    dr = geom["dot_radius"]
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">',
        f'  <circle cx="32" cy="32" r="{r:g}" fill="{spec["base"]}"/>',
        f'  <circle cx="32" cy="32" r="{rr:g}" fill="none" stroke="{spec["ring"]}" stroke-width="{rw:g}"/>',
        f'  <circle cx="32" cy="32" r="{dr:g}" fill="{spec["dot"]}"/>',
    ]
    if spec.get("error_x"):
        s, e, w = geom["error_x_start"], geom["error_x_end"], geom["error_x_width"]
        c = spec["error_x"]
        lines.append(
            f'  <path d="M{s:g} {s:g}L{e:g} {e:g}M{e:g} {s:g}L{s:g} {e:g}" '
            f'stroke="{c}" stroke-width="{w:g}" stroke-linecap="butt"/>'
        )
    lines.append("</svg>\n")
    return "\n".join(lines)


def _svg_brand(spec: dict, geom: dict) -> str:
    rx = geom["rect_radius"]
    rr = geom["ring_radius"]
    rw = geom["ring_width"]
    dr = geom["dot_radius"]
    pulse_css = ""
    dot_cls = ""
    if spec.get("pulse"):
        pulse_css = (
            "  <style>@keyframes p{0%,100%{opacity:1}50%{opacity:.38}}"
            ".p{animation:p 1.6s ease-in-out infinite}"
            "@media(prefers-reduced-motion:reduce){.p{animation:none}}</style>\n"
        )
        dot_cls = ' class="p"'
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">\n'
        f"{pulse_css}"
        f'  <rect x="0" y="0" width="64" height="64" rx="{rx:g}" ry="{rx:g}" fill="{spec["base"]}"/>\n'
        f'  <circle cx="32" cy="32" r="{rr:g}" fill="none" stroke="{spec["ring"]}" stroke-width="{rw:g}"/>\n'
        f'  <circle cx="32" cy="32" r="{dr:g}" fill="{spec["dot"]}"{dot_cls}/>\n'
        "</svg>\n"
    )


def _dist_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    vx, vy = x2 - x1, y2 - y1
    wx, wy = px - x1, py - y1
    t = max(0.0, min(1.0, (wx * vx + wy * vy) / (vx * vx + vy * vy)))
    dx, dy = px - (x1 + t * vx), py - (y1 + t * vy)
    return math.hypot(dx, dy)


def _in_rounded_rect(x: float, y: float, size: float, radius: float) -> bool:
    if x < 0 or x > size or y < 0 or y > size:
        return False
    cx = max(radius, min(size - radius, x))
    cy = max(radius, min(size - radius, y))
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius * radius


def _encode_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + row for row in rgba_rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def _render_png(size: int, spec: dict, geom: dict, *, shape: str) -> bytes:
    """4x4スーパーサンプリング（大サイズは2x2）で透過アンチエイリアスPNGを生成する。"""
    ss = 4 if size <= 64 else (2 if size <= 256 else 1)
    base_rgb = _hex_to_rgb(spec["base"])
    ring_rgb = _hex_to_rgb(spec["ring"])
    dot_rgb = _hex_to_rgb(spec["dot"])
    err_rgb = _hex_to_rgb(spec["error_x"]) if spec.get("error_x") else None

    r_out = geom["outer_radius"]
    r_ring = geom["ring_radius"]
    half_rw = geom["ring_width"] / 2.0
    r_dot = geom["dot_radius"]
    rect_r = geom["rect_radius"]
    x_s, x_e, x_half = geom["error_x_start"], geom["error_x_end"], geom["error_x_width"] / 2.0
    inv = 64.0 / size
    step = inv / ss
    half_step = step * 0.5
    samples_total = ss * ss
    rows: list[bytes] = []

    for py in range(size):
        row = bytearray(size * 4)
        base_y = py * inv
        for px in range(size):
            base_x = px * inv
            ar = ag = ab = aa = 0
            for sy in range(ss):
                cy = base_y + sy * step + half_step
                dy = cy - 32.0
                for sx in range(ss):
                    cx = base_x + sx * step + half_step
                    # Error X sits above everything and spans the full 64x64 square.
                    if err_rgb is not None:
                        d1 = _dist_segment(cx, cy, x_s, x_s, x_e, x_e)
                        d2 = _dist_segment(cx, cy, x_e, x_s, x_s, x_e)
                        if d1 <= x_half or d2 <= x_half:
                            ar += err_rgb[0]
                            ag += err_rgb[1]
                            ab += err_rgb[2]
                            aa += 255
                            continue
                    dx = cx - 32.0
                    dist = math.hypot(dx, dy)
                    inside = (dist <= r_out) if shape == "circle" else _in_rounded_rect(cx, cy, 64.0, rect_r)
                    if not inside:
                        continue
                    if dist <= r_dot:
                        c = dot_rgb
                    elif abs(dist - r_ring) <= half_rw:
                        c = ring_rgb
                    else:
                        c = base_rgb
                    ar += c[0]
                    ag += c[1]
                    ab += c[2]
                    aa += 255
            if aa:
                off = px * 4
                row[off] = round(ar / (aa / 255.0))
                row[off + 1] = round(ag / (aa / 255.0))
                row[off + 2] = round(ab / (aa / 255.0))
                row[off + 3] = round(aa / samples_total)
        rows.append(bytes(row))
    return _encode_png(size, size, rows)


def _pack_ico(frames: list[tuple[int, bytes]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = []
    payloads = []
    for size, png_data in frames:
        dim = 0 if size >= 256 else size
        entries.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_data), offset))
        payloads.append(png_data)
        offset += len(png_data)
    return header + b"".join(entries) + b"".join(payloads)


def generate_all() -> dict:
    palette = json.loads(PALETTE_PATH.read_text(encoding="utf-8"))
    geom = palette["geometry"]
    png_sizes = palette["png_sizes"]
    ico_sizes = palette["ico_sizes"]

    svg_dir = ASSETS_DIR / "svg"
    ico_dir = ASSETS_DIR / "ico"
    svg_dir.mkdir(parents=True, exist_ok=True)
    ico_dir.mkdir(parents=True, exist_ok=True)
    WEB_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    QT_ICONS_DIR.mkdir(parents=True, exist_ok=True)

    counts = {"svg": 0, "png": 0, "ico": 0}

    # 1) 6 circular states (favicon + Qt tray)
    for name, spec in palette["states"].items():
        svg_text = _svg_circle(spec, geom)
        (svg_dir / f"state-{name}.svg").write_text(svg_text, encoding="utf-8")
        (WEB_ICONS_DIR / f"favicon-{name}.svg").write_text(svg_text, encoding="utf-8")
        counts["svg"] += 1

        out_png_dir = ASSETS_DIR / "png" / f"state-{name}"
        out_png_dir.mkdir(parents=True, exist_ok=True)
        ico_frames: list[tuple[int, bytes]] = []
        for size in png_sizes:
            png_bytes = _render_png(size, spec, geom, shape="circle")
            (out_png_dir / f"{size}.png").write_bytes(png_bytes)
            counts["png"] += 1
            if size in ico_sizes:
                ico_frames.append((size, png_bytes))
        ico_bytes = _pack_ico(ico_frames)
        (ico_dir / f"state-{name}.ico").write_bytes(ico_bytes)
        shutil.copy2(ico_dir / f"state-{name}.ico", QT_ICONS_DIR / f"state-{name}.ico")
        counts["ico"] += 1

    # 2) Brand rounded-rect modes (Web logo + exe static default brand ICO)
    for name, spec in palette["brand"].items():
        svg_text = _svg_brand(spec, geom)
        (svg_dir / f"{name}.svg").write_text(svg_text, encoding="utf-8")
        (WEB_ICONS_DIR / f"{name}.svg").write_text(svg_text, encoding="utf-8")
        counts["svg"] += 1
        if spec.get("pulse"):
            continue
        out_png_dir = ASSETS_DIR / "png" / name
        out_png_dir.mkdir(parents=True, exist_ok=True)
        ico_frames = []
        for size in png_sizes:
            png_bytes = _render_png(size, spec, geom, shape="rect")
            (out_png_dir / f"{size}.png").write_bytes(png_bytes)
            counts["png"] += 1
            if size in ico_sizes:
                ico_frames.append((size, png_bytes))
        if name == "brand-default":
            ico_bytes = _pack_ico(ico_frames)
            (ico_dir / "brand-default.ico").write_bytes(ico_bytes)
            shutil.copy2(ico_dir / "brand-default.ico", QT_ICONS_DIR / "brand-default.ico")
            counts["ico"] += 1

    return counts


def verify_all() -> None:
    palette = json.loads(PALETTE_PATH.read_text(encoding="utf-8"))
    png_sizes = palette["png_sizes"]
    ico_sizes = palette["ico_sizes"]
    for name in palette["states"]:
        assert (ASSETS_DIR / "svg" / f"state-{name}.svg").is_file()
        assert (WEB_ICONS_DIR / f"favicon-{name}.svg").is_file()
        for size in png_sizes:
            p = ASSETS_DIR / "png" / f"state-{name}" / f"{size}.png"
            data = p.read_bytes()
            w, h = struct.unpack(">II", data[16:24])
            assert (w, h) == (size, size), f"{p}: {(w, h)}"
        _verify_ico(ASSETS_DIR / "ico" / f"state-{name}.ico", ico_sizes)
        _verify_ico(QT_ICONS_DIR / f"state-{name}.ico", ico_sizes)
    for name, spec in palette["brand"].items():
        assert (ASSETS_DIR / "svg" / f"{name}.svg").is_file()
        assert (WEB_ICONS_DIR / f"{name}.svg").is_file()
        if not spec.get("pulse"):
            for size in png_sizes:
                p = ASSETS_DIR / "png" / name / f"{size}.png"
                data = p.read_bytes()
                w, h = struct.unpack(">II", data[16:24])
                assert (w, h) == (size, size), f"{p}: {(w, h)}"
    _verify_ico(ASSETS_DIR / "ico" / "brand-default.ico", ico_sizes)
    _verify_ico(QT_ICONS_DIR / "brand-default.ico", ico_sizes)


def _verify_ico(path: Path, expected_sizes: list[int]) -> None:
    data = path.read_bytes()
    reserved, ico_type, count = struct.unpack("<HHH", data[:6])
    assert reserved == 0 and ico_type == 1 and count == len(expected_sizes), f"{path}: count={count}"
    found = []
    for idx in range(count):
        off = 6 + idx * 16
        w, h = data[off], data[off + 1]
        found.append(256 if w == 0 else w)
        assert w == h
    assert found == expected_sizes, f"{path}: {found} != {expected_sizes}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and verify LiveRecorder icon assets.")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    if not args.check_only:
        counts = generate_all()
        print(f"Generated icons: {counts}")
    verify_all()
    print("Icon verification passed (SVG + 12 PNG sizes + 11 ICO sizes).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
