"""
parser.py -- Instagram, prinsip sama dengan threads_keyword_scraper/parser.py:
SEMUA field mentah dipertahankan, field ternormalisasi ditambahkan dengan
prefix underscore, tidak menggantikan apapun.

BUG FIX (root cause "diarahkan ke page lain" saat comment-scraping hasil
hashtag): sebelumnya `shortcode = raw.get("shortcode") or raw.get("code")`
menerima APAPUN yang ada di key "code", padahal halaman hashtag/explore
mengembalikan banyak jenis objek GraphQL sekaligus (bukan cuma post) --
beberapa di antaranya kebetulan punya key "code" yang BUKAN shortcode post
(mis. locale/tracking code dari objek lain yang ikut ke-walk rekursif oleh
heuristik `is_post_like` di scraper.py). Shortcode palsu ini dipakai bikin
URL /p/<shortcode>/ yang redirect ke halaman lain -- itu sumber bug-nya.

FIX: validasi format shortcode dengan regex sebelum diterima. Shortcode IG
asli SELALU 11 karakter alfanumerik (+ _/-), terverifikasi dari sample
nyata yang sudah kita lihat: DbsCxQ8kRJV, DbpSW93CZ_3, dst -- semua persis
11 char. Kalau tidak match pola ini, dianggap BUKAN shortcode valid dan
_shortcode dikosongkan (post itu di-skip dari comment-scraping, lebih aman
daripada nyasar ke halaman salah).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from .utils.logger import get_logger

logger = get_logger(__name__)

# Shortcode IG: persis 11 karakter, alfanumerik + underscore/dash.
# Kalau ternyata suatu saat Instagram pakai panjang lain, longgarkan regex ini
# (mis. jadi {8,15}) setelah verifikasi manual dari sample shortcode terbaru.
_SHORTCODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _looks_like_valid_shortcode(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_SHORTCODE_PATTERN.match(value))


class InstagramRawParser:
    def parse_item(
        self, raw: Dict[str, Any], keyword: Optional[str] = None, hashtag: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        try:
            pid = raw.get("id") or raw.get("pk") or raw.get("shortcode") or raw.get("code") or ""
            if not pid:
                return None

            caption = raw.get("caption")
            if isinstance(caption, dict):
                text = caption.get("text", "")
            elif isinstance(caption, str):
                text = caption
            else:
                text = raw.get("text", "") or ""

            username = ""
            owner = raw.get("owner") or raw.get("user") or {}
            if isinstance(owner, dict):
                username = owner.get("username", "")

            like_count = (
                raw.get("like_count")
                or self._get_nested(raw, ["edge_media_preview_like", "count"])
                or self._get_nested(raw, ["edge_liked_by", "count"])
                or 0
            )
            comment_count = (
                raw.get("comment_count")
                or self._get_nested(raw, ["edge_media_to_comment", "count"])
                or self._get_nested(raw, ["edge_media_to_parent_comment", "count"])
                or 0
            )
            ts = raw.get("taken_at") or raw.get("taken_at_timestamp") or raw.get("created_at")

            # BUG FIX: dulu `raw.get("shortcode") or raw.get("code") or ""` --
            # sekarang divalidasi dulu formatnya sebelum diterima (lihat catatan
            # di atas file ini soal kenapa ini penting).
            candidate_shortcode = raw.get("shortcode") or raw.get("code") or ""
            shortcode = candidate_shortcode if _looks_like_valid_shortcode(candidate_shortcode) else ""
            if candidate_shortcode and not shortcode:
                logger.warning(
                    f"[shortcode] Nilai '{candidate_shortcode}' dari field shortcode/code TIDAK "
                    f"cocok format shortcode IG asli (11 char alfanumerik) -- ditolak, item ini "
                    f"di-skip dari comment-scraping supaya tidak nyasar ke halaman salah."
                )
            url = f"https://www.instagram.com/p/{shortcode}/" if shortcode else raw.get("url", "")

            row: Dict[str, Any] = dict(raw)
            row["_id"] = str(pid)
            row["_username"] = username
            row["_text"] = (text or "").strip()
            row["_like_count"] = self._coerce_int(like_count)
            row["_comment_count"] = self._coerce_int(comment_count)
            row["_created_at"] = self._coerce_datetime(ts)
            row["_url"] = url
            row["_shortcode"] = shortcode
            if keyword:
                row["_keyword_searched"] = keyword
            if hashtag:
                row["_hashtag_searched"] = hashtag

            return row
        except Exception as e:
            logger.exception(f"Failed to parse item: {e}")
            return None

    def parse_items(
        self, raw_items: List[Dict[str, Any]], keyword: Optional[str] = None, hashtag: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        out = []
        seen = set()
        for raw in raw_items:
            parsed = self.parse_item(raw, keyword=keyword, hashtag=hashtag)
            if not parsed:
                continue
            pid = parsed.get("_id")
            if pid and pid in seen:
                continue
            if pid:
                seen.add(pid)
            out.append(parsed)
        return out

    def _get_nested(self, obj: Dict[str, Any], path: List[str]) -> Any:
        cur: Any = obj
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur.get(key)
        return cur

    def _coerce_datetime(self, value) -> str:
        if value is None or value == "":
            return datetime.utcnow().isoformat() + "Z"
        try:
            if isinstance(value, (int, float)):
                return datetime.utcfromtimestamp(float(value)).isoformat() + "Z"
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().isoformat()
        except Exception:
            return datetime.utcnow().isoformat() + "Z"

    def _coerce_int(self, value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            raw = value.strip().lower().replace(",", "")
            if raw == "":
                return 0
            m = re.match(r"^(\d+(?:\.\d+)?)([km])$", raw)
            if m:
                num = float(m.group(1))
                mult = 1000 if m.group(2) == "k" else 1_000_000
                return int(num * mult)
            digits = re.sub(r"[^0-9]", "", raw)
            return int(digits) if digits else 0
        return 0

    def dedupe_merge(
        self, *sources: "tuple[str, List[Dict[str, Any]]]"
    ) -> List[Dict[str, Any]]:
        """Gabung beberapa list post yang SUDAH di-parse_items() (mis. hasil
        dari akun @bareksa + hasil dari hashtag #bareksa), lalu buang
        duplikat -- post yang sama bisa saja muncul di kedua sumber (post
        akun bareksa yang di-caption-nya ada kata "bareksa" otomatis juga
        lolos filter hashtag).

        Key dedup: `_shortcode` (paling reliable, 1 post = 1 shortcode unik
        di Instagram) -- fallback ke `_id` kalau shortcode kosong (jarang,
        tapi bisa terjadi untuk item yang shortcode-nya gagal divalidasi).

        Tiap `sources` berupa tuple (nama_sumber, list_post), contoh:
            parser.dedupe_merge(
                ("profile_bareksa", parsed_profile_posts),
                ("hashtag_bareksa", parsed_hashtag_posts),
            )

        Post yang muncul di lebih dari satu sumber TETAP MUNCUL SEKALI di
        hasil akhir, tapi field "_source_list" mencatat semua sumber asalnya
        (jadi tetap bisa lihat post mana yang muncul di kedua sumber, tanpa
        kehilangan info itu)."""
        merged: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        dup_count = 0

        for source_name, posts in sources:
            for p in posts:
                key = str(p.get("_shortcode") or "").strip() or str(p.get("_id") or "").strip()
                if not key:
                    # Gak ada shortcode maupun id yang valid -- gak bisa
                    # dipastikan unik, tetap dimasukkan apa adanya dengan
                    # key unik buatan (biar gak ketimpa/ketiban post lain).
                    key = f"__nokey_{len(merged)}_{source_name}"

                if key in merged:
                    dup_count += 1
                    existing_sources = merged[key].get("_source_list", [])
                    if source_name not in existing_sources:
                        existing_sources.append(source_name)
                    merged[key]["_source_list"] = existing_sources
                    continue

                p = dict(p)
                p["_source_list"] = [source_name]
                merged[key] = p
                order.append(key)

        if dup_count:
            logger.info(
                f"[dedupe] {dup_count} post duplikat dibuang (muncul di lebih dari 1 sumber, "
                f"mis. post akun bareksa yang juga lolos filter hashtag #bareksa)."
            )

        return [merged[k] for k in order]