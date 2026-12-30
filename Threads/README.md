# Threads Scraper

Mengumpulkan post + reply hasil **search keyword** (`/search?q=bareksa`) di
Threads. Diadaptasi dari [Meta-Threads-Scraper](https://github.com/KarlYu130/Meta-Threads-Scraper)
(dari mode profile → mode search keyword, + fitur reply berbasis checkpoint).

## Cara kerja

1. **HTTP GET** halaman search → ekstrak `__NEXT_DATA__` (script JSON SSR) +
   script `application/json` lain → walk rekursif cari objek "post-like"
   (punya `id`/`pk`/`code` + `text`/`caption`/metrics).
2. **Fallback Playwright** kalau HTTP tidak menghasilkan apa-apa: scroll
   halaman + intercept response `graphql`/`api`.
3. **Reply** (`--with-replies`): untuk tiap post, buka halamannya, ambil reply
   dengan pola sama.

> Halaman **search** Threads terbukti **tidak SSR** → HTTP-only selalu kosong
> untuk search. Default `skip_http_for_search: true` langsung pakai Playwright
> (hemat beberapa detik). Set `false` kalau suatu saat Threads meng-SSR search
> lagi.

## Setup

```bash
pip install -r requirements.txt          # requests, pandas, pyyaml, playwright
playwright install chromium
cp config.yaml.example config.yaml       # isi cookie kalau HTTP-only kurang hasil
```

`config.yaml`:
- `cookie` — opsional, cookie sesi login untuk fallback Playwright.
- `http_only` — `true` = tidak pernah fallback Playwright (jangan untuk search).
- `skip_http_for_search` — `true` (default) = langsung Playwright untuk search.
- `max_scrolls` (40), `stagnant_scrolls` (30), `scroll_pause_ms`,
  `page_settle_ms` — kontrol scroll.
- `dump_raw` — simpan HTML + payload mentah ke `data/raw/`.

## Cara jalankan

Sebagai module dari folder induk (folder utama repo):

```bash
cd ..
python -m Threads.main --keyword "bareksa" --limit 100
python -m Threads.main --keyword "bareksa" --limit 100 --with-replies
python -m Threads.main --keyword "bareksa" --with-replies --replies-limit 50 --replies-delay 2
```

Flag: `-k/--keyword` (wajib), `--limit`, `--with-replies`, `--replies-limit`,
`--replies-delay`, `--no-resume`.

Terputus di tengah `--with-replies` → jalankan command sama lagi, lanjut dari
`data/replies_checkpoint.json`.

Bisa juga di-import ke pipeline lain:
```python
from Threads.main import run_keyword_scrape
df, json_path, csv_path = run_keyword_scrape(keyword="bareksa", limit=100, with_replies=True)
```

## File kode

| File | Isi |
|---|---|
| `main.py` | CLI + orkestrasi, loop reply + checkpoint, `run_keyword_scrape()` |
| `scraper.py` | `ThreadsKeywordScraper` — `fetch_keyword_threads()`, `fetch_thread_replies()`, ekstraksi `__NEXT_DATA__` + fallback Playwright |
| `parser.py` | `ThreadsRawParser` — normalisasi field (semua field asli dipertahankan) |
| `exporter.py` | `Exporter` — CSV/JSON tanpa membuang kolom |
| `utils/` | `logger.py`, `error_handler.py` (`@retry`) |

## Output (`output/`)

| File | Isi |
|---|---|
| `threads_<kw>_raw.{csv,json}` | Post hasil search |
| `threads_<kw>_raw_with_replies.{csv,json}` | Post + reply digabung |
| `threads_<kw>_replies.{csv,jsonl}` | Reply saja; JSONL per-post (aman interupsi), CSV digabung ulang tiap run |
| `data/replies_checkpoint.json` | Progress: post_id yang reply-nya sudah diambil, per keyword |
