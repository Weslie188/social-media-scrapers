# TikTok Scraper

Mengumpulkan video + **comment & reply** terkait **"bareksa"** (dari search
dan hashtag #bareksa). Dua tahap dengan pendekatan **sengaja berbeda**:

| Tahap | Metode | Kenapa |
|---|---|---|
| **1. Discovery `video_id`** | **Playwright** (browser asli) — buka halaman search + `/tag/bareksa`, biarkan browser fire request-nya sendiri, **intercept** response JSON | TikTok pasang WAF challenge ("Please wait…") di endpoint search/hashtag/profil untuk HTTP polos. Browser nge-solve challenge otomatis. Kalau captcha visual muncul, script **pause** dan minta solve manual |
| **2. Comment + reply** | **HTTP request polos** (`requests.Session`, tanpa browser) ke `/api/comment/list/` & `/api/comment/list/reply/` | Endpoint comment terbukti masih bisa diakses langsung tanpa WAF — jauh lebih cepat, tanpa risiko captcha. Diadaptasi dari [tiktok-comment-scrapper](https://github.com/RomySaputraSihananda/tiktok-comment-scrapper) + tambahan `like_count` |

## Setup

```bash
pip install -r requirements.txt          # playwright, requests, jmespath, loguru, pandas
playwright install chromium
```

## Cara jalankan

```bash
cd TikTok

# Full pipeline: discovery (search + hashtag) → scrape semua comment
python3 tiktok_bareksa_pipeline.py

# Opsi
python3 tiktok_bareksa_pipeline.py --search-query "bareksa" --hashtag "bareksa"
python3 tiktok_bareksa_pipeline.py --limit 3            # batasi video (testing)
python3 tiktok_bareksa_pipeline.py --skip-discovery     # pakai videos.csv yang sudah ada
python3 tiktok_bareksa_pipeline.py --skip-comments      # discovery saja
python3 tiktok_bareksa_pipeline.py --headless           # browser tanpa jendela
```

Login manual: saat pertama kali, browser membuka halaman login TikTok. Login
manual → tekan ENTER → sesi disimpan ke `tiktok_storage_state.json` dan
dipakai ulang di run berikutnya. (Discovery bisa jalan anonim juga, tapi lebih
sering kena captcha.)

Terputus → jalankan command sama lagi. Checkpoint per-halaman
(`tiktok_discovery_checkpoint.json`) & per-video
(`tiktok_comments_checkpoint.json`).

## File kode

| File | Isi |
|---|---|
| `tiktok_bareksa_pipeline.py` | **Pipeline gabungan** (tahap 1 + 2) dalam satu file — dipakai untuk run normal |
| `tiktok_intercept_scrape.py` | Tahap 1 **saja**, standalone (versi lama sebelum digabung) |
| `tiktok_comment_scrape.py` | Tahap 2 **saja**, standalone — baca `output/tiktok_bareksa_videos.csv`, opsi `--input`, `--limit`, `--delay` |

> `tiktok_intercept_scrape.py` + `tiktok_comment_scrape.py` = versi terpisah
> yang isinya sudah dilebur ke `tiktok_bareksa_pipeline.py`. Disimpan sebagai
> alternatif kalau mau jalankan satu tahap saja tanpa yang lain.

## Output (`output/`)

| File | Kolom |
|---|---|
| `tiktok_bareksa_videos.csv` | `id, url, source, desc` (`source` = `search` / `hashtag`) |
| `tiktok_bareksa_comments.csv` | `video_id, comment_id, parent_comment_id, author_username, text, like_count, reply_count, create_time` |

Checkpoint & `tiktok_storage_state.json` ada di folder `TikTok/` (bukan `output/`).
