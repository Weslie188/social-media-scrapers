"""
=================================================================================
MODUL NOISE REDUCTION - level DATASET
=================================================================================
Beberapa noise TIDAK bisa dibersihkan hanya dengan membersihkan satu teks saja
(seperti tahap di preprocessing_pipeline.py). Noise ini baru kelihatan kalau kita
melihat dataset secara keseluruhan: duplikat, retweet, akun spam, tweet kosong,
promosi bertubi-tubi, dll. Modul ini menangani noise semacam itu SEBELUM masuk
ke pipeline pre-processing teks.

Jenis noise yang ditangani:
  1. Retweet murni (diawali "RT @user:")            -> normalisasi/dibuang
  2. Duplikat exact (teks identik persis)            -> disisakan satu
  3. Duplikat near-identik (teks sangat mirip)       -> disisakan satu
  4. Tweet kosong / hanya mention & simbol           -> dibuang
  5. Tweet terlalu pendek (< min_tokens kata)         -> dibuang
  6. Spam beruntun dari akun yang sama (isi tweet     -> dibuang selain kemunculan
     identik/hampir identik diulang berkali-kali)        pertama per user
  7. Tweet promosi/referral (pola kode referral,      -> ditandai kolom `is_promo`
     bukan otomatis dibuang, karena bisa relevan)
=================================================================================
"""

import re
from difflib import SequenceMatcher

import pandas as pd

RETWEET_PREFIX = re.compile(r"^\s*RT\s+@\w+\s*:?\s*", re.IGNORECASE)
MENTION_OR_URL_OR_PUNCT = re.compile(
    r"@\w+|#\w+|https?://\S+|www\.\S+|[^\w\s]|\d+", re.IGNORECASE
)
PROMO_PATTERN = re.compile(
    r"(kode referral|kode promo|klik link|link di bio|daftar sekarang|gunakan kode)",
    re.IGNORECASE,
)


def strip_retweet_prefix(text: str) -> str:
    """Menghapus prefix 'RT @user:' agar tweet asli & retweet-nya diperlakukan sama."""
    if not isinstance(text, str):
        return ""
    return RETWEET_PREFIX.sub("", text).strip()


def remove_exact_duplicates(df: pd.DataFrame, text_col: str) -> pd.DataFrame:
    """Membuang duplikat teks yang identik persis, sisakan kemunculan pertama."""
    return df.drop_duplicates(subset=[text_col], keep="first").reset_index(drop=True)


def remove_near_duplicates(df: pd.DataFrame, text_col: str,
                            threshold: float = 0.92) -> pd.DataFrame:
    """
    Membuang teks yang sangat mirip (bukan identik persis) dari user yang sama,
    misalnya tweet yang di-copy-paste ulang dengan sedikit modifikasi (link/typo).
    Dibandingkan HANYA dalam grup user yang sama supaya kompleksitas tetap terjaga
    (tidak membandingkan semua pasangan di 18 ribu baris).
    """
    keep_idx = []
    for _, group in df.groupby("username"):
        seen_texts = []
        for idx, text in zip(group.index, group[text_col]):
            text = str(text)
            is_dup = any(
                SequenceMatcher(None, text, seen).ratio() >= threshold
                for seen in seen_texts
            )
            if not is_dup:
                seen_texts.append(text)
                keep_idx.append(idx)
    return df.loc[keep_idx].reset_index(drop=True)


def remove_empty_or_mention_only(df: pd.DataFrame, text_col: str) -> pd.DataFrame:
    """
    Membuang baris yang isinya kosong, atau HANYA berupa mention/URL/hashtag/angka/
    tanda baca tanpa ada kata bermakna sama sekali (mis. tweet isinya cuma "@user" saja).
    Caranya: buang semua mention/URL/hashtag/angka/tanda baca dari teks, lalu cek
    apakah masih tersisa kata dengan panjang >= 2 huruf.
    """
    def has_real_content(text):
        if not isinstance(text, str) or text.strip() == "":
            return False
        remainder = MENTION_OR_URL_OR_PUNCT.sub(" ", text)
        return any(len(tok) >= 2 for tok in remainder.split())

    mask = df[text_col].apply(has_real_content)
    return df[mask].reset_index(drop=True)


def remove_too_short(df: pd.DataFrame, text_col: str, min_tokens: int = 2) -> pd.DataFrame:
    """Membuang tweet yang terlalu pendek untuk mengandung informasi bermakna."""
    mask = df[text_col].apply(lambda t: len(str(t).split()) >= min_tokens)
    return df[mask].reset_index(drop=True)


def flag_promo_spam(df: pd.DataFrame, text_col: str) -> pd.DataFrame:
    """
    Menandai (bukan membuang) tweet yang berpola promosi/referral, karena tweet
    semacam ini bisa jadi tetap relevan (mis. tetap ada unsur opini/hate speech
    di baliknya), jadi keputusan buang/tidak diserahkan ke tahap analisis berikutnya.
    """
    df = df.copy()
    df["is_promo"] = df[text_col].apply(lambda t: bool(PROMO_PATTERN.search(str(t))))
    return df


def reduce_noise(df: pd.DataFrame, text_col: str = "text",
                  min_tokens: int = 2,
                  near_dup_threshold: float = 0.92,
                  verbose: bool = True) -> pd.DataFrame:
    """Menjalankan seluruh langkah noise reduction level dataset secara berurutan."""
    df = df.copy()

    def log(step, n_before, n_after):
        if verbose:
            print(f"[Noise] {step:<28} baris dibuang: {n_before - n_after}")

    df[text_col] = df[text_col].apply(strip_retweet_prefix)

    n0 = len(df)
    df = remove_empty_or_mention_only(df, text_col)
    log("Kosong / hanya mention", n0, len(df))

    n0 = len(df)
    df = remove_exact_duplicates(df, text_col)
    log("Duplikat exact", n0, len(df))

    n0 = len(df)
    df = remove_near_duplicates(df, text_col, threshold=near_dup_threshold)
    log("Duplikat near-identik (per user)", n0, len(df))

    n0 = len(df)
    df = remove_too_short(df, text_col, min_tokens=min_tokens)
    log(f"Terlalu pendek (< {min_tokens} kata)", n0, len(df))

    df = flag_promo_spam(df, text_col)
    if verbose:
        print(f"[Noise] Ditandai sebagai promo/spam : {df['is_promo'].sum()} baris (tidak dibuang)")

    return df
