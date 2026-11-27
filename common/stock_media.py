#!/usr/bin/env python3
"""
Unified Stock Video & Media Provider (Pexels, Pixabay, Wikimedia, & Curated CC0 Fallbacks)
Allows searching and downloading portrait (9:16) stock media assets.
Works with zero API keys out-of-the-box by leveraging curated CC0 nature & wellness video assets.
"""

import logging
import os
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import requests

from common.env_loader import load_project_env

load_project_env()

logger = logging.getLogger("common.stock_media")


def extract_concise_keywords(
    text: str,
    fallback_terms: Optional[List[str]] = None,
) -> List[str]:
    """
    Transforms multi-word descriptive phrases into punchy 1-2 word tags
    optimized for stock media APIs (Pixabay, Pexels, Wikimedia Commons),
    which perform strict matching where long sentences return 0 hits.
    """
    clean = re.sub(r"[^a-zA-Z0-9\s]", " ", (text or "").lower()).strip()
    stop_words = {
        "and", "the", "for", "with", "from", "that", "this", "these", "those",
        "photo", "cinematic", "video", "footage", "shot", "showing", "view",
        "dramatic", "modern", "luxury", "classified", "dark", "moody", "over",
        "into", "about", "after", "before",
    }
    words = [w for w in clean.split() if len(w) > 2 and w not in stop_words]

    candidates: List[str] = []
    if len(words) >= 2:
        candidates.append(f"{words[0]} {words[1]}")
    if words:
        candidates.append(words[0])
    if clean and len(clean.split()) <= 3 and clean not in candidates:
        candidates.append(clean)

    for fb in (fallback_terms or []):
        if fb not in candidates:
            candidates.append(fb)

    return candidates

# Curated High-Definition CC0 Public Domain Vertical Wellness / Nature Video URLs
# These serve as instant, zero-key fallbacks so anyone can test and render immediately!
CURATED_CC0_WELLNESS_VIDEOS = [
    # 1. Warm Herbal Tea / Steaming Pour
    "https://assets.mixkit.co/videos/preview/mixkit-hot-tea-poured-into-a-cup-42898-large.mp4",
    # 2. Pouring Water Into Clear Glass
    "https://assets.mixkit.co/videos/preview/mixkit-pouring-water-into-a-glass-41484-large.mp4",
    # 3. Slicing Fresh Lemon & Botanical Ingredients
    "https://assets.mixkit.co/videos/preview/mixkit-cutting-a-lemon-in-half-on-a-wooden-board-42930-large.mp4",
    # 4. Spices & Botanical Herbs in Mortar & Pestle
    "https://assets.mixkit.co/videos/preview/mixkit-mortar-and-pestle-with-herbs-and-spices-41525-large.mp4",
    # 5. Forest River Stream / Flowing Fresh Water
    "https://assets.mixkit.co/videos/preview/mixkit-river-stream-in-the-forest-42527-large.mp4",
    # 6. Cooking Warm Nutritious Food in Pan (Metabolic Flame)
    "https://assets.mixkit.co/videos/preview/mixkit-cooking-fresh-vegetables-in-a-pan-43410-large.mp4",
    # 7. Sunlight Rays Streaming Through Green Forest Trees
    "https://assets.mixkit.co/videos/preview/mixkit-sun-rays-shining-through-the-branches-of-a-tree-42528-large.mp4",
    # 8. Calm Breathing & Deep Vitality in Nature
    "https://assets.mixkit.co/videos/preview/mixkit-woman-doing-breathing-exercises-in-nature-42529-large.mp4",
    # 9. Eating Healthy Nourishing Meal
    "https://assets.mixkit.co/videos/preview/mixkit-eating-a-healthy-salad-bowl-43407-large.mp4",
    # 10. Peaceful Night Sky / Restful Sleep
    "https://assets.mixkit.co/videos/preview/mixkit-night-sky-with-stars-and-clouds-42531-large.mp4",
]


