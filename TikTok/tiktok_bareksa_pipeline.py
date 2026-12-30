"""
tiktok_bareksa_full_pipeline.py

Pipeline LENGKAP satu file, dua tahap dengan pendekatan BERBEDA di
tiap tahap (disengaja, bukan kebetulan):

    TAHAP 1 -- DISCOVERY video_id (PAKAI PLAYWRIGHT / browser asli):
        Kenapa browser di tahap ini: TikTok pasang WAF challenge
        ("Please wait...") di endpoint search & hashtag & halaman
        profil kalau diakses via HTTP request polos (request.Session()
        biasa) -- HTML yang dibalikin cuma challenge page, bukan data
        asli. Browser bisa nge-solve challenge itu otomatis (karena
        bisa jalanin JS), jadi kita PAKAI Playwright, buka halaman
        search "bareksa" dan hashtag #bareksa, biarkan browser fire
        request natural-nya sendiri, terus "nguping" (intercept)
        response JSON yang lewat -- SAMA PERSIS filosofi yang sudah
        terbukti jalan baik di scraping video sebelumnya
        (tiktok_intercept_scrape.py). TIDAK PERNAH bikin request
        sendiri di tahap ini.

        Kalau captcha muncul (beda dari WAF challenge di atas -- ini
        captcha visual yang butuh solve manual), script PAUSE dan
        nunggu kamu solve manual di jendela browser, sesuai
        kesepakatan sebelumnya.

    TAHAP 2 -- COMMENT + REPLY SCRAPING (PAKAI DIRECT HTTP REQUEST):
        Setelah semua video_id didapat dan browser DITUTUP, kita
        beralih total ke requests.Session() biasa -- TANPA browser
        sama sekali. Ini pendekatan yang SUDAH TERBUKTI jalan tanpa
        captcha (endpoint /api/comment/list/ dan
        /api/comment/list/reply/ ternyata masih bisa diakses langsung
        tanpa WAF challenge, beda dari endpoint search/profil).
        Diadaptasi dari github.com/RomySaputraSihananda/tiktok-comment-scrapper
        dengan tambahan field like_count.

    TAHAP 3 -- DEDUPE: dipanggil SEKALI di akhir tiap tahap (bukan
        tiap kali append baris) -- baca ulang CSV, buang baris
        duplikat, tulis ulang bersih.

CARA PAKAI:
    # Full run: discovery via search+hashtag, lalu scrape semua comment
    python3 tiktok_bareksa_full_pipeline.py

    # Custom search query / hashtag
    python3 tiktok_bareksa_full_pipeline.py --search-query "bareksa" --hashtag "bareksa"

    # Testing cepat: batasi video yang di-scrape comment-nya
    python3 tiktok_bareksa_full_pipeline.py --limit 3

    # Kalau video CSV sudah ada (mau ulang comment scraping aja)
    python3 tiktok_bareksa_full_pipeline.py --skip-discovery

    # Kalau mau discovery doang, comment scraping nanti terpisah
    python3 tiktok_bareksa_full_pipeline.py --skip-comments

    # Lanjutin run yang di-Ctrl+C -- checkpoint otomatis resume,
    # tinggal jalanin command yang sama lagi.

REQUIREMENTS (pip install):
    playwright   (+ `playwright install chromium` sekali di awal)
    requests
    jmespath
    loguru
    pandas

OUTPUT:
    output/tiktok_bareksa_videos.csv     -- hasil tahap 1
    output/tiktok_bareksa_comments.csv   -- hasil tahap 2
    tiktok_discovery_checkpoint.json     -- checkpoint tahap 1
    tiktok_comments_checkpoint.json      -- checkpoint tahap 2
    tiktok_storage_state.json            -- session login (dibuat saat
                                             login manual pertama kali)
"""

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import quote

import jmespath
from loguru import logger
from requests import Response, Session

