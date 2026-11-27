#!/usr/bin/env python3
"""
Headless FastAPI Service for the Automated AI Podcast Pipeline (podcast/api.py).
Endpoints:
  - GET  /health
  - GET  /guests, POST /guests
  - GET  /series, POST /series
  - POST /assets/generate
  - POST /episodes/generate          -> returns job_id
  - GET  /episodes/{job_id}          -> stage status, selected_title, artifacts, upload_manifest.json
  - GET  /episodes/{job_id}/files/{filename} -> streams .mp4, .png, .json safely
  - POST /episodes/{job_id}/publish  -> uploads for review (unlisted / private)
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from podcast.db import (
    create_job,
    create_series,
    get_connection,
    get_guest,
    get_job,
    get_series,
    init_db,
    list_guests,
    list_series,
    upsert_guest,
)
from podcast.generate_assets import ensure_assets
from podcast.pipeline import OUTPUT_ROOT, run_episode_pipeline
from podcast.render import publish_for_review

init_db()

app = FastAPI(title="Automated AI Podcast Service", version="1.0.0")


class GuestCreate(BaseModel):
    id: str = Field(..., min_length=2, max_length=40, pattern=r"^[a-z0-9_-]+$")
    display_name: str
    persona_prompt: str
    voice_id: str
    portraits_dir: Optional[str] = None
    active: bool = True


class SeriesCreate(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    title: str
    guest_id: str
    playlist_title: str
    youtube_playlist_id: str = ""
    accent_hex: str = Field(default="#2563EB", pattern=r"^#[0-9A-Fa-f]{6}$")
    offer_key: str = "ai_cloud_brief"
    planned_episodes: int = Field(default=4, ge=1, le=50)
    target_mode: str = Field(default="standard_5m", pattern=r"^(standard_5m|midroll_8m)$")
    status: str = "active"


class EpisodeGenerateRequest(BaseModel):
    series_id: str | int
    topic_url: Optional[str] = None
    target_mode: Optional[str] = Field(default=None, pattern=r"^(standard_5m|midroll_8m)$")
    dry_run: bool = False
    publish: bool = False
    privacy: Optional[str] = Field(default="unlisted", pattern=r"^(unlisted|private|public)$")


class AssetGenerateRequest(BaseModel):
    targets: List[str] = Field(default_factory=lambda: ["all"])
    regenerate: bool = False
    placeholder_only: bool = False
    seed: Optional[int] = None


class PublishRequest(BaseModel):
    privacy: Optional[str] = Field(default="unlisted", pattern=r"^(unlisted|private|public)$")
    dry_run: bool = False


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "service": "podcast"}


@app.get("/guests")
def api_list_guests() -> List[Dict[str, Any]]:
    return list_guests()


@app.post("/guests")
def api_create_guest(payload: GuestCreate) -> Dict[str, Any]:
    return upsert_guest(
        guest_id=payload.id,
        display_name=payload.display_name,
        persona_prompt=payload.persona_prompt,
        voice_id=payload.voice_id,
        portraits_dir=payload.portraits_dir,
        active=int(payload.active),
    )


@app.get("/series")
def api_list_series() -> List[Dict[str, Any]]:
    return list_series()


@app.post("/series")
def api_create_series(payload: SeriesCreate) -> Dict[str, Any]:
    if not get_guest(payload.guest_id):
        raise HTTPException(status_code=400, detail=f"Unknown guest_id: {payload.guest_id}")
    try:
        return create_series(
            slug=payload.slug,
            title=payload.title,
            guest_id=payload.guest_id,
            playlist_title=payload.playlist_title,
            youtube_playlist_id=payload.youtube_playlist_id,
            accent_hex=payload.accent_hex,
            offer_key=payload.offer_key,
            planned_episodes=payload.planned_episodes,
            target_mode=payload.target_mode,
            status=payload.status,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/assets/generate")
def api_generate_assets(payload: AssetGenerateRequest) -> Dict[str, Any]:
    return ensure_assets(
        targets=payload.targets,
        regenerate=payload.regenerate,
        placeholder_only=payload.placeholder_only,
        seed_override=payload.seed,
    )


def _background_generate(job_id: str, req: EpisodeGenerateRequest) -> None:
    try:
        run_episode_pipeline(
            series_identifier=req.series_id,
            topic_url=req.topic_url,
            target_mode=req.target_mode,
            dry_run=req.dry_run,
            publish=req.publish,
            privacy=req.privacy,
            job_id=job_id,
        )
    except Exception:
        # Failure details are persisted inside the jobs table by run_episode_pipeline
        pass


@app.post("/episodes/generate")
def api_generate_episode(payload: EpisodeGenerateRequest, background_tasks: BackgroundTasks) -> Dict[str, Any]:
    series_row = get_series(payload.series_id)
    if not series_row:
        raise HTTPException(status_code=404, detail=f"Series not found: {payload.series_id}")
    job_id = f"job_{series_row['slug']}_{uuid.uuid4().hex[:8]}"
    create_job(job_id=job_id, series_id=int(series_row["id"]), output_dir=str(OUTPUT_ROOT / job_id))
    background_tasks.add_task(_background_generate, job_id, payload)
    return {"job_id": job_id, "series_slug": series_row["slug"], "status": "pending"}


@app.get("/episodes/{job_id}")
def api_get_episode_status(job_id: str) -> Dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    selected_title = None
    if job.get("episode_id"):
        conn = get_connection()
        try:
            row = conn.execute("SELECT selected_title FROM episodes WHERE id = ?", (job["episode_id"],)).fetchone()
            if row:
                selected_title = row["selected_title"]
        finally:
            conn.close()

    manifest = None
    if job.get("manifest_path") and Path(job["manifest_path"]).exists():
        manifest = json.loads(Path(job["manifest_path"]).read_text(encoding="utf-8"))

    out_dir = Path(job["output_dir"]) if job.get("output_dir") else None
    artifacts = sorted(p.name for p in out_dir.iterdir() if p.is_file()) if out_dir and out_dir.exists() else []

    return {
        "job_id": job["job_id"],
        "stage": job["stage"],
        "status": job["status"],
        "error": job.get("error"),
        "selected_title": selected_title,
        "artifacts": artifacts,
        "upload_manifest": manifest,
    }


@app.get("/episodes/{job_id}/files/{filename}")
def api_get_episode_file(job_id: str, filename: str) -> FileResponse:
    job = get_job(job_id)
    if not job or not job.get("output_dir"):
        raise HTTPException(status_code=404, detail="Job or output directory not found")

    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    allowed_ext = {".mp4", ".png", ".jpg", ".json", ".wav"}
    out_dir = Path(job["output_dir"]).resolve()
    target = (out_dir / filename).resolve()
    if out_dir not in target.parents or not target.is_file() or target.suffix.lower() not in allowed_ext:
        raise HTTPException(status_code=404, detail=f"File not found: {filename}")

    return FileResponse(path=str(target))


@app.post("/episodes/{job_id}/publish")
def api_publish_episode(job_id: str, payload: PublishRequest) -> Dict[str, Any]:
    job = get_job(job_id)
    if not job or not job.get("manifest_path"):
        raise HTTPException(status_code=404, detail="Completed job manifest not found")
    mp = Path(job["manifest_path"])
    if not mp.exists():
        raise HTTPException(status_code=404, detail="upload_manifest.json missing")
    return publish_for_review(manifest_path=mp, dry_run=payload.dry_run, privacy=payload.privacy)
