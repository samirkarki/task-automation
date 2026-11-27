#!/usr/bin/env python3
"""
Visual Alignment Grid Checker for podcast studio & character portraits.
Overlays eye-line, seat thirds, head-scale boxes, and mic-boom target coordinates
across Maya and all active guests into podcast/output/asset_alignment_grid.png.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import List, Tuple

from PIL import Image, ImageDraw

PODCAST_ROOT = Path(__file__).resolve().parent
if str(PODCAST_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PODCAST_ROOT.parent))

from podcast.generate_assets import load_font, load_prompts

OUT_PATH = PODCAST_ROOT / "output" / "asset_alignment_grid.png"


def _annotate_frame(img: Image.Image, label: str, seat: str) -> Image.Image:
    w, h = img.size
    canvas = img.convert("RGBA")
    draw = ImageDraw.Draw(canvas)

    # Rule-of-thirds vertical guides
    for x in (w // 3, (2 * w) // 3):
        draw.line((x, 0, x, h), fill=(0, 220, 255, 160), width=3)

    # Expected eye-line band (~31% from top) and desk line (~77% from top)
    eye_y = int(h * 0.31)
    desk_y = int(h * 0.77)
    draw.line((0, eye_y, w, eye_y), fill=(255, 210, 40, 210), width=4)
    draw.line((0, desk_y, w, desk_y), fill=(255, 100, 100, 190), width=3)

    # Expected head-scale target box
    cx = int(w * (0.29 if seat == "left" else 0.71))
    draw.rectangle((cx - 135, int(h * 0.19), cx + 135, int(h * 0.48)), outline=(90, 255, 130, 220), width=4)

    # Expected mic-boom target zone
    mx = int(w * (0.36 if seat == "left" else 0.64))
    my = int(h * 0.67)
    draw.ellipse((mx - 42, my - 28, mx + 42, my + 28), outline=(255, 140, 0, 230), width=4)

    # Label badge
    font = load_font(34, bold=True)
    draw.rectangle((24, 24, 520, 86), fill=(12, 14, 18, 220))
    draw.text((40, 34), label, fill=(245, 245, 245, 255), font=font)
    return canvas.convert("RGB")


def build_alignment_sheet(output_path: Path = OUT_PATH) -> Path:
    cfg = load_prompts()
    chars = cfg.get("characters", {})
    tiles: List[Tuple[str, Image.Image]] = []

    tile_w, tile_h = 960, 540
    for cid, cinfo in chars.items():
        p = PODCAST_ROOT / cinfo["portraits_dir"] / "neutral.png"
        if not p.exists():
            continue
        raw = Image.open(p).convert("RGB")
        annotated = _annotate_frame(raw, f"{cinfo['display_name']} ({cinfo['seat']})", cinfo["seat"])
        tiles.append((cid, annotated.resize((tile_w, tile_h), Image.Resampling.LANCZOS)))

    if not tiles:
        raise FileNotFoundError("No neutral.png portraits found. Run: python -m podcast.generate_assets --placeholder-only")

    cols = 2
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tile_w, rows * tile_h + 64), (16, 18, 22))
    sdraw = ImageDraw.Draw(sheet)
    header_font = load_font(26, bold=True)
    sdraw.text(
        (24, 18),
        "Alignment Grid: YELLOW=Eye-line  GREEN=Head-scale  CYAN=Thirds  ORANGE=Mic  RED=Desk",
        fill=(235, 238, 245),
        font=header_font,
    )

    for idx, (_, tile) in enumerate(tiles):
        r, c = divmod(idx, cols)
        sheet.paste(tile, (c * tile_w, 64 + r * tile_h))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output_path, "PNG")
    return output_path


if __name__ == "__main__":
    out = build_alignment_sheet()
    print(json.dumps({"alignment_sheet": str(out)}, indent=2))