OUTPUT_DIR = "output"
VIDEOS_CSV = os.path.join(OUTPUT_DIR, "tiktok_bareksa_videos.csv")
COMMENTS_CSV = os.path.join(OUTPUT_DIR, "tiktok_bareksa_comments.csv")
DISCOVERY_CHECKPOINT_PATH = "tiktok_discovery_checkpoint.json"
COMMENTS_CHECKPOINT_PATH = "tiktok_comments_checkpoint.json"
STORAGE_STATE_PATH = "tiktok_storage_state.json"

VIDEO_CSV_FIELDNAMES = [
    "id",
    "url",
    "source",
    "desc",
    "author",
    "create_time",
    "play_count",
    "like_count",
    "comment_count",
    "share_count",
]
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
    "Chrome/142.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Helpers umum (checkpoint, CSV append, dedupe)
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
    if file_exists:
        # CSV lama bisa punya kolom lebih sedikit; ikuti header yang sudah ada.
        with open(path, "r", newline="", encoding="utf-8") as f:
            fieldnames = next(csv.reader(f))
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def _dedupe_csv(path: str, key_field: str) -> None:
    """Baca ulang CSV, buang baris key_field duplikat (keep yang PERTAMA),
    tulis ulang. Dipanggil SEKALI di akhir tahap, bukan tiap append."""
    if not os.path.exists(path):
        return
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)

    seen = set()
    deduped = []
    n_dropped = 0
    for row in rows:
        key = row.get(key_field)
        if key in seen:
            n_dropped += 1
            continue
        seen.add(key)
        deduped.append(row)

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(deduped)

    print(f"[dedupe] {path}: {n_dropped} baris duplikat dibuang, {len(deduped)} baris tersisa")


# ---------------------------------------------------------------------------
# TAHAP 1: Discovery video_id via Playwright network interception
# ---------------------------------------------------------------------------

CAPTCHA_SELECTORS = [
    'iframe[src*="captcha"]',
    'iframe[src*="verify"]',
    'div[class*="captcha"]',
    'div[id*="captcha"]',
    '[data-testid*="captcha"]',
    'text="Verifikasi untuk melanjutkan"',
    'text="Verify to continue"',
    'text=Drag the slider',
]

# Pola URL endpoint yang relevan buat discovery video -- dari halaman
# search DAN halaman hashtag, keduanya di-intercept dengan pola yang
# sama-sama dicek tiap response lewat.
VIDEO_LIST_URL_PATTERNS = [
    re.compile(r"/api/search/item"),
    re.compile(r"/api/search/general"),
    re.compile(r"/api/challenge/item_list"),  # endpoint hashtag/tag page
    re.compile(r"/api/post/item_list"),
]


class CaptchaBlocked(Exception):
    """Captcha muncul saat tidak ada orang yang bisa menyelesaikannya."""


async def _check_and_wait_captcha(page, context_label: str = "") -> bool:
    found = False
    for sel in CAPTCHA_SELECTORS:
        try:
            if await page.query_selector(sel):
                found = True
                break
        except Exception:
            continue
    if not found:
        return False

    if not sys.stdin.isatty():
        raise CaptchaBlocked(context_label)

    print("\n" + "=" * 60)
    print(f"[CAPTCHA TERDETEKSI] {context_label}")
    print("Silakan selesaikan captcha MANUAL di jendela browser.")
    print("Setelah selesai, tekan ENTER di sini untuk lanjut...")
    print("=" * 60)
    await asyncio.get_event_loop().run_in_executor(None, input)
    await asyncio.sleep(2)
    return True


def _video_metadata(video: dict) -> Dict[str, Any]:
    """Tanggal & engagement; search pakai snake_case, hashtag pakai camelCase."""
    stats = video.get("statistics") or video.get("stats") or {}
    return {
        "create_time": video.get("create_time") or video.get("createTime") or "",
        "play_count": stats.get("play_count", stats.get("playCount", "")),
        "like_count": stats.get("digg_count", stats.get("diggCount", "")),
        "comment_count": stats.get("comment_count", stats.get("commentCount", "")),
        "share_count": stats.get("share_count", stats.get("shareCount", "")),
    }


