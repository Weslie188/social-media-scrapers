"""
Scraping tweet berdasarkan daftar keyword
via twscrape, dengan checkpoint resumable dan pengambilan conversation_id,
mengikuti pola yang sama seperti pipeline hate speech / bareksa (search
awal -> kumpulkan conversation_id unik -> loop ambil reply chain tiap
conversation_id).

Tahap 1: SEARCH KEYWORD
    Loop tiap keyword di KEYWORDS, cari tweet-nya, simpan semua tweet +
    conversation_id. Tweet yang sudah pernah ke-capture oleh keyword lain
    (duplikat, karena satu tweet bisa match >1 keyword) di-skip otomatis.

Tahap 2: LOOP CONVERSATION_ID
    Untuk tiap conversation_id unik dari tahap 1 (gabungan semua keyword),
    ambil seluruh reply chain-nya pakai query "conversation_id:<id>".

Checkpoint disimpan di checkpoint.json supaya kalau proses terhenti
(rate limit, error, dsb), bisa lanjut dari titik terakhir tanpa
mengulang dari awal. Checkpoint juga menyimpan keyword mana saja yang
sudah selesai, dan set tweet ID yang sudah pernah ditulis ke CSV
(untuk dedup lintas keyword & lintas run).

Cara pakai:
    python 02_scrape_bareksa.py --stage search
    python 02_scrape_bareksa.py --stage replies

    # campaign terpisah (output & checkpoint tidak campur dengan run lama):
    python 02_scrape_bareksa.py --campaign contoh --db accounts.db \\
        --keywords-file keywords.example.yaml \\
        --since 2025-11-01 --until 2026-11-02 \\
        --limit-per-keyword 2000 --replies-top-n 500

Output:
    output/tweets_search_bareksa.csv   -> hasil tahap 1
    output/tweets_replies_bareksa.csv  -> hasil tahap 2
    checkpoint.json                       -> progress tracker
    (dengan --campaign X: output/X/tweets_search.csv, output/X/tweets_replies.csv,
     checkpoint_X.json)
"""

import argparse
import asyncio
import csv
import json
import os
from datetime import date, datetime, timedelta

from loguru import logger
from twscrape import API, gather
from twscrape.models import Tweet

# twscrape hanya mencatat blokir 429 lalu mengembalikan hasil kosong tanpa exception.
MAX_BLOCKED_TARGETS = 20
blocked_requests = 0
blocked_targets = 0

DB_PATH = "accounts.db"
OUTPUT_DIR = "output"
CHECKPOINT_PATH = "checkpoint.json"
SEARCH_CSV = os.path.join(OUTPUT_DIR, "tweets_search_bareksa.csv")
REPLIES_CSV = os.path.join(OUTPUT_DIR, "tweets_replies_bareksa.csv")

KEYWORDS = ["bareksa"]

SEARCH_LIMIT_PER_KEYWORD = 10000000000  # batas jumlah tweet yang diambil per keyword

# Filter bahasa OPSIONAL. Kosongkan ("") kalau mau semua bahasa --
# banyak tweet berbahasa Indonesia yang salah terdeteksi lang-nya oleh
# X, jadi filter lang:id sering bikin hasil jadi under-count parah.
LANG_FILTER = ""  # contoh: "lang:id" kalau mau filter, "" kalau tidak
DATE_FILTER = ""  # diisi dari --since/--until
MONTH_SLICES = []  # diisi --split-monthly: (label, "since:... until:...")
REPLIES_LIMIT = 200  # batas tweet per thread; -1 berarti semua

os.makedirs(OUTPUT_DIR, exist_ok=True)


# ---------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------