class PexelsClient:
    """Client for Pexels Video and Photo API."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("PEXELS_API_KEY", "").strip()

    @property
    def is_available(self) -> bool:
        return bool(self.api_key)

    def search_videos(
        self,
        query: str,
        orientation: str = "portrait",
        per_page: int = 5,
    ) -> List[Dict[str, Any]]:
        """Search Pexels for stock videos matching query and orientation."""
        if not self.is_available:
            return []

        url = "https://api.pexels.com/videos/search"
        headers = {"Authorization": self.api_key}
        params = {"query": query, "orientation": orientation, "per_page": per_page}

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=12)
            if resp.status_code == 200:
                return resp.json().get("videos", [])
        except Exception as e:
            logger.warning(f"Pexels query failed: {e}")
        return []

    def download_video(
        self,
        query: str,
        output_dir: Path,
        target_filename: Optional[str] = None,
        orientation: str = "portrait",
    ) -> Optional[Path]:
        videos = self.search_videos(query=query, orientation=orientation, per_page=5)
        if not videos:
            return None

        chosen = videos[0]
        v_files = chosen.get("video_files", [])

        target_vf = None
        for vf in v_files:
            h = vf.get("height", 0)
            w = vf.get("width", 0)
            if orientation == "portrait" and (h >= 1080 or (h >= 720 and h > w)):
                target_vf = vf
                break

        if not target_vf and v_files:
            target_vf = v_files[0]

        if not target_vf or not target_vf.get("link"):
            return None

        output_dir.mkdir(parents=True, exist_ok=True)
        fname = target_filename or f"pexels_{chosen['id']}.mp4"
        out_file = output_dir / fname

        if out_file.exists() and out_file.stat().st_size > 50000:
            return out_file

        try:
            dl_resp = requests.get(target_vf["link"], stream=True, timeout=40)
            if dl_resp.status_code == 200:
                with open(out_file, "wb") as f:
                    for chunk in dl_resp.iter_content(chunk_size=1024 * 64):
                        f.write(chunk)
                return out_file
        except Exception as e:
            logger.warning(f"Failed downloading Pexels video: {e}")

        return None


class PixabayClient:
    """Client for Pixabay Video API (free instant API key)."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("PIXABAY_API_KEY", "").strip()

    @property
    def is_available(self) -> bool:
        return bool(self.api_key)

    def search_videos(self, query: str, per_page: int = 10) -> List[Dict[str, Any]]:
        if not self.is_available:
            return []
        url = "https://pixabay.com/api/videos/"
        params = {
            "key": self.api_key,
            "q": query,
            "video_type": "all",
            "per_page": per_page,
        }
        try:
            r = requests.get(url, params=params, timeout=12)
            if r.status_code == 200:
                return r.json().get("hits", [])
        except Exception as e:
            logger.warning(f"Pixabay video search error: {e}")
        return []

    def download_video(
        self,
        query: str,
        output_dir: Path,
        target_filename: Optional[str] = None,
        orientation: str = "portrait",
    ) -> Optional[Path]:
        # Try full query first, then simplified fallback phrases if no hits found
        query_variants = extract_concise_keywords(query)
        if not query_variants:
            query_variants = [query.strip()]

        hits: List[Dict[str, Any]] = []
        matched_query = query.strip()
        for q_try in query_variants:
            hits = self.search_videos(q_try)
            if hits:
                matched_query = q_try
                logger.info(f"[Pixabay] Found {len(hits)} video results for query variant '{q_try}'")
                break

        if not hits:
            logger.warning(f"[Pixabay] No video hits found for '{query}' or fallback variants")
            return None

        # Prioritize matching orientation (portrait vs landscape) when available
        chosen = hits[0]
        for h in hits:
            vids = h.get("videos", {})
            target_v = vids.get("large") or vids.get("medium") or {}
            h_val = target_v.get("height", 0)
            w_val = target_v.get("width", 0)
            if orientation == "portrait" and h_val >= w_val and h_val > 0:
                chosen = h
                break
            if orientation == "landscape" and w_val > h_val and w_val >= 1280:
                chosen = h
                break

        vids = chosen.get("videos", {})
        target = vids.get("large") or vids.get("medium") or vids.get("small")
        if not target or not target.get("url"):
            return None

        output_dir.mkdir(parents=True, exist_ok=True)
        fname = target_filename or f"pixabay_{chosen['id']}.mp4"
        out_file = output_dir / fname

        if out_file.exists() and out_file.stat().st_size > 50000:
            return out_file

        logger.info(f"[Pixabay] Downloading video ID {chosen['id']} for '{matched_query}'...")
        try:
            r = requests.get(target["url"], stream=True, timeout=40)
            if r.status_code == 200:
                with open(out_file, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 64):
                        f.write(chunk)
                logger.info(f"[+] Downloaded Pixabay clip: {out_file.name} ({out_file.stat().st_size // 1024} KB)")
                return out_file
        except Exception as e:
            logger.warning(f"Failed downloading Pixabay video: {e}")
        return None

    def download_image(
        self,
        query: str,
        output_dir: Path,
        target_filename: Optional[str] = None,
        orientation: str = "horizontal",
    ) -> Optional[Path]:
        """Searches Pixabay photos API and downloads a matching photo."""
        if not self.is_available:
            return None
        url = "https://pixabay.com/api/"
        for q_try in extract_concise_keywords(query):
            params = {
                "key": self.api_key,
                "q": q_try,
                "image_type": "photo",
                "orientation": "horizontal" if orientation in ("landscape", "horizontal") else "vertical",
                "safesearch": "true",
                "per_page": 5,
            }
            try:
                r = requests.get(url, params=params, timeout=12)
                if r.status_code != 200:
                    continue
                hits = r.json().get("hits", [])
                if not hits:
                    continue
                chosen = hits[0]
                img_url = chosen.get("largeImageURL") or chosen.get("webformatURL")
                if not img_url:
                    continue
                output_dir.mkdir(parents=True, exist_ok=True)
                fname = target_filename or f"pixabay_{chosen['id']}.jpg"
                out_file = output_dir / fname
                if out_file.exists() and out_file.stat().st_size > 15000:
                    return out_file
                ir = requests.get(img_url, timeout=20)
                if ir.status_code == 200 and len(ir.content) > 15000:
                    out_file.write_bytes(ir.content)
                    return out_file
            except Exception as e:
                logger.warning(f"[Pixabay] Image fetch error for '{q_try}': {e}")
        return None


