"""
YouTube comment scraper (YouTube Data API v3).

Target:
- Semua video dari channel di CHANNELS, bisa difilter per tahun dan keyword
- Ambil semua comment (top-level + reply) per video, lengkap dengan metadata
  author_channel_id, like_count, total_reply_count, updated_at
- Ambil statistik video (view_count, like_count, comment_count)

Checkpoint-resumable: video yang sudah selesai diambil comment-nya dicatat
di checkpoint file, jadi kalau script mati di tengah jalan tinggal dijalankan
ulang tanpa mengulang video yang sudah selesai.

Cara jalankan :
    python youtube_scraper.py

Butuh YOUTUBE_API_KEY (dari Google Cloud Console, aktifkan YouTube Data API v3).
"""

import os
import json
import time
import argparse
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

API_KEY = os.environ.get("YOUTUBE_API_KEY", "")

# handle channel (pakai @handle, bukan channel_id, biar gampang)
CHANNELS = {
    "bareksa": {"handle": "@bareksasuperapp", "keyword_filter": None, "year_filter": None},
    # contoh dengan filter:
    # "contoh": {"handle": "@nama_channel", "keyword_filter": "bareksa", "year_filter": 2021},
}

OUTPUT_DIR = Path("output")
CHECKPOINT_FILE = OUTPUT_DIR / "checkpoint.json"
COMMENTS_CSV = OUTPUT_DIR / "youtube_comments.csv"
VIDEOS_CSV = OUTPUT_DIR / "youtube_videos.csv"

MAX_RETRIES = 5
SLEEP_ON_ERROR = 5


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def load_checkpoint() -> dict:
    if CHECKPOINT_FILE.exists():
        with open(CHECKPOINT_FILE, "r") as f:
            return json.load(f)
    return {"done_videos": [], "videos_collected": False}


def save_checkpoint(checkpoint: dict) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(checkpoint, f, indent=2)


def append_comments_csv(rows: list[dict]) -> None:
    if not rows:
        return
    df = pd.DataFrame(rows)
    header = not COMMENTS_CSV.exists()
    df.to_csv(COMMENTS_CSV, mode="a", index=False, header=header)


# ---------------------------------------------------------------------------
# API call wrapper dengan retry
# ---------------------------------------------------------------------------

def call_with_retry(request):
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return request.execute()
        except HttpError as e:
            reason = ""
            try:
                reason = e.error_details[0].get("reason", "") if e.error_details else ""
            except (IndexError, AttributeError, TypeError):
                reason = ""

            # error permanen, bukan soal quota/rate-limit -> jangan retry, lempar langsung
            permanent_reasons = {
                "commentsDisabled",
                "videoNotFound",
                "forbidden",
                "commentThreadNotFound",
            }
            if reason in permanent_reasons:
                raise

            if e.resp.status in (403, 429, 500, 503):
                print(f"  [retry {attempt}/{MAX_RETRIES}] {e.resp.status}: {reason or e}")
                time.sleep(SLEEP_ON_ERROR * attempt)
            else:
                raise
    raise RuntimeError("Max retries exceeded")


# ---------------------------------------------------------------------------
# Step 1: resolve channel_id dan ambil uploads playlist id
# ---------------------------------------------------------------------------

def get_uploads_playlist_id(youtube, handle: str) -> str:
    resp = call_with_retry(
        youtube.channels().list(part="contentDetails", forHandle=handle.lstrip("@"))
    )
    items = resp.get("items", [])
    if not items:
        raise ValueError(f"Channel dengan handle {handle} tidak ditemukan")
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


# ---------------------------------------------------------------------------
# Step 2: ambil semua video dari uploads playlist, filter tahun + keyword
# ---------------------------------------------------------------------------

