#!/usr/bin/env python3
"""
SQLite Database Layer for the Automated AI Podcast Service (podcast/data/podcast.db).
Manages permanent host config reference, recurring guests, multi-episode series,
ingested topics with fact sheets, rendered episodes, and FastAPI job state.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PODCAST_ROOT = Path(__file__).resolve().parent
DATA_DIR = PODCAST_ROOT / "data"
DB_PATH = DATA_DIR / "podcast.db"

HOST_PROFILE: Dict[str, Any] = {
    "id": "maya",
    "display_name": "Maya Lin",
    "voice_id": "af_heart",
    "portraits_dir": str(PODCAST_ROOT / "assets" / "characters" / "maya"),
    "persona_prompt": (
        "You are Maya Lin, a sharp, skeptical editor in her early 30s hosting an English "
        "economics-and-technology podcast for US, UK, Canada, and Australia audiences. "
        "You constantly ask 'who actually pays for this?', demand receipts from verified "
        "numbers, keep explanations crisp and plainspoken, and never hype or give "
        "personalized financial or medical advice."
    ),
}

DEFAULT_GUESTS: List[Dict[str, Any]] = [
    {
        "id": "daniel",
        "display_name": "Daniel Okafor",
        "voice_id": "am_michael",
        "portraits_dir": str(PODCAST_ROOT / "assets" / "guests" / "daniel"),
        "persona_prompt": (
            "You are Daniel Okafor, a pragmatic cloud infrastructure and AI economics analyst "
            "in his mid-30s. You break down GPU capex, enterprise SaaS pricing, inference costs, "
            "and operating margins clearly, pushing back on overly cynical takes with unit-economics "
            "reasoning grounded strictly in the provided fact sheet."
        ),
        "active": 1,
    },
    {
        "id": "claire",
        "display_name": "Claire Bennett",
        "voice_id": "bf_emma",
        "portraits_dir": str(PODCAST_ROOT / "assets" / "guests" / "claire"),
        "persona_prompt": (
            "You are Claire Bennett, a British household-finance and rates economist in her early 40s. "
            "You translate central bank moves, mortgage resets, rent inflation, and utility pricing "
            "into what working families actually feel at the checkout or in their paycheck."
        ),
        "active": 1,
    },
    {
        "id": "rohan",
        "display_name": "Rohan Kulkarni",
        "voice_id": "bm_george",
        "portraits_dir": str(PODCAST_ROOT / "assets" / "guests" / "rohan"),
        "persona_prompt": (
            "You are Rohan Kulkarni, a South Asian trade, energy, and supply-chain strategist in "
            "his late 30s. You connect freight rates, tariffs, grid bottlenecks, and energy contracts "
            "to consumer prices and corporate margins with calm precision."
        ),
        "active": 1,
    },
]

DEFAULT_SERIES: List[Dict[str, Any]] = [
    {
        "slug": "ai-cloud-economics",
        "title": "AI & Cloud Economics",
        "guest_id": "daniel",
        "playlist_title": "AI & Cloud Economics — Who Pays the Bill?",
        "youtube_playlist_id": "",
        "accent_hex": "#2563EB",
        "offer_key": "ai_cloud_brief",
        "planned_episodes": 4,
        "target_mode": "standard_5m",
        "status": "active",
    },
    {
        "slug": "household-costs-rates",
        "title": "Household Costs & Rates",
        "guest_id": "claire",
        "playlist_title": "Household Costs & Rates — Follow the Bill",
        "youtube_playlist_id": "",
        "accent_hex": "#059669",
        "offer_key": "household_rates_toolkit",
        "planned_episodes": 4,
        "target_mode": "standard_5m",
        "status": "active",
    },
    {
        "slug": "trade-energy-supply",
        "title": "Trade, Energy & Supply",
        "guest_id": "rohan",
        "playlist_title": "Trade, Energy & Supply — The Margin Squeeze",
        "youtube_playlist_id": "",
        "accent_hex": "#D97706",
        "offer_key": "supply_energy_digest",
        "planned_episodes": 4,
        "target_mode": "standard_5m",
        "status": "active",
    },
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Path = DB_PATH) -> Path:
    """Creates tables if missing and idempotently seeds default guests and series."""
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guests (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                persona_prompt TEXT NOT NULL,
                voice_id TEXT NOT NULL,
                portraits_dir TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS series (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                guest_id TEXT NOT NULL,
                playlist_title TEXT NOT NULL,
                youtube_playlist_id TEXT DEFAULT '',
                accent_hex TEXT NOT NULL,
                offer_key TEXT NOT NULL,
                planned_episodes INTEGER NOT NULL DEFAULT 4,
                target_mode TEXT NOT NULL DEFAULT 'standard_5m',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                FOREIGN KEY (guest_id) REFERENCES guests(id)
            );

            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                source_url TEXT NOT NULL,
                headline TEXT NOT NULL,
                fact_sheet_json TEXT NOT NULL,
                rpm_score REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL,
                FOREIGN KEY (series_id) REFERENCES series(id)
            );

            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                guest_id TEXT NOT NULL,
                episode_number INTEGER NOT NULL,
                topic_id INTEGER,
                hook_style TEXT,
                layout_preset TEXT,
                selected_title TEXT,
                script_json TEXT,
                master_video_path TEXT,
                thumbnail_path TEXT,
                shorts_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                FOREIGN KEY (series_id) REFERENCES series(id),
                FOREIGN KEY (guest_id) REFERENCES guests(id),
                FOREIGN KEY (topic_id) REFERENCES topics(id)
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                series_id INTEGER,
                episode_id INTEGER,
                stage TEXT NOT NULL DEFAULT 'queued',
                status TEXT NOT NULL DEFAULT 'pending',
                output_dir TEXT,
                manifest_path TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (series_id) REFERENCES series(id),
                FOREIGN KEY (episode_id) REFERENCES episodes(id)
            );
            """
        )

        now = utc_now_iso()
        for g in DEFAULT_GUESTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO guests (id, display_name, persona_prompt, voice_id, portraits_dir, active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (g["id"], g["display_name"], g["persona_prompt"], g["voice_id"], g["portraits_dir"], g["active"], now),
            )

        for s in DEFAULT_SERIES:
            conn.execute(
                """
                INSERT OR IGNORE INTO series
                    (slug, title, guest_id, playlist_title, youtube_playlist_id, accent_hex, offer_key, planned_episodes, target_mode, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s["slug"],
                    s["title"],
                    s["guest_id"],
                    s["playlist_title"],
                    s["youtube_playlist_id"],
                    s["accent_hex"],
                    s["offer_key"],
                    s["planned_episodes"],
                    s["target_mode"],
                    s["status"],
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


# --- Guest helpers ---

def list_guests(db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute("SELECT * FROM guests ORDER BY created_at ASC, id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_guest(guest_id: str, db_path: Path = DB_PATH) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone()
        return row_to_dict(row)
    finally:
        conn.close()


def upsert_guest(
    guest_id: str,
    display_name: str,
    persona_prompt: str,
    voice_id: str,
    portraits_dir: Optional[str] = None,
    active: int = 1,
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    resolved_dir = portraits_dir or str(PODCAST_ROOT / "assets" / "guests" / guest_id)
    now = utc_now_iso()
    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO guests (id, display_name, persona_prompt, voice_id, portraits_dir, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                display_name = excluded.display_name,
                persona_prompt = excluded.persona_prompt,
                voice_id = excluded.voice_id,
                portraits_dir = excluded.portraits_dir,
                active = excluded.active
            """,
            (guest_id, display_name, persona_prompt, voice_id, resolved_dir, int(bool(active)), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


# --- Series helpers ---

def list_series(db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute("SELECT * FROM series ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_series(identifier: str | int, db_path: Path = DB_PATH) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        if isinstance(identifier, int) or str(identifier).isdigit():
            row = conn.execute("SELECT * FROM series WHERE id = ?", (int(identifier),)).fetchone()
        else:
            row = conn.execute("SELECT * FROM series WHERE slug = ?", (str(identifier),)).fetchone()
        return row_to_dict(row)
    finally:
        conn.close()


def create_series(
    slug: str,
    title: str,
    guest_id: str,
    playlist_title: str,
    accent_hex: str,
    offer_key: str,
    youtube_playlist_id: str = "",
    planned_episodes: int = 4,
    target_mode: str = "standard_5m",
    status: str = "active",
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    now = utc_now_iso()
    conn = get_connection(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO series
                (slug, title, guest_id, playlist_title, youtube_playlist_id, accent_hex, offer_key, planned_episodes, target_mode, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slug,
                title,
                guest_id,
                playlist_title,
                youtube_playlist_id,
                accent_hex,
                offer_key,
                int(planned_episodes),
                target_mode,
                status,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM series WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


# --- Topic & Episode helpers ---

def insert_topic(
    series_id: int,
    source_url: str,
    headline: str,
    fact_sheet: Dict[str, Any],
    rpm_score: float,
    status: str = "new",
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    now = utc_now_iso()
    conn = get_connection(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO topics (series_id, source_url, headline, fact_sheet_json, rpm_score, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (series_id, source_url, headline, json.dumps(fact_sheet, ensure_ascii=False), float(rpm_score), status, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM topics WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def get_recent_episodes(
    series_id: Optional[int] = None,
    limit: int = 20,
    db_path: Path = DB_PATH,
) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        if series_id is not None:
            rows = conn.execute(
                "SELECT * FROM episodes WHERE series_id = ? ORDER BY id DESC LIMIT ?",
                (series_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM episodes ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def next_episode_number(series_id: int, db_path: Path = DB_PATH) -> int:
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(episode_number), 0) AS max_ep FROM episodes WHERE series_id = ?",
            (series_id,),
        ).fetchone()
        return int(row["max_ep"]) + 1
    finally:
        conn.close()


def create_episode(
    series_id: int,
    guest_id: str,
    episode_number: int,
    topic_id: Optional[int] = None,
    status: str = "pending",
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    now = utc_now_iso()
    conn = get_connection(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO episodes (series_id, guest_id, episode_number, topic_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (series_id, guest_id, episode_number, topic_id, status, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM episodes WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def update_episode(episode_id: int, db_path: Path = DB_PATH, **fields: Any) -> Optional[Dict[str, Any]]:
    if not fields:
        return None
    allowed = {
        "topic_id",
        "hook_style",
        "layout_preset",
        "selected_title",
        "script_json",
        "master_video_path",
        "thumbnail_path",
        "shorts_json",
        "status",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return None
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [episode_id]
    conn = get_connection(db_path)
    try:
        conn.execute(f"UPDATE episodes SET {set_clause} WHERE id = ?", values)
        conn.commit()
        row = conn.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
        return row_to_dict(row)
    finally:
        conn.close()


# --- Job tracking helpers ---

def create_job(job_id: str, series_id: Optional[int] = None, output_dir: Optional[str] = None, db_path: Path = DB_PATH) -> Dict[str, Any]:
    now = utc_now_iso()
    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO jobs (job_id, series_id, stage, status, output_dir, created_at, updated_at)
            VALUES (?, ?, 'queued', 'pending', ?, ?, ?)
            """,
            (job_id, series_id, output_dir, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def update_job(job_id: str, db_path: Path = DB_PATH, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {"episode_id", "stage", "status", "output_dir", "manifest_path", "error"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    updates["updated_at"] = utc_now_iso()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [job_id]
    conn = get_connection(db_path)
    try:
        conn.execute(f"UPDATE jobs SET {set_clause} WHERE job_id = ?", values)
        conn.commit()
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return row_to_dict(row)
    finally:
        conn.close()


def get_job(job_id: str, db_path: Path = DB_PATH) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return row_to_dict(row)
    finally:
        conn.close()