def download_curated_cc0_video(index: int, output_dir: Path, target_filename: Optional[str] = None) -> Optional[Path]:
    """Downloads a royalty-free CC0 public wellness video (zero API key required)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    url = CURATED_CC0_WELLNESS_VIDEOS[index % len(CURATED_CC0_WELLNESS_VIDEOS)]
    fname = target_filename or f"cc0_wellness_{index + 1}.mp4"
    out_file = output_dir / fname

    if out_file.exists() and out_file.stat().st_size > 50000:
        return out_file

    logger.info(f"Downloading zero-key CC0 wellness clip ({index + 1}/{len(CURATED_CC0_WELLNESS_VIDEOS)})...")
    try:
        r = requests.get(url, stream=True, timeout=30)
        if r.status_code == 200:
            with open(out_file, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 64):
                    f.write(chunk)
            logger.info(f"[+] Downloaded CC0 clip: {out_file.name}")
            return out_file
    except Exception as e:
        logger.warning(f"Could not download CC0 clip from {url}: {e}")
    return None


class WikimediaClient:
    """Zero-key CC0 public-domain photo client backed by Wikimedia Commons API."""

    API_URL = "https://commons.wikimedia.org/w/api.php"
    HEADERS = {"User-Agent": "TaskAutomationPodcast/1.0 (automated editorial B-roll)"}

    @property
    def is_available(self) -> bool:
        return True

    def download_image(
        self,
        query: str,
        output_dir: Path,
        target_filename: Optional[str] = None,
        orientation: str = "landscape",
        fallback_terms: Optional[List[str]] = None,
        min_bytes: int = 15000,
    ) -> Optional[Path]:
        output_dir.mkdir(parents=True, exist_ok=True)
        candidates = extract_concise_keywords(query, fallback_terms=fallback_terms)

        for q_try in candidates:
            params = {
                "action": "query",
                "generator": "search",
                "gsrsearch": f"{q_try} filetype:bitmap",
                "gsrnamespace": 6,
                "gsrlimit": 8,
                "format": "json",
                "prop": "imageinfo",
                "iiprop": "url|size",
                "iiurlwidth": 1600 if orientation == "landscape" else 1080,
            }
            try:
                r = requests.get(self.API_URL, params=params, headers=self.HEADERS, timeout=12)
                if r.status_code != 200:
                    continue
                pages = r.json().get("query", {}).get("pages", {})
                for _, page in pages.items():
                    ii = (page.get("imageinfo") or [{}])[0]
                    w = int(ii.get("width") or 0)
                    h = int(ii.get("height") or 0)
                    if orientation == "landscape" and h > 0 and w < h:
                        continue
                    if orientation == "portrait" and w > 0 and h < w:
                        continue
                    img_url = ii.get("thumburl") or ii.get("url")
                    if not img_url:
                        continue
                    clean_url = img_url.split("?")[0].lower()
                    if not clean_url.endswith((".jpg", ".jpeg", ".png")):
                        continue
                    ext = Path(clean_url).suffix or ".jpg"
                    fname = target_filename or f"wiki_{abs(hash(q_try)) % 100000}{ext}"
                    out_file = output_dir / fname
                    if out_file.exists() and out_file.stat().st_size > min_bytes:
                        return out_file
                    ir = requests.get(img_url, headers=self.HEADERS, timeout=15)
                    if ir.status_code == 200 and len(ir.content) >= min_bytes:
                        out_file.write_bytes(ir.content)
                        logger.info(f"[Wikimedia] Downloaded CC0 photo for '{q_try}': {out_file.name}")
                        return out_file
            except Exception as e:
                logger.warning(f"[Wikimedia] Fetch error for '{q_try}': {e}")
        return None


def fetch_editorial_broll(
    query: str,
    output_dir: Union[str, Path],
    stem: str = "broll",
    orientation: str = "landscape",
    prefer_video: bool = True,
    fallback_terms: Optional[List[str]] = None,
) -> Optional[Tuple[Path, str, str]]:
    """
    Editorial / podcast B-roll fallback chain (no wellness CC0 clips):
      1. Pixabay video/photo (if PIXABAY_API_KEY is configured)
      2. Pexels video (if PEXELS_API_KEY is configured)
      3. Wikimedia Commons CC0 photo (zero-key fallback)
    Returns (file_path, media_type, provider_name) or None (caller falls back to Pillow stat card).
    """
    out_p = Path(output_dir).resolve()
    out_p.mkdir(parents=True, exist_ok=True)

    pixabay = PixabayClient()
    if pixabay.is_available:
        if prefer_video:
            vid = pixabay.download_video(
                query=query,
                output_dir=out_p,
                target_filename=f"{stem}_pixabay.mp4",
                orientation=orientation,
            )
            if vid:
                return vid, "video", "pixabay"
        img = pixabay.download_image(
            query=query,
            output_dir=out_p,
            target_filename=f"{stem}_pixabay.jpg",
            orientation="horizontal" if orientation == "landscape" else "vertical",
        )
        if img:
            return img, "image", "pixabay"

    pexels = PexelsClient()
    if pexels.is_available and prefer_video:
        vid = pexels.download_video(
            query=query,
            output_dir=out_p,
            target_filename=f"{stem}_pexels.mp4",
            orientation=orientation,
        )
        if vid:
            return vid, "video", "pexels"

    wiki = WikimediaClient()
    img = wiki.download_image(
        query=query,
        output_dir=out_p,
        target_filename=f"{stem}_wiki.jpg",
        orientation=orientation,
        fallback_terms=fallback_terms or ["economics", "technology", "finance", "office", "energy"],
    )
    if img:
        return img, "image", "wikimedia"

    return None


def download_batch_stock_videos(
    queries: List[str],
    output_dir: Union[str, Path],
    orientation: str = "portrait",
) -> List[Path]:
    """
    Downloads stock videos with smart fallback order:
    1. Pexels (if PEXELS_API_KEY is present)
    2. Pixabay (if PIXABAY_API_KEY is present)
    3. Curated zero-key CC0 wellness clips (works out of the box with 0 keys!)
    """
    out_p = Path(output_dir).resolve()
    out_p.mkdir(parents=True, exist_ok=True)

    pexels = PexelsClient()
    pixabay = PixabayClient()

    downloaded: List[Path] = []
    for idx, q in enumerate(queries, 1):
        target_name = f"clip_{idx}.mp4"
        clip_path = None

        # 1. Try Pexels if configured
        if pexels.is_available:
            clip_path = pexels.download_video(q, out_p, target_filename=target_name, orientation=orientation)

        # 2. Try Pixabay if configured
        if not clip_path and pixabay.is_available:
            clip_path = pixabay.download_video(q, out_p, target_filename=target_name, orientation=orientation)

        # 3. Fallback to Curated Free CC0 Wellness Videos (Zero-Key)
        if not clip_path:
            clip_path = download_curated_cc0_video(idx - 1, out_p, target_filename=target_name)

        if clip_path:
            downloaded.append(clip_path)

    return downloaded