def _extract_video_ids_from_payload(payload: dict) -> List[Dict[str, str]]:
    """Coba beberapa kemungkinan struktur JSON (search vs hashtag/tag
    page punya bentuk field yang beda-beda), return list dict
    {id, url, desc}."""
    results = []

    # Bentuk 1: search/item/full -- list di 'item_list', video di
    # 'aweme_info' per entry.
    for entry in (payload.get("item_list") or []):
        video = entry.get("aweme_info", entry)
        vid = video.get("aweme_id") or video.get("id")
        if not vid:
            continue
        author = jmespath.search("author.unique_id", video) or ""
        desc = (video.get("desc") or "").replace("\n", " ").strip()
        results.append({
            "id": str(vid),
            "url": f"https://www.tiktok.com/@{author}/video/{vid}",
            "desc": desc,
            "author": author,
            **_video_metadata(video),
        })

    # Bentuk 2: challenge/item_list (hashtag page) -- list biasanya di
    # 'itemList', tiap entry LANGSUNG objek video (bukan dibungkus
    # aweme_info).
    for video in (payload.get("itemList") or []):
        vid = video.get("id") or video.get("aweme_id")
        if not vid:
            continue
        author = jmespath.search("author.uniqueId", video) or jmespath.search("author.unique_id", video) or ""
        desc = (video.get("desc") or "").replace("\n", " ").strip()
        results.append({
            "id": str(vid),
            "url": f"https://www.tiktok.com/@{author}/video/{vid}",
            "desc": desc,
            "author": author,
            **_video_metadata(video),
        })

    return results


async def _run_discovery_page(
    page,
    url: str,
    source_label: str,
    max_scroll: int,
    debug: bool,
) -> List[Dict[str, str]]:
    """Buka satu halaman (search ATAU hashtag), intercept response,
    scroll sampai stale, return list video ditemukan di halaman ini."""
    collected: Dict[str, Dict[str, str]] = {}

    async def handle_response(response):
        url_now = response.url
        if not any(p.search(url_now) for p in VIDEO_LIST_URL_PATTERNS):
            return
        try:
            payload = await response.json()
        except Exception:
            return
        videos = _extract_video_ids_from_payload(payload)
        for v in videos:
            if v["id"] not in collected:
                v["source"] = source_label
                collected[v["id"]] = v
        if debug and videos:
            print(f"[debug] {source_label}: +{len(videos)} video dari response ({url_now[:80]})")

    page.on("response", handle_response)

    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await asyncio.sleep(2)
    await _check_and_wait_captcha(page, context_label=f"saat buka {source_label}")
    await asyncio.sleep(2)

    stale_rounds = 0
    max_stale_rounds = 4
    scroll_attempt = 0
    while scroll_attempt < max_scroll:
        before = len(collected)
        await page.mouse.wheel(0, 1200)
        await asyncio.sleep(1.8)
        scroll_attempt += 1
        if len(collected) == before:
            stale_rounds += 1
        else:
            stale_rounds = 0
        if stale_rounds >= max_stale_rounds:
            if debug:
                print(f"[debug] {source_label}: {stale_rounds}x scroll tanpa video baru, berhenti "
                      f"(collected={len(collected)})")
            break

    page.remove_listener("response", handle_response)
    if not collected:
        await _check_and_wait_captcha(page, context_label=f"saat buka {source_label}")
    return list(collected.values())


