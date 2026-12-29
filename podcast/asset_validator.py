#!/usr/bin/env python3
"""
Automated Quality & Framing Validator for podcast studio & character assets.
Checks:
  - Image integrity & exposure/contrast (no black, white, or washed-out frames)
  - Studio plate: no accidental face, clean contrast
  - Character neutral.png:
      * Clearly different from empty studio_plate.png (catches empty-room img2img bug)
      * Face present (OpenCV Haar frontal+profile cascade, with numpy saliency fallback)
      * Single prominent person (no accidental extra background people)
      * Seat alignment (Maya left half, guests right half)
      * Head scale appropriate for medium close-up
  - Character expressions (talking, skeptical, smiling):
      * Face still present on the correct seat
      * Distinct from neutral.png (expression actually shifted)
      * Consistent with neutral.png (identity & studio didn't drift completely away)

Also suggests concrete ComfyUI parameter adjustments (seed, cfg, steps, denoise,
prompt/negative hints) for the auto-retry loop in generate_assets.py.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

logger = logging.getLogger("podcast.asset_validator")

PODCAST_ROOT = Path(__file__).resolve().parent
STUDIO_PLATE_PATH = PODCAST_ROOT / "assets" / "studio" / "studio_plate.png"

try:
    import cv2  # type: ignore

    _HAS_CV2 = True
except ImportError:
    cv2 = None
    _HAS_CV2 = False


def _load_rgb_array(path: Path, max_w: int = 640) -> np.ndarray:
    img = Image.open(path).convert("RGB")
    if img.width > max_w:
        scale = max_w / float(img.width)
        img = img.resize((max_w, int(round(img.height * scale))), Image.Resampling.BILINEAR)
    return np.asarray(img, dtype=np.float32)


def _mean_abs_diff(path_a: Path, path_b: Path) -> Optional[float]:
    if not path_a.exists() or not path_b.exists():
        return None
    try:
        a = _load_rgb_array(path_a, max_w=480)
        b = _load_rgb_array(path_b, max_w=480)
        if a.shape != b.shape:
            b_img = Image.fromarray(b.astype(np.uint8)).resize((a.shape[1], a.shape[0]), Image.Resampling.BILINEAR)
            b = np.asarray(b_img, dtype=np.float32)
        return float(np.mean(np.abs(a - b)))
    except Exception:
        return None


def _detect_faces_cv2(rgb_u8: np.ndarray) -> List[Tuple[int, int, int, int]]:
    raw_gray = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2GRAY)
    eq_gray = cv2.equalizeHist(raw_gray)
    h, w = raw_gray.shape
    min_dim = max(32, int(min(h, w) * 0.07))

    faces: List[Tuple[int, int, int, int]] = []
    # Try multiple Haar cascades (alt2 handles 3/4 angles & warm moody lighting much better)
    frontal_candidates = [
        ("haarcascade_frontalface_alt2.xml", 1.08, 4),
        ("haarcascade_frontalface_default.xml", 1.08, 4),
        ("haarcascade_frontalface_alt2.xml", 1.06, 3),
    ]
    for xml_name, sf, mn in frontal_candidates:
        xml_path = Path(cv2.data.haarcascades) / xml_name
        if not xml_path.exists():
            continue
        clf = cv2.CascadeClassifier(str(xml_path))
        for g in (raw_gray, eq_gray):
            det = clf.detectMultiScale(g, scaleFactor=sf, minNeighbors=mn, minSize=(min_dim, min_dim))
            if len(det) > 0:
                faces.extend([(int(x), int(y), int(fw), int(fh)) for (x, y, fw, fh) in det])
                break
        if faces:
            break

    # Fallback to profile cascade (characters face slightly left/right)
    if not faces:
        prof_xml = Path(cv2.data.haarcascades) / "haarcascade_profileface.xml"
        if prof_xml.exists():
            pclf = cv2.CascadeClassifier(str(prof_xml))
            for g in (eq_gray, raw_gray):
                det_l = pclf.detectMultiScale(g, scaleFactor=1.08, minNeighbors=3, minSize=(min_dim, min_dim))
                if len(det_l) > 0:
                    faces.extend([(int(x), int(y), int(fw), int(fh)) for (x, y, fw, fh) in det_l])
                    break
                flipped = cv2.flip(g, 1)
                det_r = pclf.detectMultiScale(flipped, scaleFactor=1.08, minNeighbors=3, minSize=(min_dim, min_dim))
                if len(det_r) > 0:
                    for (x, y, fw, fh) in det_r:
                        faces.append((int(w - x - fw), int(y), int(fw), int(fh)))
                    break

    faces.sort(key=lambda b: b[2] * b[3], reverse=True)
    return faces


def _detect_subject_fallback(rgb: np.ndarray, seat: str) -> Tuple[bool, float]:
    """Pure-numpy fallback if OpenCV is unavailable: checks skin-like warm tone presence."""
    h, w, _ = rgb.shape
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    skin = (r > 95) & (g > 45) & (b > 25) & (r > g) & ((r - b) > 18) & (r < 245)
    # Focus on upper-middle 65% where face/shoulders live
    roi = skin[int(h * 0.12) : int(h * 0.72), :]
    ratio_left = float(np.mean(roi[:, : w // 2]))
    ratio_right = float(np.mean(roi[:, w // 2 :]))
    expected = ratio_left if seat == "left" else ratio_right
    return expected >= 0.035, round(expected, 4)


def validate_studio_plate(image_path: Path) -> Dict[str, Any]:
    reasons: List[str] = []
    codes: List[str] = []
    metrics: Dict[str, Any] = {}

    if not image_path.exists() or image_path.stat().st_size < 10_000:
        return {"passed": False, "score": 0.0, "codes": ["missing_or_corrupt"], "reasons": ["File missing or too small"], "metrics": {}}

    rgb = _load_rgb_array(image_path, max_w=640)
    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    mean_l = float(np.mean(luma))
    std_l = float(np.std(luma))
    metrics["mean_luma"] = round(mean_l, 2)
    metrics["std_luma"] = round(std_l, 2)

    if mean_l < 18 or mean_l > 195:
        codes.append("bad_exposure")
        reasons.append(f"Studio exposure out of range (mean_luma={mean_l:.1f})")
    if std_l < 20:
        codes.append("low_contrast")
        reasons.append(f"Studio contrast too low (std_luma={std_l:.1f})")

    if _HAS_CV2:
        faces = _detect_faces_cv2(rgb.astype(np.uint8))
        metrics["face_count"] = len(faces)
        if faces:
            codes.append("unexpected_face")
            reasons.append(f"Expected empty studio, detected {len(faces)} face(s)")

    passed = len(codes) == 0
    score = 1.0 if passed else max(0.0, 1.0 - 0.35 * len(codes))
    return {"passed": passed, "score": round(score, 3), "codes": codes, "reasons": reasons, "metrics": metrics}


def validate_portrait(
    image_path: Path,
    seat: str,
    expression: str,
    studio_plate_path: Optional[Path] = STUDIO_PLATE_PATH,
    neutral_path: Optional[Path] = None,
    framing: str = "halfbody",
) -> Dict[str, Any]:
    """Validates a generated character portrait and returns pass/fail, score, codes, reasons, metrics."""
    codes: List[str] = []
    reasons: List[str] = []
    metrics: Dict[str, Any] = {"expression": expression, "seat": seat, "detector": "cv2" if _HAS_CV2 else "numpy_fallback"}
    score = 1.0

    if not image_path.exists() or image_path.stat().st_size < 10_000:
        return {"passed": False, "score": 0.0, "codes": ["missing_or_corrupt"], "reasons": ["File missing or too small"], "metrics": metrics}

    rgb = _load_rgb_array(image_path, max_w=640)
    h, w, _ = rgb.shape
    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    mean_l = float(np.mean(luma))
    std_l = float(np.std(luma))
    metrics["mean_luma"] = round(mean_l, 2)
    metrics["std_luma"] = round(std_l, 2)

    if mean_l < 16 or mean_l > 215 or std_l < 18:
        codes.append("bad_exposure")
        reasons.append(f"Poor exposure/contrast (mean={mean_l:.1f}, std={std_l:.1f})")
        score -= 0.35

    # 1. Anti-empty-studio check
    if studio_plate_path and studio_plate_path.exists():
        studio_mad = _mean_abs_diff(image_path, studio_plate_path)
        if studio_mad is not None:
            metrics["studio_mad"] = round(studio_mad, 2)
            if studio_mad < 14.0:
                codes.append("too_similar_to_studio")
                reasons.append(f"Image looks too similar to empty studio_plate.png (mad={studio_mad:.1f} < 14.0)")
                score -= 0.60

    # 2. Face detection / seat alignment / head scale
    if _HAS_CV2:
        faces = _detect_faces_cv2(rgb.astype(np.uint8))
        metrics["face_count"] = len(faces)
        if not faces:
            # Soft fallback for dramatic 3/4 angles or warm-lit portraits where Haar misses a real face:
            # accept only if clearly distinct from the empty studio AND strong skin-tone subject present.
            ok_subj, skin_ratio = _detect_subject_fallback(rgb, seat)
            metrics["subject_skin_ratio"] = skin_ratio
            studio_mad_val = float(metrics.get("studio_mad", 0.0))
            if ok_subj and studio_mad_val >= 28.0:
                metrics["detector"] = "cv2+subject_fallback"
            else:
                codes.append("no_face")
                reasons.append(f"No face detected (studio_mad={studio_mad_val:.1f}, skin_ratio={skin_ratio:.3f})")
                score -= 0.65
        else:
            fx, fy, fw, fh = faces[0]
            cx = (fx + fw / 2.0) / float(w)
            cy = (fy + fh / 2.0) / float(h)
            fh_ratio = fh / float(h)
            metrics["face_cx"] = round(cx, 3)
            metrics["face_cy"] = round(cy, 3)
            metrics["face_h_ratio"] = round(fh_ratio, 3)

            # Reject if a second prominent face (>= 45% area of main face) is detected
            if len(faces) > 1:
                main_area = fw * fh
                second_area = faces[1][2] * faces[1][3]
                if second_area >= main_area * 0.45:
                    codes.append("multiple_faces")
                    reasons.append(f"Detected {len(faces)} prominent faces; expected single person")
                    score -= 0.40

            # Seat side check (generous tolerance so natural 3/4 framing passes)
            if seat == "left" and cx > 0.62:
                codes.append("wrong_seat")
                reasons.append(f"Expected left-seat framing (cx <= 0.62), got cx={cx:.2f}")
                score -= 0.30
            elif seat == "right" and cx < 0.38:
                codes.append("wrong_seat")
                reasons.append(f"Expected right-seat framing (cx >= 0.38), got cx={cx:.2f}")
                score -= 0.30

            # Head scale check: half-body framing needs smaller head so hands/torso fit
            min_fh = 0.09 if framing == "halfbody" else 0.11
            max_fh = 0.38 if framing == "halfbody" else 0.68
            if fh_ratio < min_fh:
                codes.append("face_too_small")
                reasons.append(f"Face too small for {framing} framing (h_ratio={fh_ratio:.2f} < {min_fh})")
                score -= 0.30
            elif fh_ratio > max_fh:
                codes.append("face_too_large")
                reasons.append(f"Face too large for {framing} framing (h_ratio={fh_ratio:.2f} > {max_fh}); need room for hands/shoulders")
                score -= 0.25
    else:
        ok_subj, skin_ratio = _detect_subject_fallback(rgb, seat)
        metrics["subject_skin_ratio"] = skin_ratio
        if not ok_subj:
            codes.append("no_face")
            reasons.append(f"Low subject presence on {seat} side (skin_ratio={skin_ratio:.3f})")
            score -= 0.60

    # 3. Expression delta vs neutral.png
    if expression != "neutral" and neutral_path and neutral_path.exists():
        n_mad = _mean_abs_diff(image_path, neutral_path)
        if n_mad is not None:
            metrics["neutral_mad"] = round(n_mad, 2)
            if n_mad < 1.8:
                codes.append("expression_unchanged")
                reasons.append(f"Expression '{expression}' too identical to neutral.png (mad={n_mad:.2f} < 1.8)")
                score -= 0.40
            elif n_mad > 62.0:
                codes.append("identity_drift")
                reasons.append(f"Expression '{expression}' drifted too far from neutral.png (mad={n_mad:.2f} > 62.0)")
                score -= 0.45

    passed = len(codes) == 0
    return {
        "passed": passed,
        "score": round(max(0.0, score), 3),
        "codes": codes,
        "reasons": reasons,
        "metrics": metrics,
    }


def adjust_generation_params(
    codes: List[str],
    expression: str,
    seat: str,
    prompt: str,
    negative_prompt: str,
    seed: int,
    steps: int,
    cfg: float,
    denoise: float,
    fast_model: bool = False,
) -> Dict[str, Any]:
    """Computes adjusted ComfyUI parameters based on validation failure codes."""
    new_seed = seed + 17
    max_steps = 8 if fast_model else 36
    min_cfg = 1.2 if fast_model else 4.5
    max_cfg = 2.5 if fast_model else 8.0

    new_steps = min(max_steps, steps)
    new_cfg = max(min_cfg, min(max_cfg, cfg))
    new_denoise = denoise
    new_prompt = prompt
    new_neg = negative_prompt

    if "no_face" in codes or "too_similar_to_studio" in codes:
        if fast_model:
            new_steps = min(max_steps, steps + 1)
            new_cfg = max(min_cfg, min(max_cfg, round(cfg + 0.15, 2)))
        else:
            new_steps = min(max_steps, steps + 4)
            new_cfg = min(max_cfg, round(cfg + 0.5, 2))
        prefix = "Medium close-up portrait of a single person, clearly visible face and shoulders, "
        if not new_prompt.lower().startswith("medium close-up portrait of a single person"):
            new_prompt = prefix + new_prompt
        if "empty room" not in new_neg.lower():
            new_neg = f"{new_neg}, empty room, no people, empty chairs, wide establishing shot"

    if "wrong_seat" in codes:
        new_seed += 12
        side_hint = f"Subject seated on the {seat} third of the frame, "
        if side_hint.lower() not in new_prompt.lower():
            new_prompt = side_hint + new_prompt

    if "face_too_small" in codes:
        new_prompt = "Closer head-and-shoulders framing, " + new_prompt
        new_steps = min(max_steps, new_steps + (1 if fast_model else 2))
    elif "face_too_large" in codes:
        new_prompt = "Medium bust shot with comfortable headroom, " + new_prompt

    if "multiple_faces" in codes:
        new_seed += 20
        new_prompt = "Single solo person only, " + new_prompt
        if "multiple people" not in new_neg.lower():
            new_neg = f"{new_neg}, multiple people, two people, crowd, background person"

    if "bad_exposure" in codes or "low_contrast" in codes:
        delta = -0.1 if fast_model else -0.3
        new_cfg = max(min_cfg, min(max_cfg, round(cfg + (delta if cfg > (1.8 if fast_model else 6.5) else -delta), 2)))

    if expression != "neutral":
        if "expression_unchanged" in codes:
            new_denoise = min(0.72, round(denoise + 0.09, 2))
        elif "identity_drift" in codes or "no_face" in codes or "wrong_seat" in codes:
            new_denoise = max(0.30, round(denoise - 0.08, 2))

    return {
        "seed": new_seed,
        "steps": new_steps,
        "cfg": new_cfg,
        "denoise": new_denoise,
        "prompt": new_prompt,
        "negative_prompt": new_neg,
    }


def audit_all_assets() -> Dict[str, Any]:
    """Audits existing assets under podcast/assets/ without modifying them."""
    prompts_file = PODCAST_ROOT / "config" / "prompts.json"
    cfg = json.loads(prompts_file.read_text(encoding="utf-8"))
    report: Dict[str, Any] = {
        "studio_plate": validate_studio_plate(STUDIO_PLATE_PATH),
        "characters": {},
    }
    all_ok = report["studio_plate"]["passed"]
    for cid, cinfo in cfg.get("characters", {}).items():
        pdir = PODCAST_ROOT / cinfo["portraits_dir"]
        neutral_p = pdir / "neutral.png"
        char_rep: Dict[str, Any] = {}
        for expr in ("neutral", "talking", "skeptical", "smiling"):
            res = validate_portrait(
                image_path=pdir / f"{expr}.png",
                seat=cinfo["seat"],
                expression=expr,
                studio_plate_path=STUDIO_PLATE_PATH,
                neutral_path=neutral_p if expr != "neutral" else None,
            )
            char_rep[expr] = res
            if not res["passed"]:
                all_ok = False
        report["characters"][cid] = char_rep
    report["all_passed"] = all_ok
    return report


if __name__ == "__main__":
    print(json.dumps(audit_all_assets(), indent=2))
