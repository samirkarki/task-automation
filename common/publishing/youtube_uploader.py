#!/usr/bin/env python3
"""
YouTube Shorts Uploader via YouTube Data API v3 with OAuth2.
Handles resumable video uploads, metadata injection, and automated pinned comment posting.
"""

import json
import logging
import os
import sys
from pathlib import Path
from typing import Dict, Any, Optional, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.env_loader import load_project_env

load_project_env()

os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
logger = logging.getLogger("common.publishing.youtube")

SECRETS_DIR = PROJECT_ROOT / "secrets"


def resolve_youtube_token_path() -> Path:
    """Discovers youtube_token.json anchored to PROJECT_ROOT."""
    env_token = os.getenv("YOUTUBE_TOKEN_FILE")
    if env_token:
        p = Path(env_token)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        if p.exists() and p.stat().st_size > 10:
            return p.resolve()

    canonical = (SECRETS_DIR / "youtube_token.json").resolve()
    if canonical.exists() and canonical.stat().st_size > 10:
        return canonical

    # Search candidates across subdirectories and unify to canonical
    candidates = [
        PROJECT_ROOT / "youtube_token.json",
        Path.cwd() / "secrets" / "youtube_token.json",
        Path.cwd() / "youtube_token.json",
        PROJECT_ROOT / "ayurveda-content" / "orchestrator" / "secrets" / "youtube_token.json",
        PROJECT_ROOT / "clipping" / "secrets" / "youtube_token.json",
    ]
    for p in candidates:
        if p.exists() and p.stat().st_size > 10:
            try:
                SECRETS_DIR.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copyfile(str(p), str(canonical))
                logger.info(f"Unified existing YouTube token from {p} -> {canonical}")
            except Exception:
                pass
            return canonical

    return canonical


def resolve_youtube_client_secrets_path() -> Path:
    """Returns the standardized path for client_secrets.json anchored to PROJECT_ROOT."""
    env_secret = os.getenv("YOUTUBE_CLIENT_SECRETS_FILE")
    if env_secret:
        p = Path(env_secret)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        if p.exists() and p.stat().st_size > 10:
            return p.resolve()

    canonical = (SECRETS_DIR / "client_secrets.json").resolve()
    if canonical.exists() and canonical.stat().st_size > 10:
        return canonical

    candidates = [
        Path.cwd() / "secrets" / "client_secrets.json",
        Path.cwd() / "client_secrets.json",
        PROJECT_ROOT / "client_secrets.json",
        PROJECT_ROOT / "ayurveda-content" / "orchestrator" / "secrets" / "client_secrets.json",
        PROJECT_ROOT / "clipping" / "secrets" / "client_secrets.json",
    ]
    for p in candidates:
        if p.exists() and p.stat().st_size > 10:
            try:
                SECRETS_DIR.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copyfile(str(p), str(canonical))
                logger.info(f"Unified existing client_secrets from {p} -> {canonical}")
            except Exception:
                pass
            return canonical

    return canonical


DEFAULT_CLIENT_SECRETS = str(resolve_youtube_client_secrets_path())
DEFAULT_TOKEN_FILE = str(resolve_youtube_token_path())

YOUTUBE_CLIENT_SECRETS = os.getenv("YOUTUBE_CLIENT_SECRETS_FILE", DEFAULT_CLIENT_SECRETS)
YOUTUBE_TOKEN_FILE = os.getenv("YOUTUBE_TOKEN_FILE", DEFAULT_TOKEN_FILE)
DEFAULT_PRIVACY = os.getenv("YOUTUBE_PRIVACY_STATUS", "public")
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]


