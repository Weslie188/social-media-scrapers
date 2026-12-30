"""
parser.py -- diadaptasi dari `ThreadsParser` (repo KarlYu130/Meta-Threads-Scraper).

PERBEDAAN DARI ASLINYA:
    - Parser asli MEMBUANG semua field di luar 8 kolom tetap
      (id, username, text, like_count, reply_count, repost_count,
      created_at, url) -- lihat return dict di `parse_item` aslinya.
    - Versi ini TIDAK membuang apapun. `parse_item()` mengembalikan
      SEMUA field asli dari objek mentah (row = dict(raw)), lalu
      MENAMBAHKAN field ternormalisasi dengan prefix underscore
      (_id, _username, _text, _like_count, dst) sebagai pelengkap
      supaya tetap gampang dipakai tanpa kehilangan data mentah.
    - Logic ekstraksi like_count/reply_count/caption/text_fragments
      dipertahankan persis dari parser asli (helper `_get_nested`,
      `_coerce_int`, `_coerce_datetime`, `_extract_text_fragments`),
      cuma dipindah jadi field tambahan, bukan field pengganti.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from .utils.logger import get_logger

logger = get_logger(__name__)


class ThreadsRawParser:
    """Normalisasi TANPA menghilangkan data mentah."""

    def parse_item(self, raw: Dict[str, Any], keyword: Optional[str] = None) -> Optional[Dict[str, Any]]:
        try:
            post = raw.get("post") or raw.get("thread") or raw
            pid = post.get("id") or post.get("pk") or post.get("code") or ""

            if isinstance(pid, str) and "mediainfo" in pid.lower():
                return None

            caption = (
                (post.get("caption") or {}).get("text")
                if isinstance(post.get("caption"), dict)
                else post.get("caption") or ""
            )
            if not caption:
                caption = self._extract_text_fragments(post)
            if not caption and isinstance(post.get("text"), str):
                caption = post.get("text")

            user_obj = post.get("user") or {}
            username = user_obj.get("username") or ""

            like_count = (
                post.get("like_count")
                or post.get("like_count_string")
                or post.get("likes")
                or self._get_nested(post, ["text_post_app_info", "like_count"])
                or self._get_nested(post, ["metrics", "like_count"])
                or self._get_nested(post, ["counts", "like"])
                or 0
            )
            reply_count = (
                post.get("direct_reply_count")
                or post.get("reply_count")
                or post.get("replies_count")
                or post.get("comments_count")
                or post.get("comment_count")
                or post.get("replies")
                or self._get_nested(post, ["text_post_app_info", "direct_reply_count"])
                or self._get_nested(post, ["text_post_app_info", "reply_count"])
                or self._get_nested(post, ["metrics", "reply_count"])
                or self._get_nested(post, ["counts", "reply"])
                or 0
            )
            repost_count = (
                post.get("repost_count")
                or post.get("reposts")
                or self._get_nested(post, ["text_post_app_info", "repost_count"])
                or self._get_nested(post, ["metrics", "repost_count"])
                or self._get_nested(post, ["counts", "repost"])
                or 0
            )
            ts = post.get("taken_at") or post.get("timestamp") or post.get("created_at")
            created_iso = self._coerce_datetime(ts)
            url = post.get("url") or ""

            # --- BEDA UTAMA: mulai dari semua field asli, bukan dict baru kosong ---
            row: Dict[str, Any] = dict(post)

            # field ternormalisasi ditambahkan, tidak menggantikan apapun
            row["_id"] = str(pid)
            row["_username"] = username
            row["_text"] = (caption or "").strip()
            row["_like_count"] = self._coerce_int(like_count or 0)
            row["_reply_count"] = self._coerce_int(reply_count or 0)
            row["_repost_count"] = self._coerce_int(repost_count or 0)
            row["_created_at"] = created_iso
            row["_url"] = url
            if keyword:
                row["_keyword_searched"] = keyword

            return row
        except Exception as e:
            logger.exception(f"Failed to parse item: {e}")
            return None

    def parse_items(self, raw_items: List[Dict[str, Any]], keyword: Optional[str] = None) -> List[Dict[str, Any]]:
        out = []
        seen_ids = set()
        for raw in raw_items:
            parsed = self.parse_item(raw, keyword=keyword)
            if not parsed:
                continue
            pid = parsed.get("_id")
            if pid and pid in seen_ids:
                continue
            if pid:
                seen_ids.add(pid)
            out.append(parsed)
        return out

    # -- helper, persis dari parser asli --

    def _extract_text_fragments(self, post: Dict[str, Any]) -> str:
        info = post.get("text_post_app_info") or {}
        fragments = (info.get("text_fragments") or {}).get("fragments")
        if not isinstance(fragments, list):
            return ""
        parts: List[str] = []
        for frag in fragments:
            if not isinstance(frag, dict):
                continue
            text = frag.get("plaintext") or frag.get("linkified_web_url") or ""
            if text:
                parts.append(str(text))
        return "".join(parts).strip()

    def _coerce_datetime(self, value) -> str:
        if value is None or value == "":
            return ""
        try:
            if isinstance(value, (int, float)):
                return datetime.utcfromtimestamp(float(value)).isoformat() + "Z"
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().isoformat()
        except Exception:
            return ""

    def _get_nested(self, obj: Dict[str, Any], path: List[str]) -> Any:
        cur: Any = obj
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur.get(key)
        return cur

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