def load_checkpoint() -> dict:
    if os.path.exists(CHECKPOINT_PATH):
        with open(CHECKPOINT_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {}

    # default structure, biar backward-compatible kalau checkpoint lama
    # belum punya field baru
    state.setdefault("keywords_done", [])
    state.setdefault("conversation_ids", [])
    state.setdefault("conversation_ids_done", [])
    state.setdefault("tweet_ids_seen", [])
    return state


def save_checkpoint(state: dict):
    with open(CHECKPOINT_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------

FIELDNAMES = [
    "id",
    "conversation_id",
    "date",
    "username",
    "user_id",
    "text",
    "lang",
    "reply_count",
    "retweet_count",
    "like_count",
    "quote_count",
    "in_reply_to_tweet_id",
    "url",
    "matched_keyword",
]


def tweet_to_row(tw: Tweet, matched_keyword: str = "") -> dict:
    return {
        "id": tw.id,
        "conversation_id": tw.conversationId,
        "date": tw.date.isoformat() if tw.date else "",
        "username": tw.user.username if tw.user else "",
        "user_id": tw.user.id if tw.user else "",
        "text": (tw.rawContent or "").replace("\n", " ").strip(),
        "lang": tw.lang,
        "reply_count": tw.replyCount,
        "retweet_count": tw.retweetCount,
        "like_count": tw.likeCount,
        "quote_count": tw.quoteCount,
        "in_reply_to_tweet_id": tw.inReplyToTweetId,
        "url": tw.url,
        "matched_keyword": matched_keyword,
    }


def append_rows_to_csv(path: str, rows: list[dict]):
    file_exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def load_existing_csv_ids(path: str) -> set:
    """Baca ID tweet yang sudah ada di CSV (kalau file-nya sudah ada).

    Dipakai supaya dedup tidak cuma bergantung pada checkpoint.json --
    kalau checkpoint out-of-sync (mis. dihapus manual, atau crash di
    antara nulis CSV dan nulis checkpoint), CSV tetap tidak akan
    kemasukan baris duplikat karena dicek langsung dari isi filenya.
    """
    ids = set()
    if os.path.exists(path):
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ids.add(str(row["id"]))
    return ids


def dedupe_csv_file(path: str):
    """Baca ulang seluruh isi CSV, buang baris dengan id duplikat
    (baris pertama yang dipertahankan), lalu tulis ulang file-nya.

    Ini dedup langsung di level file -- dijalankan di akhir tiap stage
    supaya CSV yang jadi output benar-benar bersih dari duplikat,
    apapun yang terjadi selama proses penulisan sebelumnya.
    """
    if not os.path.exists(path):
        return

    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    seen = set()
    deduped_rows = []
    for row in rows:
        tid = row.get("id")
        if tid in seen:
            continue
        seen.add(tid)
        deduped_rows.append(row)

    removed = len(rows) - len(deduped_rows)

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(deduped_rows)

    if removed > 0:
        print(f"[dedupe] {path}: {removed} baris duplikat dihapus, "
              f"{len(deduped_rows)} baris tersisa")
    else:
        print(f"[dedupe] {path}: tidak ada duplikat, "
              f"{len(deduped_rows)} baris")


def count_blocked_request(_message):
    global blocked_requests
    blocked_requests += 1


def target_blocked(stage: str, label: str, requests_before: int) -> bool:
    """True kalau target ini kena blokir: jangan ditandai selesai. Berhenti kalau berulang."""
    global blocked_targets
    if blocked_requests == requests_before:
        return False
    blocked_targets += 1
    print(f"[{stage}] DIBLOKIR {label}, tidak ditandai selesai ({blocked_targets}/{MAX_BLOCKED_TARGETS})")
    if blocked_targets >= MAX_BLOCKED_TARGETS:
        print(f"[{stage}] DIHENTIKAN: {MAX_BLOCKED_TARGETS} target kena blokir pada run ini.")
        raise SystemExit(3)
    return True


def load_keywords_file(path: str) -> list[str]:
    """Baca keyword untuk Twitter dari YAML campaign, urut sesuai file."""
    import yaml

    with open(path, "r", encoding="utf-8") as f:
        groups = yaml.safe_load(f)["groups"]
    keywords = []
    for group in groups.values():
        if "twitter" in group.get("platforms", []):
            keywords.extend(group["keywords"])
    return keywords


def month_slices(since: str, until: str) -> list[tuple[str, str]]:
    """Pecah rentang tanggal per bulan kalender. X menghentikan hasil pencarian
    pada kedalaman tertentu, jadi rentang lebih pendek menjangkau lebih banyak."""
    slices = []
    start = date.fromisoformat(since)
    end = date.fromisoformat(until)
    while start < end:
        next_month = (start.replace(day=1) + timedelta(days=32)).replace(day=1)
        stop = min(next_month, end)
        slices.append((start.strftime("%Y-%m"), f"since:{start} until:{stop}"))
        start = stop
    return slices


def top_conversation_ids(path: str, top_n: int, lang: str | None = None) -> list[str]:
    """Conversation dengan reply terbanyak dari CSV hasil search."""
    totals = {}
    with open(path, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if lang and row["lang"] != lang:
                continue
            cid = row["conversation_id"]
            totals[cid] = max(totals.get(cid, 0), int(row["reply_count"] or 0))
    ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    return [cid for cid, n_replies in ranked if n_replies > 0][:top_n]


# ---------------------------------------------------------------------
# Tahap 1: search tiap keyword -> kumpulkan conversation_id, dedup tweet
# ---------------------------------------------------------------------

async def stage_search(api: API, state: dict):
    out_path = SEARCH_CSV

    conv_ids = set(state["conversation_ids"])
    # gabungkan ID dari checkpoint DAN ID yang benar-benar sudah ada di
    # CSV, supaya dedup tetap akurat walau checkpoint out-of-sync
    seen_ids = set(state["tweet_ids_seen"]) | load_existing_csv_ids(out_path)
    keywords_done = set(state["keywords_done"])

    # Tiap target = (label checkpoint, keyword, filter tanggal)
    if MONTH_SLICES:
        targets = [(f"{kw}|{label}", kw, date_filter) for kw in KEYWORDS for label, date_filter in MONTH_SLICES]
    else:
        targets = [(kw, kw, DATE_FILTER) for kw in KEYWORDS]
    keywords_todo = [target for target in targets if target[0] not in keywords_done]
    if not keywords_todo:
        print("[search] semua keyword sudah selesai, skip. "
              "Hapus checkpoint.json kalau mau ulang dari nol.")
        return

    print(f"[search] {len(keywords_todo)} keyword tersisa dari "
          f"{len(targets)} total")

    consecutive_empty = 0

    # Bulan kosong wajar untuk keyword langka, jadi ambangnya lebih longgar.
    max_consecutive_empty = 36 if MONTH_SLICES else 2

    for kw_i, (label, keyword, date_filter) in enumerate(keywords_todo, 1):
        query = " ".join(f"{keyword} {LANG_FILTER} {date_filter}".split())
        print(f"[search] ({kw_i}/{len(keywords_todo)}) keyword='{label}'")

        count_new = 0
        count_dupe = 0
        buffer = []
        requests_before = blocked_requests

        async for tw in api.search(query, limit=SEARCH_LIMIT_PER_KEYWORD):
            tid = str(tw.id)

            if tid in seen_ids:
                count_dupe += 1
                continue

            seen_ids.add(tid)
            conv_ids.add(str(tw.conversationId))
            buffer.append(tweet_to_row(tw, matched_keyword=keyword))
            count_new += 1

            # flush tiap 20 tweet baru supaya progress tidak hilang
            # kalau crash
            if len(buffer) >= 20:
                append_rows_to_csv(out_path, buffer)
                buffer = []
                state["conversation_ids"] = list(conv_ids)
                print(f"[search]   progress: {count_new} tweet baru, "
                      f"{count_dupe} duplikat di-skip")

        if buffer:
            append_rows_to_csv(out_path, buffer)

        state["conversation_ids"] = list(conv_ids)
        save_checkpoint(state)
        if target_blocked("search", label, requests_before):
            continue

        # Hasil kosong total biasanya berarti search sedang dibatasi, bukan
        # keyword-nya tidak punya tweet. Jangan tandai selesai supaya bisa
        # dicoba lagi, dan berhenti kalau berulang.
        if count_new + count_dupe == 0:
            consecutive_empty += 1
            print(f"[search] KOSONG keyword='{label}', tidak ditandai selesai")
            if consecutive_empty >= max_consecutive_empty:
                print(f"[search] DIHENTIKAN: {max_consecutive_empty} target berturut-turut kosong, "
                      "kemungkinan search dibatasi.")
                break
            continue
        consecutive_empty = 0

        keywords_done.add(label)
        state["keywords_done"] = list(keywords_done)
        state["conversation_ids"] = list(conv_ids)
        state["tweet_ids_seen"] = list(seen_ids)
        save_checkpoint(state)

        print(f"[search] selesai keyword='{label}': "
              f"{count_new} tweet baru, {count_dupe} duplikat di-skip")

    print(f"[search] semua keyword selesai. total "
          f"{len(seen_ids)} tweet unik, {len(conv_ids)} conversation_id "
          f"unik -> {out_path}")

    dedupe_csv_file(out_path)


# ---------------------------------------------------------------------
# Tahap 2: loop tiap conversation_id -> ambil reply chain
# ---------------------------------------------------------------------

async def stage_replies(api: API, state: dict, top_n: int | None = None, lang: str | None = None):
    if not state["conversation_ids"]:
        print("[replies] belum ada conversation_id. "
              "Jalankan --stage search dulu.")
        return

    out_path = REPLIES_CSV
    done = set(state["conversation_ids_done"])
    # gabungkan ID dari checkpoint DAN ID yang sudah ada di kedua CSV
    # (search + replies), supaya tidak ada tweet yang sama muncul dobel
    # baik di dalam satu file maupun lintas file
    search_csv_path = SEARCH_CSV
    seen_ids = (
        set(state["tweet_ids_seen"])
        | load_existing_csv_ids(search_csv_path)
        | load_existing_csv_ids(out_path)
    )
    targets = top_conversation_ids(search_csv_path, top_n, lang) if top_n else state["conversation_ids"]
    todo = [cid for cid in targets if cid not in done]

    print(f"[replies] {len(todo)} conversation_id tersisa dari "
          f"{len(targets)} total")

    for i, conv_id in enumerate(todo, 1):
        try:
            # tweet_thread menggunakan endpoint TweetDetail langsung
            # (bukan search index), jadi tidak dibatasi jendela waktu
            # pencarian dan bisa ambil thread lama sekalipun, selama
            # tweet-nya masih ada / tidak dihapus/private.
            rows = []
            requests_before = blocked_requests
            for tw in [t async for t in api.tweet_thread(int(conv_id), limit=REPLIES_LIMIT)]:
                tid = str(tw.id)
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                rows.append(tweet_to_row(tw, matched_keyword="reply_thread"))

            if rows:
                append_rows_to_csv(out_path, rows)

            if target_blocked("replies", f"conversation_id={conv_id}", requests_before):
                continue

            done.add(conv_id)
            state["conversation_ids_done"] = list(done)
            save_checkpoint(state)

            print(f"[replies] ({i}/{len(todo)}) conversation_id={conv_id} "
                  f"-> {len(rows)} tweet baru")

        except Exception as e:
            # Jangan hentikan seluruh proses kalau satu conversation_id
            # gagal (mis. tweet sudah dihapus, akun private, rate limit
            # sementara). Checkpoint tidak di-update untuk id ini supaya
            # dicoba lagi di run berikutnya.
            print(f"[replies] ERROR conversation_id={conv_id}: {e}")
            await asyncio.sleep(5)
            continue

    print(f"[replies] selesai untuk batch ini -> {out_path}")

    dedupe_csv_file(out_path)


# ---------------------------------------------------------------------
# Tahap 3: telusuri cabang -> buka tiap reply yang balasannya belum lengkap
# ---------------------------------------------------------------------

def replies_to_expand(lang: str | None, expanded: set[str]) -> list[str]:
    """Reply yang reply_count-nya lebih besar dari jumlah anak yang sudah tersimpan."""
    in_scope = set()
    with open(SEARCH_CSV, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not lang or row["lang"] == lang:
                in_scope.add(row["conversation_id"])
    children = {}
    candidates = []
    with open(REPLIES_CSV, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            parent = row["in_reply_to_tweet_id"]
            if parent:
                children[parent] = children.get(parent, 0) + 1
            if row["conversation_id"] in in_scope and row["id"] not in expanded:
                candidates.append((row["id"], int(row["reply_count"] or 0)))
    return [tid for tid, n_replies in candidates if n_replies > children.get(tid, 0)]


async def stage_expand(api: API, state: dict, lang: str | None):
    state.setdefault("expanded_ids", [])
    expanded = set(state["expanded_ids"])
    seen_ids = load_existing_csv_ids(SEARCH_CSV) | load_existing_csv_ids(REPLIES_CSV)
    consecutive_errors = 0
    depth_round = 0

    while True:
        todo = replies_to_expand(lang, expanded)
        depth_round += 1
        print(f"[expand] putaran {depth_round}: {len(todo)} reply perlu dibuka")
        if not todo:
            break
        for i, tweet_id in enumerate(todo, 1):
            try:
                rows = []
                requests_before = blocked_requests
                for tw in [t async for t in api.tweet_thread(int(tweet_id), limit=REPLIES_LIMIT)]:
                    tid = str(tw.id)
                    if tid not in seen_ids:
                        seen_ids.add(tid)
                        rows.append(tweet_to_row(tw, matched_keyword="reply_thread"))
                if rows:
                    append_rows_to_csv(REPLIES_CSV, rows)
                state["expanded_ids"] = list(expanded)
                if blocked_requests != requests_before:
                    save_checkpoint(state)
                if target_blocked("expand", f"tweet_id={tweet_id}", requests_before):
                    continue
                expanded.add(tweet_id)
                consecutive_errors = 0
                if i % 50 == 0 or i == len(todo):
                    state["expanded_ids"] = list(expanded)
                    save_checkpoint(state)
                    print(f"[expand] ({i}/{len(todo)}) total dibuka {len(expanded)}")
            except Exception as e:
                consecutive_errors += 1
                print(f"[expand] ERROR tweet_id={tweet_id}: {e}")
                if consecutive_errors >= 20:
                    state["expanded_ids"] = list(expanded)
                    save_checkpoint(state)
                    print("[expand] DIHENTIKAN: 20 error berturut-turut.")
                    return
                await asyncio.sleep(5)
        state["expanded_ids"] = list(expanded)
        save_checkpoint(state)

    print("[expand] selesai")
    dedupe_csv_file(REPLIES_CSV)


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

async def main():
    global KEYWORDS, SEARCH_LIMIT_PER_KEYWORD, DATE_FILTER, MONTH_SLICES, REPLIES_LIMIT
    global SEARCH_CSV, REPLIES_CSV, CHECKPOINT_PATH

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--stage",
        choices=["search", "replies", "expand", "all"],
        default="all",
        help="Tahap yang ingin dijalankan",
    )
    parser.add_argument("--keywords-file", help="YAML keyword campaign (menggantikan KEYWORDS)")
    parser.add_argument("--campaign", help="Pisahkan output & checkpoint ke output/<campaign>/")
    parser.add_argument("--since", help="Tanggal awal, YYYY-MM-DD")
    parser.add_argument("--until", help="Tanggal akhir (eksklusif), YYYY-MM-DD")
    parser.add_argument("--limit-per-keyword", type=int, help="Batas tweet per keyword")
    parser.add_argument("--replies-top-n", type=int, help="Ambil reply hanya dari N conversation teramai")
    parser.add_argument("--replies-lang", help="Dengan --replies-top-n: hanya conversation berbahasa ini, mis. in")
    parser.add_argument("--split-monthly", action="store_true", help="Pecah pencarian per bulan (perlu --since dan --until)")
    parser.add_argument("--replies-limit", type=int, default=200, help="Batas tweet per thread, -1 untuk semua")
    parser.add_argument("--expand-tree", action="store_true", help="Setelah replies, telusuri cabang balasan")
    parser.add_argument("--db", default=DB_PATH, help="Path accounts DB twscrape")
    args = parser.parse_args()

    if args.keywords_file:
        KEYWORDS = load_keywords_file(args.keywords_file)
    if args.limit_per_keyword:
        SEARCH_LIMIT_PER_KEYWORD = args.limit_per_keyword
    DATE_FILTER = " ".join(
        f"{op}:{value}" for op, value in (("since", args.since), ("until", args.until)) if value
    )
    REPLIES_LIMIT = args.replies_limit
    if args.split_monthly:
        MONTH_SLICES = month_slices(args.since, args.until)
    if args.campaign:
        campaign_dir = os.path.join(OUTPUT_DIR, args.campaign)
        os.makedirs(campaign_dir, exist_ok=True)
        SEARCH_CSV = os.path.join(campaign_dir, "tweets_search.csv")
        REPLIES_CSV = os.path.join(campaign_dir, "tweets_replies.csv")
        CHECKPOINT_PATH = f"checkpoint_{args.campaign}.json"

    logger.add(count_blocked_request, level="WARNING", filter=lambda record: "Blocked by" in record["message"])
    api = API(args.db)
    state = load_checkpoint()

    if args.stage in ("search", "all"):
        await stage_search(api, state)

    if args.stage in ("replies", "all"):
        state = load_checkpoint()  # reload in case search stage updated it
        await stage_replies(api, state, top_n=args.replies_top_n, lang=args.replies_lang)

    if args.stage == "expand" or (args.stage == "all" and args.expand_tree):
        await stage_expand(api, load_checkpoint(), args.replies_lang)


if __name__ == "__main__":
    asyncio.run(main())