def get_authenticated_service():
    """Returns authenticated YouTube Data API client or None if unconfigured."""
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        logger.warning("Google API client not installed. Run: pip install google-api-python-client google-auth-oauthlib")
        return None

    token_path = resolve_youtube_token_path()
    secrets_path = resolve_youtube_client_secrets_path()
    creds = None

    if token_path.exists() and token_path.stat().st_size > 10:
        logger.info(f"Loading existing YouTube token from: {token_path}")
        try:
            # Load credentials without rigid scope constraint to avoid rejection of prior tokens
            creds = Credentials.from_authorized_user_file(str(token_path))
        except Exception as e:
            logger.warning(f"Existing token file invalid ({e}).")

    if creds and not creds.valid:
        if creds.refresh_token:
            try:
                from google.auth.transport.requests import Request
                logger.info("YouTube access token expired. Refreshing via refresh_token...")
                creds.refresh(Request())
                with open(token_path, "w", encoding="utf-8") as token_out:
                    token_out.write(creds.to_json())
                logger.info(f"[+] Successfully refreshed YouTube token at {token_path}")
            except Exception as e:
                logger.error(
                    f"Failed to refresh YouTube OAuth token: {e}\n"
                    "Note: In Google Cloud Console, if your OAuth consent screen is in 'Testing' mode, "
                    "refresh tokens expire automatically after 7 days.\n"
                    "Fix: Re-authenticate, and in Google Cloud Console -> 'OAuth consent screen', click 'Publish App'."
                )
                creds = None
        else:
            creds = None

    if not creds:
        if not secrets_path.exists() or secrets_path.stat().st_size < 10:
            logger.warning(f"YouTube client_secrets file not found. Searched candidate paths around: {secrets_path}")
            return None

        logger.info(f"Authenticating YouTube OAuth with client secret: {secrets_path}")
        try:
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), YOUTUBE_SCOPES)
            creds = flow.run_local_server(port=0)
            token_path.parent.mkdir(parents=True, exist_ok=True)
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
            logger.info(f"[+] Saved newly authenticated token to: {token_path}")
        except Exception as local_err:
            logger.info("No desktop browser detected. Switching to headless console authorization...")
            try:
                redirect_uri = "http://localhost:8080/"
                flow = InstalledAppFlow.from_client_secrets_file(
                    str(secrets_path),
                    scopes=YOUTUBE_SCOPES,
                    redirect_uri=redirect_uri,
                )
                auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
                print("\n" + "=" * 70)
                print("      HEADLESS YOUTUBE AUTHENTICATION (NO BROWSER NEEDED)")
                print("=" * 70)
                print("\nStep 1: Open this URL in any browser (phone or laptop):")
                print(auth_url)
                print("\nStep 2: Sign in and approve YouTube upload permissions.")
                print("Step 3: Copy the redirect URL (http://localhost:8080/?state=...&code=...) and paste below:")
                redirect_response = input("Paste redirected URL: ").strip()
                if redirect_response:
                    if not redirect_response.startswith("http"):
                        redirect_response = "http://" + redirect_response
                    flow.fetch_token(authorization_response=redirect_response)
                    creds = flow.credentials
                    token_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(token_path, "w", encoding="utf-8") as f:
                        f.write(creds.to_json())
                    logger.info(f"[+] Saved newly authenticated token to: {token_path}")
            except Exception as headless_err:
                logger.error(f"Failed to authenticate with YouTube: {headless_err}")
                return None

    return build("youtube", "v3", credentials=creds)


def upload_short_to_youtube(
    video_path: Path,
    metadata: Dict[str, Any],
    privacy: Optional[str] = None,
    dry_run: bool = False,
    is_short: bool = True,
    category_id: str = "26",
    contains_synthetic_media: bool = False,
    thumbnail_path: Optional[Path] = None,
    playlist_id: Optional[str] = None,
    pinned_comment: Optional[str] = None,
) -> Optional[str]:
    """
    Uploads vertical Shorts or long-form 16:9 MP4 videos to YouTube via Data API v3.
    Set is_short=False for long-form episodes so '#Shorts' is not appended to the title.
    """
    video_path = Path(video_path).resolve()
    if not video_path.exists():
        logger.error(f"Video file not found: {video_path}")
        return None

    privacy_status = (privacy or DEFAULT_PRIVACY).lower()
    if privacy_status not in ("public", "unlisted", "private"):
        privacy_status = "unlisted" if not is_short else "public"

    raw_title = metadata.get("title", metadata.get("title_a", "Ayurvedic Insights #Shorts")).strip()
    if is_short:
        if "#Shorts" not in raw_title and "#shorts" not in raw_title:
            # Guarantee "#Shorts" fits within YouTube's 100 character limit without truncation
            max_base_len = 100 - len(" #Shorts")
            title = f"{raw_title[:max_base_len].rstrip()} #Shorts"
        else:
            title = raw_title[:100]
    else:
        title = raw_title[:100]

    description = metadata.get("description", metadata.get("description_a", ""))
    tags = metadata.get("tags", ["Shorts", "Health", "Ayurveda"] if is_short else ["Podcast", "Economics", "AI"])

    if dry_run:
        kind = "YouTube Shorts" if is_short else "YouTube Video"
        logger.info(
            f"[DRY-RUN] Would upload {video_path.name} to {kind} (privacy={privacy_status}, "
            f"containsSyntheticMedia={contains_synthetic_media}):\n  Title: {title}"
        )
        return "dry_run_yt_id"

    service = get_authenticated_service()
    if not service:
        logger.warning("YouTube service unauthenticated. Skipping YouTube upload.")
        return None

    try:
        from googleapiclient.http import MediaFileUpload

        status_body: Dict[str, Any] = {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        }
        if contains_synthetic_media:
            status_body["containsSyntheticMedia"] = True

        body = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": str(category_id),
            },
            "status": status_body,
        }

        media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
        request = service.videos().insert(part="snippet,status", body=body, media_body=media)

        logger.info(f"Uploading {video_path.name} to YouTube (privacy={privacy_status})...")
        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                logger.info(f"Upload progress: {int(status.progress() * 100)}%")

        video_id = response.get("id")
        logger.info(f"Successfully uploaded to YouTube! Video ID: {video_id} (https://youtu.be/{video_id})")

        # Optional custom thumbnail upload (16:9 episodes)
        if video_id and thumbnail_path:
            thumb_p = Path(thumbnail_path).resolve()
            if thumb_p.exists():
                try:
                    mime = "image/png" if thumb_p.suffix.lower() == ".png" else "image/jpeg"
                    service.thumbnails().set(
                        videoId=video_id,
                        media_body=MediaFileUpload(str(thumb_p), mimetype=mime),
                    ).execute()
                    logger.info(f"Uploaded custom thumbnail: {thumb_p.name}")
                except Exception as te:
                    logger.warning(f"Could not set custom thumbnail for {video_id}: {te}")

        # Optional playlist assignment
        if video_id and playlist_id:
            try:
                service.playlistItems().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {"kind": "youtube#video", "videoId": video_id},
                        }
                    },
                ).execute()
                logger.info(f"Added {video_id} to playlist {playlist_id}")
            except Exception as pe:
                logger.warning(f"Could not add {video_id} to playlist {playlist_id}: {pe}")

        # Optional comment draft posting (note: YouTube API cannot pin programmatically)
        if video_id and pinned_comment and privacy_status != "private":
            try:
                service.commentThreads().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": video_id,
                            "topLevelComment": {"snippet": {"textOriginal": pinned_comment}},
                        }
                    },
                ).execute()
                logger.info(f"Posted top-level comment draft on {video_id}")
            except Exception as ce:
                logger.warning(f"Could not post comment on {video_id}: {ce}")

        return video_id
    except Exception as e:
        logger.error(f"Failed to upload video to YouTube: {e}")
        return None


