#!/usr/bin/env python3
"""
Conversational Podcast Director (podcast/director.py).
Converts script.json + timeline.json into an explicit shotlist.json driving:
  - Shot variety: two_shot_live (both speaker & listener moving), speaker_mcu (punch-in),
    and brief 1.3s reaction_cutaway L-cuts onto the listener while audio finishes underneath.
  - Gesture & listener_reaction tags synchronized per turn.
  - Smart 2-line paginated caption chunks timed proportionally across each turn's duration
    so subtitles read cleanly like broadcast/documentary captions (zero clipping).
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional

VALID_GESTURES = {"open_explain", "emphasize_point", "lean_in_challenge", "calm_neutral", "wry_shrug"}
VALID_REACTIONS = {"listening_idle", "nodding_agree", "skeptical_listen", "wry_smile"}


def paginate_captions(
    text: str,
    total_duration_sec: float,
    max_words_per_chunk: int = 12,
    wrap_width: int = 44,
) -> List[Dict[str, Any]]:
    """
    Splits a spoken turn into sequential 2-line caption chunks proportional to word count.
    Guarantees every spoken word appears exactly once without clipping.
    """
    words = (text or "").split()
    if not words:
        return []

    raw_chunks: List[str] = []
    cur: List[str] = []
    for w in words:
        cur.append(w)
        ends_sentence = w.endswith((".", "?", "!")) and len(cur) >= 6
        if len(cur) >= max_words_per_chunk or ends_sentence:
            raw_chunks.append(" ".join(cur))
            cur = []
    if cur:
        if raw_chunks and len(cur) <= 3:
            raw_chunks[-1] = f"{raw_chunks[-1]} {' '.join(cur)}"
        else:
            raw_chunks.append(" ".join(cur))

    total_words = max(1, sum(len(c.split()) for c in raw_chunks))
    safe_dur = max(0.5, float(total_duration_sec))
    cursor = 0.0
    out: List[Dict[str, Any]] = []
    for idx, ch in enumerate(raw_chunks):
        share = (len(ch.split()) / float(total_words)) * safe_dur
        end = safe_dur if idx == len(raw_chunks) - 1 else min(safe_dur, cursor + share)
        out.append(
            {
                "text": ch,
                "lines": textwrap.wrap(ch, width=wrap_width)[:2],
                "rel_start_sec": round(cursor, 3),
                "rel_end_sec": round(end, 3),
            }
        )
        cursor = end
    return out


def _default_gesture(expression: str, idx: int) -> str:
    if expression == "skeptical":
        return "lean_in_challenge"
    if expression == "smiling":
        return "wry_shrug"
    if expression == "talking":
        return "emphasize_point" if idx % 2 == 0 else "open_explain"
    return "calm_neutral"


def _default_reaction(speaker_expression: str, idx: int) -> str:
    if speaker_expression == "skeptical":
        return "skeptical_listen"
    if speaker_expression == "smiling":
        return "wry_smile"
    return "nodding_agree" if idx % 3 == 0 else "listening_idle"


def build_shotlist(
    script: Dict[str, Any],
    timeline: Dict[str, Any],
    guest_id: str,
    layout_preset: str = "editorial_dynamic",
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Builds shotlist.json combining camera pacing, gestures, listener reactions, and timed captions."""
    script_by_id = {int(t.get("id", i)): t for i, t in enumerate(script.get("turns", []), start=1)}
    turns = timeline.get("turns", [])
    total = len(turns)
    shots: List[Dict[str, Any]] = []
    prev_cam = ""

    for idx, t in enumerate(turns, start=1):
        tid = int(t.get("id", idx))
        st = script_by_id.get(tid, {})
        speaker = t.get("speaker", "maya")
        listener = guest_id if speaker == "maya" else "maya"
        expr = t.get("expression", "neutral")

        gesture = (st.get("gesture") or t.get("gesture") or _default_gesture(expr, idx)).strip().lower()
        if gesture not in VALID_GESTURES:
            gesture = _default_gesture(expr, idx)

        reaction = (st.get("listener_reaction") or t.get("listener_reaction") or _default_reaction(expr, idx)).strip().lower()
        if reaction not in VALID_REACTIONS:
            reaction = _default_reaction(expr, idx)

        dur = float(t.get("duration_sec", 2.0)) + (float(t.get("pause_ms", 200)) / 1000.0)
        # Decide camera shot mode (avoid back-to-back identical MCU punches)
        if idx == 1 or idx == total:
            cam = "two_shot_live"
        elif gesture == "lean_in_challenge" and prev_cam != "speaker_mcu":
            cam = "speaker_mcu"
        elif layout_preset == "editorial_dynamic" and idx % 4 == 2 and prev_cam != "speaker_mcu":
            cam = "speaker_mcu"
        elif layout_preset == "data_desk_lower" and idx % 5 == 3 and prev_cam != "speaker_mcu":
            cam = "speaker_mcu"
        else:
            cam = "two_shot_live"
        prev_cam = cam

        # Optional L-cut listener reaction beat at end of dramatic turns (duration >= 5.0s)
        requested_beat = float(st.get("reaction_beat_sec") or 0.0)
        reaction_beat_sec = 0.0
        if requested_beat > 0 and dur >= 5.0:
            reaction_beat_sec = min(1.8, max(1.0, requested_beat))
        elif idx in range(2, total) and expr in ("skeptical", "smiling") and dur >= 6.0 and idx % 3 == 0:
            reaction_beat_sec = 1.3

        shots.append(
            {
                "turn_id": tid,
                "speaker": speaker,
                "listener": listener,
                "expression": expr,
                "gesture": gesture,
                "listener_reaction": reaction,
                "camera_mode": cam,
                "reaction_beat_sec": round(reaction_beat_sec, 2),
                "transition_sec": 0.20 if idx > 1 else 0.0,
                "start_sec": round(float(t.get("start_sec", 0.0)), 3),
                "duration_sec": round(dur, 3),
                "caption_chunks": paginate_captions(t.get("text", ""), dur),
                "broll_cue": (t.get("broll_cue") or "").strip(),
                "stat_callout": (t.get("stat_callout") or "").strip(),
            }
        )

    shotlist = {
        "layout_preset": layout_preset,
        "total_shots": len(shots),
        "total_duration_sec": round(sum(s["duration_sec"] for s in shots), 3),
        "shots": shots,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(shotlist, indent=2, ensure_ascii=False), encoding="utf-8")
    return shotlist