def list_all_videos(youtube, uploads_playlist_id: str) -> list[dict]:
    videos = []
    next_page_token = None
    while True:
        resp = call_with_retry(
            youtube.playlistItems().list(
                part="snippet,contentDetails",
                playlistId=uploads_playlist_id,
                maxResults=50,
                pageToken=next_page_token,
            )
        )
        for item in resp.get("items", []):
            snippet = item["snippet"]
            videos.append(
                {
                    "video_id": item["contentDetails"]["videoId"],
                    "title": snippet["title"],
                    "description": snippet.get("description", ""),
                    "published_at": snippet["publishedAt"],
                }
            )
        next_page_token = resp.get("nextPageToken")
        if not next_page_token:
            break
    return videos


def attach_video_statistics(youtube, videos: list[dict]) -> list[dict]:
    """Tambahkan view_count, like_count, comment_count ke tiap video (batch 50 id/call)."""
    stats_by_id = {}
    video_ids = [v["video_id"] for v in videos]
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        resp = call_with_retry(
            youtube.videos().list(part="statistics", id=",".join(batch))
        )
        for item in resp.get("items", []):
            stats_by_id[item["id"]] = item.get("statistics", {})

    for v in videos:
        stats = stats_by_id.get(v["video_id"], {})
        v["view_count"] = stats.get("viewCount")
        v["like_count"] = stats.get("likeCount")
        v["comment_count"] = stats.get("commentCount")
    return videos


def filter_videos(videos: list[dict], year: int | None, keyword: str | None) -> list[dict]:
    filtered = []
    for v in videos:
        if year is not None:
            published = datetime.fromisoformat(v["published_at"].replace("Z", "+00:00"))
            if published.year != year:
                continue
        if keyword:
            haystack = (v["title"] + " " + v["description"]).lower()
            if keyword.lower() not in haystack:
                continue
        filtered.append(v)
    return filtered


# ---------------------------------------------------------------------------
# Step 3: ambil semua comment (top-level + reply) dari satu video
# ---------------------------------------------------------------------------

def get_video_comments(youtube, video_id: str, channel_label: str) -> list[dict]:
    rows = []
    next_page_token = None
    while True:
        try:
            resp = call_with_retry(
                youtube.commentThreads().list(
                    part="snippet,replies",
                    videoId=video_id,
                    maxResults=100,
                    pageToken=next_page_token,
                    textFormat="plainText",
                )
            )
        except HttpError as e:
            # comment disabled di video ini
            if e.resp.status == 403:
                print(f"  comment disabled untuk video {video_id}")
                return rows
            raise

        for item in resp.get("items", []):
            top = item["snippet"]["topLevelComment"]["snippet"]
            total_reply_count = item["snippet"]["totalReplyCount"]
            rows.append(
                {
                    "channel_source": channel_label,
                    "video_id": video_id,
                    "comment_id": item["snippet"]["topLevelComment"]["id"],
                    "parent_id": None,
                    "author": top["authorDisplayName"],
                    "author_channel_id": top.get("authorChannelId", {}).get("value"),
                    "text": top["textDisplay"],
                    "like_count": top["likeCount"],
                    "total_reply_count": total_reply_count,
                    "published_at": top["publishedAt"],
                    "updated_at": top["updatedAt"],
                    "is_reply": False,
                }
            )

            # replies yang sudah include di response (kalau ada)
            for reply in item.get("replies", {}).get("comments", []):
                rs = reply["snippet"]
                rows.append(
                    {
                        "channel_source": channel_label,
                        "video_id": video_id,
                        "comment_id": reply["id"],
                        "parent_id": rs["parentId"],
                        "author": rs["authorDisplayName"],
                        "author_channel_id": rs.get("authorChannelId", {}).get("value"),
                        "text": rs["textDisplay"],
                        "like_count": rs["likeCount"],
                        "total_reply_count": None,
                        "published_at": rs["publishedAt"],
                        "updated_at": rs["updatedAt"],
                        "is_reply": True,
                    }
                )

            # kalau reply count > yang di-include response, tarik manual
            fetched_replies = len(item.get("replies", {}).get("comments", []))
            if total_reply_count > fetched_replies:
                rows.extend(
                    get_remaining_replies(
                        youtube,
                        item["snippet"]["topLevelComment"]["id"],
                        channel_label,
                        video_id,
                    )
                )

        next_page_token = resp.get("nextPageToken")
        if not next_page_token:
            break

    return rows


