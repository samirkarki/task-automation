#!/usr/bin/env python3
"""
One-Time Cached Interactive Listener Reaction Loop Generator (podcast/generate_loops.py).
Builds 4 seamless 4-second video loops per character under podcast/assets/loops/{char_id}/:
  - listening_idle.mp4
  - nodding_agree.mp4
  - skeptical_listen.mp4
  - wry_smile.mp4

Generated ONCE per character and reused across EVERY episode with zero extra GPU cost!
Backends:
  - echomimic_v2 (preferred if installed; uses silent soft WAV + calm pose)
  - sadtalker    (head nods, blinking, soft posture if SadTalker is installed)
  - motion_fallback (smooth FFmpeg ping-pong breathing/micro-zoom from matching expression PNG)
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from podcast.generate_assets import load_prompts
from podcast.talking_head import (
    cleanup_lipsync_vram,
    detect_anim_backend,
    generate_talking_head_clip,
)

logger = logging.getLogger("podcast.generate_loops")

PODCAST_ROOT = Path(__file__).resolve().parent
LOOPS_ROOT = PODCAST_ROOT / "assets" / "loops"

REACTION_SPECS: Dict[str, Dict[str, str]] = {
    "listening_idle": {"expr": "neutral", "gesture": "calm_neutral"},
    "nodding_agree": {"expr": "neutral", "gesture": "open_explain"},
    "skeptical_listen": {"expr": "skeptical", "gesture": "lean_in_challenge"},
    "wry_smile": {"expr": "smiling", "gesture": "wry_shrug"},
}


def _write_silent_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(duration_sec * sample_rate)
    # Very tiny low-level noise floor so audio-driven encoders stay stable without moving lips wildly
    rng = np.random.default_rng(42)
    samples = (rng.normal(0.0, 0.0005, n) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return path


def _make_seamless_loop(src_mp4: Path, out_mp4: Path) -> Path:
    """Normalizes loop video to 25 fps H.264 yuv420p (ping-ponged so end matches start)."""
    rev_mp4 = out_mp4.with_suffix(".rev.mp4")
    cat_txt = out_mp4.with_suffix(".cat.txt")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src_mp4), "-vf", "reverse,fps=25", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(rev_mp4)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cat_txt.write_text(f"file '{src_mp4.as_posix()}'\nfile '{rev_mp4.as_posix()}'\n", encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(cat_txt), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(out_mp4)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    finally:
        for tmp in (rev_mp4, cat_txt):
            if tmp.exists():
                tmp.unlink()
    return out_mp4


def _render_breathing_fallback(portrait_png: Path, out_mp4: Path, duration_sec: float = 4.0) -> Path:
    """Smooth breathing micro-zoom fallback loop (ping-ponged) if no GPU animator is installed."""
    frames = max(25, int(round(duration_sec * 25)))
    raw = out_mp4.with_suffix(".raw.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-loop", "1", "-i", str(portrait_png),
            "-vf", (
                f"zoompan=z='1.0+0.018*sin(2*PI*on/{frames})':"
                f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={frames}:s=1280x720:fps=25,format=yuv420p"
            ),
            "-t", f"{duration_sec:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-an",
            str(raw),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    raw.replace(out_mp4)
    return out_mp4


def build_loops_for_character(
    char_id: str,
    char_cfg: Dict[str, Any],
    backend: Optional[str] = None,
    regenerate: bool = False,
) -> Dict[str, Any]:
    portraits_dir = PODCAST_ROOT / char_cfg["portraits_dir"]
    loops_dir = LOOPS_ROOT / char_id
    loops_dir.mkdir(parents=True, exist_ok=True)
    resolved_backend = backend or detect_anim_backend()
    silent_wav = _write_silent_wav(loops_dir / "_silent_driver.wav", duration_sec=4.0)

    built: List[str] = []
    skipped: List[str] = []
    try:
        for reaction, spec in REACTION_SPECS.items():
            out_mp4 = loops_dir / f"{reaction}.mp4"
            if out_mp4.exists() and not regenerate:
                skipped.append(str(out_mp4))
                continue
            src_png = portraits_dir / f"{spec['expr']}.png"
            if not src_png.exists():
                src_png = portraits_dir / "neutral.png"
            if not src_png.exists():
                logger.warning(f"Skipping {char_id}/{reaction}: missing {src_png}")
                continue

            raw_anim: Optional[Path] = None
            if resolved_backend != "none":
                cand = loops_dir / f"_{reaction}_raw.mp4"
                raw_anim = generate_talking_head_clip(
                    portrait_path=src_png,
                    audio_wav=silent_wav,
                    output_mp4=cand,
                    expression=spec["expr"],
                    gesture=spec["gesture"],
                    backend=resolved_backend,
                    still_mode=(reaction == "listening_idle"),
                )
            if raw_anim and raw_anim.exists():
                _make_seamless_loop(raw_anim, out_mp4)
                try:
                    raw_anim.unlink()
                except Exception:
                    pass
            else:
                _render_breathing_fallback(src_png, out_mp4, duration_sec=4.0)
            built.append(str(out_mp4))
    finally:
        if silent_wav.exists():
            try:
                silent_wav.unlink()
            except Exception:
                pass
        cleanup_lipsync_vram()

    return {"character": char_id, "backend": resolved_backend, "built": built, "skipped": skipped}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description="Build one-time cached listener reaction MP4 loops")
    parser.add_argument("--target", type=str, default="all", help="Comma-separated: all, maya, daniel, claire, rohan")
    parser.add_argument("--backend", type=str, choices=["auto", "echomimic_v2", "sadtalker", "none"], default="auto")
    parser.add_argument("--regenerate", action="store_true", help="Rebuild existing loops")
    args = parser.parse_args()

    cfg = load_prompts()
    chars = cfg.get("characters", {})
    want = [t.strip().lower() for t in args.target.split(",") if t.strip()]
    selected = list(chars.keys()) if "all" in want else [c for c in want if c in chars]
    backend = None if args.backend == "auto" else args.backend

    results = [
        build_loops_for_character(cid, chars[cid], backend=backend, regenerate=args.regenerate)
        for cid in selected
    ]
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
