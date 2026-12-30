"""
tiktok_scrape_comments.py

TAHAP 2 SAJA -- scrape comment + reply dari video_id yang sudah
ditemukan oleh tiktok_discover_videos.py, PAKAI DIRECT HTTP REQUEST
(TANPA browser sama sekali).

KENAPA HTTP REQUEST DI SINI (bukan Playwright):
    Endpoint /api/comment/list/ dan /api/comment/list/reply/ TERBUKTI
    masih bisa diakses langsung tanpa WAF challenge / captcha -- beda
    dari endpoint search/hashtag/profil yang butuh browser. Jadi di
    tahap ini kita gak perlu browser sama sekali, request polos jauh
    lebih cepat dan gak ada risiko captcha.

    Diadaptasi dari github.com/RomySaputraSihananda/tiktok-comment-scrapper,
    dengan tambahan field like_count (dari digg_count, yang di versi
    asli library gak di-extract).

INPUT:
    output/tiktok_bareksa_videos.csv   -- hasil tiktok_discover_videos.py
                                           (butuh kolom 'id')

OUTPUT:
    output/tiktok_bareksa_comments.csv  -- kolom: video_id, comment_id,
                                            parent_comment_id,
                                            author_username, text,
                                            like_count, reply_count,
                                            create_time
    tiktok_comments_checkpoint.json     -- checkpoint per-video (resumable)

CARA PAKAI:
    python3 tiktok_scrape_comments.py
    python3 tiktok_scrape_comments.py --limit 3          # testing cepat
    python3 tiktok_scrape_comments.py --input custom.csv --delay 3

REQUIREMENTS:
    requests
    jmespath
"""

import argparse
import csv
import json
import os
import time
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

import jmespath
from requests import Response, Session

OUTPUT_DIR = "output"
DEFAULT_INPUT_CSV = os.path.join(OUTPUT_DIR, "tiktok_bareksa_videos.csv")
COMMENTS_CSV = os.path.join(OUTPUT_DIR, "tiktok_bareksa_comments.csv")
COMMENTS_CHECKPOINT_PATH = "tiktok_comments_checkpoint.json"

