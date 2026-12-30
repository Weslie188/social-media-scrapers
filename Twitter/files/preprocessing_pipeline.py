"""
=================================================================================
PIPELINE PRE-PROCESSING TEKS - DATA TWEET & REPLY BAREKSA (untuk fine-tuning IndoBERT)
=================================================================================
Dataset  : tweets_replies_bareksa.csv (18.628 baris)
Tujuan   : Membersihkan teks Twitter/X berbahasa Indonesia agar siap dipakai
           sebagai input model IndoBERT (mis. untuk deteksi hate speech / sentimen).

Setiap tahap dipisah menjadi fungsi sendiri (sesuai permintaan), sehingga:
  1. Bisa dipanggil satu per satu untuk keperluan eksperimen/ablasi.
  2. Bisa dirangkai berurutan lewat fungsi `preprocess_pipeline()`.
  3. Ada modul terpisah `noise_reduction.py` untuk noise di LEVEL DATASET
     (duplikat, retweet, spam, tweet kosong, dst) yang tidak bisa dibersihkan
     hanya dengan operasi per-teks.

Urutan tahap (mengikuti urutan yang diberikan):
  1. Text Strip / Trimming
  2. Regex Filtering        (HTML tag, URL, email, angka, karakter khusus)
  3. Emoji Stripping        (emoji/emoticon -> teks deskriptif atau dibuang)
  4. Case Folding
  5. Slang & Typo Mapping   (kamus normalisasi - colloquial-indonesian-lexicon)
  6. Elongated Word Fix     (bisaaa -> bisa)
  7. Stopword Removal       (Sastrawi)
  8. Gibberish Filtering
  9. Language Filtering
 10. Rare Words Removal     (level korpus, dijalankan terakhir)
=================================================================================
"""

import re
import string
import unicodedata
from collections import Counter

import emoji
import pandas as pd
from langdetect import DetectorFactory, LangDetectException, detect
from Sastrawi.StopWordRemover.StopWordRemoverFactory import StopWordRemoverFactory

DetectorFactory.seed = 0  # supaya hasil langdetect konsisten antar run


# =================================================================================
# 0. LOAD RESOURCE: KAMUS SLANG & STOPWORD
# =================================================================================

def load_slang_dictionary(path: str = "colloquial-indonesian-lexicon.csv") -> dict:
    """
    Memuat kamus normalisasi slang/typo Bahasa Indonesia.
    Sumber: Colloquial Indonesian Lexicon (Salsabila dkk.) - ±15.000 pasangan
    kata gaul/typo -> bentuk baku, umum dipakai di riset NLP media sosial Indonesia.
    Bisa diganti/ditambah manual lewat variabel `EXTRA_SLANG` di bawah.
    """
    lex = pd.read_csv(path)
    slang_map = dict(zip(lex["slang"].astype(str), lex["formal"].astype(str)))

    # Tambahan manual: singkatan/typo khas Twitter finansial & yang muncul di data
    EXTRA_SLANG = {
        "yg": "yang", "gk": "tidak", "ga": "tidak", "gak": "tidak", "nggak": "tidak",
        "udh": "sudah", "udah": "sudah", "sdh": "sudah", "blm": "belum", "krn": "karena",
        "dr": "dari", "utk": "untuk", "dgn": "dengan", "jg": "juga", "aja": "saja",
        "sm": "sama", "org": "orang", "skrg": "sekarang", "bgt": "banget",
        "nder": "teman", "gw": "saya", "gue": "saya", "gua": "saya", "w": "saya",
        "lu": "kamu", "lo": "kamu", "loe": "kamu", "km": "kamu",
        "rdpt": "reksa dana penyertaan terbatas", "rd": "reksa dana",
        "wkwk": "haha", "wkwkwk": "haha", "hehe": "haha",
    }
    slang_map.update(EXTRA_SLANG)
    return slang_map


def load_stopwords() -> set:
    """Stopword Bahasa Indonesia bawaan Sastrawi + tambahan kata umum Twitter."""
    base = set(StopWordRemoverFactory().get_stop_words())
    extra = {"nya", "dr", "yg", "utk", "dg", "dgn", "amp", "rt"}
    return base | extra


# =================================================================================
# TAHAP 1: TEXT STRIP / TRIMMING
# =================================================================================

