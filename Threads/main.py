"""
main.py -- diadaptasi dari `main.py` (repo KarlYu130/Meta-Threads-Scraper).

PERBEDAAN DARI ASLINYA:
    - CLI arg `-u/--usernames` (nargs="+") diganti `-k/--keyword` (satu keyword).
    - Tidak ada mode --offline (tidak relevan untuk search keyword).
    - Loop per-username dihapus -> cuma 1x panggilan fetch_keyword_threads.
    - Exporter dipanggil tanpa memaksa 8 kolom (lihat exporter.py).
    - BARU: opsi --with-replies -- setelah dapat post dari search, loop
      tiap post untuk ambil reply-nya juga (pakai fetch_thread_replies
      di scraper.py). Opsional karena bikin run jauh lebih lambat
      (1 request/scroll tambahan PER POST, bukan cuma 1x untuk search).
    - BARU: CHECKPOINT + APPEND-PER-POST untuk reply, pola sama persis
      dengan tiktok_scrape_comments.py (checkpoint JSON resumable +
      tulis ke CSV langsung per-post, bukan nunggu semua post selesai).
      Ini penting karena reply-scraping lambat & rawan terputus di tengah
      jalan (network error, Ctrl+C, dsb) -- tanpa ini semua progress hilang.

CARA PAKAI SEBAGAI SCRIPT:
    python main.py --keyword "bareksa" --limit 100
    python main.py --keyword "bareksa" --limit 100 --with-replies
    python main.py --keyword "bareksa" --with-replies --replies-limit 50 --replies-delay 2

    # Kalau run sebelumnya terputus di tengah jalan (mis. Ctrl+C), jalankan
    # command YANG SAMA lagi -- otomatis lanjut dari post yang belum selesai
    # (dibaca dari data/replies_checkpoint.json), tidak scraping ulang dari nol.

CARA PAKAI SEBAGAI FUNCTION YANG DI-IMPORT (kebutuhanmu):
    dari file lain (mis. pipeline lain):

        from threads_keyword_scraper.main import run_keyword_scrape

        df, json_path, csv_path = run_keyword_scrape(keyword="bareksa", limit=100, with_replies=True)

    atau kalau cuma butuh list of dict mentah tanpa nulis file:

        from threads_keyword_scraper.scraper import ThreadsKeywordScraper
        from threads_keyword_scraper.parser import ThreadsRawParser

        scraper = ThreadsKeywordScraper()
        parser = ThreadsRawParser()
        raw_items = scraper.fetch_keyword_threads(keyword="bareksa", limit=100)
        parsed = parser.parse_items(raw_items, keyword="bareksa")

        # opsional, per post:
        for item in parsed:
            replies = scraper.fetch_thread_replies(post_url=item["_url"], thread_id=item["_id"])
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
import yaml

from .scraper import ThreadsKeywordScraper
from .parser import ThreadsRawParser
from .exporter import Exporter
from .utils.logger import get_logger

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"
CONFIG_PATH = ROOT / "config.yaml"
REPLIES_CHECKPOINT_PATH = DATA_DIR / "replies_checkpoint.json"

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


def run_keyword_scrape(
    keyword: str,
    limit: int = 100,
    settings: Dict[str, Any] | None = None,
    write_files: bool = True,
    with_replies: bool = False,
    replies_limit: int = 200,
    replies_delay: float = 1.5,
    resume: bool = True,
    replies_top_n: int | None = None,
) -> Tuple[pd.DataFrame, Path | None, Path | None]:
    """Fungsi utama yang bisa di-import langsung ke pipeline lain.

    with_replies=True: setelah dapat post, loop tiap post untuk ambil reply-nya
    juga. Reply ditulis LANGSUNG per-post ke file terpisah
    (output/threads_<keyword>_replies.jsonl / .csv), bukan nunggu semua post
    selesai -- kalau proses terputus, data yang sudah kekumpul tetap aman.

    resume=True (default): kalau ada checkpoint dari run sebelumnya untuk
    keyword yang sama, post yang sudah pernah diambil reply-nya di-skip,
    lanjut dari yang belum selesai.

    Return: (dataframe POST SAJA, json_path atau None, csv_path atau None)
    -- reply ada di file terpisah, lihat log untuk pathnya.
    """
    settings = settings if settings is not None else _load_settings()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    scraper = ThreadsKeywordScraper(settings=settings, data_dir=DATA_DIR)
    parser = ThreadsRawParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)

    logger.info(f"Scraping Threads untuk keyword: '{keyword}' (limit={limit})")
    raw_items: List[Dict[str, Any]] = scraper.fetch_keyword_threads(keyword=keyword, limit=limit)
    logger.info(f"-> {len(raw_items)} objek mentah ditemukan")

    parsed_items = parser.parse_items(raw_items, keyword=keyword)
    for item in parsed_items:
        item["_is_reply"] = False
        item["_parent_post_id"] = None
    logger.info(f"-> {len(parsed_items)} post unik setelah parsing (semua field asli dipertahankan)")

    safe_kw = "".join(ch for ch in keyword if ch.isalnum() or ch in ("_", "-", " ")).replace(" ", "_")

    if with_replies and parsed_items:
        replies_jsonl_path = OUTPUT_DIR / f"threads_{safe_kw}_replies.jsonl"
        replies_csv_path = OUTPUT_DIR / f"threads_{safe_kw}_replies.csv"

        # --- Checkpoint: per keyword, simpan post_id mana yang sudah selesai ---
        state = (
            _load_checkpoint(REPLIES_CHECKPOINT_PATH, default={})
            if resume
            else {}
        )
        kw_state = state.get(keyword, {"post_ids_done": []})
        done_ids = set(str(x) for x in kw_state.get("post_ids_done", []))

        reply_targets = parsed_items
        if replies_top_n:
            ranked = sorted(parsed_items, key=lambda item: item.get("_reply_count") or 0, reverse=True)
            reply_targets = [item for item in ranked if item.get("_reply_count")][:replies_top_n]

        todo = [item for item in reply_targets if str(item.get("_id")) not in done_ids]
        skipped = len(reply_targets) - len(todo)
        if skipped:
            logger.info(f"[replies] Resume: {skipped} post sudah pernah diambil sebelumnya, di-skip.")
        logger.info(f"[replies] {len(todo)} post tersisa untuk diambil reply-nya (bisa lama) ...")

        total_replies = 0
        try:
            for i, item in enumerate(todo, 1):
                post_url = item.get("_url") or item.get("url") or ""
                post_id = str(item.get("_id") or "")
                if not post_url or not post_id:
                    continue
                try:
                    raw_replies = scraper.fetch_thread_replies(
                        post_url=post_url, thread_id=post_id, limit=replies_limit
                    )
                    parsed_replies = parser.parse_items(raw_replies, keyword=keyword)
                    for r in parsed_replies:
                        r["_is_reply"] = True
                        r["_parent_post_id"] = post_id

                    # --- Tulis LANGSUNG per-post, bukan nunggu semua selesai ---
                    if parsed_replies:
                        with open(replies_jsonl_path, "a", encoding="utf-8") as f:
                            for r in parsed_replies:
                                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                        tmp_dir = OUTPUT_DIR / "_tmp_replies"
                        tmp_dir.mkdir(parents=True, exist_ok=True)
                        pd.DataFrame(parsed_replies).to_csv(
                            tmp_dir / f"post_{post_id}.csv", index=False, encoding="utf-8-sig"
                        )

                    total_replies += len(parsed_replies)
                    logger.info(f"[replies] ({i}/{len(todo)}) post {post_id} -> {len(parsed_replies)} reply")

                    # --- Checkpoint update SETELAH tiap post sukses ---
                    done_ids.add(post_id)
                    kw_state["post_ids_done"] = list(done_ids)
                    state[keyword] = kw_state
                    _save_checkpoint(REPLIES_CHECKPOINT_PATH, state)

                except Exception as e:
                    logger.warning(f"[replies] Gagal ambil reply untuk post {post_id}: {e}")

                if i < len(todo):
                    time.sleep(replies_delay)
        except KeyboardInterrupt:
            logger.warning(
                "\n[replies] DIHENTIKAN (Ctrl+C). Checkpoint tersimpan -- "
                "jalankan command yang sama lagi untuk lanjut."
            )
            raise
        finally:
            # Gabungkan semua CSV sementara jadi 1 file akhir yang rapi.
            _consolidate_tmp_replies_csv(OUTPUT_DIR, replies_csv_path)

        logger.info(f"[replies] Total {total_replies} reply baru terkumpul di run ini")
        logger.info(f"[replies] Semua reply (JSONL, aman dari interupsi) -> {replies_jsonl_path}")
        logger.info(f"[replies] Semua reply (CSV, digabung ulang tiap run) -> {replies_csv_path}")

    df = pd.DataFrame(parsed_items)

    if not write_files or df.empty:
        return df, None, None

    json_path = exporter.to_json(parsed_items, filename=f"threads_{safe_kw}_raw.json")
    csv_path = exporter.to_csv(parsed_items, filename=f"threads_{safe_kw}_raw.csv")

    logger.info(f"Wrote JSON (post saja) -> {json_path}")
    logger.info(f"Wrote CSV  (post saja) -> {csv_path}")

    return df, json_path, csv_path


def _consolidate_tmp_replies_csv(output_dir: Path, final_csv_path: Path) -> None:
    """Gabungkan file-file CSV sementara per-post jadi 1 CSV akhir.
    Dipanggil tiap akhir run (termasuk kalau terputus) supaya CSV final
    selalu up-to-date tanpa perlu nunggu semua post selesai."""
    tmp_dir = output_dir / "_tmp_replies"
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


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Threads keyword scraper (raw, semua field dipertahankan).")
    p.add_argument("-k", "--keyword", required=True, help="Keyword pencarian, mis. 'bareksa'")
    p.add_argument("--limit", type=int, default=100, help="Target jumlah post unik yang dikumpulkan")
    p.add_argument("--with-replies", action="store_true", help="Ambil reply/balasan untuk tiap post juga (lebih lambat)")
    p.add_argument("--replies-limit", type=int, default=200, help="Target jumlah reply per post")
    p.add_argument("--replies-delay", type=float, default=1.5, help="Jeda antar post saat ambil reply (detik)")
    p.add_argument("--no-resume", action="store_true", help="Abaikan checkpoint, scraping reply dari nol lagi")
    p.add_argument("--replies-top-n", type=int, help="Ambil reply hanya dari N post dengan reply terbanyak")
    p.add_argument("--campaign", help="Pisahkan output & checkpoint ke output/<campaign>/ dan data/<campaign>/")
    return p.parse_args()


def main() -> None:
    global DATA_DIR, OUTPUT_DIR, REPLIES_CHECKPOINT_PATH

    args = _parse_args()

    if args.campaign:
        DATA_DIR = DATA_DIR / args.campaign
        OUTPUT_DIR = OUTPUT_DIR / args.campaign
        REPLIES_CHECKPOINT_PATH = DATA_DIR / "replies_checkpoint.json"
    df, json_path, csv_path = run_keyword_scrape(
        keyword=args.keyword,
        limit=args.limit,
        with_replies=args.with_replies,
        replies_limit=args.replies_limit,
        replies_delay=args.replies_delay,
        resume=not args.no_resume,
        replies_top_n=args.replies_top_n,
    )

    if df.empty:
        logger.warning("Tidak ada hasil. Kemungkinan Threads memblokir akses HTTP polos -- "
                        "coba isi cookie di config.yaml, atau cek koneksi Playwright fallback.")
        sys.exit(0)

    logger.info(f"Selesai. Total {len(df)} post unik untuk keyword '{args.keyword}'.")


if __name__ == "__main__":
    main()