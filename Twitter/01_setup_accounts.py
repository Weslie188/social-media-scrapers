"""
Daftarkan akun X ke accounts.db (SQLite lokal) untuk twscrape, memakai cookie sesi.

Isi accounts.json (contoh: accounts.example.json). File itu dan accounts.db ada di
.gitignore, karena auth_token setara dengan sesi login penuh. Jangan pakai akun utama.

auth_token dan ct0 diambil dari browser setelah login ke x.com:
DevTools > Application > Cookies > https://x.com

    python 01_setup_accounts.py
"""

import asyncio
import json
import sys
from pathlib import Path

ACCOUNTS_FILE = Path("accounts.json")

# Panjang wajar, untuk menangkap nilai yang terpotong saat disalin.
AUTH_TOKEN_MIN_LEN = 30
CT0_MIN_LEN = 100


def validate(account: dict) -> list[str]:
    problems = []
    for name, minimum in (("auth_token", AUTH_TOKEN_MIN_LEN), ("ct0", CT0_MIN_LEN)):
        value = account.get(name, "")
        if len(value.strip()) < minimum:
            problems.append(f"{name} kosong atau terpotong ({len(value.strip())} karakter)")
        if value != value.strip() or '"' in value or "'" in value:
            problems.append(f"{name} mengandung spasi atau tanda kutip")
    return problems


async def main():
    if not ACCOUNTS_FILE.exists():
        sys.exit("accounts.json belum ada. Salin dari accounts.example.json lalu isi.")
    accounts = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))

    problems = [f"{a.get('label')}: {p}" for a in accounts for p in validate(a)]
    if problems:
        sys.exit("Perbaiki dulu accounts.json:\n  " + "\n  ".join(problems))

    from twscrape import API

    api = API("accounts.db")
    for a in accounts:
        await api.pool.add_account(
            username=a["label"],
            password="unused",  # login lewat cookie, bukan password
            email="unused",
            email_password="unused",
            cookies=f"auth_token={a['auth_token']}; ct0={a['ct0']}",
        )
    for acc in await api.pool.accounts_info():
        print(f"{acc['username']}: active={acc['active']}")


if __name__ == "__main__":
    asyncio.run(main())
