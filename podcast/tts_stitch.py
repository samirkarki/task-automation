#!/usr/bin/env python3
"""
Stage 3 — Sequential Kokoro-82M Multi-Speaker Synthesis & Timeline Builder
(podcast/tts_stitch.py).
- Reuses common.tts_engine.synthesize_with_kokoro (cached pipelines + auto 'a'/'b'
  lang_code inference for Maya/Daniel/Claire/Rohan) with Edge-TTS fallback.
- Inserts pause_ms silence gaps (150-350 ms) plus a 600 ms chapter breath at
  midroll_break_after_turn when target_mode == 'midroll_8m'.
- Exports episode_master.wav (24 kHz mono) and exact cumulative timeline.json.
- Releases Kokoro pipeline cache to free GPU VRAM before FFmpeg rendering.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import soundfile as sf

from common.tts_engine import (
    infer_kokoro_lang_code,
    release_kokoro_cache,
    synthesize_with_edge,
    synthesize_with_kokoro,
)
from podcast.db import HOST_PROFILE

logger = logging.getLogger("podcast.tts_stitch")

SAMPLE_RATE = 24000
EDGE_FALLBACK_VOICES = {
    "af_heart": "en-US-AvaNeural",
    "am_michael": "en-US-AndrewNeural",
    "bf_emma": "en-GB-SoniaNeural",
    "bm_george": "en-GB-RyanNeural",
}


def _load_mono_24k(audio_path: Path) -> np.ndarray:
    if audio_path.suffix.lower() != ".wav":
        wav_path = audio_path.with_suffix(".converted.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(audio_path), "-ar", str(SAMPLE_RATE), "-ac", "1", str(wav_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        audio_path = wav_path
    data, sr = sf.read(str(audio_path), dtype="float32")
    if data.ndim > 1:
        data = data[:, 0]
    if sr != SAMPLE_RATE and len(data) > 0:
        # Lightweight linear resample if backend emitted another sample rate
        target_len = int(round(len(data) * (SAMPLE_RATE / float(sr))))
        x_old = np.linspace(0.0, 1.0, len(data), endpoint=False)
        x_new = np.linspace(0.0, 1.0, max(1, target_len), endpoint=False)
        data = np.interp(x_new, x_old, data).astype(np.float32)
    return data


def synthesize_episode_audio(
    script: Dict[str, Any],
    guest_row: Dict[str, Any],
    output_dir: Path,
    target_mode: str = "standard_5m",
) -> Dict[str, Any]:
    """
    Synthesizes every turn sequentially, writes episode_master.wav + timeline.json,
    and returns the parsed timeline dictionary.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    turns_dir = output_dir / "turns_audio"
    turns_dir.mkdir(parents=True, exist_ok=True)

    voice_map = {
        HOST_PROFILE["id"]: HOST_PROFILE["voice_id"],
        guest_row["id"]: guest_row["voice_id"],
    }
    midroll_after = script.get("midroll_break_after_turn")
    midroll_cue_sec: Optional[float] = None

    segments: List[np.ndarray] = []
    timeline_turns: List[Dict[str, Any]] = []
    cursor_sec = 0.0

    try:
        for idx, turn in enumerate(script.get("turns", []), start=1):
            turn_id = int(turn.get("id", idx))
            speaker = turn.get("speaker", HOST_PROFILE["id"])
            voice = voice_map.get(speaker, HOST_PROFILE["voice_id"])
            lang_code = infer_kokoro_lang_code(voice)
            text = (turn.get("text") or "").strip()
            if not text:
                continue

            turn_wav = turns_dir / f"turn_{turn_id:03d}_{speaker}.wav"
            try:
                synthesize_with_kokoro(
                    text=text,
                    output_path=turn_wav,
                    voice=voice,
                    lang_code=lang_code,
                    speed=1.0,
                )
            except Exception as kokoro_err:
                edge_voice = EDGE_FALLBACK_VOICES.get(voice, "en-US-AndrewNeural")
                logger.warning(f"Kokoro failed on turn {turn_id} ({kokoro_err}); falling back to Edge-TTS ({edge_voice}).")
                turn_mp3 = turns_dir / f"turn_{turn_id:03d}_{speaker}.mp3"
                synthesize_with_edge(text=text, output_path=turn_mp3, voice=edge_voice)
                turn_wav = turn_mp3

            audio = _load_mono_24k(turn_wav)
            dur_sec = len(audio) / float(SAMPLE_RATE)
            start_sec = cursor_sec
            end_sec = start_sec + dur_sec

            # Compute pause_ms clamped to spec [150, 350], plus 600ms mid-roll chapter breath
            raw_pause = int(turn.get("pause_ms") or 220)
            pause_ms = max(150, min(350, raw_pause))
            if target_mode == "midroll_8m" and midroll_after is not None and turn_id == int(midroll_after):
                pause_ms = 600
                midroll_cue_sec = round(end_sec + 0.30, 3)

            silence_samples = int(round((pause_ms / 1000.0) * SAMPLE_RATE))
            segments.append(audio)
            segments.append(np.zeros(silence_samples, dtype=np.float32))

            timeline_turns.append(
                {
                    "id": turn_id,
                    "speaker": speaker,
                    "voice_id": voice,
                    "expression": turn.get("expression", "neutral"),
                    "text": text,
                    "start_sec": round(start_sec, 3),
                    "end_sec": round(end_sec, 3),
                    "duration_sec": round(dur_sec, 3),
                    "pause_ms": pause_ms,
                    "broll_cue": turn.get("broll_cue", ""),
                    "stat_callout": turn.get("stat_callout", ""),
                }
            )
            cursor_sec = end_sec + (pause_ms / 1000.0)

        master_audio = np.concatenate(segments, axis=0) if segments else np.zeros(SAMPLE_RATE, dtype=np.float32)
        # Soft peak normalization before FFmpeg -14 LUFS loudnorm
        peak = float(np.max(np.abs(master_audio))) if len(master_audio) else 0.0
        if peak > 0.001:
            master_audio = (master_audio / peak) * 0.92

        master_wav = output_dir / "episode_master.wav"
        sf.write(str(master_wav), master_audio, SAMPLE_RATE)

        timeline = {
            "sample_rate": SAMPLE_RATE,
            "total_duration_sec": round(len(master_audio) / float(SAMPLE_RATE), 3),
            "target_mode": target_mode,
            "midroll_cue_sec": midroll_cue_sec,
            "master_wav_path": str(master_wav),
            "turns": timeline_turns,
        }
        timeline_path = output_dir / "timeline.json"
        timeline_path.write_text(json.dumps(timeline, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info(
            f"[+] Stitched episode audio: {master_wav.name} ({timeline['total_duration_sec']:.1f}s, {len(timeline_turns)} turns)"
        )
        return timeline
    finally:
        release_kokoro_cache()
