"""
Reset progress scraping: checkpoint.json dan/atau file output CSV.

Berguna kalau ada run sebelumnya yang gagal/kosong (mis. karena token
akun belum valid saat itu) dan checkpoint-nya kadung menandai tahap
tertentu "selesai" padahal hasilnya 0.

Cara pakai:
    python 06_reset_scrape_progress.py            # hapus checkpoint saja
    python 06_reset_scrape_progress.py --all       # hapus checkpoint + output CSV
"""

import argparse
import os
import shutil

CHECKPOINT_PATH = "checkpoint.json"
OUTPUT_DIR = "output"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all",
        action="store_true",
        help="Hapus juga folder output/ (hasil CSV), bukan cuma checkpoint",
    )
    args = parser.parse_args()

    if os.path.exists(CHECKPOINT_PATH):
        os.remove(CHECKPOINT_PATH)
        print(f"[reset] {CHECKPOINT_PATH} dihapus")
    else:
        print(f"[reset] {CHECKPOINT_PATH} tidak ditemukan, skip")

    if args.all:
        if os.path.exists(OUTPUT_DIR):
            shutil.rmtree(OUTPUT_DIR)
            print(f"[reset] folder {OUTPUT_DIR}/ dihapus")
        else:
            print(f"[reset] folder {OUTPUT_DIR}/ tidak ditemukan, skip")
    else:
        print(
            f"[reset] folder {OUTPUT_DIR}/ TIDAK dihapus "
            "(pakai --all kalau mau hapus juga)"
        )

    print("\nSelesai. Jalankan ulang 02_scrape_bareksa.py untuk mulai fresh.")


if __name__ == "__main__":
    main()