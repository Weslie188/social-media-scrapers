"""
exporter.py -- diadaptasi dari `Exporter` (repo KarlYu130/Meta-Threads-Scraper).

PERBEDAAN DARI ASLINYA:
    - `to_csv()` asli MEMAKSA kolom jadi 8 field tetap
      (`df = df[cols]` dengan cols = [id, username, text, ...]) --
      field lain di luar itu DIBUANG.
    - Versi ini TIDAK membuang kolom apapun. Union dari SEMUA key yang
      pernah muncul di seluruh items dipakai sebagai kolom CSV/JSON.
      Kolom "penting" (_id, _username, _text, dst) ditaruh di depan
      biar gampang dibaca, sisanya menyusul apa adanya.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from .utils.logger import get_logger

logger = get_logger(__name__)

# Kolom "penting" ditaruh di depan kalau ada; sisanya union apa adanya di belakang.
PRIORITY_COLUMNS = [
    "_id",
    "_username",
    "_text",
    "_like_count",
    "_comment_count",
    "_shortcode",
    "_created_at",
    "_url",
    "_keyword_searched",
    "_hashtag_searched",
]


class Exporter:
    def __init__(self, output_dir: Path, data_dir: Optional[Path] = None):
        self.output_dir = Path(output_dir)
        self.data_dir = Path(data_dir) if data_dir else self.output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, filename: str, subdir: Optional[str] = None) -> Path:
        base = self.output_dir if subdir is None else (self.data_dir / subdir)
        base.mkdir(parents=True, exist_ok=True)
        return base / filename

    def to_json(
        self,
        items: List[Dict[str, Any]],
        filename: str = "threads_results.json",
        subdir: Optional[str] = None,
    ) -> Path:
        path = self._resolve_path(filename, subdir=subdir)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2, default=str)
        return path

    def to_csv(
        self,
        items: List[Dict[str, Any]],
        filename: str = "threads_results.csv",
        subdir: Optional[str] = None,
    ) -> Path:
        path = self._resolve_path(filename, subdir=subdir)

        if not items:
            pd.DataFrame().to_csv(path, index=False)
            return path

        df = pd.DataFrame(items)

        # Susun urutan kolom: priority dulu (kalau ada), sisanya union apa adanya.
        existing_priority = [c for c in PRIORITY_COLUMNS if c in df.columns]
        rest = [c for c in df.columns if c not in existing_priority]
        df = df[existing_priority + rest]

        # Kolom yang isinya dict/list (nested JSON) di-stringify biar CSV valid.
        for col in df.columns:
            if df[col].apply(lambda v: isinstance(v, (dict, list))).any():
                df[col] = df[col].apply(lambda v: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)

        df.to_csv(path, index=False, encoding="utf-8-sig")
        return path