# Alias for generic video uploads
upload_video_to_youtube = upload_short_to_youtube

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="YouTube Video Uploader & Authentication Tool")
    parser.add_argument("--test", action="store_true", help="Verify YouTube API connection and print channel info")
    parser.add_argument("--reauth", action="store_true", help="Force new authentication flow")
    parser.add_argument("--video", type=str, default=None, help="Path to video file (.mp4) to upload")
    parser.add_argument("--title", type=str, default=None, help="Title of the video (ensure #Shorts is included for vertical videos)")
    parser.add_argument("--description", type=str, default="Ayurvedic Wellness & Longevity Secrets\n\n#Ayurveda #Wellness #Health #Shorts", help="Description of the video")
    parser.add_argument("--tags", type=str, default="Ayurveda,Health,Wellness,Shorts", help="Comma-separated tags")
    parser.add_argument("--privacy", type=str, choices=["public", "unlisted", "private"], default="unlisted", help="YouTube privacy status (default: unlisted)")
    parser.add_argument("--dry-run", action="store_true", help="Simulate upload without pushing to YouTube")
    args = parser.parse_args()

    token_p = resolve_youtube_token_path()
    if args.reauth and token_p.exists():
        logger.info(f"Removing expired/existing token: {token_p}")
        token_p.unlink()

    # Upload flow if --video is provided
    if args.video:
        target_path = Path(args.video).resolve()
        if not target_path.exists():
            print(f"❌ Error: Video file not found at {target_path}")
            sys.exit(1)

        upload_title = args.title or f"{target_path.stem.replace('_', ' ').title()} #Shorts"
        upload_tags = [t.strip() for t in args.tags.split(",") if t.strip()]

        print("\n" + "=" * 65)
        print(f"🚀 Uploading Video to YouTube ({args.privacy.upper()}):")
        print(f"   File:        {target_path.name}")
        print(f"   Title:       {upload_title}")
        print(f"   Privacy:     {args.privacy}")
        print(f"   Dry Run:     {args.dry_run}")
        print("=" * 65 + "\n")

        v_id = upload_short_to_youtube(
            video_path=target_path,
            metadata={
                "title": upload_title,
                "description": args.description,
                "tags": upload_tags,
            },
            privacy=args.privacy,
            dry_run=args.dry_run,
        )

        if v_id:
            print("\n" + "=" * 65)
            print(f"✅ Video successfully published!")
            print(f"   YouTube URL: https://youtu.be/{v_id}")
            print(f"   Privacy:     {args.privacy}")
            print("=" * 65 + "\n")
            sys.exit(0)
        else:
            print("❌ Video upload failed. Check logs above.")
            sys.exit(1)

    # Diagnostic / verification flow
    service = get_authenticated_service()
    if service:
        try:
            resp = service.channels().list(mine=True, part="snippet").execute()
            items = resp.get("items", [])
            if items:
                ch_title = items[0]["snippet"]["title"]
                ch_id = items[0]["id"]
                print("\n" + "=" * 65)
                print(f"✅ SUCCESS! Authenticated with YouTube Channel:")
                print(f"   Title: {ch_title}")
                print(f"   ID:    {ch_id}")
                print("=" * 65 + "\n")
            else:
                print("✅ Successfully authenticated with YouTube API (no channel found on this account).")
        except Exception as e:
            print(f"❌ Authenticated credentials failed API query: {e}")
    else:
        print("❌ YouTube authentication failed.")
