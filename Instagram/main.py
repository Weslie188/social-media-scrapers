"""
main.py -- Instagram, pola sama dengan threads_keyword_scraper/main.py
(checkpoint resumable untuk comments, append-per-post, dsb).

MODE PAKAI:
    1. Profile (default: HTTP-only, endpoint JSON publik, ~12 post terakhir):
        python main.py --username bareksa

    2. Search keyword (Playwright wajib, tidak ada endpoint publik stabil):
        python main.py --keyword "bareksa" --limit 100

    3. Hashtag / explore-tag (Playwright wajib, sama seperti search keyword):
        python main.py --hashtag "bareksa" --limit 100
        python main.py --hashtag "#bareksa" --limit 100

    4. GABUNGAN -- akun @bareksa DAN hashtag #bareksa sekaligus, otomatis
       dedupe post yang muncul di kedua sumber:
        python main.py --username bareksa --hashtag bareksa --all-time

    5. Tambahkan --with-comments untuk ambil comment tiap post (checkpoint
       resumable sama seperti reply di Threads):
        python main.py --username bareksa --with-comments
        python main.py --keyword "bareksa" --with-comments
        python main.py --hashtag "bareksa" --with-comments
        python main.py --username bareksa --hashtag bareksa --with-comments

    6. --all-time (alias --no-limit) -- TANPA LIMIT, ambil SEMUA post/comment
       yang ada (scroll sampai beneran mentok, bukan berhenti di --limit N).
       Bisa dipakai di mode manapun di atas:
        python main.py --username bareksa --hashtag bareksa --all-time --with-comments

CATATAN PENTING SOAL --username TANPA --hashtag:
    Default-nya (tanpa --all-time) tetap pakai endpoint publik HTTP-only
    (cepat, tapi cuma ~12 post terakhir -- batasan resmi endpoint). Kalau
    ditambah --all-time, otomatis pindah ke jalur Playwright
    (fetch_profile_posts_all) yang scroll SEMUA post di grid profile-nya,
    lebih lambat tapi coverage-nya lengkap sejak awal akun posting.

CATATAN PENTING SOAL COMMENTS:
    Default-nya fallback Playwright (lebih lambat tapi tidak butuh doc_id).
    Kalau mau lebih cepat, isi `comments_doc_id` di config.yaml (lihat
    instruksi cara dapatnya di scraper.py -- docstring fetch_post_comments),
    TAPI doc_id ini sering berubah (riset: siklus 2-4 minggu), jadi harus
    di-update manual kalau tiba-tiba gagal.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
import yaml

from .scraper import InstagramScraper
from .parser import InstagramRawParser
from .exporter import Exporter
from .utils.logger import get_logger

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"
CONFIG_PATH = ROOT / "config.yaml"
COMMENTS_CHECKPOINT_PATH = DATA_DIR / "comments_checkpoint.json"

logger = get_logger(__name__)


def _load_settings() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _load_checkpoint(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning(f"Checkpoint {path} korup, mulai dari kosong lagi.")
    return default


def _save_checkpoint(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def _consolidate_tmp_csv(tmp_dir: Path, final_csv_path: Path) -> None:
    if not tmp_dir.exists():
        return
    frames = []
    for f in sorted(tmp_dir.glob("post_*.csv")):
        try:
            frames.append(pd.read_csv(f))
        except Exception:
            continue
    if frames:
        combined = pd.concat(frames, ignore_index=True)
        combined.to_csv(final_csv_path, index=False, encoding="utf-8-sig")


def _run_comments_for_posts(
    scraper: InstagramScraper,
    parser: InstagramRawParser,
    parsed_posts: List[Dict[str, Any]],
    run_key: str,
    comments_limit: int | None,
    comments_delay: float,
    resume: bool,
) -> Tuple[int, Path, Path]:
    """Loop tiap post untuk ambil comment, checkpoint resumable per run_key
    (mis. per username atau per keyword), append-per-post ke JSONL/CSV.
    comments_limit=None berarti TANPA LIMIT per post (semua comment diambil)."""
    comments_jsonl_path = OUTPUT_DIR / f"instagram_{run_key}_comments.jsonl"
    comments_csv_path = OUTPUT_DIR / f"instagram_{run_key}_comments.csv"
    tmp_dir = OUTPUT_DIR / f"_tmp_comments_{run_key}"

    if not resume:
        # BUG FIX: sebelumnya checkpoint di-reset ("mulai dari kosong lagi")
        # tapi file JSONL/CSV lama TIDAK dihapus -- karena ditulis dengan mode
        # append ("a"), jalankan --no-resume dua kali bikin comment yang sama
        # tertulis dobel/tiga kali dst di output akhir. Sekarang file lama
        # (dan tmp per-post CSV) dibersihkan dulu sebelum mulai run baru.
        for f in (comments_jsonl_path, comments_csv_path):
            try:
                if f.exists():
                    f.unlink()
            except Exception:
                logger.warning(f"[comments] Gagal hapus file lama {f}, dilanjut apa adanya.")
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

    state = _load_checkpoint(COMMENTS_CHECKPOINT_PATH, default={}) if resume else {}
    key_state = state.get(run_key, {"shortcodes_done": []})
    done = set(str(x) for x in key_state.get("shortcodes_done", []))

    todo = [p for p in parsed_posts if str(p.get("_shortcode")) not in done and p.get("_shortcode")]
    skipped = len(parsed_posts) - len(todo)
    if skipped:
        logger.info(f"[comments] Resume: {skipped} post sudah pernah diambil, di-skip.")
    logger.info(f"[comments] {len(todo)} post tersisa untuk diambil comment-nya ...")

    total_comments = 0
    try:
        for i, post in enumerate(todo, 1):
            shortcode = str(post.get("_shortcode") or "")
            if not shortcode:
                continue
            try:
                raw_comments = scraper.fetch_post_comments(shortcode=shortcode, limit=comments_limit)
                parsed_comments = parser.parse_items(raw_comments)
                for c in parsed_comments:
                    c["_parent_shortcode"] = shortcode
                    c["_is_comment"] = True

                if parsed_comments:
                    with open(comments_jsonl_path, "a", encoding="utf-8") as f:
                        for c in parsed_comments:
                            f.write(json.dumps(c, ensure_ascii=False, default=str) + "\n")
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    pd.DataFrame(parsed_comments).to_csv(
                        tmp_dir / f"post_{shortcode}.csv", index=False, encoding="utf-8-sig"
                    )

                total_comments += len(parsed_comments)
                logger.info(f"[comments] ({i}/{len(todo)}) post {shortcode} -> {len(parsed_comments)} comment")

                done.add(shortcode)
                key_state["shortcodes_done"] = list(done)
                state[run_key] = key_state
                _save_checkpoint(COMMENTS_CHECKPOINT_PATH, state)

            except Exception as e:
                logger.warning(f"[comments] Gagal ambil comment untuk post {shortcode}: {e}")

            if i < len(todo):
                time.sleep(comments_delay)
    except KeyboardInterrupt:
        logger.warning("\n[comments] DIHENTIKAN (Ctrl+C). Checkpoint tersimpan -- jalankan lagi untuk lanjut.")
        raise
    finally:
        _consolidate_tmp_csv(tmp_dir, comments_csv_path)

    return total_comments, comments_jsonl_path, comments_csv_path


def run_profile_scrape(
    username: str,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    with_comments: bool = False,
    comments_limit: int = 200,
    comments_delay: float = 1.5,
    resume: bool = True,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Scrape profile (HTTP-only, endpoint publik). Return (df post, json_path, csv_path)."""
    settings = settings if settings is not None else _load_settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    scraper = InstagramScraper(settings=settings, data_dir=DATA_DIR)
    parser = InstagramRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    try:
        logger.info(f"Mengambil profile @{username} (HTTP-only, endpoint publik) ...")
        payload = scraper.fetch_profile_posts(username=username)
        raw_posts = scraper.extract_posts_from_profile_payload(payload)
        logger.info(f"-> {len(raw_posts)} post ditemukan (endpoint publik cuma nyediain ~12 post terakhir)")

        parsed_posts = parser.parse_items(raw_posts)
        for p in parsed_posts:
            p["_is_comment"] = False
            p["_parent_shortcode"] = None

        safe_name = "".join(ch for ch in username if ch.isalnum() or ch in ("_", "-"))

        if with_comments and parsed_posts:
            total, jsonl_path, csv_path = _run_comments_for_posts(
                scraper, parser, parsed_posts, run_key=safe_name,
                comments_limit=comments_limit, comments_delay=comments_delay, resume=resume,
            )
            logger.info(f"[comments] Total {total} comment baru terkumpul di run ini")
            logger.info(f"[comments] -> {jsonl_path}")
            logger.info(f"[comments] -> {csv_path}")

        df = pd.DataFrame(parsed_posts)
        if not write_files or df.empty:
            return df, None, None

        json_path = exporter.to_json(parsed_posts, filename=f"instagram_{safe_name}_posts.json")
        csv_path = exporter.to_csv(parsed_posts, filename=f"instagram_{safe_name}_posts.csv")
        logger.info(f"Wrote JSON (post saja) -> {json_path}")
        logger.info(f"Wrote CSV  (post saja) -> {csv_path}")
        return df, json_path, csv_path
    finally:
        # Tutup browser Playwright (kalau sempat kebuka) sekali di akhir run,
        # bukan per-post -- lihat InstagramScraper._ensure_playwright()/close().
        scraper.close()