async def run_discovery_playwright(
    search_query: Optional[str],
    hashtag: Optional[str],
    max_scroll: int = 15,
    headless: bool = False,
    debug: bool = False,
) -> List[str]:
    """Tahap 1 lengkap: buka halaman search + hashtag via Playwright,
    intercept, checkpoint per-halaman (bukan per-video, karena scroll
    dalam 1 halaman itu cepat dan gak masuk akal di-checkpoint
    per-video). Return list semua video_id (setelah dedupe)."""
    from playwright.async_api import async_playwright

    state = _load_checkpoint(DISCOVERY_CHECKPOINT_PATH, default={"pages_done": []})
    pages_done = set(state.get("pages_done", []))

    pages_to_run = []
    if search_query:
        pages_to_run.append((f"search:{search_query}", f"https://www.tiktok.com/search/video?q={quote(search_query)}"))
    if hashtag:
        pages_to_run.append((f"hashtag:{hashtag}", f"https://www.tiktok.com/tag/{quote(hashtag)}"))

    # Checkpoint lama memakai label "search"/"hashtag" untuk run "bareksa".
    if "search" in pages_done:
        pages_done.add("search:bareksa")
    if "hashtag" in pages_done:
        pages_done.add("hashtag:bareksa")
    pages_to_run = [(label, url) for label, url in pages_to_run if label not in pages_done]

    if not pages_to_run:
        print("[discovery] semua halaman discovery sudah selesai sebelumnya (checkpoint), skip Playwright.")
    else:
        async with async_playwright() as p:
            common_kwargs = dict(viewport={"width": 1280, "height": 900}, user_agent=DEFAULT_UA)
            has_session = os.path.exists(STORAGE_STATE_PATH)

            launch_kwargs = dict(headless=headless, args=["--disable-blink-features=AutomationControlled"])
            try:
                browser = await p.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception:
                browser = await p.chromium.launch(**launch_kwargs)

            if has_session:
                print(f"[session] pakai session tersimpan dari {STORAGE_STATE_PATH}")
                context = await browser.new_context(storage_state=STORAGE_STATE_PATH, **common_kwargs)
            else:
                print("\n" + "=" * 60)
                print("[session] Belum ada session tersimpan. Silakan LOGIN MANUAL")
                print("ke akun TikTok di jendela browser yang kebuka. Setelah")
                print("login berhasil, kembali ke sini dan tekan ENTER.")
                print("=" * 60)
                context = await browser.new_context(**common_kwargs)
                login_page = await context.new_page()
                await login_page.goto("https://www.tiktok.com/login", timeout=30000)
                await asyncio.get_event_loop().run_in_executor(None, input)
                await context.storage_state(path=STORAGE_STATE_PATH)
                await login_page.close()

            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            page = await context.new_page()
            try:
                for label, url in pages_to_run:
                    print(f"[discovery] buka halaman {label}: {url}")
                    try:
                        videos = await _run_discovery_page(page, url, label, max_scroll, debug)
                        _append_rows_to_csv(VIDEOS_CSV, videos, VIDEO_CSV_FIELDNAMES)
                        print(f"[discovery] {label}: {len(videos)} video ditemukan")
                        if not videos:
                            print(f"[discovery] {label}: kosong, tidak dicatat selesai di checkpoint")
                            continue

                        pages_done.add(label)
                        state["pages_done"] = list(pages_done)
                        _save_checkpoint(DISCOVERY_CHECKPOINT_PATH, state)
                    except CaptchaBlocked:
                        raise
                    except Exception as e:
                        print(f"[discovery] ERROR di halaman {label}: {e}")

                    await asyncio.sleep(3)
            finally:
                await page.close()
                await context.storage_state(path=STORAGE_STATE_PATH)
                await browser.close()

    _dedupe_csv(VIDEOS_CSV, key_field="id")

    if not os.path.exists(VIDEOS_CSV):
        return []
    with open(VIDEOS_CSV, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return [row["id"] for row in reader if row.get("id")]


# ---------------------------------------------------------------------------
# TAHAP 2: Comment + reply scraping via direct HTTP request (TERBUKTI
# jalan tanpa captcha -- adaptasi dari repo referensi, + fix like_count)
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

    def get_all_comments(self, aweme_id: str, max_comments: Optional[int] = None) -> List[Comment]:
        page = 1
        result = self.get_comments(aweme_id=aweme_id, page=page)
        all_comments = list(result["comments"])
        while result.get("has_more") and (max_comments is None or len(all_comments) < max_comments):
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


def run_comment_scraping(
    video_ids: List[str],
    delay_seconds: float = 2.0,
    limit: Optional[int] = None,
    max_comments: Optional[int] = None,
) -> None:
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
                comments = scraper.get_all_comments(aweme_id=video_id, max_comments=max_comments)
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

    _dedupe_csv(COMMENTS_CSV, key_field="comment_id")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    global VIDEOS_CSV, COMMENTS_CSV, DISCOVERY_CHECKPOINT_PATH, COMMENTS_CHECKPOINT_PATH

    parser = argparse.ArgumentParser()
    parser.add_argument("--search-query", default="bareksa", help="Query pencarian (kosongkan string buat skip)")
    parser.add_argument("--hashtag", default="bareksa", help="Hashtag tanpa # (kosongkan string buat skip)")
    parser.add_argument("--skip-discovery", action="store_true", help="Skip tahap 1, pakai video CSV yang sudah ada")
    parser.add_argument("--skip-comments", action="store_true", help="Skip tahap 2, cuma discovery video")
    parser.add_argument("--max-scroll", type=int, default=15)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--limit", type=int, default=None, help="Batasi jumlah video buat comment scraping (testing)")
    parser.add_argument("--comment-delay", type=float, default=2.0)
    parser.add_argument("--max-comments-per-video", type=int, default=None)
    parser.add_argument("--campaign", help="Pisahkan output & checkpoint ke output/<campaign>/")
    args = parser.parse_args()

    if args.campaign:
        campaign_dir = os.path.join(OUTPUT_DIR, args.campaign)
        os.makedirs(campaign_dir, exist_ok=True)
        VIDEOS_CSV = os.path.join(campaign_dir, "tiktok_videos.csv")
        COMMENTS_CSV = os.path.join(campaign_dir, "tiktok_comments.csv")
        DISCOVERY_CHECKPOINT_PATH = f"tiktok_discovery_checkpoint_{args.campaign}.json"
        COMMENTS_CHECKPOINT_PATH = f"tiktok_comments_checkpoint_{args.campaign}.json"

    if args.skip_discovery:
        if not os.path.exists(VIDEOS_CSV):
            raise FileNotFoundError(f"{VIDEOS_CSV} belum ada, jalankan tanpa --skip-discovery dulu")
        with open(VIDEOS_CSV, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            video_ids = [row["id"] for row in reader if row.get("id")]
        print(f"[main] skip discovery, pakai {len(video_ids)} video dari {VIDEOS_CSV}")
    else:
        try:
            video_ids = asyncio.run(
                run_discovery_playwright(
                    search_query=args.search_query or None,
                    hashtag=args.hashtag or None,
                    max_scroll=args.max_scroll,
                    headless=args.headless,
                    debug=args.debug,
                )
            )
        except CaptchaBlocked as e:
            print(f"[discovery] DIHENTIKAN: captcha terdeteksi {e}, perlu penyelesaian manual.")
            sys.exit(3)
        print(f"[main] total {len(video_ids)} video_id unik hasil discovery")

    if not args.skip_comments:
        run_comment_scraping(
            video_ids,
            delay_seconds=args.comment_delay,
            limit=args.limit,
            max_comments=args.max_comments_per_video,
        )

    print("\n[pipeline] SELESAI.")
    print(f"  Video list  -> {VIDEOS_CSV}")
    if not args.skip_comments:
        print(f"  Comments    -> {COMMENTS_CSV}")


if __name__ == "__main__":
    main()