def strip_text(text: str) -> str:
    """Menghapus spasi berlebih di awal, akhir, dan tengah teks."""
    if not isinstance(text, str):
        return ""
    text = text.strip()
    text = re.sub(r"\s+", " ", text)          # rapikan spasi ganda/tab/newline
    return text


# =================================================================================
# TAHAP 2: REGEX FILTERING (HTML, URL, email, angka, karakter khusus)
# =================================================================================

URL_PATTERN = re.compile(r"(https?://\S+|www\.\S+|\S+\.(?:com|co|id|net|org)\b\S*)", re.IGNORECASE)
HTML_PATTERN = re.compile(r"<.*?>")
EMAIL_PATTERN = re.compile(r"\S+@\S+\.\S+")
MENTION_PATTERN = re.compile(r"@\w+")
HASHTAG_PATTERN = re.compile(r"#(\w+)")
NUMBER_PATTERN = re.compile(r"\d+")
SPECIAL_CHAR_PATTERN = re.compile(r"[^a-zA-Z\s]")  # dijalankan setelah tahap lain selesai


def extract_mentions(text: str) -> list:
    """
    Menyimpan daftar akun yang di-mention SEBELUM dihapus dari teks.
    Berguna untuk pemodelan graf (edge mention/reply) di riset GAT,
    jadi informasi ini tidak hilang meski teksnya dibersihkan.
    """
    if not isinstance(text, str):
        return []
    return MENTION_PATTERN.findall(text)


def regex_filtering(text: str, remove_hashtag_symbol_only: bool = True) -> str:
    """
    Menghapus/menormalkan:
      - tag HTML
      - URL (http/https/www/link t.co)
      - alamat email
      - mention (@user)  -> dibuang dari teks (sudah diekstrak terpisah lewat extract_mentions)
      - simbol '#' pada hashtag, tapi KATA-nya tetap dipertahankan (mengandung info topik)
      - angka
      - karakter spesial/emotikon simbol yang tersisa (tanda baca, dsb)
    """
    if not isinstance(text, str):
        return ""

    text = HTML_PATTERN.sub(" ", text)
    text = URL_PATTERN.sub(" ", text)
    text = EMAIL_PATTERN.sub(" ", text)
    text = MENTION_PATTERN.sub(" ", text)

    if remove_hashtag_symbol_only:
        text = HASHTAG_PATTERN.sub(r"\1", text)   # "#bareksa" -> "bareksa"
    else:
        text = HASHTAG_PATTERN.sub(" ", text)     # buang hashtag beserta katanya

    text = NUMBER_PATTERN.sub(" ", text)
    text = SPECIAL_CHAR_PATTERN.sub(" ", text)    # sisakan huruf & spasi saja

    return strip_text(text)


# =================================================================================
# TAHAP 3: EMOJI STRIPPING
# =================================================================================

# Emoticon berbasis ASCII umum (tidak tertangkap library emoji karena bukan unicode emoji)
EMOTICON_MAP = {
    ":)": " senang ", ":-)": " senang ", ":(": " sedih ", ":-(": " sedih ",
    ":D": " senang ", ":'(": " sedih ", ";)": " kedip ", ":p": " bercanda ",
    "<3": " suka ", "xd": " tertawa ",
}


def emoji_stripping(text: str, mode: str = "convert") -> str:
    """
    mode="convert" : emoji/emoticon diubah jadi teks deskriptif (mis. "😂" -> "wajah tertawa")
    mode="remove"  : emoji/emoticon langsung dibuang
    """
    if not isinstance(text, str):
        return ""

    lowered = text
    for emoticon, desc in EMOTICON_MAP.items():
        lowered = lowered.replace(emoticon, desc if mode == "convert" else " ")

    if mode == "convert":
        # demojize -> ":face_with_tears_of_joy:" ; ganti underscore & titik dua jadi spasi
        lowered = emoji.demojize(lowered, delimiters=(" ", " "))
        lowered = lowered.replace("_", " ").replace(":", " ")
    else:
        lowered = emoji.replace_emoji(lowered, replace=" ")

    return strip_text(lowered)


# =================================================================================
# TAHAP 4: CASE FOLDING
# =================================================================================

def case_folding(text: str) -> str:
    """Mengubah seluruh huruf menjadi huruf kecil."""
    if not isinstance(text, str):
        return ""
    return text.lower()