def run_profile_scrape_all(
    username: str,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    with_comments: bool = False,
    comments_limit: int | None = None,
    comments_delay: float = 1.5,
    resume: bool = True,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Sama seperti run_profile_scrape(), tapi ambil SEMUA post (all-time)
    lewat fetch_profile_posts_all() (Playwright, scroll sampai mentok) --
    bukan endpoint publik web_profile_info yang cuma nyediain ~12 post
    terakhir. Lebih lambat karena butuh Playwright, tapi coverage-nya
    lengkap sejak akun itu pertama kali posting."""
    settings = settings if settings is not None else _load_settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    scraper = InstagramScraper(settings=settings, data_dir=DATA_DIR)
    parser = InstagramRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    try:
        logger.info(f"Mengambil SEMUA post @{username} (all-time, Playwright, scroll sampai mentok) ...")
        raw_posts = scraper.fetch_profile_posts_all(username=username, limit=None)
        logger.info(f"-> {len(raw_posts)} post ditemukan (all-time, tanpa limit)")

        parsed_posts = parser.parse_items(raw_posts)
        for p in parsed_posts:
            p["_is_comment"] = False
            p["_parent_shortcode"] = None

        safe_name = "".join(ch for ch in username if ch.isalnum() or ch in ("_", "-"))

        if with_comments and parsed_posts:
            total, jsonl_path, csv_path = _run_comments_for_posts(
                scraper, parser, parsed_posts, run_key=safe_name,
                comments_limit=comments_limit, comments_delay=comments_delay, resume=resume,
            )
            logger.info(f"[comments] Total {total} comment baru terkumpul di run ini")
            logger.info(f"[comments] -> {jsonl_path}")
            logger.info(f"[comments] -> {csv_path}")

        df = pd.DataFrame(parsed_posts)
        if not write_files or df.empty:
            return df, None, None

        json_path = exporter.to_json(parsed_posts, filename=f"instagram_{safe_name}_all_posts.json")
        csv_path = exporter.to_csv(parsed_posts, filename=f"instagram_{safe_name}_all_posts.csv")
        logger.info(f"Wrote JSON (post saja, all-time) -> {json_path}")
        logger.info(f"Wrote CSV  (post saja, all-time) -> {csv_path}")
        return df, json_path, csv_path
    finally:
        scraper.close()


def run_keyword_scrape(
    keyword: str,
    limit: int = 100,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    with_comments: bool = False,
    comments_limit: int = 200,
    comments_delay: float = 1.5,
    resume: bool = True,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Scrape search keyword (Playwright wajib). Return (df post, json_path, csv_path)."""
    settings = settings if settings is not None else _load_settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    scraper = InstagramScraper(settings=settings, data_dir=DATA_DIR)
    parser = InstagramRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    try:
        logger.info(f"Scraping Instagram search untuk keyword: '{keyword}' (limit={limit})")
        raw_posts = scraper.fetch_keyword_search(keyword=keyword, limit=limit)
        logger.info(f"-> {len(raw_posts)} objek mentah ditemukan")

        parsed_posts = parser.parse_items(raw_posts, keyword=keyword)
        for p in parsed_posts:
            p["_is_comment"] = False
            p["_parent_shortcode"] = None
        logger.info(f"-> {len(parsed_posts)} post unik setelah parsing")

        safe_kw = "".join(ch for ch in keyword if ch.isalnum() or ch in ("_", "-", " ")).replace(" ", "_")

        if with_comments and parsed_posts:
            total, jsonl_path, csv_path = _run_comments_for_posts(
                scraper, parser, parsed_posts, run_key=safe_kw,
                comments_limit=comments_limit, comments_delay=comments_delay, resume=resume,
            )
            logger.info(f"[comments] Total {total} comment baru terkumpul di run ini")
            logger.info(f"[comments] -> {jsonl_path}")
            logger.info(f"[comments] -> {csv_path}")

        df = pd.DataFrame(parsed_posts)
        if not write_files or df.empty:
            return df, None, None

        json_path = exporter.to_json(parsed_posts, filename=f"instagram_{safe_kw}_search.json")
        csv_path = exporter.to_csv(parsed_posts, filename=f"instagram_{safe_kw}_search.csv")
        logger.info(f"Wrote JSON (post saja) -> {json_path}")
        logger.info(f"Wrote CSV  (post saja) -> {csv_path}")
        return df, json_path, csv_path
    finally:
        scraper.close()


def run_hashtag_scrape(
    hashtag: str,
    limit: int = 100,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    with_comments: bool = False,
    comments_limit: int = 200,
    comments_delay: float = 1.5,
    resume: bool = True,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Scrape halaman hashtag/explore-tag (mis. #bareksa). Playwright wajib,
    pola sama persis dengan run_keyword_scrape. Return (df post, json_path, csv_path)."""
    settings = settings if settings is not None else _load_settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    scraper = InstagramScraper(settings=settings, data_dir=DATA_DIR)
    parser = InstagramRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    try:
        clean_tag = (hashtag or "").lstrip("#").strip()
        logger.info(f"Scraping Instagram hashtag: '#{clean_tag}' (limit={limit})")
        raw_posts = scraper.fetch_hashtag_posts(hashtag=clean_tag, limit=limit)
        logger.info(f"-> {len(raw_posts)} objek mentah ditemukan")

        parsed_posts = parser.parse_items(raw_posts, hashtag=clean_tag)
        for p in parsed_posts:
            p["_is_comment"] = False
            p["_parent_shortcode"] = None
        logger.info(f"-> {len(parsed_posts)} post unik setelah parsing")

        safe_tag = "".join(ch for ch in clean_tag if ch.isalnum() or ch in ("_", "-"))

        if with_comments and parsed_posts:
            total, jsonl_path, csv_path = _run_comments_for_posts(
                scraper, parser, parsed_posts, run_key=safe_tag,
                comments_limit=comments_limit, comments_delay=comments_delay, resume=resume,
            )
            logger.info(f"[comments] Total {total} comment baru terkumpul di run ini")
            logger.info(f"[comments] -> {jsonl_path}")
            logger.info(f"[comments] -> {csv_path}")

        df = pd.DataFrame(parsed_posts)
        if not write_files or df.empty:
            return df, None, None

        json_path = exporter.to_json(parsed_posts, filename=f"instagram_hashtag_{safe_tag}_posts.json")
        csv_path = exporter.to_csv(parsed_posts, filename=f"instagram_hashtag_{safe_tag}_posts.csv")
        logger.info(f"Wrote JSON (post saja) -> {json_path}")
        logger.info(f"Wrote CSV  (post saja) -> {csv_path}")
        return df, json_path, csv_path
    finally:
        scraper.close()


def run_combined_scrape(
    username: str,
    hashtag: str,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    all_time: bool = True,
    limit: int | None = 100,
    with_comments: bool = False,
    comments_limit: int | None = 200,
    comments_delay: float = 1.5,
    resume: bool = True,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Mode GABUNGAN: ambil SEMUA post dari akun @username (all-time, lewat
    fetch_profile_posts_all -- bukan endpoint ~12-post) DAN SEMUA post dari
    hashtag #hashtag, gabungkan jadi satu dataset, buang duplikat (post yang
    muncul di kedua sumber, mis. post akun bareksa yang caption-nya sendiri
    mengandung kata "bareksa" sehingga otomatis lolos filter hashtag juga).

    all_time=True (default) -> limit diabaikan, scroll sampai beneran mentok
    (lihat catatan "TANPA LIMIT" di scraper.py: fetch_profile_posts_all /
    fetch_hashtag_posts). Kalau all_time=False, dipakai nilai `limit`."""
    settings = settings if settings is not None else _load_settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    effective_limit = None if all_time else limit

    scraper = InstagramScraper(settings=settings, data_dir=DATA_DIR)
    parser = InstagramRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    clean_username = (username or "").lstrip("@").strip()
    clean_tag = (hashtag or "").lstrip("#").strip()

    try:
        mode_label = "TANPA LIMIT (all-time)" if all_time else f"limit={effective_limit}"
        logger.info(f"[combined] Mengambil SEMUA post akun @{clean_username} ({mode_label}) ...")
        raw_profile_posts = scraper.fetch_profile_posts_all(username=clean_username, limit=effective_limit)
        logger.info(f"[combined] -> {len(raw_profile_posts)} post mentah dari akun @{clean_username}")

        logger.info(f"[combined] Mengambil SEMUA post hashtag #{clean_tag} ({mode_label}) ...")
        raw_hashtag_posts = scraper.fetch_hashtag_posts(hashtag=clean_tag, limit=effective_limit)
        logger.info(f"[combined] -> {len(raw_hashtag_posts)} post mentah dari hashtag #{clean_tag}")

        parsed_profile = parser.parse_items(raw_profile_posts)
        parsed_hashtag = parser.parse_items(raw_hashtag_posts, hashtag=clean_tag)

        merged_posts = parser.dedupe_merge(
            (f"profile_{clean_username}", parsed_profile),
            (f"hashtag_{clean_tag}", parsed_hashtag),
        )
        for p in merged_posts:
            p["_is_comment"] = False
            p["_parent_shortcode"] = None
        logger.info(
            f"[combined] Total {len(merged_posts)} post UNIK setelah gabung + dedupe "
            f"(dari {len(parsed_profile)} post profile + {len(parsed_hashtag)} post hashtag)."
        )

        run_key = f"combined_{clean_username}_{clean_tag}"
        safe_run_key = "".join(ch for ch in run_key if ch.isalnum() or ch in ("_", "-"))

        if with_comments and merged_posts:
            eff_comments_limit = None if all_time else comments_limit
            total, jsonl_path, csv_path = _run_comments_for_posts(
                scraper, parser, merged_posts, run_key=safe_run_key,
                comments_limit=eff_comments_limit, comments_delay=comments_delay, resume=resume,
            )
            logger.info(f"[comments] Total {total} comment baru terkumpul di run ini")
            logger.info(f"[comments] -> {jsonl_path}")
            logger.info(f"[comments] -> {csv_path}")

        df = pd.DataFrame(merged_posts)
        if not write_files or df.empty:
            return df, None, None

        json_path = exporter.to_json(merged_posts, filename=f"instagram_{safe_run_key}_posts.json")
        csv_path = exporter.to_csv(merged_posts, filename=f"instagram_{safe_run_key}_posts.csv")
        logger.info(f"Wrote JSON (post gabungan, unik) -> {json_path}")
        logger.info(f"Wrote CSV  (post gabungan, unik) -> {csv_path}")
        return df, json_path, csv_path
    finally:
        scraper.close()


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Instagram scraper (profile HTTP-only / search & hashtag Playwright).")
    p.add_argument("-u", "--username", help="Scrape profile. Kombinasikan dengan --hashtag untuk mode gabungan+dedupe.")
    p.add_argument("-k", "--keyword", help="Scrape search keyword (Playwright)")
    p.add_argument("-t", "--hashtag", help="Scrape halaman hashtag, mis. --hashtag bareksa atau '#bareksa' (Playwright). Kombinasikan dengan --username untuk mode gabungan+dedupe.")
    p.add_argument("--limit", type=int, default=100, help="Target jumlah post unik untuk search/hashtag/profile-all. Diabaikan kalau --all-time dipasang.")
    p.add_argument(
        "--all-time", "--no-limit", dest="all_time", action="store_true",
        help="TANPA LIMIT -- ambil semua post yang ada (scroll sampai beneran mentok, bukan berhenti di angka tertentu). Override --limit.",
    )
    p.add_argument("--with-comments", action="store_true", help="Ambil comment tiap post (lebih lambat)")
    p.add_argument("--comments-limit", type=int, default=200, help="Diabaikan (jadi tanpa limit) kalau --all-time dipasang.")
    p.add_argument("--comments-delay", type=float, default=1.5)
    p.add_argument("--no-resume", action="store_true", help="Abaikan checkpoint comments")
    p.add_argument("--campaign", help="Pisahkan output & checkpoint ke output/<campaign>/ dan data/<campaign>/")
    args = p.parse_args()

    if not (args.username or args.keyword or args.hashtag):
        p.error("Wajib isi salah satu: --username, --keyword, atau --hashtag "
                 "(atau --username + --hashtag sekaligus untuk mode gabungan+dedupe).")
    if args.keyword and (args.username or args.hashtag):
        p.error("--keyword tidak bisa dikombinasikan dengan --username/--hashtag.")
    return args


def main() -> None:
    global DATA_DIR, OUTPUT_DIR, COMMENTS_CHECKPOINT_PATH

    args = _parse_args()

    if args.campaign:
        DATA_DIR = DATA_DIR / args.campaign
        OUTPUT_DIR = OUTPUT_DIR / args.campaign
        COMMENTS_CHECKPOINT_PATH = DATA_DIR / "comments_checkpoint.json"

    if args.username and args.hashtag:
        # MODE GABUNGAN: @username + #hashtag, dedupe otomatis.
        df, json_path, csv_path = run_combined_scrape(
            username=args.username,
            hashtag=args.hashtag,
            all_time=args.all_time,
            limit=args.limit,
            with_comments=args.with_comments,
            comments_limit=args.comments_limit,
            comments_delay=args.comments_delay,
            resume=not args.no_resume,
        )
        label = f"gabungan @{args.username} + #{args.hashtag.lstrip(chr(35))}"
    elif args.username:
        if args.all_time:
            # Mode all-time untuk profile TUNGGAL (tanpa hashtag) -- pakai
            # fetch_profile_posts_all (Playwright, scroll sampai mentok),
            # BUKAN endpoint publik lama yang cuma nyediain ~12 post.
            df, json_path, csv_path = run_profile_scrape_all(
                username=args.username,
                with_comments=args.with_comments,
                comments_limit=None,
                comments_delay=args.comments_delay,
                resume=not args.no_resume,
            )
        else:
            df, json_path, csv_path = run_profile_scrape(
                username=args.username,
                with_comments=args.with_comments,
                comments_limit=args.comments_limit,
                comments_delay=args.comments_delay,
                resume=not args.no_resume,
            )
        label = f"@{args.username}"
    elif args.keyword:
        eff_limit = None if args.all_time else args.limit
        df, json_path, csv_path = run_keyword_scrape(
            keyword=args.keyword,
            limit=eff_limit,
            with_comments=args.with_comments,
            comments_limit=(None if args.all_time else args.comments_limit),
            comments_delay=args.comments_delay,
            resume=not args.no_resume,
        )
        label = f"keyword '{args.keyword}'"
    else:
        eff_limit = None if args.all_time else args.limit
        df, json_path, csv_path = run_hashtag_scrape(
            hashtag=args.hashtag,
            limit=eff_limit,
            with_comments=args.with_comments,
            comments_limit=(None if args.all_time else args.comments_limit),
            comments_delay=args.comments_delay,
            resume=not args.no_resume,
        )
        label = f"hashtag '#{args.hashtag.lstrip(chr(35))}'"

    if df.empty:
        logger.warning("Tidak ada hasil.")
        sys.exit(0)

    logger.info(f"Selesai. Total {len(df)} post unik untuk {label}.")


if __name__ == "__main__":
    main()