# YouTube Scraper

Mengumpulkan video + **semua comment (top-level + reply)** via **YouTube Data
API v3** (API resmi Google).

## Target

| Channel | Filter | Alasan |
|---|---|---|
| `@bareksasuperapp` | tanpa filter (semua video, all time) | channel resmi Bareksa |

Ubah target di dict `CHANNELS` dalam `youtube_scraper.py`.

## Setup

```bash
pip install -r requirements.txt          # google-api-python-client, pandas
export YOUTUBE_API_KEY="AIza..."          # dari Google Cloud Console, aktifkan "YouTube Data API v3"
```

## Cara jalankan

```bash
cd YouTube
python youtube_scraper.py
# atau: python youtube_scraper.py --api-key AIza...
```

Disarankan `caffeinate -i python3 youtube_scraper.py` (macOS) supaya tidak
tidur di tengah run yang panjang.

**Checkpoint-resumable:** video yang comment-nya sudah selesai dicatat di
`output/checkpoint.json`. Kalau mati di tengah jalan, jalankan ulang → skip
video yang sudah selesai. Daftar video di-cache di `output/youtube_videos.csv`.

## Kuota API

Default kuota YouTube Data API = **10.000 unit/hari**. `commentThreads.list`
= 1 unit/panggilan (100 comment/panggilan). Channel besar bisa menghabiskan
kuota → lanjutkan besoknya (checkpoint menjaga progress). Error `403/429/500/503`
di-retry dengan backoff; `commentsDisabled`/`videoNotFound` di-skip.

## Output (`output/`)

| File | Kolom utama |
|---|---|
| `youtube_videos.csv` | `video_id, title, description, published_at, view_count, like_count, comment_count, channel_source` |
| `youtube_comments.csv` | `channel_source, video_id, comment_id, parent_id, author, author_channel_id, text, like_count, total_reply_count, published_at, updated_at, is_reply` |
| `checkpoint.json` | `done_videos[]`, `videos_collected` |