COMMENT_CSV_FIELDNAMES = [
    "video_id",
    "comment_id",
    "parent_comment_id",
    "author_username",
    "text",
    "like_count",
    "reply_count",
    "create_time",
]

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_checkpoint(path: str, default: dict) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def _save_checkpoint(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def _append_rows_to_csv(path: str, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    file_exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# Comment scraper (adaptasi repo referensi + fix like_count)
# ---------------------------------------------------------------------------


class Comment:
    def __init__(
        self,
        comment_id: str,
        username: str,
        nickname: str,
        comment: str,
        create_time: str,
        avatar: str,
        total_reply: int,
        like_count: Optional[int] = 0,
        replies: Optional[List["Comment"]] = None,
    ) -> None:
        self.comment_id = comment_id
        self.username = username
        self.nickname = nickname
        self.comment = comment
        self.create_time = datetime.fromtimestamp(create_time).strftime("%Y-%m-%dT%H:%M:%S")
        self.avatar = avatar
        self.total_reply = total_reply
        # PATCH vs repo asli: field ini ditambahin, gak ada di versi original.
        self.like_count = like_count or 0
        self.replies = replies if replies is not None else []


class TiktokComment:
    BASE_URL = "https://www.tiktok.com"
    API_URL = "%s/api" % BASE_URL

    def __init__(self) -> None:
        self.__session = Session()
        self.__session.headers.update({"User-Agent": DEFAULT_UA})

    def __parse_comment(self, data: Dict[str, Any]) -> Comment:
        parsed: Dict[str, Any] = jmespath.search(
            """
            {
                comment_id: cid,
                username: user.unique_id,
                nickname: user.nickname,
                comment: text,
                create_time: create_time,
                avatar: user.avatar_thumb.url_list[0],
                total_reply: reply_comment_total,
                like_count: digg_count
            }
            """,
            data,
        )
        return Comment(
            **parsed,
            replies=list(self.get_all_replies(parsed.get("comment_id")))
            if parsed.get("total_reply")
            else [],
        )

    def get_all_replies(self, comment_id: str) -> Iterator[Comment]:
        page = 1
        while True:
            replies = self.get_replies(comment_id=comment_id, page=page)
            if not replies:
                break
            for reply in replies:
                yield reply
            page += 1

    def get_replies(self, comment_id: str, size: int = 50, page: int = 1) -> List[Comment]:
        response: Response = self.__session.get(
            "%s/comment/list/reply/" % self.API_URL,
            params={
                "aid": 1988,
                "comment_id": comment_id,
                "item_id": self.aweme_id,
                "count": size,
                "cursor": (page - 1) * size,
            },
        )
        try:
            payload = response.json()
        except Exception:
            return []
        return [self.__parse_comment(c) for c in (payload.get("comments") or [])]

    def get_comments(self, aweme_id: str, size: int = 50, page: int = 1) -> Dict[str, Any]:
        self.aweme_id = aweme_id
        response: Response = self.__session.get(
            "%s/comment/list/" % self.API_URL,
            params={"aid": 1988, "aweme_id": aweme_id, "count": size, "cursor": (page - 1) * size},
        )
        try:
            raw = response.json()
        except Exception:
            return {"comments": [], "has_more": 0}
        comments_raw = raw.get("comments") or []
        return {
            "comments": [self.__parse_comment(c) for c in comments_raw],
            "has_more": raw.get("has_more", 0),
        }

    def get_all_comments(self, aweme_id: str) -> List[Comment]:
        page = 1
        result = self.get_comments(aweme_id=aweme_id, page=page)
        all_comments = list(result["comments"])
        while result.get("has_more"):
            page += 1
            result = self.get_comments(aweme_id=aweme_id, page=page)
            if not result["comments"]:
                break
            all_comments.extend(result["comments"])
        return all_comments


def _flatten_comments(video_id: str, comments: List[Comment], parent_id: str = "") -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for c in comments:
        rows.append({
            "video_id": video_id,
            "comment_id": c.comment_id,
            "parent_comment_id": parent_id,
            "author_username": c.username,
            "text": (c.comment or "").replace("\n", " ").strip(),
            "like_count": c.like_count,
            "reply_count": c.total_reply or 0,
            "create_time": c.create_time,
        })
        if c.replies:
            rows.extend(_flatten_comments(video_id, c.replies, parent_id=c.comment_id))
    return rows


# ---------------------------------------------------------------------------
# Batch runner
# ---------------------------------------------------------------------------


def run_comment_scraping(
    input_csv: str,
    delay_seconds: float = 2.0,
    limit: Optional[int] = None,
) -> None:
    if not os.path.exists(input_csv):
        raise FileNotFoundError(
            f"{input_csv} belum ada. Jalankan tiktok_discover_videos.py dulu "
            f"buat menghasilkan file ini."
        )

    with open(input_csv, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        video_ids = [row["id"] for row in reader if row.get("id")]

    state = _load_checkpoint(COMMENTS_CHECKPOINT_PATH, default={"video_ids_done": []})
    done = set(str(x) for x in state["video_ids_done"])

    todo = [v for v in video_ids if str(v) not in done]
    print(f"[comments] {len(todo)} video tersisa dari {len(video_ids)} total")

    if limit:
        todo = todo[:limit]
        print(f"[comments] dibatasi ke {len(todo)} video (limit={limit})")

    scraper = TiktokComment()

    try:
        for i, video_id in enumerate(todo, 1):
            try:
                comments = scraper.get_all_comments(aweme_id=video_id)
                rows = _flatten_comments(video_id, comments)
                _append_rows_to_csv(COMMENTS_CSV, rows, COMMENT_CSV_FIELDNAMES)
                print(f"[comments] ({i}/{len(todo)}) video_id={video_id} -> {len(rows)} baris (termasuk reply)")

                done.add(str(video_id))
                state["video_ids_done"] = list(done)
                _save_checkpoint(COMMENTS_CHECKPOINT_PATH, state)
            except Exception as e:
                print(f"[comments] ERROR video_id={video_id}: {e}")

            if i < len(todo):
                time.sleep(delay_seconds)
    except KeyboardInterrupt:
        print("\n[comments] DIHENTIKAN (Ctrl+C). Checkpoint tersimpan, jalanin lagi buat lanjut.")
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default=DEFAULT_INPUT_CSV, help="CSV hasil tiktok_discover_videos.py (kolom 'id')")
    parser.add_argument("--delay", type=float, default=2.0, help="Jeda antar video (detik)")
    parser.add_argument("--limit", type=int, default=None, help="Batasi jumlah video (testing)")
    args = parser.parse_args()

    run_comment_scraping(input_csv=args.input, delay_seconds=args.delay, limit=args.limit)

    print(f"\n[done] SELESAI -> {COMMENTS_CSV}")


if __name__ == "__main__":
    main()