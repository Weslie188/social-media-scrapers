"""
tiktok_discover_videos.py

TAHAP 1 SAJA -- discovery video_id yang berhubungan dengan "bareksa",
baik dari hasil SEARCH maupun HASHTAG #bareksa, PAKAI PLAYWRIGHT
(browser asli).

KENAPA PAKAI BROWSER DI SINI:
    TikTok pasang WAF challenge ("Please wait...") di endpoint
    search/hashtag/profil kalau diakses via HTTP request polos --
    HTML yang dibalikin cuma challenge page, bukan data asli. Browser
    bisa nge-solve challenge itu otomatis (karena bisa jalanin JS),
    jadi kita buka halaman search & hashtag pakai Playwright, biarkan
    browser fire request natural-nya sendiri, lalu "nguping"
    (intercept) response JSON yang lewat -- TIDAK PERNAH bikin request
    sendiri. Sama filosofi dengan tiktok_intercept_scrape.py
    sebelumnya yang sudah terbukti jalan baik.

    Kalau captcha visual muncul (beda dari WAF challenge di atas),
    script PAUSE dan nunggu kamu solve manual di jendela browser.

OUTPUT:
    output/tiktok_bareksa_videos.csv   -- kolom: id, url, source, desc
    tiktok_discovery_checkpoint.json   -- checkpoint per-halaman (resumable)

NOTE: script ini TIDAK login ke akun apapun -- browser jalan anonim.
    Kalau captcha muncul, script akan pause dan minta kamu solve manual
    di jendela browser, lalu lanjut otomatis.

CARA PAKAI:
    python3 tiktok_discover_videos.py
    python3 tiktok_discover_videos.py --search-query "bareksa" --hashtag "bareksa"
    python3 tiktok_discover_videos.py --debug
    python3 tiktok_discover_videos.py --hashtag "bareksa" --search-query ""   # skip search, hashtag saja

Setelah file ini selesai, lanjut ke tiktok_scrape_comments.py yang baca
output/tiktok_bareksa_videos.csv hasil sini.

REQUIREMENTS:
    playwright   (+ `playwright install chromium` sekali di awal)
    jmespath
"""

import argparse
import asyncio
import csv
import json
import os
import re
from typing import Any, Dict, List, Optional

import jmespath

OUTPUT_DIR = "output"
VIDEOS_CSV = os.path.join(OUTPUT_DIR, "tiktok_bareksa_videos.csv")
DISCOVERY_CHECKPOINT_PATH = "tiktok_discovery_checkpoint.json"

VIDEO_CSV_FIELDNAMES = ["id", "url", "source", "desc"]

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

CAPTCHA_SELECTORS = [
    'iframe[src*="captcha"]',
    'iframe[src*="verify"]',
    'div[class*="captcha"]',
    'div[id*="captcha"]',
    '[data-testid*="captcha"]',
    'text="Verifikasi untuk melanjutkan"',
    'text="Verify to continue"',
]

# Pola URL endpoint yang relevan buat discovery video -- dicek di SEMUA
# response yang lewat, baik dari halaman search maupun hashtag.
VIDEO_LIST_URL_PATTERNS = [
    re.compile(r"/api/search/item"),
    re.compile(r"/api/search/general"),
    re.compile(r"/api/challenge/item_list"),  # endpoint hashtag/tag page
    re.compile(r"/api/post/item_list"),
]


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


def _dedupe_csv(path: str, key_field: str) -> None:
    """Baca ulang CSV, buang baris key_field duplikat, tulis ulang.
    Dipanggil SEKALI di akhir run, bukan tiap append."""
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

    print("\n" + "=" * 60)
    print(f"[CAPTCHA TERDETEKSI] {context_label}")
    print("Silakan selesaikan captcha MANUAL di jendela browser.")
    print("Setelah selesai, tekan ENTER di sini untuk lanjut...")
    print("=" * 60)
    await asyncio.get_event_loop().run_in_executor(None, input)
    await asyncio.sleep(2)
    return True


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
        })

    return results


# ---------------------------------------------------------------------------
# Discovery per halaman
# ---------------------------------------------------------------------------


