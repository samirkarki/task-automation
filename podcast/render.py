#!/usr/bin/env python3
"""
Stage 4 — FFmpeg + Pillow Compositor, Thumbnail, 3 Vertical Shorts & Manifest Builder
(podcast/render.py).
- Uses studio_plate.png + right-wall accent_hex glow + Maya (left) + Guest (right).
- B-roll cutaways reuse common.stock_media.fetch_editorial_broll (Pixabay -> Wikimedia Commons)
  and fall back cleanly to branded Pillow stat/comparison cards.
- Produces:
    episode_16x9.mp4 (1920x1080, 30 fps, H.264/AAC, -14 LUFS)
    thumbnail_16x9.png (1280x720)
    short_1.mp4, short_2.mp4, short_3.mp4 (1080x1920 with 3s CTA end card)
    upload_manifest.json (containsSyntheticMedia: true, sources, disclaimer, offer CTA)
- Provides publish_for_review() using common.publishing.youtube_uploader (unlisted by
  default, forced private when manual_review_required=True).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter

from common.publishing.youtube_uploader import upload_short_to_youtube
from common.stock_media import fetch_editorial_broll
from podcast.db import HOST_PROFILE
from podcast.generate_assets import (
    CANVAS_H,
    CANVAS_W,
    STUDIO_PLATE_PATH,
    ensure_assets,
    hex_to_rgb,
    load_font,
)

logger = logging.getLogger("podcast.render")

PODCAST_ROOT = Path(__file__).resolve().parent
OFFERS_FILE = PODCAST_ROOT / "config" / "offers.json"
DEFAULT_DISCLAIMER = (
    "Disclosure & Disclaimer: This episode features AI-generated hosts and synthetic narration "
    "for educational analysis of public reporting. It is not personalized financial, investment, "
    "or medical advice."
)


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


def _apply_accent_glow(base: Image.Image, accent_hex: str) -> Image.Image:
    rgb = hex_to_rgb(accent_hex)
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size
    draw.ellipse((int(w * 0.56), int(h * 0.08), int(w * 0.96), int(h * 0.68)), fill=(*rgb, 78))
    draw.rectangle((int(w * 0.81), int(h * 0.14), int(w * 0.822), int(h * 0.62)), fill=(*rgb, 185))
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=42))
    return Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")


def _load_portrait(portraits_dir: Path, expression: str) -> Image.Image:
    p = portraits_dir / f"{expression}.png"
    if not p.exists():
        p = portraits_dir / "neutral.png"
    img = Image.open(p).convert("RGB")
    if img.size != (CANVAS_W, CANVAS_H):
        img = img.resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)
    return img


def _render_stat_card(text: str, accent_hex: str, size: Tuple[int, int] = (560, 220)) -> Image.Image:
    accent = hex_to_rgb(accent_hex)
    card = Image.new("RGBA", size, (14, 18, 24, 232))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((2, 2, size[0] - 2, size[1] - 2), radius=18, outline=(*accent, 255), width=4)
    draw.rectangle((2, 2, 16, size[1] - 2), fill=(*accent, 255))
    label_font = load_font(22, bold=True)
    stat_font = load_font(44, bold=True)
    draw.text((38, 28), "VERIFIED DATA POINT", fill=(*accent, 255), font=label_font)
    lines = textwrap.wrap(text, width=20)[:2]
    y = 78
    for line in lines:
        draw.text((38, y), line, fill=(246, 248, 252, 255), font=stat_font)
        y += 52
    return card


def _compose_turn_frame(
    studio_plate: Image.Image,
    maya_dir: Path,
    guest_dir: Path,
    guest_id: str,
    accent_hex: str,
    speaker: str,
    expression: str,
    caption: str,
    stat_callout: str,
    layout_preset: str,
    broll_img: Optional[Image.Image] = None,
) -> Image.Image:
    maya_expr = expression if speaker == "maya" else "neutral"
    guest_expr = expression if speaker == guest_id else "neutral"

    left_img = _load_portrait(maya_dir, maya_expr)
    right_img = _load_portrait(guest_dir, guest_expr)

    # Split-compose left half (Maya) and right half (Guest) over the studio base
    frame = _apply_accent_glow(studio_plate, accent_hex)
    left_crop = left_img.crop((0, 0, CANVAS_W // 2, CANVAS_H))
    right_crop = right_img.crop((CANVAS_W // 2, 0, CANVAS_W, CANVAS_H))
    frame.paste(left_crop, (0, 0))
    frame.paste(right_crop, (CANVAS_W // 2, 0))

    accent = hex_to_rgb(accent_hex)
    draw = ImageDraw.Draw(frame, "RGBA")

    # Subtle center divider synced with layout_preset
    if layout_preset != "classic_split":
        draw.line((CANVAS_W // 2, 40, CANVAS_W // 2, int(CANVAS_H * 0.78)), fill=(*accent, 110), width=4)

    # Active-speaker glow bar + name tag
    bar_y = int(CANVAS_H * 0.79)
    if speaker == "maya":
        draw.rectangle((48, bar_y, CANVAS_W // 2 - 36, bar_y + 8), fill=(214, 152, 86, 235))
        draw.rectangle((CANVAS_W // 2 + 36, bar_y, CANVAS_W - 48, bar_y + 6), fill=(70, 74, 82, 160))
    else:
        draw.rectangle((48, bar_y, CANVAS_W // 2 - 36, bar_y + 6), fill=(70, 74, 82, 160))
        draw.rectangle((CANVAS_W // 2 + 36, bar_y, CANVAS_W - 48, bar_y + 8), fill=(*accent, 245))

    # Optional B-roll cutaway picture-in-picture card
    if broll_img is not None:
        bw, bh = 540, 304
        pip = broll_img.resize((bw, bh), Image.Resampling.LANCZOS).convert("RGBA")
        px = CANVAS_W - bw - 56 if speaker == "maya" else 56
        py = 56
        draw.rounded_rectangle((px - 6, py - 6, px + bw + 6, py + bh + 6), radius=16, fill=(10, 12, 16, 220), outline=(*accent, 240), width=3)
        frame.paste(pip.convert("RGB"), (px, py))

    # Optional Pillow stat card
    if stat_callout:
        card = _render_stat_card(stat_callout, accent_hex)
        cx = (CANVAS_W - card.width) // 2 if layout_preset == "data_desk_lower" else 64
        cy = 68 if layout_preset != "data_desk_lower" else int(CANVAS_H * 0.50)
        frame.paste(card, (cx, cy), card)

    # Lower-third burned caption box
    cap_top = int(CANVAS_H * 0.82)
    draw.rounded_rectangle((48, cap_top, CANVAS_W - 48, CANVAS_H - 36), radius=18, fill=(10, 12, 18, 224), outline=(*accent, 140), width=2)
    spk_label = "MAYA LIN" if speaker == "maya" else speaker.upper()
    spk_font = load_font(26, bold=True)
    cap_font = load_font(34, bold=False)
    draw.text((82, cap_top + 18), spk_label, fill=(*accent, 255) if speaker != "maya" else (235, 178, 112, 255), font=spk_font)
    wrapped = textwrap.wrap(caption, width=82)[:2]
    cy = cap_top + 56
    for line in wrapped:
        draw.text((82, cy), line, fill=(246, 248, 252, 255), font=cap_font)
        cy += 44

    return frame


def render_thumbnail(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    thumbnail_text: str,
    output_path: Path,
) -> Path:
    accent_hex = series_row["accent_hex"]
    accent = hex_to_rgb(accent_hex)
    studio = Image.open(STUDIO_PLATE_PATH).convert("RGB")
    maya_dir = Path(HOST_PROFILE["portraits_dir"])
    guest_dir = Path(guest_row["portraits_dir"])

    frame = _compose_turn_frame(
        studio_plate=studio,
        maya_dir=maya_dir,
        guest_dir=guest_dir,
        guest_id=guest_row["id"],
        accent_hex=accent_hex,
        speaker="maya",
        expression="skeptical",
        caption="",
        stat_callout="",
        layout_preset="editorial_dynamic",
    )
    thumb = frame.resize((1280, 720), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(thumb, "RGBA")
    draw.rectangle((0, 490, 1280, 720), fill=(10, 12, 18, 228))
    draw.rectangle((0, 490, 1280, 500), fill=(*accent, 255))
    big_font = load_font(86, bold=True)
    badge_font = load_font(28, bold=True)
    draw.text((48, 518), series_row["title"].upper(), fill=(*accent, 255), font=badge_font)
    draw.text((48, 562), (thumbnail_text or "WHO PAYS NOW?").upper()[:24], fill=(250, 250, 252, 255), font=big_font)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    thumb.save(output_path, "PNG")
    return output_path


def _render_short_clip(
    episode_video: Path,
    start_sec: float,
    end_sec: float,
    cta_line: str,
    accent_hex: str,
    output_path: Path,
    speaker: str = "maya",
) -> Path:
    """Slices a 9:16 vertical Short from episode_16x9.mp4 with a 3-second CTA end card."""
    duration = max(4.0, end_sec - start_sec)
    # Crop onto left (Maya) or right (Guest) half, scale to 1080x1920
    crop_x = "0" if speaker == "maya" else "iw/2"
    vf = (
        f"crop=iw/2:ih:{crop_x}:0,"
        f"scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920"
    )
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
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Generate 3-second CTA end card PNG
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
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    concat_txt = output_path.with_suffix(".concat.txt")
    concat_txt.write_text(
        f"file '{body_mp4.as_posix()}'\nfile '{cta_mp4.as_posix()}'\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(output_path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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
) -> Dict[str, Any]:
    """Renders 16:9 master video (-14 LUFS), 1280x720 thumbnail, 3 vertical Shorts, and manifest."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ensure_assets(targets=["studio", "maya", guest_row["id"]], regenerate=False)

    studio_plate = Image.open(STUDIO_PLATE_PATH).convert("RGB")
    maya_dir = Path(HOST_PROFILE["portraits_dir"])
    guest_dir = Path(guest_row["portraits_dir"])
    accent_hex = series_row["accent_hex"]
    layout_preset = script.get("layout_preset", "classic_split")

    frames_dir = output_dir / "frames"
    broll_dir = output_dir / "broll"
    frames_dir.mkdir(parents=True, exist_ok=True)
    broll_dir.mkdir(parents=True, exist_ok=True)

    concat_entries: List[str] = []
    last_frame_path: Optional[Path] = None

    for idx, turn in enumerate(timeline.get("turns", []), start=1):
        broll_img: Optional[Image.Image] = None
        cue = (turn.get("broll_cue") or "").strip()
        if cue:
            fetched = fetch_editorial_broll(
                query=cue,
                output_dir=broll_dir,
                stem=f"turn_{idx:03d}",
                orientation="landscape",
                prefer_video=False,
            )
            if fetched and fetched[1] == "image":
                try:
                    broll_img = Image.open(fetched[0]).convert("RGB")
                except Exception:
                    broll_img = None

        frame = _compose_turn_frame(
            studio_plate=studio_plate,
            maya_dir=maya_dir,
            guest_dir=guest_dir,
            guest_id=guest_row["id"],
            accent_hex=accent_hex,
            speaker=turn["speaker"],
            expression=turn.get("expression", "neutral"),
            caption=turn.get("text", ""),
            stat_callout=turn.get("stat_callout", ""),
            layout_preset=layout_preset,
            broll_img=broll_img,
        )
        frame_path = frames_dir / f"turn_{idx:03d}.png"
        frame.save(frame_path, "PNG")
        dur = float(turn.get("duration_sec", 2.0)) + (float(turn.get("pause_ms", 200)) / 1000.0)
        concat_entries.append(f"file '{frame_path.as_posix()}'\nduration {max(0.2, dur):.3f}")
        last_frame_path = frame_path

    if last_frame_path:
        concat_entries.append(f"file '{last_frame_path.as_posix()}'")

    concat_file = output_dir / "frames_concat.txt"
    concat_file.write_text("\n".join(concat_entries) + "\n", encoding="utf-8")

    master_video = output_dir / "episode_16x9.mp4"
    master_wav = Path(timeline["master_wav_path"])
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-i", str(master_wav),
            "-vf", "scale=1920:1080,fps=30,format=yuv420p",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-shortest",
            str(master_video),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    thumb_path = render_thumbnail(
        series_row=series_row,
        guest_row=guest_row,
        thumbnail_text=script.get("thumbnail_text", "WHO PAYS NOW?"),
        output_path=output_dir / "thumbnail_16x9.png",
    )

    # Slice 3 vertical promo Shorts from timeline.json
    turns_by_id = {int(t["id"]): t for t in timeline.get("turns", [])}
    short_paths: List[Path] = []
    for s_idx, sh in enumerate(script.get("shorts", [])[:3], start=1):
        t_start = turns_by_id.get(int(sh.get("start_turn", 1)), timeline["turns"][0])
        t_end = turns_by_id.get(int(sh.get("end_turn", len(timeline["turns"]))), timeline["turns"][-1])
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
    }


def publish_for_review(
    manifest_path: Path,
    dry_run: bool = False,
    privacy: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Publishes the rendered episode + 3 Shorts for review using common.publishing.youtube_uploader.
    Defaults to 'unlisted' and forces 'private' when manual_review_required=True.
    """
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
