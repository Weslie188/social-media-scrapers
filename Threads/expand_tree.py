"""
Ambil semua balasan post Threads hasil campaign, lalu telusuri cabangnya.

Hasil masuk ke output/<campaign>/threads_tree_replies.jsonl. `_parent_post_id` berisi
post atau reply yang halamannya dibuka, `_root_post_id` post asalnya, `_depth` kedalaman.

Cara pakai (dari folder utama repo):
    python -m Threads.expand_tree --campaign contoh --since 2025-11-01 --depth 3
"""

import argparse
import glob
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .main import _load_checkpoint, _load_settings, _save_checkpoint
from .parser import ThreadsRawParser
from .scraper import ThreadsKeywordScraper
from .utils.logger import get_logger

ROOT = Path(__file__).resolve().parent
logger = get_logger(__name__)

INDONESIAN_RE = re.compile(
    r"\b(yang|dan|di|ke|dari|untuk|ini|itu|aku|saya|gue|gua|gw|kamu|ga|gak|nggak|tidak|"
    r"kalo|kalau|udah|sudah|aja|saja|banget|bisa|buat|sama|ada|apa|dong|sih|nih|kok|beli|jual|rugi|untung)\b",
    re.IGNORECASE,
)
MAX_CONSECUTIVE_ERRORS = 10
MAX_CONSECUTIVE_EMPTY = 40
REPLIES_LIMIT = 100000
# Nilai config (30 x 2 detik) membuat tiap halaman menunggu sekitar 1 menit setelah balasan habis.
STAGNANT_SCROLLS = 8
OFFLINE_WAIT_SECONDS = 60


def load_posts(output_dir: Path, since: str) -> dict:
    posts = {}
    for path in glob.glob(str(output_dir / "threads_*_raw.json")):
        for item in json.load(open(path, encoding="utf-8")):
            posts[str(item.get("_id"))] = item
    start = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
    selected = {}
    for post_id, item in posts.items():
        created = str(item.get("_created_at") or "")
        try:
            in_window = datetime.fromisoformat(created.replace("Z", "+00:00")) >= start
        except ValueError:
            in_window = False
        if in_window and len(INDONESIAN_RE.findall(str(item.get("_text")))) >= 2:
            selected[post_id] = item
    return selected


def main() -> None:
    parser_args = argparse.ArgumentParser()
    parser_args.add_argument("--campaign", required=True)
    parser_args.add_argument("--since", required=True)
    parser_args.add_argument("--depth", type=int, default=3)
    parser_args.add_argument("--delay", type=float, default=3)
    args = parser_args.parse_args()

    data_dir = ROOT / "data" / args.campaign
    output_dir = ROOT / "output" / args.campaign
    checkpoint_path = data_dir / "tree_checkpoint.json"
    out_path = output_dir / "threads_tree_replies.jsonl"

    state = _load_checkpoint(checkpoint_path, default={"opened": []})
    opened = set(state["opened"])
    scraper = ThreadsKeywordScraper(settings=_load_settings(), data_dir=data_dir)
    scraper.stagnant_scrolls = STAGNANT_SCROLLS
    parser = ThreadsRawParser()

    # Antrean: (id, url, jumlah reply dilaporkan, kedalaman, id post asal, keyword)
    queue = []
    for post_id, item in load_posts(output_dir, args.since).items():
        if (item.get("_reply_count") or 0) > 0:
            queue.append((post_id, item.get("_url"), item["_reply_count"], 1, post_id, item.get("_keyword_searched")))
    # Reply yang sudah tersimpan ikut dibuka kalau punya balasan sendiri.
    if out_path.exists():
        with open(out_path, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if (r.get("_reply_count") or 0) > 0 and r["_depth"] < args.depth:
                    queue.append((str(r["_id"]), r.get("_url"), r["_reply_count"], r["_depth"] + 1,
                                  r["_root_post_id"], r.get("_keyword_searched")))
    logger.info(f"[tree] {len(queue)} halaman awal, {len(opened)} sudah dibuka")

    consecutive_errors = 0
    consecutive_empty = 0
    total = 0
    i = 0
    while i < len(queue):
        node_id, url, n_replies, depth, root_id, keyword = queue[i]
        i += 1
        if node_id in opened or not url:
            continue
        try:
            raw = scraper.fetch_thread_replies(post_url=url, thread_id=node_id, limit=REPLIES_LIMIT, expected=n_replies)
            replies = parser.parse_items(raw, keyword=keyword)
        except Exception as e:
            # Mac tidur atau internet putus bukan tanda diblokir: tunggu lalu ulangi halaman ini.
            if "ERR_INTERNET_DISCONNECTED" in str(e):
                logger.warning("[tree] Internet terputus, menunggu koneksi.")
                time.sleep(OFFLINE_WAIT_SECONDS)
                i -= 1
                continue
            consecutive_errors += 1
            logger.warning(f"[tree] Gagal membuka {node_id}: {e}")
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                logger.error("[tree] DIHENTIKAN: error berturut-turut, sesi atau akses kemungkinan bermasalah.")
                sys.exit(3)
            time.sleep(args.delay)
            continue

        consecutive_errors = 0
        consecutive_empty = 0 if replies else consecutive_empty + 1
        if consecutive_empty >= MAX_CONSECUTIVE_EMPTY:
            logger.error("[tree] DIHENTIKAN: banyak halaman kosong berturut-turut, kemungkinan diblokir.")
            sys.exit(3)

        with open(out_path, "a", encoding="utf-8") as f:
            for r in replies:
                r.update(_is_reply=True, _parent_post_id=node_id, _root_post_id=root_id, _depth=depth)
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                if (r.get("_reply_count") or 0) > 0 and depth < args.depth:
                    queue.append((str(r["_id"]), r.get("_url"), r["_reply_count"], depth + 1, root_id, keyword))

        total += len(replies)
        opened.add(node_id)
        state["opened"] = list(opened)
        _save_checkpoint(checkpoint_path, state)
        logger.info(f"[tree] ({i}/{len(queue)}) depth={depth} dilaporkan={n_replies} didapat={len(replies)} total={total}")
        time.sleep(args.delay)

    logger.info(f"[tree] selesai. {total} balasan baru -> {out_path}")


if __name__ == "__main__":
    main()
