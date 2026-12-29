#!/usr/bin/env python3
"""
End-to-End Automated Podcast Pipeline Orchestrator & CLI (podcast/pipeline.py).
Runs stages strictly sequentially for Nvidia L4 24GB VRAM safety:
  1. ingest.py   (CPU: RSS -> fact_sheet_json + rpm_score)
  2. script_gen.py (Ollama GPU -> unload_all_ollama_models())
  3. tts_stitch.py (Kokoro GPU/CPU -> release_kokoro_cache())
  4. render.py   (FFmpeg + Pillow -> 16:9, thumbnail, 3 Shorts, upload_manifest.json)
  5. optional publish_for_review() (unlisted, or private when manual_review_required=True)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.env_loader import load_project_env

load_project_env()

from podcast.db import (
    DB_PATH,
    PODCAST_ROOT,
    create_episode,
    get_guest,
    get_series,
    init_db,
    next_episode_number,
    update_episode,
    update_job,
)
from podcast.director import build_shotlist
from podcast.generate_assets import free_comfyui_vram
from podcast.ingest import ingest_topic_for_series
from podcast.render import build_upload_manifest, publish_for_review, render_episode_bundle
from podcast.script_gen import generate_episode_script
from podcast.tts_stitch import synthesize_episode_audio

logger = logging.getLogger("podcast.pipeline")

OUTPUT_ROOT = PODCAST_ROOT / "output"


def run_episode_pipeline(
    series_identifier: str | int,
    topic_url: Optional[str] = None,
    target_mode: Optional[str] = None,
    dry_run: bool = False,
    publish: bool = False,
    privacy: Optional[str] = None,
    job_id: Optional[str] = None,
    max_turns: Optional[int] = None,
    db_path: Path = DB_PATH,
    on_stage: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    init_db(db_path)

    series_row = get_series(series_identifier, db_path=db_path)
    if not series_row:
        raise ValueError(f"Series not found: {series_identifier}")
    guest_row = get_guest(series_row["guest_id"], db_path=db_path)
    if not guest_row:
        raise ValueError(f"Guest not found: {series_row['guest_id']}")

    resolved_mode = target_mode or series_row.get("target_mode") or "standard_5m"
    ep_num = next_episode_number(int(series_row["id"]), db_path=db_path)
    run_id = job_id or f"{series_row['slug']}_ep{ep_num:03d}_{uuid.uuid4().hex[:6]}"
    output_dir = OUTPUT_ROOT / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    def _stage(name: str, **extra: Any) -> None:
        logger.info(f"[{run_id}] Stage -> {name}")
        if on_stage:
            on_stage(name)
        if job_id:
            update_job(job_id, db_path=db_path, stage=name, status="running", output_dir=str(output_dir), **extra)

    episode = create_episode(
        series_id=int(series_row["id"]),
        guest_id=guest_row["id"],
        episode_number=ep_num,
        status="running",
        db_path=db_path,
    )
    ep_id = int(episode["id"])

    try:
        # Stage 1: Ingestion
        _stage("ingesting", episode_id=ep_id)
        topic_row = ingest_topic_for_series(
            series_row=series_row,
            topic_url=topic_url,
            offline_fallback=dry_run,
            db_path=db_path,
        )
        update_episode(ep_id, db_path=db_path, topic_id=int(topic_row["id"]))

        # Stage 2: Script Generation (free residual ComfyUI VRAM first; Ollama evicted in finally)
        _stage("scripting")
        if not dry_run:
            free_comfyui_vram()
        script = generate_episode_script(
            series_row=series_row,
            guest_row=guest_row,
            topic_row=topic_row,
            episode_number=ep_num,
            target_mode=resolved_mode,
            allow_offline_fallback=dry_run,
            db_path=db_path,
        )
        script_path = output_dir / "script.json"
        script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")
        update_episode(
            ep_id,
            db_path=db_path,
            hook_style=script.get("hook_style"),
            layout_preset=script.get("layout_preset"),
            selected_title=script.get("selected_title"),
            script_json=json.dumps(script, ensure_ascii=False),
            shorts_json=json.dumps(script.get("shorts", []), ensure_ascii=False),
        )

        if max_turns and max_turns > 0:
            logger.info(f"[{run_id}] Pilot mode: trimming script to first {max_turns} turns.")
            script["turns"] = script.get("turns", [])[:max_turns]

        if dry_run:
            _stage("manifest_only")
            fake_timeline = {
                "turns": [
                    {**t, "start_sec": (i - 1) * 8.0, "duration_sec": 7.7}
                    for i, t in enumerate(script.get("turns", []), start=1)
                ]
            }
            shotlist_path = output_dir / "shotlist.json"
            build_shotlist(
                script=script,
                timeline=fake_timeline,
                guest_id=guest_row["id"],
                layout_preset=script.get("layout_preset", "editorial_dynamic"),
                output_path=shotlist_path,
            )
            manifest_path = build_upload_manifest(
                series_row=series_row,
                guest_row=guest_row,
                episode_number=ep_num,
                script=script,
                target_mode=resolved_mode,
                output_dir=output_dir,
            )
            update_episode(ep_id, db_path=db_path, status="dry_run_complete")
            if job_id:
                update_job(job_id, db_path=db_path, stage="completed", status="completed", manifest_path=str(manifest_path))
            return {
                "job_id": run_id,
                "episode_id": ep_id,
                "episode_number": ep_num,
                "series_slug": series_row["slug"],
                "guest_id": guest_row["id"],
                "target_mode": resolved_mode,
                "selected_title": script.get("selected_title"),
                "hook_style": script.get("hook_style"),
                "layout_preset": script.get("layout_preset"),
                "output_dir": str(output_dir),
                "script_path": str(script_path),
                "shotlist_path": str(shotlist_path),
                "manifest_path": str(manifest_path),
                "manual_review_required": bool(script.get("manual_review_required", False)),
                "dry_run": True,
            }

        # Stage 3: Sequential Kokoro TTS
        _stage("synthesizing_audio")
        timeline = synthesize_episode_audio(
            script=script,
            guest_row=guest_row,
            output_dir=output_dir,
            target_mode=resolved_mode,
        )

        # Stage 3b: Conversational Director (shotlist.json with L-cuts, gestures & 2-line caption chunks)
        _stage("directing")
        shotlist = build_shotlist(
            script=script,
            timeline=timeline,
            guest_id=guest_row["id"],
            layout_preset=script.get("layout_preset", "editorial_dynamic"),
            output_path=output_dir / "shotlist.json",
        )

        # Stage 4: Dual-Live-Video FFmpeg + Pillow Render
        _stage("rendering")
        artifacts = render_episode_bundle(
            series_row=series_row,
            guest_row=guest_row,
            episode_number=ep_num,
            script=script,
            timeline=timeline,
            output_dir=output_dir,
            target_mode=resolved_mode,
            shotlist=shotlist,
        )
        update_episode(
            ep_id,
            db_path=db_path,
            master_video_path=artifacts["master_video_path"],
            thumbnail_path=artifacts["thumbnail_path"],
            status="rendered",
        )

        publish_result = None
        if publish:
            _stage("publishing_for_review")
            publish_result = publish_for_review(
                manifest_path=Path(artifacts["manifest_path"]),
                dry_run=False,
                privacy=privacy,
            )
            update_episode(ep_id, db_path=db_path, status="published_for_review")

        if job_id:
            update_job(job_id, db_path=db_path, stage="completed", status="completed", manifest_path=artifacts["manifest_path"])

        return {
            "job_id": run_id,
            "episode_id": ep_id,
            "episode_number": ep_num,
            "series_slug": series_row["slug"],
            "guest_id": guest_row["id"],
            "target_mode": resolved_mode,
            "selected_title": script.get("selected_title"),
            "output_dir": str(output_dir),
            **artifacts,
            "publish_result": publish_result,
            "dry_run": False,
        }
    except Exception as exc:
        update_episode(ep_id, db_path=db_path, status="failed")
        if job_id:
            update_job(job_id, db_path=db_path, stage="failed", status="failed", error=str(exc))
        raise
    finally:
        if not dry_run:
            free_comfyui_vram()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    parser = argparse.ArgumentParser(description="Automated AI Podcast Episode Pipeline")
    parser.add_argument("--series", type=str, required=True, help="Series slug or ID (e.g. ai-cloud-economics)")
    parser.add_argument("--topic-url", type=str, default=None, help="Optional direct article URL")
    parser.add_argument("--target-mode", type=str, choices=["standard_5m", "midroll_8m"], default=None)
    parser.add_argument("--dry-run", action="store_true", help="Run ingest + script validation + shotlist + manifest without TTS/FFmpeg")
    parser.add_argument("--publish", action="store_true", help="Upload episode + Shorts for review (unlisted/private)")
    parser.add_argument("--privacy", type=str, choices=["unlisted", "private", "public"], default="unlisted")
    parser.add_argument("--max-turns", type=int, default=None, help="Pilot test mode: render only the first N turns")
    args = parser.parse_args()

    res = run_episode_pipeline(
        series_identifier=args.series,
        topic_url=args.topic_url,
        target_mode=args.target_mode,
        dry_run=args.dry_run,
        publish=args.publish,
        privacy=args.privacy,
        max_turns=args.max_turns,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