def get_remaining_replies(youtube, parent_id: str, channel_label: str, video_id: str) -> list[dict]:
    rows = []
    next_page_token = None
    while True:
        resp = call_with_retry(
            youtube.comments().list(
                part="snippet",
                parentId=parent_id,
                maxResults=100,
                pageToken=next_page_token,
                textFormat="plainText",
            )
        )
        for item in resp.get("items", []):
            rs = item["snippet"]
            rows.append(
                {
                    "channel_source": channel_label,
                    "video_id": video_id,
                    "comment_id": item["id"],
                    "parent_id": rs["parentId"],
                    "author": rs["authorDisplayName"],
                    "author_channel_id": rs.get("authorChannelId", {}).get("value"),
                    "text": rs["textDisplay"],
                    "like_count": rs["likeCount"],
                    "total_reply_count": None,
                    "published_at": rs["publishedAt"],
                    "updated_at": rs["updatedAt"],
                    "is_reply": True,
                }
            )
        next_page_token = resp.get("nextPageToken")
        if not next_page_token:
            break
    return rows


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def collect_target_videos(youtube) -> pd.DataFrame:
    all_videos = []
    for channel_label, cfg in CHANNELS.items():
        print(f"Mengambil daftar video channel {channel_label} ({cfg['handle']})...")
        uploads_id = get_uploads_playlist_id(youtube, cfg["handle"])
        videos = list_all_videos(youtube, uploads_id)
        filtered = filter_videos(videos, cfg["year_filter"], cfg["keyword_filter"])
        filter_desc = []
        if cfg["year_filter"]:
            filter_desc.append(f"tahun {cfg['year_filter']}")
        if cfg["keyword_filter"]:
            filter_desc.append(f"keyword '{cfg['keyword_filter']}'")
        desc_str = " + ".join(filter_desc) if filter_desc else "tanpa filter (all time)"
        print(f"  total video: {len(videos)}, lolos filter ({desc_str}): {len(filtered)}")
        filtered = attach_video_statistics(youtube, filtered)
        for v in filtered:
            v["channel_source"] = channel_label
        all_videos.extend(filtered)

    df = pd.DataFrame(all_videos)
    OUTPUT_DIR.mkdir(exist_ok=True)
    df.to_csv(VIDEOS_CSV, index=False)
    return df


def run(api_key: str) -> None:
    youtube = build("youtube", "v3", developerKey=api_key)
    checkpoint = load_checkpoint()

    if VIDEOS_CSV.exists() and checkpoint.get("videos_collected"):
        videos_df = pd.read_csv(VIDEOS_CSV)
    else:
        videos_df = collect_target_videos(youtube)
        checkpoint["videos_collected"] = True
        save_checkpoint(checkpoint)

    done_videos = set(checkpoint.get("done_videos", []))
    remaining = videos_df[~videos_df["video_id"].isin(done_videos)]
    print(f"\nTotal video target: {len(videos_df)}, sudah selesai: {len(done_videos)}, "
          f"sisa: {len(remaining)}")

    for _, row in remaining.iterrows():
        video_id = row["video_id"]
        channel_source = row["channel_source"]
        print(f"Scraping comment video {video_id} ({channel_source}) - {row['title'][:60]}")
        try:
            comments = get_video_comments(youtube, video_id, channel_source)
            append_comments_csv(comments)
            print(f"  {len(comments)} comment tersimpan")
        except Exception as e:
            print(f"  GAGAL video {video_id}: {e}")
            print("  checkpoint disimpan, lanjut ke video berikutnya")
            continue

        checkpoint["done_videos"].append(video_id)
        save_checkpoint(checkpoint)

    print(f"\nSelesai. Total comment tersimpan di {COMMENTS_CSV}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-key", default=API_KEY, help="YouTube Data API v3 key")
    args = parser.parse_args()

    if not args.api_key:
        raise SystemExit(
            "API key belum diset. Export YOUTUBE_API_KEY atau pakai --api-key."
        )

    run(args.api_key)