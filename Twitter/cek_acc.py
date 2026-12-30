"""
Cek status semua akun yang sudah ditambahkan ke accounts.db.

Jalankan ini setelah 01_setup_accounts.py untuk memastikan akun
benar-benar valid sebelum lanjut scraping. Error seperti:

    (353) This request requires a matching csrf cookie and header

artinya ct0 tidak cocok/valid untuk sesi auth_token akun tersebut.

Cara pakai:
    python 00_check_accounts.py
"""

import asyncio
from twscrape import API


async def main():
    api = API("accounts.db")

    accounts = await api.pool.accounts_info()
    if not accounts:
        print("Belum ada akun di accounts.db. Jalankan "
              "01_setup_accounts.py dulu.")
        return

    print(f"Total akun terdaftar: {len(accounts)}\n")

    for acc in accounts:
        print(f"- {acc['username']}: active={acc['active']}, "
              f"last_used={acc['last_used']}, "
              f"error_msg={acc.get('error_msg')}")

    # Catatan: twscrape tidak menyediakan cara memilih akun spesifik
    # lewat api.search() -- pool yang otomatis memilih akun mana yang
    # dipakai per request. Jadi kalau salah satu akun error 353,
    # solusinya adalah menghapus & menambahkan ulang akun itu dengan
    # auth_token + ct0 yang baru, bukan testing satu-satu.
    inactive = [a for a in accounts if not a["active"]]
    if inactive:
        print(f"\n{len(inactive)} akun tidak aktif / bermasalah:")
        for acc in inactive:
            print(f"  - {acc['username']}: {acc.get('error_msg')}")
        print(
            "\nUntuk akun yang bermasalah, jalankan ulang login manual "
            "di browser (incognito), ambil auth_token & ct0 BARU "
            "(pastikan diambil dalam satu sesi yang sama, jangan "
            "campur dari tab/window berbeda), lalu re-add akun itu."
        )
    else:
        print("\nSemua akun berstatus active=True.")


if __name__ == "__main__":
    asyncio.run(main())