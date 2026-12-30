# Instagram Scraper

Mengumpulkan post + comment yang berhubungan dengan **"bareksa"** dari:
akun **@bareksa**, hasil **search keyword**, dan halaman **hashtag #bareksa**.

Diadaptasi dari pola [Meta-Threads-Scraper](https://github.com/KarlYu130/Meta-Threads-Scraper),
disesuaikan dengan karakteristik Instagram.

## Cara kerja (per jenis target)

| Target | Metode | Kenapa |
|---|---|---|
| **Profile** (default, ~12 post terakhir) | HTTP endpoint publik `i.instagram.com/api/v1/users/web_profile_info/` (header `X-IG-App-ID: 936619743392459`) | Return JSON langsung, tanpa browser. Batas resmi endpoint: ~12 post terbaru |
| **Profile** `--all-time` | Playwright — scroll grid profil, intercept response GraphQL/API | Endpoint publik tidak menyediakan pagination untuk visitor |
| **Search keyword** | Playwright — scroll `/explore/search/keyword/?q=...` | Tidak ada endpoint JSON publik yang stabil (2025+) |
| **Hashtag** | Playwright — scroll `/explore/tags/<tag>/`, + filter caption harus mengandung kata hashtag (jaring pengaman kebocoran section "suggested") | idem search |
| **Comments** | Playwright — ekstraksi **DOM langsung** via `page.evaluate()`, anchor `<time datetime>` + `<a href="/username/">` | `preview_comments` di JSON selalu kosong; comment cuma ada di DOM React. Opsi GraphQL `doc_id` tersedia tapi fragile (berubah tiap 2–4 minggu) |

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
cp config.yaml.example config.yaml     # lalu isi cookie kalau perlu
```

`config.yaml` — parameter penting:
- `cookie` — string cookie sesi login (akun sekunder). Profile publik jalan
  tanpa ini; **search & comments hampir pasti butuh**.
- `dump_raw` — `true` menyimpan HTML/JSON mentah ke `data/raw/` (bisa ratusan
  MB; set `false` kalau tidak debug).
- `max_scrolls` / `max_scrolls_unlimited` / `stagnant_scrolls` — kontrol
  kedalaman scroll. Proses berhenti kalau `stagnant_scrolls` putaran berturut
  tidak ada item baru.
- `comments_doc_id` — opsional, untuk jalur GraphQL comment yang lebih cepat.

## Cara jalankan

Dijalankan sebagai module dari folder **induk** (folder utama repo):

```bash
cd ..
python -m Instagram.main --username bareksa                       # ~12 post terakhir (HTTP)
python -m Instagram.main --username bareksa --all-time            # SEMUA post akun (Playwright)
python -m Instagram.main --keyword "bareksa" --limit 100          # search
python -m Instagram.main --hashtag "bareksa" --limit 100          # hashtag
python -m Instagram.main --username bareksa --hashtag bareksa --all-time   # gabungan + dedupe

# tambahkan --with-comments untuk ambil comment tiap post (jauh lebih lambat)
python -m Instagram.main --username bareksa --all-time --with-comments
```

Flag: `--limit N` (target post unik; diabaikan bila `--all-time`),
`--all-time`/`--no-limit` (tanpa batas), `--with-comments`,
`--comments-limit`, `--comments-delay`, `--no-resume` (abaikan checkpoint).

Kalau terputus di tengah `--with-comments`, jalankan command sama lagi →
lanjut dari post yang belum diambil comment-nya (`data/comments_checkpoint.json`).

## File kode

| File | Isi |
|---|---|
| `main.py` | CLI + orkestrasi (profile / search / hashtag / combined, loop comment + checkpoint) |
| `scraper.py` | `InstagramScraper` — fetch profile/search/hashtag/comment, sesi HTTP + Playwright (browser di-reuse lintas panggilan) |
| `parser.py` | `InstagramRawParser` — normalisasi field (`_text`, `_like_count`, …), validasi format shortcode (11 char), `dedupe_merge()` |
| `exporter.py` | `Exporter` — tulis CSV/JSON tanpa membuang kolom apa pun (union semua key) |
| `utils/logger.py`, `utils/error_handler.py` | Logger + decorator `@retry` |

## Output (`output/`)

| Pola file | Isi |
|---|---|
| `instagram_<name>_posts.{csv,json}` | Post dari profile (~12 terakhir) |
| `instagram_<name>_all_posts.{csv,json}` | Post dari profile all-time |
| `instagram_<kw>_search.{csv,json}` | Post hasil search |
| `instagram_hashtag_<tag>_posts.{csv,json}` | Post hasil hashtag |
| `instagram_combined_<user>_<tag>_posts.{csv,json}` | Gabungan profile + hashtag, sudah dedupe (`_source_list` mencatat asal) |
| `instagram_<runkey>_comments.{csv,jsonl}` | Comment; JSONL ditulis per-post (aman dari interupsi), CSV digabung ulang tiap run |