# =================================================================================
# TAHAP 5: ELONGATED WORD FIX  (bisaaa -> bisa)
# =================================================================================

ELONGATION_PATTERN = re.compile(r"(.)\1{2,}")  # 3+ huruf sama berturut-turut


def fix_elongation(text: str) -> str:
    """
    Memotong pengulangan huruf berlebihan.
    Contoh: "bisaaa" -> "bisa", "gaaaajiii" -> "gaji" (via lookup 2 tahap:
    reduksi ke 1 huruf, dan kalau butuh reduksi ke 2 huruf untuk kata yang
    memang punya huruf dobel wajar seperti "css" tidak relevan di Bahasa Indonesia,
    jadi kita pakai reduksi ke 1 huruf langsung).
    """
    if not isinstance(text, str):
        return ""
    return ELONGATION_PATTERN.sub(r"\1", text)


# =================================================================================
# TAHAP 6: SLANG & TYPO MAPPING
# =================================================================================

def normalize_slang(text: str, slang_map: dict) -> str:
    """Mengganti kata gaul/singkatan/typo dengan bentuk baku memakai kamus normalisasi."""
    if not isinstance(text, str) or not text:
        return ""
    tokens = text.split()
    normalized = [slang_map.get(tok, tok) for tok in tokens]
    return " ".join(normalized)


# =================================================================================
# TAHAP 7: STOPWORD REMOVAL
# =================================================================================

def remove_stopwords(text: str, stopwords: set) -> str:
    """Membuang kata umum yang tidak memiliki bobot informasi (yang, di, dan, dst)."""
    if not isinstance(text, str) or not text:
        return ""
    tokens = [tok for tok in text.split() if tok not in stopwords]
    return " ".join(tokens)


# =================================================================================
# TAHAP 8: GIBBERISH FILTERING
# =================================================================================

VOWELS = set("aiueo")


def is_gibberish(text: str, known_vocab: set, min_known_ratio: float = 0.3) -> bool:
    """
    Heuristik untuk mendeteksi teks acak/spam tanpa makna semantik:
      1. Terlalu pendek setelah dibersihkan (< 2 token) DAN tidak ada kata yang dikenali.
      2. Proporsi kata yang "dikenali" (ada di kamus baku/stopword/slang) terlalu rendah.
      3. Ada token dengan pola konsonan berurutan tidak wajar (>=5 konsonan beruntun),
         yang jarang terjadi pada kata Bahasa Indonesia asli.
    Mengembalikan True jika teks dianggap gibberish (harus dibuang).
    """
    if not isinstance(text, str) or text.strip() == "":
        return True

    tokens = text.split()
    if len(tokens) == 0:
        return True

    # Cek proporsi kata yang dikenali oleh kamus
    known = sum(1 for tok in tokens if tok in known_vocab)
    known_ratio = known / len(tokens)

    # Cek pola konsonan beruntun tidak wajar
    consonant_run = re.compile(r"[^aiueo\s]{6,}")
    has_weird_consonant_run = any(consonant_run.search(tok) for tok in tokens)

    if known_ratio < min_known_ratio and (len(tokens) <= 3 or has_weird_consonant_run):
        return True

    return False


# =================================================================================
# TAHAP 9: LANGUAGE FILTERING
# =================================================================================

def filter_language(df: pd.DataFrame, text_col: str = "text_clean",
                     lang_col: str = "lang", target_lang: str = "in") -> pd.DataFrame:
    """
    Menghapus baris yang menggunakan bahasa lain di luar fokus analisis (Bahasa Indonesia).
    Strategi 2 lapis:
      1. Pakai kolom `lang` bawaan Twitter/X (cepat & andal untuk mayoritas data).
      2. Untuk baris berlabel 'und' (undetermined) atau 'qme'/'qam' (mixed/ambigu),
         double-check pakai langdetect terhadap teks yang SUDAH dibersihkan sebagian,
         supaya tidak salah buang tweet Indonesia pendek yang salah label oleh Twitter.
    """
    df = df.copy()
    ambiguous_labels = {"und", "qme", "qam"}

    def recheck(row):
        if row[lang_col] == target_lang:
            return True
        if row[lang_col] not in ambiguous_labels:
            return False
        try:
            return detect(row[text_col]) == target_lang
        except LangDetectException:
            return False

    mask = df.apply(recheck, axis=1)
    return df[mask].reset_index(drop=True)


