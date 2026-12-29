#!/usr/bin/env python3
"""
Studio Plate & Character Portrait Asset Generator for podcast/.
- Supports ComfyUI REST API (reusing ayurveda-content's connection helpers) when available,
  generating studio_plate.png first, then each character's neutral.png, then expression
  variants locked to neutral.png's seed and identity reference.
- Falls back cleanly to high-contrast studio-framed Pillow placeholder PNGs matching
  the exact 1920x1080 left/right seat geometry and accent glow so the pipeline always runs.
- Supports --generate-missing (default) and --regenerate (reset/overwrite selected or all assets).
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.env_loader import load_project_env
from podcast.asset_validator import (
    adjust_generation_params,
    validate_portrait,
    validate_studio_plate,
)

load_project_env()

logger = logging.getLogger("podcast.generate_assets")

PODCAST_ROOT = Path(__file__).resolve().parent
PROMPTS_FILE = PODCAST_ROOT / "config" / "prompts.json"
STUDIO_PLATE_PATH = PODCAST_ROOT / "assets" / "studio" / "studio_plate.png"
EXPRESSIONS = ("neutral", "talking", "skeptical", "smiling")
CANVAS_W, CANVAS_H = 1920, 1080


def load_prompts() -> Dict[str, Any]:
    with open(PROMPTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    c = (hex_color or "#2563EB").strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return (37, 99, 235)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


# -----------------------------------------------------------------------------
# Studio-Framed Placeholder Generator (Exact 1920x1080 Geometry)
# -----------------------------------------------------------------------------

def _draw_walnut_slat_wall(draw: ImageDraw.ImageDraw, w: int, h: int) -> None:
    """Draws dark walnut acoustic slat wall matching the studio spec."""
    draw.rectangle((0, 0, w, h), fill=(26, 19, 15))
    slat_w = 24
    gap = 12
    for x in range(0, w, slat_w + gap):
        draw.rectangle((x, 0, x + slat_w, int(h * 0.78)), fill=(44, 30, 22))
        draw.line((x + slat_w, 0, x + slat_w, int(h * 0.78)), fill=(16, 11, 8), width=2)


def _apply_radial_glow(
    img: Image.Image,
    center: Tuple[int, int],
    radius: int,
    color_rgb: Tuple[int, int, int],
    strength: float = 0.42,
) -> Image.Image:
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    cx, cy = center
    gdraw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        fill=(*color_rgb, int(255 * strength)),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(30, radius // 3)))
    return Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")


def _draw_desk_and_mic(draw: ImageDraw.ImageDraw, w: int, h: int, seat: str = "both") -> None:
    desk_top = int(h * 0.77)
    draw.rectangle((0, desk_top, w, h), fill=(38, 24, 16))
    draw.rectangle((0, desk_top, w, desk_top + 6), fill=(72, 48, 32))

    def _mic(mx: int, arm_from_left: bool) -> None:
        my = int(h * 0.67)
        if arm_from_left:
            draw.line((mx - 210, h - 10, mx - 40, my + 12), fill=(22, 22, 25), width=14)
        else:
            draw.line((mx + 210, h - 10, mx + 40, my + 12), fill=(22, 22, 25), width=14)
        draw.rounded_rectangle((mx - 30, my - 18, mx + 30, my + 18), radius=14, fill=(18, 19, 22), outline=(65, 68, 74), width=2)

    if seat in ("left", "both"):
        _mic(int(w * 0.36), arm_from_left=False)
    if seat in ("right", "both"):
        _mic(int(w * 0.64), arm_from_left=True)


def render_studio_plate_placeholder(output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (CANVAS_W, CANVAS_H), (22, 17, 14))
    draw = ImageDraw.Draw(img)
    _draw_walnut_slat_wall(draw, CANVAS_W, CANVAS_H)

    # Warm 3400K shelf glow on left seat background, neutral cool slate on right
    img = _apply_radial_glow(img, (int(CANVAS_W * 0.24), int(CANVAS_H * 0.36)), 380, (214, 152, 86), 0.30)
    img = _apply_radial_glow(img, (int(CANVAS_W * 0.78), int(CANVAS_H * 0.36)), 360, (110, 140, 175), 0.18)

    draw = ImageDraw.Draw(img)
    # Recessed shelf lines (left side)
    for sy in (220, 350, 480):
        draw.rectangle((100, sy, 620, sy + 14), fill=(62, 42, 28))
        draw.line((100, sy + 15, 620, sy + 15), fill=(214, 152, 86), width=2)
    # Vertical practical strip (right side — tinted dynamically during render)
    draw.rectangle((1560, 160, 1574, 680), fill=(180, 190, 205))

    _draw_desk_and_mic(draw, CANVAS_W, CANVAS_H, seat="both")
    font = load_font(22)
    draw.text((40, 36), "STUDIO PLATE PLACEHOLDER (1920x1080) — Replace via ComfyUI or drop PNG", fill=(160, 150, 140), font=font)
    img.save(output_path, "PNG")
    return output_path


def render_portrait_placeholder(
    output_path: Path,
    display_name: str,
    seat: str,
    expression: str,
    accent_hex: str,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    accent = hex_to_rgb(accent_hex)
    img = Image.new("RGB", (CANVAS_W, CANVAS_H), (22, 17, 14))
    draw = ImageDraw.Draw(img)
    _draw_walnut_slat_wall(draw, CANVAS_W, CANVAS_H)

    cx = int(CANVAS_W * (0.29 if seat == "left" else 0.71))
    glow_color = (214, 152, 86) if seat == "left" else accent
    img = _apply_radial_glow(img, (cx, int(CANVAS_H * 0.38)), 420, glow_color, 0.38)
    draw = ImageDraw.Draw(img)

    # Shoulders & torso silhouette
    torso_color = (42, 46, 52) if seat == "left" else (max(20, accent[0] // 3), max(20, accent[1] // 3), max(20, accent[2] // 3))
    draw.rounded_rectangle((cx - 210, 490, cx + 210, 960), radius=120, fill=torso_color, outline=(*accent, 255), width=3)

    # Head + warm key / cool rim hint
    head_box = (cx - 120, 215, cx + 120, 505)
    draw.ellipse(head_box, fill=(196, 158, 134), outline=(235, 198, 162), width=3)

    # Expression cues (eyebrows + mouth)
    eye_y = 335
    eye_dx = 44
    draw.ellipse((cx - eye_dx - 11, eye_y - 9, cx - eye_dx + 11, eye_y + 9), fill=(30, 26, 24))
    draw.ellipse((cx + eye_dx - 11, eye_y - 9, cx + eye_dx + 11, eye_y + 9), fill=(30, 26, 24))

    brow_offset = -10 if expression == "skeptical" else 0
    draw.line((cx - eye_dx - 24, eye_y - 26, cx - eye_dx + 22, eye_y - 26), fill=(34, 28, 24), width=6)
    draw.line((cx + eye_dx - 22, eye_y - 26 + brow_offset, cx + eye_dx + 24, eye_y - 26 + brow_offset // 2), fill=(34, 28, 24), width=6)

    if expression == "talking":
        draw.ellipse((cx - 32, 412, cx + 32, 452), fill=(85, 36, 36), outline=(145, 76, 72), width=3)
    elif expression == "smiling":
        draw.arc((cx - 48, 392, cx + 48, 448), start=10, end=170, fill=(92, 44, 42), width=6)
    elif expression == "skeptical":
        draw.line((cx - 32, 430, cx + 36, 422), fill=(92, 44, 42), width=5)
    else:
        draw.line((cx - 32, 428, cx + 32, 428), fill=(92, 44, 42), width=5)

    _draw_desk_and_mic(draw, CANVAS_W, CANVAS_H, seat=seat)

    title_font = load_font(34, bold=True)
    sub_font = load_font(22)
    label_x = 56 if seat == "left" else CANVAS_W - 560
    draw.rounded_rectangle((label_x - 16, 44, label_x + 500, 146), radius=14, fill=(14, 16, 20), outline=accent, width=2)
    draw.text((label_x, 58), f"{display_name} ({seat.upper()})", fill=(242, 244, 248), font=title_font)
    draw.text((label_x, 102), f"Expression: {expression} | Placeholder", fill=(185, 195, 210), font=sub_font)
    img.save(output_path, "PNG")
    return output_path


# -----------------------------------------------------------------------------
# ComfyUI Integration (reuses ayurveda-content's connectivity helpers)
# -----------------------------------------------------------------------------

def _find_comfyui_endpoint() -> Optional[str]:
    try:
        from importlib import import_module
        orch_dir = str(PROJECT_ROOT / "ayurveda-content" / "orchestrator")
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        ai_visuals = import_module("ai_visuals")
        ok, msg, url = ai_visuals.check_comfyui_connection(timeout=3.0)
        if ok and url:
            logger.info(f"ComfyUI online: {msg}")
            return url
    except Exception as e:
        logger.debug(f"ComfyUI helper check skipped: {e}")
    return None


def free_comfyui_vram(comfy_url: Optional[str] = None) -> bool:
    """
    Asks ComfyUI to unload models and free residual GPU VRAM via POST /free.
    Safe to call when ComfyUI is offline (returns False without raising).
    """
    target_url = (comfy_url or _find_comfyui_endpoint() or "").rstrip("/")
    if not target_url:
        return False
    try:
        resp = requests.post(
            f"{target_url}/free",
            json={"unload_models": True, "free_memory": True},
            timeout=10,
        )
        if resp.status_code == 200:
            logger.info(f"[+] Freed ComfyUI GPU VRAM residual ({target_url}/free).")
            return True
        logger.debug(f"ComfyUI /free returned HTTP {resp.status_code} at {target_url}")
    except Exception as e:
        logger.debug(f"Could not free ComfyUI VRAM at {target_url}: {e}")
    return False


def _pick_comfyui_checkpoint(comfy_url: str) -> Optional[str]:
    try:
        r = requests.get(f"{comfy_url}/object_info/CheckpointLoaderSimple", timeout=6)
        if r.status_code == 200:
            data = r.json()
            ckpts = (
                data.get("CheckpointLoaderSimple", {})
                .get("input", {})
                .get("required", {})
                .get("ckpt_name", [[]])[0]
            )
            if isinstance(ckpts, list) and ckpts:
                # Prefer SDXL/Flux photoreal checkpoints over tiny video checkpoints
                for pref in ("flux", "juggernaut", "realvis", "sdxl", "sd_xl"):
                    for c in ckpts:
                        if pref in str(c).lower():
                            return str(c)
                return str(ckpts[0])
    except Exception as e:
        logger.warning(f"Failed querying ComfyUI checkpoints: {e}")
    return None


def _upload_image_to_comfyui(comfy_url: str, image_path: Path) -> Optional[str]:
    try:
        with open(image_path, "rb") as f:
            r = requests.post(
                f"{comfy_url}/upload/image",
                files={"image": (image_path.name, f, "image/png")},
                data={"overwrite": "true"},
                timeout=30,
            )
        if r.status_code == 200:
            return r.json().get("name")
    except Exception as e:
        logger.warning(f"ComfyUI reference upload failed for {image_path.name}: {e}")
    return None


def _resolve_sampler_preset(checkpoint: str) -> Dict[str, Any]:
    """
    Auto-selects safe sampler, scheduler, steps, and CFG based on checkpoint family.
    Critically prevents over-baking SDXL-Lightning / Turbo checkpoints at steps=24, cfg=6.0.
    """
    name = (checkpoint or "").lower()
    if "lightning" in name:
        return {
            "steps": 6,
            "cfg": 1.8,
            "sampler_name": "dpmpp_sde",
            "scheduler": "karras",
            "fast_model": True,
        }
    if "turbo" in name or "lcm" in name:
        return {
            "steps": 6,
            "cfg": 1.5,
            "sampler_name": "euler_ancestral",
            "scheduler": "normal",
            "fast_model": True,
        }
    if "flux" in name:
        return {
            "steps": 20,
            "cfg": 1.0,
            "sampler_name": "euler",
            "scheduler": "simple",
            "fast_model": False,
        }
    return {
        "steps": 24,
        "cfg": 6.0,
        "sampler_name": "euler",
        "scheduler": "normal",
        "fast_model": False,
    }


def _generate_with_comfyui(
    comfy_url: str,
    checkpoint: str,
    prompt: str,
    negative_prompt: str,
    seed: int,
    output_path: Path,
    ref_image: Optional[Path] = None,
    denoise: float = 0.80,
    width: int = 1280,
    height: int = 720,
    steps: int = 24,
    cfg: float = 6.0,
    sampler_name: str = "euler",
    scheduler: str = "normal",
) -> Optional[Path]:
    """Submits a txt2img or img2img workflow to ComfyUI and saves a 1920x1080 PNG."""
    client_id = str(uuid.uuid4())
    workflow: Dict[str, Any] = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": checkpoint}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["1", 1]}},
    }

    uploaded_name = _upload_image_to_comfyui(comfy_url, ref_image) if ref_image and ref_image.exists() else None
    if uploaded_name:
        workflow["4"] = {"class_type": "LoadImage", "inputs": {"image": uploaded_name}}
        workflow["5"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["4", 0], "vae": ["1", 2]}}
        latent_ref = ["5", 0]
        actual_denoise = denoise
    else:
        workflow["5"] = {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}}
        latent_ref = ["5", 0]
        actual_denoise = 1.0

    workflow["6"] = {
        "class_type": "KSampler",
        "inputs": {
            "seed": int(seed),
            "steps": steps,
            "cfg": cfg,
            "sampler_name": sampler_name,
            "scheduler": scheduler,
            "denoise": actual_denoise,
            "model": ["1", 0],
            "positive": ["2", 0],
            "negative": ["3", 0],
            "latent_image": latent_ref,
        },
    }
    workflow["7"] = {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["1", 2]}}
    workflow["8"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": f"podcast_{output_path.stem}", "images": ["7", 0]}}

    try:
        pr = requests.post(f"{comfy_url}/prompt", json={"prompt": workflow, "client_id": client_id}, timeout=20)
        if pr.status_code != 200:
            logger.warning(f"ComfyUI rejected prompt ({pr.status_code}): {pr.text[:200]}")
            return None
        prompt_id = pr.json().get("prompt_id")
        if not prompt_id:
            return None

        deadline = time.time() + 180
        while time.time() < deadline:
            hr = requests.get(f"{comfy_url}/history/{prompt_id}", timeout=15)
            if hr.status_code == 200:
                hist = hr.json().get(prompt_id)
                if hist and hist.get("outputs"):
                    images = hist["outputs"].get("8", {}).get("images", [])
                    if images:
                        info = images[0]
                        vr = requests.get(
                            f"{comfy_url}/view",
                            params={"filename": info["filename"], "subfolder": info.get("subfolder", ""), "type": info.get("type", "output")},
                            timeout=30,
                        )
                        if vr.status_code == 200:
                            img = Image.open(io.BytesIO(vr.content)).convert("RGB")
                            if img.size != (CANVAS_W, CANVAS_H):
                                img = img.resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)
                            output_path.parent.mkdir(parents=True, exist_ok=True)
                            img.save(output_path, "PNG")
                            return output_path
            time.sleep(2.5)
    except Exception as e:
        logger.warning(f"ComfyUI generation failed for {output_path.name}: {e}")
    return None


# -----------------------------------------------------------------------------
# Public Asset Orchestration
# -----------------------------------------------------------------------------

def _apply_framing_prompt(prompt: str, seat: str, framing: str, cfg: Dict[str, Any]) -> str:
    profiles = cfg.get("framing_profiles", {})
    prof = profiles.get(framing) or {}
    prefix = prof.get("prefix", "")
    suffix = prof.get("suffix", "")
    gaze = (
        "looking slightly right toward the guest across the frame, "
        if seat == "left"
        else "looking slightly left toward the host across the frame, "
    )
    out = prompt
    if framing == "halfbody":
        out = out.replace("medium close-up", "waist-up medium shot").replace("Medium close-up", "Waist-up medium shot")
    return f"{prefix}{gaze}{out}{suffix}".strip()


def _generate_validated_asset(
    comfy_url: str,
    checkpoint: str,
    output_path: Path,
    prompt: str,
    negative_prompt: str,
    seed: int,
    expr: str,
    seat: Optional[str] = None,
    ref_image: Optional[Path] = None,
    neutral_path: Optional[Path] = None,
    denoise: float = 1.0,
    steps: Optional[int] = None,
    cfg: Optional[float] = None,
    sampler_name: Optional[str] = None,
    scheduler: Optional[str] = None,
    fast_model: Optional[bool] = None,
    max_attempts: int = 3,
    framing: str = "halfbody",
) -> Tuple[Optional[Path], Dict[str, Any]]:
    """
    Generates an asset via ComfyUI, validates it, and if validation fails,
    adjusts parameters and retries up to max_attempts. Keeps the best-scoring candidate.
    """
    preset = _resolve_sampler_preset(checkpoint)
    tmp_path = output_path.with_suffix(".candidate.png")
    best_score = -1.0
    best_path: Optional[Path] = None
    best_report: Dict[str, Any] = {"passed": False, "score": 0.0, "codes": ["generation_failed"], "reasons": ["No candidate rendered"], "attempts": 0}

    cur_prompt = prompt
    cur_neg = negative_prompt
    cur_seed = seed
    cur_steps = int(steps if steps is not None else preset["steps"])
    cur_cfg = float(cfg if cfg is not None else preset["cfg"])
    cur_sampler = sampler_name or preset["sampler_name"]
    cur_scheduler = scheduler or preset["scheduler"]
    is_fast = bool(fast_model if fast_model is not None else preset["fast_model"])
    cur_denoise = denoise
    attempt_history: List[Dict[str, Any]] = []

    for attempt in range(1, max(1, max_attempts) + 1):
        logger.info(
            f"[Validate/Gen] {output_path.parent.name}/{output_path.name} "
            f"attempt {attempt}/{max_attempts} (seed={cur_seed}, steps={cur_steps}, cfg={cur_cfg}, "
            f"sampler={cur_sampler}/{cur_scheduler}, denoise={cur_denoise})"
        )
        rendered = _generate_with_comfyui(
            comfy_url=comfy_url,
            checkpoint=checkpoint,
            prompt=cur_prompt,
            negative_prompt=cur_neg,
            seed=cur_seed,
            output_path=tmp_path,
            ref_image=ref_image,
            denoise=cur_denoise,
            steps=cur_steps,
            cfg=cur_cfg,
            sampler_name=cur_sampler,
            scheduler=cur_scheduler,
        )
        if not rendered or not rendered.exists():
            attempt_history.append({"attempt": attempt, "passed": False, "reasons": ["ComfyUI returned no image"]})
            cur_seed += 17
            continue

        if expr == "studio":
            val = validate_studio_plate(rendered)
        else:
            val = validate_portrait(
                image_path=rendered,
                seat=seat or "left",
                expression=expr,
                studio_plate_path=STUDIO_PLATE_PATH,
                neutral_path=neutral_path if expr != "neutral" else None,
                framing=framing,
            )

        params_used = {
            "seed": cur_seed,
            "steps": cur_steps,
            "cfg": cur_cfg,
            "sampler_name": cur_sampler,
            "scheduler": cur_scheduler,
            "denoise": cur_denoise,
        }
        attempt_history.append({"attempt": attempt, "params": params_used, **val})

        if val["score"] > best_score:
            best_score = val["score"]
            best_report = {**val, "attempts": attempt, "final_params": params_used, "history": attempt_history}
            if best_path and best_path.exists():
                try:
                    best_path.unlink()
                except Exception:
                    pass
            best_candidate = output_path.with_suffix(".best.png")
            rendered.replace(best_candidate)
            best_path = best_candidate
        else:
            try:
                rendered.unlink()
            except Exception:
                pass

        if val["passed"]:
            logger.info(
                f"[PASS] {output_path.parent.name}/{output_path.name} passed on attempt {attempt} "
                f"(score={val['score']}, metrics={val.get('metrics', {})})"
            )
            break

        logger.warning(
            f"[RETRY] {output_path.parent.name}/{output_path.name} failed validation on attempt {attempt}: "
            f"{'; '.join(val['reasons'])} | metrics={val.get('metrics', {})}"
        )
        if attempt < max_attempts:
            adj = adjust_generation_params(
                codes=val["codes"],
                expression=expr,
                seat=seat or "left",
                prompt=cur_prompt,
                negative_prompt=cur_neg,
                seed=cur_seed,
                steps=cur_steps,
                cfg=cur_cfg,
                denoise=cur_denoise,
                fast_model=is_fast,
            )
            cur_seed = adj["seed"]
            cur_steps = adj["steps"]
            cur_cfg = adj["cfg"]
            cur_denoise = adj["denoise"]
            cur_prompt = adj["prompt"]
            cur_neg = adj["negative_prompt"]

    if best_path and best_path.exists():
        output_path.parent.mkdir(parents=True, exist_ok=True)
        best_path.replace(output_path)
        return output_path, best_report

    if tmp_path.exists():
        try:
            tmp_path.unlink()
        except Exception:
            pass
    best_report["history"] = attempt_history
    return None, best_report


def ensure_assets(
    targets: Optional[List[str]] = None,
    regenerate: bool = False,
    placeholder_only: bool = False,
    seed_override: Optional[int] = None,
    expr_denoise: float = 0.48,
    max_attempts: int = 3,
    validate: bool = True,
    framing: str = "halfbody",
) -> Dict[str, Any]:
    """
    Generates missing (or forced-regenerated) studio plate and character portraits.
    When ComfyUI is used and validate=True, each generated image is checked and
    retried with adjusted parameters up to max_attempts if validation fails.
    """
    cfg = load_prompts()
    neg_prompt = cfg.get("negative_prompt", "")
    characters = cfg.get("characters", {})

    raw_targets = [t.strip().lower() for t in (targets or ["all"]) if t.strip()]
    want_all = "all" in raw_targets
    want_studio = want_all or "studio" in raw_targets

    comfy_url = None if placeholder_only else _find_comfyui_endpoint()
    checkpoint = _pick_comfyui_checkpoint(comfy_url) if comfy_url else None
    use_comfy = bool(comfy_url and checkpoint)

    if use_comfy:
        logger.info(f"Using ComfyUI ({comfy_url}) with checkpoint '{checkpoint}' (validate={validate}, max_attempts={max_attempts})")
    else:
        logger.info("Using studio-framed Pillow placeholder generator (ComfyUI offline or --placeholder-only)")

    generated: List[str] = []
    skipped: List[str] = []
    validation_report: Dict[str, Any] = {}
    failed_assets: List[str] = []

    try:
        # 1. Master Studio Plate
        if want_studio:
            if STUDIO_PLATE_PATH.exists() and not regenerate:
                skipped.append(str(STUDIO_PLATE_PATH))
            else:
                sp_cfg = cfg["studio_plate"]
                seed = seed_override if seed_override is not None else int(sp_cfg.get("seed", 1001))
                out = None
                if use_comfy:
                    if validate:
                        out, rep = _generate_validated_asset(
                            comfy_url=comfy_url,
                            checkpoint=checkpoint,
                            output_path=STUDIO_PLATE_PATH,
                            prompt=sp_cfg["prompt"],
                            negative_prompt=neg_prompt,
                            seed=seed,
                            expr="studio",
                            max_attempts=max_attempts,
                        )
                        validation_report["studio_plate"] = rep
                        if not rep.get("passed"):
                            failed_assets.append("studio_plate")
                    else:
                        out = _generate_with_comfyui(
                            comfy_url=comfy_url,
                            checkpoint=checkpoint,
                            prompt=sp_cfg["prompt"],
                            negative_prompt=neg_prompt,
                            seed=seed,
                            output_path=STUDIO_PLATE_PATH,
                        )
                if not out:
                    out = render_studio_plate_placeholder(STUDIO_PLATE_PATH)
                generated.append(str(out))

        # 2. Characters (Maya + Guests)
        for char_id, char_cfg in characters.items():
            selected_exprs: List[str] = []
            if want_all or char_id in raw_targets:
                selected_exprs = list(EXPRESSIONS)
            else:
                for t in raw_targets:
                    if t.startswith(f"{char_id}:"):
                        expr = t.split(":", 1)[1]
                        if expr in EXPRESSIONS:
                            selected_exprs.append(expr)

            if not selected_exprs:
                continue

            portraits_dir = PODCAST_ROOT / char_cfg["portraits_dir"]
            neutral_path = portraits_dir / "neutral.png"
            base_seed = seed_override if seed_override is not None else int(char_cfg.get("seed", 2001))

            # Always generate neutral first if requested or missing
            ordered_exprs = (["neutral"] if "neutral" in selected_exprs else []) + [
                e for e in selected_exprs if e != "neutral"
            ]
            for expr in ordered_exprs:
                out_path = portraits_dir / f"{expr}.png"
                if out_path.exists() and not regenerate:
                    skipped.append(str(out_path))
                    continue

                out = None
                if use_comfy:
                    # Generate neutral.png via txt2img (NOT img2img from empty studio_plate.png),
                    # otherwise VAEEncode locks the empty wide-room geometry and suppresses the person.
                    # Then generate talking/skeptical/smiling via img2img from the character's neutral.png.
                    if expr == "neutral":
                        ref_img = None
                        denoise = 1.0
                    else:
                        ref_img = neutral_path if neutral_path.exists() else None
                        denoise = max(0.25, min(0.75, float(expr_denoise)))

                    framed_prompt = _apply_framing_prompt(
                        char_cfg["expressions"][expr], char_cfg["seat"], framing, cfg
                    )
                    if validate:
                        out, rep = _generate_validated_asset(
                            comfy_url=comfy_url,
                            checkpoint=checkpoint,
                            output_path=out_path,
                            prompt=framed_prompt,
                            negative_prompt=neg_prompt,
                            seed=base_seed,
                            expr=expr,
                            seat=char_cfg["seat"],
                            ref_image=ref_img,
                            neutral_path=neutral_path if expr != "neutral" else None,
                            denoise=denoise,
                            max_attempts=max_attempts,
                            framing=framing,
                        )
                        validation_report[f"{char_id}:{expr}"] = rep
                        if not rep.get("passed"):
                            failed_assets.append(f"{char_id}:{expr}")
                    else:
                        out = _generate_with_comfyui(
                            comfy_url=comfy_url,
                            checkpoint=checkpoint,
                            prompt=framed_prompt,
                            negative_prompt=neg_prompt,
                            seed=base_seed,
                            output_path=out_path,
                            ref_image=ref_img,
                            denoise=denoise,
                        )
                if not out:
                    out = render_portrait_placeholder(
                        output_path=out_path,
                        display_name=char_cfg["display_name"],
                        seat=char_cfg["seat"],
                        expression=expr,
                        accent_hex=char_cfg["accent_hex"],
                    )
                generated.append(str(out))
    finally:
        if use_comfy:
            free_comfyui_vram(comfy_url)

    report_path = PODCAST_ROOT / "output" / "asset_validation_report.json"
    if validation_report:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(validation_report, indent=2), encoding="utf-8")

    return {
        "backend": "comfyui" if use_comfy else "placeholder",
        "checkpoint": checkpoint,
        "generated_count": len(generated),
        "skipped_count": len(skipped),
        "failed_validation_count": len(failed_assets),
        "failed_validation": failed_assets,
        "validation_report_path": str(report_path) if validation_report else None,
        "generated": generated,
        "skipped": skipped,
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description="Generate or reset podcast studio & character assets")
    parser.add_argument("--generate-missing", action="store_true", help="Generate only missing assets (default)")
    parser.add_argument("--regenerate", action="store_true", help="Force-overwrite existing target assets")
    parser.add_argument("--target", type=str, default="all", help="Comma-separated: all, studio, maya, daniel, claire, rohan, or char:expr")
    parser.add_argument("--placeholder-only", action="store_true", help="Skip ComfyUI and render studio-framed placeholders")
    parser.add_argument("--seed", type=int, default=None, help="Optional seed override for deterministic rerolls")
    parser.add_argument("--expr-denoise", type=float, default=0.48, help="Img2img denoise for talking/skeptical/smiling from neutral.png (0.25-0.75)")
    parser.add_argument("--max-attempts", type=int, default=3, help="Max validate-adjust-retry attempts per asset")
    parser.add_argument("--no-validate", action="store_true", help="Skip automated image validation & auto-retry")
    parser.add_argument("--framing", type=str, choices=["halfbody", "closeup"], default="halfbody", help="Portrait framing: halfbody (room for gestures/hands) or closeup")
    args = parser.parse_args()

    targets = [t.strip() for t in args.target.split(",") if t.strip()]
    result = ensure_assets(
        targets=targets,
        regenerate=args.regenerate,
        placeholder_only=args.placeholder_only,
        seed_override=args.seed,
        expr_denoise=args.expr_denoise,
        max_attempts=args.max_attempts,
        validate=not args.no_validate,
        framing=args.framing,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