async def _run_discovery_page(page, url: str, source_label: str, max_scroll: int, debug: bool) -> List[Dict[str, str]]:
    """Buka satu halaman (search ATAU hashtag), intercept response,
    scroll sampai stale, return list video ditemukan di halaman ini."""
    collected: Dict[str, Dict[str, str]] = {}

    async def handle_response(response):
        url_now = response.url
        # DEBUG: kalau --debug, print SEMUA request /api/ (bukan cuma yang
        # match pola tebakan kita) -- ini buat diagnosis kalau 0 video
        # ditemukan, supaya ketauan endpoint APA yang sebenarnya dipakai
        # TikTok buat search sekarang (pola kita mungkin salah/berubah).
        if debug and "/api/" in url_now:
            print(f"[debug-all-api] {url_now[:160]}")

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
        if debug:
            if videos:
                print(f"[debug] {source_label}: +{len(videos)} video dari response ({url_now[:80]})")
            else:
                # Endpoint COCOK pola kita, tapi extraction-nya dapat 0 --
                # berarti bukan salah pola URL, tapi struktur JSON
                # response-nya beda dari yang kita asumsikan. Dump raw
                # keys biar ketauan bentuknya.
                print(f"[debug] {source_label}: endpoint match tapi 0 video ter-extract dari "
                      f"{url_now[:80]} -- top_keys={list(payload.keys())}")

    page.on("response", handle_response)

    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    # PATCH: perpanjang tunggu awal -- kemungkinan pattern terlalu cepat
    # (load lalu langsung scroll) bikin TikTok diam-diam throttle
    # response tanpa nunjukin captcha/error apapun (endpoint search
    # simply gak fire). Kasih waktu lebih manusiawi sebelum interaksi apapun.
    await asyncio.sleep(6)
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    await asyncio.sleep(4)
    await _check_and_wait_captcha(page, context_label=f"saat buka {source_label}")
    await asyncio.sleep(3)

    stale_rounds = 0
    max_stale_rounds = 5
    scroll_attempt = 0
    while scroll_attempt < max_scroll:
        before = len(collected)
        # PATCH: scroll pixel dikurangi (kayak scroll manusia yang gak
        # langsung lompat jauh) + delay antar scroll diperpanjang dari
        # 1.8s -> 3.5-5s (acak dikit biar gak pola tetap persis).
        import random
        await page.mouse.wheel(0, random.randint(600, 900))
        await asyncio.sleep(random.uniform(3.5, 5.0))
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
    return list(collected.values())


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def run_discovery(
    search_query: Optional[str],
    hashtag: Optional[str],
    max_scroll: int = 15,
    headless: bool = False,
    debug: bool = False,
) -> List[str]:
    from playwright.async_api import async_playwright

    state = _load_checkpoint(DISCOVERY_CHECKPOINT_PATH, default={"pages_done": []})
    pages_done = set(state.get("pages_done", []))

    pages_to_run = []
    if search_query:
        pages_to_run.append(("search", f"https://www.tiktok.com/search/video?q={search_query}"))
    if hashtag:
        pages_to_run.append(("hashtag", f"https://www.tiktok.com/tag/{hashtag}"))

    pages_to_run = [(label, url) for label, url in pages_to_run if label not in pages_done]

    if not pages_to_run:
        print("[discovery] semua halaman sudah selesai sebelumnya (checkpoint), skip.")
    else:
        async with async_playwright() as p:
            common_kwargs = dict(viewport={"width": 1280, "height": 900}, user_agent=DEFAULT_UA)

            launch_kwargs = dict(headless=headless, args=["--disable-blink-features=AutomationControlled"])
            try:
                browser = await p.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception:
                browser = await p.chromium.launch(**launch_kwargs)

            # PATCH: gak pakai login/session tersimpan sama sekali --
            # langsung browser anonim tiap run. Captcha (kalau muncul)
            # ditangani manual lewat _check_and_wait_captcha, jadi gak
            # butuh login buat kurangin captcha.
            context = await browser.new_context(**common_kwargs)

            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            page = await context.new_page()
            try:
                for label, url in pages_to_run:
                    print(f"[discovery] buka halaman {label}: {url}")
                    try:
                        videos = await _run_discovery_page(page, url, label, max_scroll, debug)
                        rows = [{"id": v["id"], "url": v["url"], "source": v["source"], "desc": v["desc"]} for v in videos]
                        _append_rows_to_csv(VIDEOS_CSV, rows, VIDEO_CSV_FIELDNAMES)
                        print(f"[discovery] {label}: {len(rows)} video ditemukan")

                        pages_done.add(label)
                        state["pages_done"] = list(pages_done)
                        _save_checkpoint(DISCOVERY_CHECKPOINT_PATH, state)
                    except Exception as e:
                        print(f"[discovery] ERROR di halaman {label}: {e}")

                    await asyncio.sleep(8)
            finally:
                await page.close()
                await browser.close()

    _dedupe_csv(VIDEOS_CSV, key_field="id")

    if not os.path.exists(VIDEOS_CSV):
        return []
    with open(VIDEOS_CSV, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return [row["id"] for row in reader if row.get("id")]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--search-query", default="bareksa", help="Query pencarian (kosongkan string buat skip)")
    parser.add_argument("--hashtag", default="bareksa", help="Hashtag tanpa # (kosongkan string buat skip)")
    parser.add_argument("--max-scroll", type=int, default=15)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    video_ids = asyncio.run(
        run_discovery(
            search_query=args.search_query or None,
            hashtag=args.hashtag or None,
            max_scroll=args.max_scroll,
            headless=args.headless,
            debug=args.debug,
        )
    )

    print(f"\n[discovery] SELESAI. Total {len(video_ids)} video_id unik -> {VIDEOS_CSV}")
    print("Lanjut jalankan tiktok_scrape_comments.py buat ambil komentar+reply-nya.")


if __name__ == "__main__":
    main()