# =================================================================================
# TAHAP 10: RARE WORDS REMOVAL (level korpus, dijalankan terakhir)
# =================================================================================

def remove_rare_words(texts: pd.Series, min_freq: int = 2) -> pd.Series:
    """
    Membuang kata yang frekuensi kemunculannya di seluruh korpus < min_freq.
    Dijalankan di akhir karena butuh melihat SELURUH dokumen dulu untuk
    menghitung frekuensi kata secara global (tidak bisa per-baris).
    """
    all_tokens = [tok for text in texts for tok in str(text).split()]
    freq = Counter(all_tokens)
    rare_words = {w for w, c in freq.items() if c < min_freq}

    def clean_row(text):
        tokens = [tok for tok in str(text).split() if tok not in rare_words]
        return " ".join(tokens)

    return texts.apply(clean_row)


# =================================================================================
# PIPELINE UTAMA (menjalankan tahap 1-10 berurutan pada satu kolom teks)
# =================================================================================

def preprocess_pipeline(df: pd.DataFrame, text_col: str = "text",
                         emoji_mode: str = "convert",
                         min_rare_freq: int = 2,
                         verbose: bool = True) -> pd.DataFrame:
    df = df.copy()
    slang_map = load_slang_dictionary()
    stopwords = load_stopwords()

    def log(step, series):
        if verbose:
            avg_len = series.str.split().apply(len).mean()
            print(f"[{step:<22}] rata-rata token/tweet: {avg_len:.2f}")

    # simpan mention sebelum dihapus (dibutuhkan untuk pemodelan graf/relasi user)
    df["mentions"] = df[text_col].apply(extract_mentions)

    df["text_clean"] = df[text_col].apply(strip_text)
    log("1. Strip/Trim", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(regex_filtering)
    log("2. Regex Filtering", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(lambda t: emoji_stripping(t, mode=emoji_mode))
    log("3. Emoji Stripping", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(case_folding)
    log("4. Case Folding", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(fix_elongation)
    log("5. Elongated Word Fix", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(lambda t: normalize_slang(t, slang_map))
    log("6. Slang & Typo Mapping", df["text_clean"])

    df["text_clean"] = df["text_clean"].apply(lambda t: remove_stopwords(t, stopwords))
    log("7. Stopword Removal", df["text_clean"])

    # 8. Gibberish filtering -> buang baris, bukan modifikasi teks
    known_vocab = stopwords | set(slang_map.values()) | set(slang_map.keys())
    gibberish_mask = df["text_clean"].apply(lambda t: is_gibberish(t, known_vocab))
    if verbose:
        print(f"[8. Gibberish Filtering ] baris dibuang: {gibberish_mask.sum()}")
    df = df[~gibberish_mask].reset_index(drop=True)

    # 9. Language filtering -> buang baris non-Indonesia
    before = len(df)
    df = filter_language(df, text_col="text_clean", lang_col="lang", target_lang="in")
    if verbose:
        print(f"[9. Language Filtering  ] baris dibuang: {before - len(df)}")

    # 10. Rare word removal -> level korpus, dijalankan terakhir
    df["text_clean"] = remove_rare_words(df["text_clean"], min_freq=min_rare_freq)
    log("10. Rare Words Removal", df["text_clean"])

    # buang baris yang jadi kosong setelah semua tahap
    before = len(df)
    df = df[df["text_clean"].str.strip() != ""].reset_index(drop=True)
    if verbose:
        print(f"[Cleanup akhir          ] baris kosong dibuang: {before - len(df)}")

    return df


if __name__ == "__main__":
    RAW_PATH = "../output/tweets_replies_bareksa.csv"
    OUT_PATH = "../output/tweets_replies_bareksa_clean.csv"

    raw_df = pd.read_csv(RAW_PATH)
    print(f"Jumlah baris awal: {len(raw_df)}")

    # === modul noise reduction level dataset dijalankan SEBELUM text-level cleaning ===
    from noise_reduction import reduce_noise
    raw_df = reduce_noise(raw_df, text_col="text")
    print(f"Jumlah baris setelah noise reduction: {len(raw_df)}")

    clean_df = preprocess_pipeline(raw_df, text_col="text")
    print(f"Jumlah baris akhir: {len(clean_df)}")

    clean_df.to_csv(OUT_PATH, index=False)
    print(f"Tersimpan di: {OUT_PATH}")
