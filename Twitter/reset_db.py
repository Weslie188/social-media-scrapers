"""
Reset accounts.db -- hapus semua akun yang tersimpan supaya bisa mulai
dari nol (berguna kalau token lama sudah terlanjur salah/ke-truncate
dan mau ditambahkan ulang dari awal).

Cara pakai:
    python 04_reset_accounts_db.py

Ini akan menghapus file accounts.db sepenuhnya. checkpoint.json dan
hasil scraping di folder output/ TIDAK ikut terhapus (beda file).
"""

import os

DB_PATH = "accounts.db"


def main():
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print(f"[reset] {DB_PATH} berhasil dihapus. "
              "Jalankan ulang script tambah akun untuk mulai dari nol.")
    else:
        print(f"[reset] {DB_PATH} tidak ditemukan, tidak ada yang dihapus.")


if __name__ == "__main__":
    main()