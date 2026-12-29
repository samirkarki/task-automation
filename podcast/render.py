#!/usr/bin/env python3
"""
Stage 4 — Broadcast Dual-Live-Video Podcast Compositor (podcast/render.py).

Full-motion production features:
  1. Consumes shotlist.json from podcast.director (two_shot_live, speaker_mcu, reaction_cutaway L-cuts).
  2. Dual live video compositing:
       - Active speaker panel: EchoMimicV2 half-body gesture + lip-sync MP4 (or SadTalker full fallback).
       - Inactive listener panel: cached seamless reaction MP4 loop (listening_idle / nodding_agree /
         skeptical_listen / wry_smile), gently dimmed (brightness=0.82) so reactions remain readable!
  3. Consistent studio color-grade & light match across both panels over blurred studio_plate.png.
  4. Paginated 2-line timed caption overlays synced proportionally across each turn.
  5. Synthesized subtle studio room-tone bed (-42 dBFS) mixed under speech so pauses sound natural.
  6. Sleek live audio-reactive waveform indicator inside the active speaker panel badge.
  7. Clean full-face 1280x720 thumbnail and full-face 1080x1920 vertical Shorts.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from common.publishing.youtube_uploader import upload_short_to_youtube
from common.stock_media import fetch_editorial_broll
from podcast.db import HOST_PROFILE
from podcast.director import build_shotlist
from podcast.generate_assets import (
    CANVAS_H,
    CANVAS_W,
    STUDIO_PLATE_PATH,
    ensure_assets,
    hex_to_rgb,
    load_font,
)
from podcast.talking_head import (
    cleanup_lipsync_vram,
    detect_anim_backend,
    generate_talking_head_clip,
    resolve_listener_loop,
)

logger = logging.getLogger("podcast.render")

PODCAST_ROOT = Path(__file__).resolve().parent
OFFERS_FILE = PODCAST_ROOT / "config" / "offers.json"
DEFAULT_DISCLAIMER = (
    "Disclosure & Disclaimer: This episode features AI-generated hosts and synthetic narration "
    "for educational analysis of public reporting. It is not personalized financial, investment, "
    "or medical advice."
)
MAX_BROLL_CUTAWAYS = 5

try:
    import cv2  # type: ignore

    _HAS_CV2 = True
except ImportError:
    cv2 = None
    _HAS_CV2 = False


def load_offers() -> Dict[str, Any]:
    if not OFFERS_FILE.exists():
        return {}
    with open(OFFERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_offer(offer_key: str) -> Dict[str, str]:
    offers = load_offers()
    entry = offers.get(offer_key) or next(iter(offers.values()), {})
    url_env = entry.get("url_env", "BRIDGE_PAGE_URL")
    url = os.getenv(url_env) or os.getenv("BRIDGE_PAGE_URL") or "https://example.com/briefing"
    cta_block = (entry.get("cta_block") or "Weekly briefing: ${BRIDGE_PAGE_URL}").replace("${BRIDGE_PAGE_URL}", url)
    pinned = (entry.get("pinned_comment") or "What stood out most? ${BRIDGE_PAGE_URL}").replace("${BRIDGE_PAGE_URL}", url)
    return {"label": entry.get("label", offer_key), "cta_block": cta_block, "pinned_comment": pinned, "url": url}


def build_upload_manifest(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    episode_number: int,
    script: Dict[str, Any],
    target_mode: str,
    output_dir: Path,
    timeline: Optional[Dict[str, Any]] = None,
    master_video_path: Optional[Path] = None,
    thumbnail_path: Optional[Path] = None,
    short_paths: Optional[List[Path]] = None,
) -> Path:
    offer = resolve_offer(series_row.get("offer_key", "ai_cloud_brief"))
    sources = script.get("sources") or []
    sources_block = "\n".join(f"• {s}" for s in sources)
    description = (
        f"{script.get('description_summary', '').strip()}\n\n"
        f"Sources Referenced:\n{sources_block}\n\n"
        f"{offer['cta_block']}\n\n"
        f"{DEFAULT_DISCLAIMER}\n\n"
        f"#Podcast #Economics #AI #Business"
    ).strip()

    manual_review = bool(script.get("manual_review_required", False))
    shorts_meta = []
    for idx, sh in enumerate(script.get("shorts", []), start=1):
        spath = short_paths[idx - 1] if short_paths and idx - 1 < len(short_paths) else output_dir / f"short_{idx}.mp4"
        shorts_meta.append(
            {
                "label": sh.get("label", f"Short {idx}"),
                "title": sh.get("title", script.get("selected_title", f"Highlight {idx}")),
                "start_turn": sh.get("start_turn"),
                "end_turn": sh.get("end_turn"),
                "cta_line": sh.get("cta_line", f"Watch full episode in {series_row['playlist_title']}"),
                "video_path": str(spath),
                "related_video_ref": f"episode:{series_row['slug']}:ep{episode_number}",
            }
        )

    manifest: Dict[str, Any] = {
        "containsSyntheticMedia": True,
        "series_id": series_row["id"],
        "series_slug": series_row["slug"],
        "guest_id": guest_row["id"],
        "playlist_title": series_row["playlist_title"],
        "youtube_playlist_id": series_row.get("youtube_playlist_id") or "",
        "episode_number": episode_number,
        "target_mode": target_mode,
        "hook_style": script.get("hook_style"),
        "layout_preset": script.get("layout_preset"),
        "selected_title": script.get("selected_title"),
        "thumbnail_text": script.get("thumbnail_text"),
        "midroll_cue_sec": timeline.get("midroll_cue_sec") if timeline else None,
        "master_video_path": str(master_video_path or (output_dir / "episode_16x9.mp4")),
        "thumbnail_path": str(thumbnail_path or (output_dir / "thumbnail_16x9.png")),
        "description": description,
        "pinned_comment": script.get("pinned_comment") or offer["pinned_comment"],
        "offer": offer,
        "sources": sources,
        "manual_review_required": manual_review,
        "recommended_privacy": "private" if manual_review else "unlisted",
        "shorts": shorts_meta,
    }
    manifest_path = output_dir / "upload_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest_path


# -----------------------------------------------------------------------------
# Face-Aware Framing & Broadcast Compositing Helpers
# -----------------------------------------------------------------------------

def _detect_primary_face(img: Image.Image) -> Optional[Tuple[float, float, float, float]]:
    if not _HAS_CV2:
        return None
    try:
        from podcast.asset_validator import _detect_faces_cv2

        small = img.copy()
        if small.width > 640:
            scale = 640.0 / small.width
            small = small.resize((640, int(round(small.height * scale))), Image.Resampling.BILINEAR)
        arr = np.asarray(small.convert("RGB"), dtype=np.uint8)
        faces = _detect_faces_cv2(arr)
        if not faces:
            return None
        fx, fy, fw, fh = faces[0]
        sw, sh = small.size
        return (fx + fw / 2.0) / sw, (fy + fh / 2.0) / sh, fw / float(sw), fh / float(sh)
    except Exception:
        return None


def _face_aware_crop_resize(
    img: Image.Image,
    target_w: int,
    target_h: int,
    headroom_bias: float = 0.36,
    face_box: Optional[Tuple[float, float, float, float]] = None,
) -> Image.Image:
    sw, sh = img.size
    target_ar = target_w / float(target_h)
    src_ar = sw / float(sh)

    if src_ar > target_ar:
        crop_h = sh
        crop_w = int(round(sh * target_ar))
    else:
        crop_w = sw
        crop_h = int(round(sw / target_ar))

    box = face_box if face_box is not None else _detect_primary_face(img)
    if box is not None:
        fcx, fcy, _, _ = box
        center_x = fcx * sw
        center_y = fcy * sh + (crop_h * (0.5 - headroom_bias))
    else:
        center_x = sw * 0.5
        center_y = sh * 0.45

    left = int(round(max(0, min(sw - crop_w, center_x - crop_w / 2.0))))
    top = int(round(max(0, min(sh - crop_h, center_y - crop_h / 2.0))))
    return img.crop((left, top, left + crop_w, top + crop_h)).resize((target_w, target_h), Image.Resampling.LANCZOS)


def _rounded_mask(size: Tuple[int, int], radius: int = 24) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0], size[1]), radius=radius, fill=255)
    return mask


def _build_studio_backdrop(studio_plate: Image.Image, accent_hex: str) -> Image.Image:
    bg = studio_plate.resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(radius=14))
    bg = ImageEnhance.Brightness(bg).enhance(0.42)
    rgb = hex_to_rgb(accent_hex)
    glow = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((int(CANVAS_W * 0.54), int(CANVAS_H * 0.05), int(CANVAS_W * 1.05), int(CANVAS_H * 0.85)), fill=(*rgb, 75))
    gdraw.ellipse((int(-CANVAS_W * 0.05), int(CANVAS_H * 0.12), int(CANVAS_W * 0.42), int(CANVAS_H * 0.82)), fill=(214, 152, 86, 52))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=60))
    return Image.alpha_composite(bg.convert("RGBA"), glow).convert("RGB")


def _load_portrait(portraits_dir: Path, expression: str) -> Image.Image:
    p = portraits_dir / f"{expression}.png"
    if not p.exists():
        p = portraits_dir / "neutral.png"
    return Image.open(p).convert("RGB")


def _render_stat_card(text: str, accent_hex: str, size: Tuple[int, int] = (540, 175)) -> Image.Image:
    accent = hex_to_rgb(accent_hex)
    card = Image.new("RGBA", size, (12, 16, 24, 236))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((2, 2, size[0] - 2, size[1] - 2), radius=18, outline=(*accent, 255), width=4)
    draw.rectangle((2, 2, 14, size[1] - 2), fill=(*accent, 255))
    label_font = load_font(20, bold=True)
    stat_font = load_font(38, bold=True)
    draw.text((34, 22), "KEY DATA POINT", fill=(*accent, 255), font=label_font)
    y = 64
    for line in textwrap.wrap(text, width=22)[:2]:
        draw.text((34, y), line, fill=(248, 250, 254, 255), font=stat_font)
        y += 46
    return card


def _render_caption_overlay_png(
    lines: List[str],
    speaker_label: str,
    speaker_color: Tuple[int, int, int],
    output_path: Path,
    size: Tuple[int, int] = (1840, 156),
) -> Path:
    """Renders a transparent 2-line broadcast caption pill PNG for timed overlay."""
    w, h = size
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=20, fill=(10, 12, 18, 226), outline=(*speaker_color, 170), width=2)
    spk_font = load_font(23, bold=True)
    cap_font = load_font(34, bold=False)
    draw.text((34, 16), speaker_label, fill=(*speaker_color, 255), font=spk_font)
    y = 54
    for line in lines[:2]:
        draw.text((34, y), line, fill=(248, 250, 254, 255), font=cap_font)
        y += 44
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, "PNG")
    return output_path


def _compose_broadcast_frame(
    backdrop: Image.Image,
    maya_img: Image.Image,
    guest_img: Image.Image,
    maya_face: Optional[Tuple[float, float, float, float]],
    guest_face: Optional[Tuple[float, float, float, float]],
    guest_name: str,
    accent_hex: str,
    speaker: str,
    camera_mode: str = "two_shot_live",
    broll_img: Optional[Image.Image] = None,
    stat_callout: str = "",
    series_title: str = "",
) -> Tuple[Image.Image, Tuple[int, int, int, int], Optional[Tuple[int, int, int, int]]]:
    """
    Composites the clean studio backdrop, panel borders, badges, and optional stat/B-roll cards.
    Returns (frame_png_image, active_panel_rect, inactive_panel_rect_or_None).
    """
    frame = backdrop.copy()
    accent = hex_to_rgb(accent_hex)
    warm = (224, 162, 92)
    is_maya = speaker == "maya"
    draw = ImageDraw.Draw(frame, "RGBA")

    if series_title:
        tf = load_font(20, bold=True)
        pill_w = max(240, len(series_title) * 14 + 48)
        draw.rounded_rectangle((40, 22, 40 + pill_w, 60), radius=19, fill=(14, 16, 22, 210), outline=(*accent, 180), width=2)
        draw.text((62, 29), series_title.upper(), fill=(*accent, 255), font=tf)

    panel_top = 74
    panel_h = 770
    inactive_rect: Optional[Tuple[int, int, int, int]] = None

    if camera_mode in ("speaker_mcu", "closeup"):
        pw, ph = 1320, panel_h
        px = (CANVAS_W - pw) // 2
        py = panel_top
        src = maya_img if is_maya else guest_img
        fbox = maya_face if is_maya else guest_face
        panel = _face_aware_crop_resize(src, pw, ph, headroom_bias=0.35, face_box=fbox)
        frame.paste(panel, (px, py), _rounded_mask((pw, ph), 26))
        border_col = warm if is_maya else accent
        draw = ImageDraw.Draw(frame, "RGBA")
        draw.rounded_rectangle((px, py, px + pw, py + ph), radius=26, outline=(*border_col, 240), width=5)
        name_txt = "MAYA LIN  •  HOST" if is_maya else f"{guest_name.upper()}  •  GUEST"
        nf = load_font(22, bold=True)
        draw.rounded_rectangle((px + 24, py + ph - 58, px + 380, py + ph - 18), radius=12, fill=(10, 12, 18, 220))
        draw.text((px + 42, py + ph - 50), name_txt, fill=(*border_col, 255), font=nf)
        active_rect = (px, py, pw, ph)
    else:
        gap = 28
        pw = (CANVAS_W - 80 - gap) // 2  # 906px each
        lx, rx = 40, 40 + pw + gap

        left_panel = _face_aware_crop_resize(maya_img, pw, panel_h, headroom_bias=0.36, face_box=maya_face)
        right_panel = _face_aware_crop_resize(guest_img, pw, panel_h, headroom_bias=0.36, face_box=guest_face)

        # Keep inactive listener readable (0.80 brightness) so live nodding/blinking shows!
        if is_maya:
            right_panel = ImageEnhance.Brightness(right_panel).enhance(0.80)
        else:
            left_panel = ImageEnhance.Brightness(left_panel).enhance(0.80)

        mask = _rounded_mask((pw, panel_h), 24)
        frame.paste(left_panel, (lx, panel_top), mask)
        frame.paste(right_panel, (rx, panel_top), mask)

        draw = ImageDraw.Draw(frame, "RGBA")
        draw.rounded_rectangle(
            (lx, panel_top, lx + pw, panel_top + panel_h),
            radius=24,
            outline=(*warm, 245) if is_maya else (95, 102, 114, 150),
            width=5 if is_maya else 2,
        )
        draw.rounded_rectangle(
            (rx, panel_top, rx + pw, panel_top + panel_h),
            radius=24,
            outline=(*accent, 245) if not is_maya else (95, 102, 114, 150),
            width=5 if not is_maya else 2,
        )

        nf = load_font(21, bold=True)
        draw.rounded_rectangle((lx + 22, panel_top + panel_h - 56, lx + 250, panel_top + panel_h - 18), radius=10, fill=(10, 12, 18, 220))
        draw.text((lx + 38, panel_top + panel_h - 49), "MAYA LIN", fill=(*warm, 255) if is_maya else (196, 202, 212, 255), font=nf)

        draw.rounded_rectangle((rx + 22, panel_top + panel_h - 56, rx + 320, panel_top + panel_h - 18), radius=10, fill=(10, 12, 18, 220))
        draw.text((rx + 38, panel_top + panel_h - 49), guest_name.upper(), fill=(*accent, 255) if not is_maya else (196, 202, 212, 255), font=nf)

        if is_maya:
            active_rect = (lx, panel_top, pw, panel_h)
            inactive_rect = (rx, panel_top, pw, panel_h)
        else:
            active_rect = (rx, panel_top, pw, panel_h)
            inactive_rect = (lx, panel_top, pw, panel_h)

    if broll_img is not None:
        bw, bh = 420, 236
        pip = broll_img.resize((bw, bh), Image.Resampling.LANCZOS)
        px = CANVAS_W - bw - 58 if is_maya else 58
        py = 96
        draw.rounded_rectangle((px - 5, py - 5, px + bw + 5, py + bh + 5), radius=16, fill=(10, 12, 16, 220), outline=(*accent, 235), width=3)
        frame.paste(pip, (px, py), _rounded_mask((bw, bh), 12))

    if stat_callout:
        card = _render_stat_card(stat_callout, accent_hex)
        cx = CANVAS_W - card.width - 58 if is_maya else 58
        cy = 96 if broll_img is None else 356
        frame.paste(card, (cx, cy), card)

    return frame, active_rect, inactive_rect


def render_thumbnail(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    thumbnail_text: str,
    output_path: Path,
) -> Path:
    """Clean 1280x720 thumbnail with FULL faces side-by-side and zero ghost caption box."""
    accent_hex = series_row["accent_hex"]
    accent = hex_to_rgb(accent_hex)
    maya_img = _load_portrait(Path(HOST_PROFILE["portraits_dir"]), "skeptical")
    guest_img = _load_portrait(Path(guest_row["portraits_dir"]), "talking")
    maya_face = _detect_primary_face(maya_img)
    guest_face = _detect_primary_face(guest_img)

    w, h = 1280, 720
    half = w // 2
    thumb = Image.new("RGB", (w, h), (12, 14, 18))
    left_p = _face_aware_crop_resize(maya_img, half - 3, h, headroom_bias=0.33, face_box=maya_face)
    right_p = _face_aware_crop_resize(guest_img, half - 3, h, headroom_bias=0.33, face_box=guest_face)
    thumb.paste(left_p, (0, 0))
    thumb.paste(right_p, (half + 3, 0))

    draw = ImageDraw.Draw(thumb, "RGBA")
    draw.rectangle((half - 3, 0, half + 3, h), fill=(*accent, 255))
    for i in range(260):
        alpha = int(235 * (i / 259.0) ** 1.4)
        y = h - 260 + i
        draw.line((0, y, w, y), fill=(8, 10, 16, alpha))

    badge_font = load_font(24, bold=True)
    big_font = load_font(88, bold=True)
    title_str = series_row["title"].upper()
    draw.rounded_rectangle((46, 510, 46 + max(260, len(title_str) * 16 + 44), 554), radius=10, fill=(*accent, 255))
    draw.text((66, 518), title_str, fill=(255, 255, 255, 255), font=badge_font)
    draw.text((46, 566), (thumbnail_text or "WHO PAYS NOW?").upper()[:22], fill=(252, 252, 255, 255), font=big_font)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    thumb.save(output_path, "PNG")
    return output_path


def _extract_turn_wav(master_wav: Path, start_sec: float, duration_sec: float, out_wav: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-ss", f"{max(0.0, start_sec):.3f}",
            "-t", f"{max(0.25, duration_sec):.3f}",
            "-i", str(master_wav),
            "-ar", "16000", "-ac", "1",
            str(out_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_wav


def _render_shot_segment(
    frame_png: Path,
    turn_wav: Path,
    duration_sec: float,
    output_mp4: Path,
    active_rect: Tuple[int, int, int, int],
    inactive_rect: Optional[Tuple[int, int, int, int]],
    accent_hex: str,
    caption_chunks: List[Dict[str, Any]],
    speaker_label: str,
    speaker_color: Tuple[int, int, int],
    speaker_video: Optional[Path] = None,
    listener_loop_video: Optional[Path] = None,
    reaction_beat_sec: float = 0.0,
) -> Path:
    """
    Composites a single 25 fps broadcast shot:
      - Dual live videos in two_shot_live (active speaker + looped listener reaction).
      - Optional L-cut listener reaction cutaway during final `reaction_beat_sec`.
      - Timed 2-line paginated caption overlays synced across duration.
      - Subtle warm studio room-tone color-grade consistency + live audio waveform.
    """
    tmp_dir = output_mp4.parent / f"_cap_{output_mp4.stem}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cap_pngs: List[Tuple[Path, float, float]] = []
    for c_idx, ch in enumerate(caption_chunks):
        cp = _render_caption_overlay_png(
            lines=ch.get("lines") or [ch.get("text", "")],
            speaker_label=speaker_label,
            speaker_color=speaker_color,
            output_path=tmp_dir / f"cap_{c_idx:02d}.png",
        )
        cap_pngs.append((cp, float(ch.get("rel_start_sec", 0.0)), float(ch.get("rel_end_sec", duration_sec))))

    inputs = ["-loop", "1", "-t", f"{duration_sec:.3f}", "-i", str(frame_png)]
    audio_idx = 1
    inputs.extend(["-i", str(turn_wav)])

    next_idx = 2
    spk_vid_idx: Optional[int] = None
    if speaker_video and speaker_video.exists():
        spk_vid_idx = next_idx
        inputs.extend(["-i", str(speaker_video)])
        next_idx += 1

    lst_vid_idx: Optional[int] = None
    if listener_loop_video and listener_loop_video.exists() and inactive_rect is not None:
        lst_vid_idx = next_idx
        inputs.extend(["-stream_loop", "-1", "-i", str(listener_loop_video)])
        next_idx += 1

    cap_indices: List[Tuple[int, float, float]] = []
    for cp, rs, re_s in cap_pngs:
        inputs.extend(["-loop", "1", "-t", f"{duration_sec:.3f}", "-i", str(cp)])
        cap_indices.append((next_idx, rs, re_s))
        next_idx += 1

    fc_parts: List[str] = []
    cur_label = "base0"
    if spk_vid_idx is not None:
        ax, ay, aw, ah = active_rect
        fc_parts.append(
            f"[{spk_vid_idx}:v]scale={aw}:{ah}:force_original_aspect_ratio=increase,crop={aw}:{ah},"
            f"eq=contrast=1.03:saturation=0.98,fps=25[spk]"
        )
        fc_parts.append(f"[0:v][spk]overlay={ax}:{ay}:shortest=1[{cur_label}]")
    else:
        frames_n = max(10, int(round(duration_sec * 25)))
        fc_parts.append(
            f"[0:v]zoompan=z='min(zoom+0.0005,1.03)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames_n}:s={CANVAS_W}x{CANVAS_H}:fps=25[{cur_label}]"
        )

    if lst_vid_idx is not None and inactive_rect is not None:
        ix, iy, iw, ih = inactive_rect
        next_lbl = "with_lst"
        fc_parts.append(
            f"[{lst_vid_idx}:v]scale={iw}:{ih}:force_original_aspect_ratio=increase,crop={iw}:{ih},"
            f"eq=brightness=-0.06:saturation=0.88,fps=25[lst]"
        )
        fc_parts.append(f"[{cur_label}][lst]overlay={ix}:{iy}:shortest=1[{next_lbl}]")
        cur_label = next_lbl

    # Optional L-cut listener reaction cutaway near end of turn (shows live listener full focus!)
    if lst_vid_idx is not None and reaction_beat_sec >= 1.0 and duration_sec > reaction_beat_sec + 1.5:
        cut_start = max(0.0, duration_sec - reaction_beat_sec)
        next_lbl = "with_cut"
        fc_parts.append(
            f"[{lst_vid_idx}:v]scale=1320:770:force_original_aspect_ratio=increase,crop=1320:770,fps=25[react]"
        )
        fc_parts.append(
            f"[{cur_label}][react]overlay=x=300:y=74:enable='between(t,{cut_start:.2f},{duration_sec:.2f})':shortest=1[{next_lbl}]"
        )
        cur_label = next_lbl

    # Live sleek audio waveform inside bottom-right of caption zone
    wave_color = accent_hex.lstrip("#")
    next_lbl = "with_wave"
    fc_parts.append(f"[{audio_idx}:a]showwaves=s=190x32:mode=cline:rate=25:colors=#{wave_color}[wave]")
    fc_parts.append(f"[{cur_label}][wave]overlay=x={CANVAS_W - 255}:y=922:shortest=1[{next_lbl}]")
    cur_label = next_lbl

    # Timed 2-line caption PNG overlays
    for ci, (c_idx, rs, re_s) in enumerate(cap_indices):
        out_lbl = f"cap{ci}"
        fc_parts.append(
            f"[{cur_label}][{c_idx}:v]overlay=x=40:y=896:enable='between(t,{rs:.3f},{re_s:.3f})':shortest=1[{out_lbl}]"
        )
        cur_label = out_lbl

    fc_parts.append(f"[{cur_label}]format=yuv420p[outv]")
    fc = ";".join(fc_parts)

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", fc,
        "-map", "[outv]", "-map", f"{audio_idx}:a",
        "-t", f"{duration_sec:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
        str(output_mp4),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for cp, _, _ in cap_pngs:
        if cp.exists():
            cp.unlink()
    try:
        tmp_dir.rmdir()
    except Exception:
        pass
    return output_mp4


def _render_short_clip(
    episode_video: Path,
    start_sec: float,
    end_sec: float,
    cta_line: str,
    accent_hex: str,
    output_path: Path,
    speaker: str = "maya",
) -> Path:
    duration = max(4.0, end_sec - start_sec)
    crop_x = "40" if speaker == "maya" else "974"
    vf = f"crop=906:770:{crop_x}:74,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    body_mp4 = output_path.with_suffix(".body.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-ss", f"{start_sec:.3f}",
            "-t", f"{duration:.3f}",
            "-i", str(episode_video),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            str(body_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    card = Image.new("RGB", (1080, 1920), (14, 16, 22))
    accent = hex_to_rgb(accent_hex)
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((72, 680, 1008, 1240), radius=32, fill=(20, 24, 34), outline=accent, width=6)
    hf = load_font(56, bold=True)
    cf = load_font(42, bold=False)
    draw.text((130, 790), "FULL EPISODE", fill=accent, font=hf)
    y = 890
    for line in textwrap.wrap(cta_line, width=26)[:4]:
        draw.text((130, y), line, fill=(246, 248, 252), font=cf)
        y += 58
    cta_png = output_path.with_suffix(".cta.png")
    card.save(cta_png, "PNG")

    cta_mp4 = output_path.with_suffix(".cta.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-loop", "1", "-t", "3", "-i", str(cta_png),
            "-f", "lavfi", "-t", "3", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-shortest",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            str(cta_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    concat_txt = output_path.with_suffix(".concat.txt")
    concat_txt.write_text(f"file '{body_mp4.as_posix()}'\nfile '{cta_mp4.as_posix()}'\n", encoding="utf-8")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(output_path)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for tmp in (body_mp4, cta_mp4, cta_png, concat_txt):
        if tmp.exists():
            tmp.unlink()
    return output_path


def render_episode_bundle(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    episode_number: int,
    script: Dict[str, Any],
    timeline: Dict[str, Any],
    output_dir: Path,
    target_mode: str = "standard_5m",
    shotlist: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Renders broadcast dual-live-video 16:9 episode (-14 LUFS + room tone), clean thumbnail, 3 Shorts, and manifest."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ensure_assets(targets=["studio", "maya", guest_row["id"]], regenerate=False)

    if shotlist is None:
        shotlist = build_shotlist(
            script=script,
            timeline=timeline,
            guest_id=guest_row["id"],
            layout_preset=script.get("layout_preset", "editorial_dynamic"),
            output_path=output_dir / "shotlist.json",
        )

    studio_plate = Image.open(STUDIO_PLATE_PATH).convert("RGB")
    accent_hex = series_row["accent_hex"]
    backdrop = _build_studio_backdrop(studio_plate, accent_hex)
    maya_dir = Path(HOST_PROFILE["portraits_dir"])
    guest_dir = Path(guest_row["portraits_dir"])
    guest_name = guest_row.get("display_name") or guest_row["id"].title()
    warm = (224, 162, 92)
    accent = hex_to_rgb(accent_hex)

    face_cache: Dict[str, Optional[Tuple[float, float, float, float]]] = {}

    def _get_portrait_and_face(pdir: Path, expr: str) -> Tuple[Image.Image, Optional[Tuple[float, float, float, float]]]:
        img = _load_portrait(pdir, expr)
        key = f"{pdir.name}:{expr}"
        if key not in face_cache:
            face_cache[key] = _detect_primary_face(img)
        return img, face_cache[key]

    frames_dir = output_dir / "frames"
    broll_dir = output_dir / "broll"
    seg_dir = output_dir / "segments"
    wav_dir = output_dir / "turn_wavs"
    anim_dir = output_dir / "anim_clips"
    for d in (frames_dir, broll_dir, seg_dir, wav_dir, anim_dir):
        d.mkdir(parents=True, exist_ok=True)

    anim_backend = detect_anim_backend()
    logger.info(f"[Render] Talking-head animation backend: {anim_backend}")

    master_wav = Path(timeline["master_wav_path"])
    shots = shotlist.get("shots", [])
    seg_paths: List[Path] = []
    broll_used = 0

    try:
        for idx, shot in enumerate(shots, start=1):
            speaker = shot["speaker"]
            listener = shot["listener"]
            expr = shot.get("expression", "neutral")
            gesture = shot.get("gesture", "open_explain")
            reaction = shot.get("listener_reaction", "listening_idle")
            cam_mode = shot.get("camera_mode", "two_shot_live")

            maya_expr = expr if speaker == "maya" else ("skeptical" if reaction == "skeptical_listen" else "neutral")
            guest_expr = expr if speaker == guest_row["id"] else ("skeptical" if reaction == "skeptical_listen" else "neutral")
            maya_img, maya_face = _get_portrait_and_face(maya_dir, maya_expr)
            guest_img, guest_face = _get_portrait_and_face(guest_dir, guest_expr)

            broll_img: Optional[Image.Image] = None
            stat_callout = (shot.get("stat_callout") or "").strip()
            cue = (shot.get("broll_cue") or "").strip()
            if cue and not stat_callout and broll_used < MAX_BROLL_CUTAWAYS and (idx in (3, 9, 15, 21, 27)):
                fetched = fetch_editorial_broll(query=cue, output_dir=broll_dir, stem=f"turn_{idx:03d}", orientation="landscape", prefer_video=False)
                if fetched and fetched[1] == "image":
                    try:
                        broll_img = Image.open(fetched[0]).convert("RGB")
                        broll_used += 1
                    except Exception:
                        broll_img = None

            frame, active_rect, inactive_rect = _compose_broadcast_frame(
                backdrop=backdrop,
                maya_img=maya_img,
                guest_img=guest_img,
                maya_face=maya_face,
                guest_face=guest_face,
                guest_name=guest_name,
                accent_hex=accent_hex,
                speaker=speaker,
                camera_mode=cam_mode,
                broll_img=broll_img,
                stat_callout=stat_callout,
                series_title=series_row["title"],
            )
            frame_path = frames_dir / f"turn_{idx:03d}.png"
            frame.save(frame_path, "PNG")

            dur = float(shot["duration_sec"])
            turn_wav = _extract_turn_wav(master_wav, float(shot["start_sec"]), dur, wav_dir / f"turn_{idx:03d}.wav")

            speaker_video: Optional[Path] = None
            if anim_backend != "none":
                src_portrait = (maya_dir / f"{maya_expr}.png") if speaker == "maya" else (guest_dir / f"{guest_expr}.png")
                if not src_portrait.exists():
                    src_portrait = (maya_dir / "neutral.png") if speaker == "maya" else (guest_dir / "neutral.png")
                speaker_video = generate_talking_head_clip(
                    portrait_path=src_portrait,
                    audio_wav=turn_wav,
                    output_mp4=anim_dir / f"turn_{idx:03d}.mp4",
                    expression=expr,
                    gesture=gesture,
                    backend=anim_backend,
                )

            listener_loop = resolve_listener_loop(listener, reaction)
            spk_label = "MAYA LIN" if speaker == "maya" else guest_name.upper()
            spk_col = warm if speaker == "maya" else accent

            seg_mp4 = _render_shot_segment(
                frame_png=frame_path,
                turn_wav=turn_wav,
                duration_sec=dur,
                output_mp4=seg_dir / f"seg_{idx:03d}.mp4",
                active_rect=active_rect,
                inactive_rect=inactive_rect,
                accent_hex=accent_hex,
                caption_chunks=shot.get("caption_chunks") or [],
                speaker_label=spk_label,
                speaker_color=spk_col,
                speaker_video=speaker_video,
                listener_loop_video=listener_loop,
                reaction_beat_sec=float(shot.get("reaction_beat_sec") or 0.0),
            )
            seg_paths.append(seg_mp4)
    finally:
        cleanup_lipsync_vram()

    seg_list = output_dir / "segments_concat.txt"
    seg_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_paths) + "\n", encoding="utf-8")

    total_dur = max(1.0, float(shotlist.get("total_duration_sec") or 5.0))
    master_video = output_dir / "episode_16x9.mp4"
    # Mix subtle warm studio room-tone bed (-42 dBFS pink noise) so turn gaps feel mic'd & natural
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(seg_list),
            "-f", "lavfi", "-t", f"{total_dur:.2f}", "-i", "anoisesrc=c=pink:r=44100:a=0.008",
            "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first:dropout_transition=0,loudnorm=I=-14:TP=-1.5:LRA=11[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            str(master_video),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    thumb_path = render_thumbnail(
        series_row=series_row,
        guest_row=guest_row,
        thumbnail_text=script.get("thumbnail_text", "WHO PAYS NOW?"),
        output_path=output_dir / "thumbnail_16x9.png",
    )

    turns = timeline.get("turns", [])
    turns_by_id = {int(t["id"]): t for t in turns}
    short_paths: List[Path] = []
    for s_idx, sh in enumerate(script.get("shorts", [])[:3], start=1):
        t_start = turns_by_id.get(int(sh.get("start_turn", 1)), turns[0])
        t_end = turns_by_id.get(int(sh.get("end_turn", len(turns))), turns[-1])
        sp = _render_short_clip(
            episode_video=master_video,
            start_sec=float(t_start["start_sec"]),
            end_sec=float(t_end["end_sec"]),
            cta_line=sh.get("cta_line", f"Watch full episode in {series_row['playlist_title']}"),
            accent_hex=accent_hex,
            output_path=output_dir / f"short_{s_idx}.mp4",
            speaker=t_start.get("speaker", "maya"),
        )
        short_paths.append(sp)

    manifest_path = build_upload_manifest(
        series_row=series_row,
        guest_row=guest_row,
        episode_number=episode_number,
        script=script,
        target_mode=target_mode,
        output_dir=output_dir,
        timeline=timeline,
        master_video_path=master_video,
        thumbnail_path=thumb_path,
        short_paths=short_paths,
    )
    return {
        "master_video_path": str(master_video),
        "thumbnail_path": str(thumb_path),
        "short_paths": [str(p) for p in short_paths],
        "manifest_path": str(manifest_path),
        "anim_backend": anim_backend,
    }


def publish_for_review(
    manifest_path: Path,
    dry_run: bool = False,
    privacy: Optional[str] = None,
) -> Dict[str, Any]:
    """Publishes rendered episode + 3 Shorts for review (unlisted, or private when manual_review_required=True)."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manual_review = bool(manifest.get("manual_review_required", False))
    effective_privacy = "private" if manual_review else (privacy or "unlisted")

    episode_yt_id = upload_short_to_youtube(
        video_path=Path(manifest["master_video_path"]),
        metadata={
            "title": manifest["selected_title"],
            "description": manifest["description"],
            "tags": ["Podcast", "Economics", "AI", "Business", manifest["series_slug"]],
        },
        privacy=effective_privacy,
        dry_run=dry_run,
        is_short=False,
        category_id="27",
        contains_synthetic_media=True,
        thumbnail_path=Path(manifest["thumbnail_path"]),
        playlist_id=manifest.get("youtube_playlist_id") or None,
        pinned_comment=manifest.get("pinned_comment"),
    )

    short_ids: List[Optional[str]] = []
    for sh in manifest.get("shorts", []):
        sid = upload_short_to_youtube(
            video_path=Path(sh["video_path"]),
            metadata={
                "title": sh["title"],
                "description": f"{sh['cta_line']}\n\n{manifest['description']}",
                "tags": ["Shorts", "Podcast", "Economics", manifest["series_slug"]],
            },
            privacy=effective_privacy,
            dry_run=dry_run,
            is_short=True,
            category_id="27",
            contains_synthetic_media=True,
        )
        short_ids.append(sid)

    return {
        "privacy": effective_privacy,
        "manual_review_required": manual_review,
        "episode_youtube_id": episode_yt_id,
        "short_youtube_ids": short_ids,
    }
