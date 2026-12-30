#!/usr/bin/env python3
"""
Audio-Driven Full Upper-Body Gesture & Lip-Sync Engine (podcast/talking_head.py).

Backends (auto-detected via env PODCAST_ANIM_ENGINE / PODCAST_LIPSYNC_ENGINE):
  1. echomimic_v2 (PRIMARY — half-body lips + blinks + head pose + shoulders + hand gestures!)
     Install once on Linux L4 24GB via: chmod +x podcast/setup_echomimic_v2.sh && ./podcast/setup_echomimic_v2.sh
  2. sadtalker    (FALLBACK — head/face lip-sync with --preprocess full to avoid shoulder jump)
  3. none         (graceful fallback to breathing/zoom motion in render.py)

Also provides resolve_listener_loop(char_id, reaction) for zero-cost cached reaction MP4s.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger("podcast.talking_head")

PODCAST_ROOT = Path(__file__).resolve().parent
LOOPS_ROOT = PODCAST_ROOT / "assets" / "loops"
PROMPTS_FILE = PODCAST_ROOT / "config" / "prompts.json"

EXPRESSION_PARAMS: Dict[str, Dict[str, float | int]] = {
    "neutral": {"expression_scale": 0.85, "pose_style": 0},
    "talking": {"expression_scale": 1.12, "pose_style": 2},
    "skeptical": {"expression_scale": 1.08, "pose_style": 8},
    "smiling": {"expression_scale": 1.25, "pose_style": 12},
}


def find_echomimic_dir() -> Optional[Path]:
    env_dir = os.getenv("PODCAST_ECHOMIMIC_DIR", "").strip()
    candidates = [
        Path(env_dir) if env_dir else None,
        Path.home() / "EchoMimicV2",
        Path.home() / "echomimic_v2",
        Path("/opt/EchoMimicV2"),
        Path("/workspace/EchoMimicV2"),
    ]
    for p in candidates:
        if p and ((p / "infer_acc.py").is_file() or (p / "infer.py").is_file()) and (p / "pretrained_weights").is_dir():
            return p.resolve()
    return None


def find_sadtalker_dir() -> Optional[Path]:
    env_dir = os.getenv("PODCAST_SADTALKER_DIR", "").strip()
    candidates = [
        Path(env_dir) if env_dir else None,
        Path.home() / "SadTalker",
        Path("/opt/SadTalker"),
        Path("/workspace/SadTalker"),
    ]
    for p in candidates:
        if p and (p / "inference.py").is_file() and (p / "checkpoints").is_dir():
            return p.resolve()
    return None


def detect_anim_backend() -> str:
    pref = (os.getenv("PODCAST_ANIM_ENGINE") or os.getenv("PODCAST_LIPSYNC_ENGINE") or "auto").strip().lower()
    if pref == "none":
        return "none"
    if pref == "echomimic_v2":
        return "echomimic_v2" if find_echomimic_dir() else "none"
    if pref == "sadtalker":
        return "sadtalker" if find_sadtalker_dir() else "none"
    if find_echomimic_dir():
        return "echomimic_v2"
    if find_sadtalker_dir():
        return "sadtalker"
    return "none"


# Backwards-compatible alias
detect_lipsync_backend = detect_anim_backend


def cleanup_lipsync_vram() -> None:
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def resolve_listener_loop(char_id: str, reaction: str = "listening_idle") -> Optional[Path]:
    """Finds a cached seamless reaction MP4 loop for the non-speaking host/guest."""
    char_dir = LOOPS_ROOT / char_id
    for name in (reaction, "listening_idle"):
        cand = char_dir / f"{name}.mp4"
        if cand.exists() and cand.stat().st_size > 15_000:
            return cand
    return None


def _resolve_python(repo_dir: Path) -> str:
    env_py = os.getenv("PODCAST_PYTHON", "").strip()
    if env_py and Path(env_py).exists():
        return env_py
    # Prefer repo-local venv first so pinned numpy<2 deps (e.g. EchoMimicV2) never clash with ~/ai_env (numpy>=2)
    for rel in ("venv/bin/python", ".venv/bin/python", "venv/Scripts/python.exe"):
        cand = repo_dir / rel
        if cand.exists():
            return str(cand)
    shared_ai_env = Path.home() / "ai_env" / "bin" / "python"
    if shared_ai_env.exists():
        return str(shared_ai_env)
    return sys.executable


def _wav_duration_sec(wav_path: Path) -> float:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / float(rate) if rate > 0 else 4.0
    except Exception:
        return 4.0


def _resolve_echomimic_pose_name(repo: Path, gesture: str) -> Optional[str]:
    """Maps a script gesture to an EchoMimicV2 half-body pose template folder name."""
    pose_map: Dict[str, str] = {}
    try:
        if PROMPTS_FILE.exists():
            pose_map = json.loads(PROMPTS_FILE.read_text(encoding="utf-8")).get("gesture_pose_map", {})
    except Exception:
        pass
    desired = pose_map.get(gesture, "pose_01")
    pose_root = repo / "assets" / "halfbody_demo" / "pose"
    if not pose_root.is_dir():
        return None
    if (pose_root / desired).exists():
        return desired
    # Fallback to first available pose folder shipped with EchoMimicV2
    for child in sorted(pose_root.iterdir()):
        if child.is_dir():
            return child.name
    return None


def _run_echomimic_v2(
    portrait_path: Path,
    audio_wav: Path,
    output_mp4: Path,
    gesture: str = "open_explain",
    seed: int = 3407,
) -> Optional[Path]:
    repo = find_echomimic_dir()
    if not repo:
        return None

    script = repo / ("infer_acc.py" if (repo / "infer_acc.py").is_file() else "infer.py")
    cfg_rel = "configs/prompts/infer_acc.yaml" if script.name == "infer_acc.py" else "configs/prompts/infer.yaml"
    pose_name = _resolve_echomimic_pose_name(repo, gesture)
    dur_sec = _wav_duration_sec(audio_wav)
    # Cap per-call length to keep L4 24GB VRAM safe
    length_frames = max(48, min(300, int(round(dur_sec * 24))))

    py_bin = _resolve_python(repo)
    cmd = [
        py_bin,
        str(script),
        "--config", f"./{cfg_rel}",
        "--refimg_name", str(portrait_path.resolve()),
        "--audio_name", str(audio_wav.resolve()),
        "-W", "768",
        "-H", "768",
        "-L", str(length_frames),
        "--seed", str(seed),
    ]
    if pose_name:
        cmd.extend(["--pose_name", pose_name])

    before_mp4s = {p.resolve() for p in (repo / "output").rglob("*.mp4")} if (repo / "output").is_dir() else set()
    try:
        logger.info(f"[Anim/EchoMimicV2] Rendering {output_mp4.name} (gesture={gesture}, pose={pose_name}, L={length_frames})...")
        proc = subprocess.run(
            cmd,
            cwd=str(repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=480,
        )
        if proc.returncode != 0:
            logger.warning(f"EchoMimicV2 failed ({proc.returncode}): {proc.stderr[-400:]}")
            return None

        after_mp4s = sorted(
            [p.resolve() for p in (repo / "output").rglob("*.mp4") if p.resolve() not in before_mp4s],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ) if (repo / "output").is_dir() else []
        if not after_mp4s:
            logger.warning("EchoMimicV2 finished without emitting a new MP4 under output/.")
            return None
        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(after_mp4s[0]), str(output_mp4))
        return output_mp4
    except Exception as e:
        logger.warning(f"EchoMimicV2 execution error: {e}")
        return None
    finally:
        cleanup_lipsync_vram()


def _run_sadtalker(
    portrait_path: Path,
    audio_wav: Path,
    output_mp4: Path,
    expression: str = "talking",
    still_mode: bool = False,
) -> Optional[Path]:
    repo = find_sadtalker_dir()
    if not repo:
        return None

    params = EXPRESSION_PARAMS.get(expression, EXPRESSION_PARAMS["talking"])
    tmp_dir = output_mp4.parent / f"_sadtalker_{output_mp4.stem}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    py_bin = _resolve_python(repo)
    cmd = [
        py_bin,
        str(repo / "inference.py"),
        "--driven_audio", str(audio_wav.resolve()),
        "--source_image", str(portrait_path.resolve()),
        "--result_dir", str(tmp_dir.resolve()),
        # Use 'full' so animated head pastes back seamlessly without zoom-jump crop mismatch
        "--preprocess", "full",
        "--size", "512",
        "--expression_scale", str(params["expression_scale"]),
        "--pose_style", str(params["pose_style"]),
        "--batch_size", "4",
    ]
    if still_mode:
        cmd.append("--still")
    if os.getenv("PODCAST_LIPSYNC_ENHANCE", "false").lower() in ("1", "true", "yes"):
        cmd.extend(["--enhancer", "gfpgan"])

    try:
        logger.info(f"[LipSync/SadTalker] Rendering {output_mp4.name} (expr={expression}, preprocess=full)...")
        proc = subprocess.run(
            cmd,
            cwd=str(repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            logger.warning(f"SadTalker failed ({proc.returncode}): {proc.stderr[-400:]}")
            return None

        mp4s = sorted(tmp_dir.rglob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not mp4s:
            return None
        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(mp4s[0]), str(output_mp4))
        return output_mp4
    except Exception as e:
        logger.warning(f"SadTalker execution error: {e}")
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        cleanup_lipsync_vram()


def generate_talking_head_clip(
    portrait_path: Path,
    audio_wav: Path,
    output_mp4: Path,
    expression: str = "talking",
    gesture: str = "open_explain",
    backend: Optional[str] = None,
    still_mode: bool = False,
) -> Optional[Path]:
    """
    Generates an animated speaking clip for a single turn:
      - echomimic_v2: half-body lip-sync + head motion + shoulders + hand gestures
      - sadtalker:    head/face lip-sync with seamless --preprocess full paste-back
      - none:         returns None (caller uses smooth motion fallback)
    """
    resolved = backend or detect_anim_backend()
    if resolved == "none":
        return None
    if output_mp4.exists() and output_mp4.stat().st_size > 20_000:
        return output_mp4
    if resolved == "echomimic_v2":
        return _run_echomimic_v2(
            portrait_path=portrait_path,
            audio_wav=audio_wav,
            output_mp4=output_mp4,
            gesture=gesture,
        )
    if resolved == "sadtalker":
        return _run_sadtalker(
            portrait_path=portrait_path,
            audio_wav=audio_wav,
            output_mp4=output_mp4,
            expression=expression,
            still_mode=still_mode,
        )
    return None
