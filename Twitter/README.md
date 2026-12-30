# Twitter / X Scraper

Mengumpulkan tweet dan seluruh rantai balasannya untuk daftar keyword, lewat
[twscrape](https://github.com/vladkens/twscrape).

```bash
pip install -r requirements.txt
cp accounts.example.json accounts.json          # isi auth_token dan ct0 akun sekunder
python 01_setup_accounts.py                     # daftarkan akun ke accounts.db lokal
python cek_acc.py                               # cek akun aktif
python 02_scrape_bareksa.py --stage search      # tahap 1: cari tweet per keyword
python 02_scrape_bareksa.py --stage replies     # tahap 2: ambil balasan tiap percakapan
```

Kalau terputus, jalankan perintah yang sama lagi. Progres tersimpan di `checkpoint.json`.
Opsi lain (rentang tanggal, pecah per bulan, telusuri cabang balasan) ada di `--help`.

| File | Isi |
|---|---|
| `02_scrape_bareksa.py` | Pencarian, rantai balasan, dan penelusuran cabang, dengan checkpoint dan dedup |
| `reset_db.py`, `resetz_scrape.py` | Hapus akun lokal, atau mulai scraping dari nol |
| `files/noise_reduction.py` | Buang retweet murni, duplikat, tweet kosong, dan spam beruntun |
| `files/preprocessing_pipeline.py` | Bersihkan teks: emoji, slang, kata memanjang, stopword, dan bahasa |

`preprocessing_pipeline.py` memerlukan `colloquial-indonesian-lexicon.csv` dari
[kamus-alay](https://github.com/nasalsabila/kamus-alay). Simpan di folder `files/`.
