"""
scraper.py -- Instagram, pola sama dengan threads_keyword_scraper/scraper.py
tapi disesuaikan dengan karakteristik Instagram yang BEDA dari Threads.

TEMUAN RISET (bukan asumsi, dikonfirmasi dari banyak sumber scraper publik):
    1. PROFILE: Instagram punya endpoint JSON PUBLIK resmi:
         GET https://i.instagram.com/api/v1/users/web_profile_info/?username=X
         Header wajib: X-IG-App-ID: 936619743392459
       Endpoint ini return JSON LANGSUNG (bukan HTML), tanpa perlu Playwright
       sama sekali -- LEBIH SIMPEL dari Threads yang butuh parsing __NEXT_DATA__.
       Include ~12 post terakhir + caption, like/comment count, timestamp.

    2. SEARCH KEYWORD: tidak ada endpoint JSON publik yang confirmed stabil
       untuk 2026 (topsearch endpoint historis sering berubah/dimatikan).
       Sama seperti Threads: butuh Playwright, scroll halaman
       /explore/search/keyword/?q=... dan intercept response GraphQL.
       Tidak ada jaminan HTTP-first bisa dipakai di sini.

    3. COMMENTS: endpoint GraphQL (/graphql/query) butuh `doc_id` yang
       sering berubah (siklus 2-4 minggu menurut riset komunitas scraper) --
       sama fragile-nya dengan masalah doc_id yang kita temui di Threads.
       Di sini disediakan SEBAGAI OPSI EKSPERIMENTAL (doc_id perlu diisi
       manual, lihat catatan di fetch_post_comments), dengan fallback
       Playwright kalau doc_id tidak diisi/invalid.

RISIKO YANG PERLU DIKETAHUI:
    - X-IG-App-ID dan endpoint publik ini TIDAK didokumentasikan resmi oleh
      Meta -- bisa berubah/ditutup kapan saja tanpa pemberitahuan.
    - Rate-limiting Instagram untuk endpoint publik cenderung lebih ketat
      dibanding Threads, terutama tanpa cookie/login.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests

from .utils.error_handler import retry
from .utils.logger import get_logger

logger = get_logger(__name__)

X_IG_APP_ID = "936619743392459"  # dipakai konsisten di semua scraper publik yang dicek

# Sama persis dengan _SHORTCODE_PATTERN di parser.py -- dipakai di sini juga
# supaya heuristik is_media_like bisa pakai validasi format sebagai sinyal
# tambahan (lihat catatan panjang di is_media_like).
_SHORTCODE_FORMAT_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _looks_like_shortcode_format(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_SHORTCODE_FORMAT_RE.match(value))


class InstagramScraper:
    def __init__(self, settings: Optional[Dict[str, Any]] = None, data_dir: Optional[Path] = None):
        self.settings = settings or {}
        self.data_dir = Path(data_dir) if data_dir else Path("data")

        self.web_base_url = str(self.settings.get("base_url") or "https://www.instagram.com").rstrip("/")
        self.api_base_url = "https://i.instagram.com"
        self.timeout = int(self.settings.get("timeout") or 15)

        self.playwright_headless = bool(self.settings.get("playwright_headless", True))
        self.max_scrolls = int(self.settings.get("max_scrolls", 20) or 20)
        # Cap scroll khusus mode "all-time"/tanpa-limit -- jauh lebih besar
        # dari max_scrolls biasa karena target-nya "sampai beneran mentok",
        # bukan berhenti di angka N. Ini cuma safety-net (hindari infinite
        # loop kalau stagnant detection somehow gak pernah kena); yang
        # BENERAN nentuin berhenti tetap stagnant_scrolls di bawah.
        self.max_scrolls_unlimited = int(self.settings.get("max_scrolls_unlimited", 500) or 500)
        self.scroll_pause_ms = int(self.settings.get("scroll_pause_ms", 1200) or 1200)
        self.page_settle_ms = int(self.settings.get("page_settle_ms", 2500) or 2500)
        self.stagnant_scrolls = int(self.settings.get("stagnant_scrolls", 3) or 3)
        self.dump_raw = bool(self.settings.get("dump_raw", True))

        # doc_id untuk comments GraphQL -- lihat catatan panjang di fetch_post_comments.
        # Sengaja tidak diisi default (tidak ada nilai valid yang bisa dijamin stabil).
        self.comments_doc_id = str(self.settings.get("comments_doc_id") or "").strip()

        cookie = (self.settings.get("cookie") or "").strip()

        self.raw_dir = self.data_dir / "raw"
        self.raw_dir.mkdir(parents=True, exist_ok=True)

        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/142.0.0.0 Safari/537.36"
                ),
                "X-IG-App-ID": X_IG_APP_ID,
                "Accept": "*/*",
            }
        )
        if cookie:
            self._session.headers["Cookie"] = cookie
            n_pairs = len([p for p in cookie.split(";") if "=" in p])
            logger.info(f"[cookie] Cookie terdeteksi & di-load: {n_pairs} pasangan name=value.")
        else:
            logger.warning(
                "[cookie] Tidak ada cookie ter-load. Profile publik masih bisa jalan tanpa "
                "cookie, tapi search/comments kemungkinan lebih terbatas."
            )

        self._last_payloads: List[Any] = []
        self._last_html: Optional[str] = None

        # Playwright browser/context di-reuse lintas panggilan (bukan launch baru
        # tiap kali) -- lihat _ensure_playwright() / close(). Sebelumnya tiap
        # fetch_post_comments() / fetch_keyword_search() / fetch_hashtag_posts()
        # buka+tutup Chromium sendiri-sendiri, sangat mahal kalau dipanggil
        # ratusan kali (mis. --with-comments untuk banyak post).
        self._pw = None
        self._browser = None
        self._context = None

    # -----------------------------------------------------------------
    # 1) PROFILE -- via endpoint JSON publik, HTTP saja, tanpa Playwright
    # -----------------------------------------------------------------

    def fetch_profile_posts(self, username: str) -> Dict[str, Any]:
        """Return dict mentah dari web_profile_info -- termasuk data user
        (followers, bio, dll) DAN ~12 post terakhir di edge_owner_to_timeline_media.

        Ini HTTP-only, tidak butuh Playwright sama sekali (beda dari Threads).
        """
        username = (username or "").lstrip("@").strip()
        if not username:
            return {}

        url = f"{self.api_base_url}/api/v1/users/web_profile_info/?username={quote(username)}"
        try:
            resp = self._get(url)
            data = resp.json()
        except Exception as e:
            logger.warning(f"Gagal fetch profile @{username}: {e}")
            return {}

        if self.dump_raw:
            self._dump_debug(name=f"profile_{username}", payload=data)

        return data

    def extract_posts_from_profile_payload(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Ambil list post mentah dari payload web_profile_info. Endpoint ini
        cuma nyediain ~12 post terakhir (batasan resmi endpoint, bukan bug kita).
        Kalau butuh SEMUA post (all-time), pakai fetch_profile_posts_all() di
        bawah, bukan method ini."""
        try:
            user = (payload.get("data") or {}).get("user") or {}
            edges = ((user.get("edge_owner_to_timeline_media") or {}).get("edges")) or []
            return [e.get("node") for e in edges if isinstance(e, dict) and e.get("node")]
        except Exception:
            return []

    def fetch_profile_posts_all(self, username: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Ambil SEMUA post dari sebuah profile lewat halaman grid-nya
        langsung (bukan cuma ~12 post terakhir dari endpoint publik
        web_profile_info di atas). Playwright wajib -- endpoint HTTP publik
        tidak menyediakan pagination untuk visitor biasa, jadi satu-satunya
        cara dapat SEMUA post (all-time) adalah scroll halaman profile-nya
        sendiri, sama persis mekanismenya dengan fetch_hashtag_posts (network
        interception + scroll sampai mentok).

        limit=None (atau 0) berarti TANPA LIMIT -- ambil semua post yang ada
        di profile ini, sejak akun itu pertama kali posting.
        """
        username = (username or "").lstrip("@").strip()
        if not username:
            return []

        effective_limit = int(limit) if limit else None
        if effective_limit is not None:
            effective_limit = max(1, effective_limit)

        profile_url = f"{self.web_base_url}/{quote(username)}/"

        items = self._collect_with_playwright(url=profile_url, target_count=effective_limit)
        if self.dump_raw:
            try:
                self._dump_debug_html(
                    name=f"profile_all_{username}", html=self._last_html or "", payloads=self._last_payloads
                )
            except Exception:
                pass

        return items[:effective_limit] if effective_limit else items

    # -----------------------------------------------------------------
    # 2) SEARCH KEYWORD -- tidak ada endpoint publik stabil, Playwright wajib
    # -----------------------------------------------------------------

    def fetch_keyword_search(self, keyword: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Search berdasarkan keyword. TIDAK ADA jalur HTTP-only yang confirmed
        stabil untuk 2026 -- langsung Playwright, sama seperti Threads search.

        limit=None (atau 0) berarti TANPA LIMIT -- ambil semua post yang
        Instagram mau kasih (scroll sampai beneran mentok)."""
        keyword = (keyword or "").strip()
        if not keyword:
            return []

        effective_limit = int(limit) if limit else None
        if effective_limit is not None:
            effective_limit = max(1, effective_limit)

        search_url = f"{self.web_base_url}/explore/search/keyword/?q={quote(keyword)}"

        items = self._collect_with_playwright(url=search_url, target_count=effective_limit)
        if self.dump_raw:
            try:
                self._dump_debug_html(name=f"search_{keyword}", html=self._last_html or "", payloads=self._last_payloads)
            except Exception:
                pass

        return items[:effective_limit] if effective_limit else items

    # -----------------------------------------------------------------
    # 2b) HASHTAG -- sama seperti search keyword: tidak ada endpoint JSON
    #     publik yang confirmed stabil untuk 2026, Playwright wajib.
    # -----------------------------------------------------------------

    def fetch_hashtag_posts(self, hashtag: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Scrape halaman explore/tags/<hashtag>/ (mis. #bareksa). Terima
        hashtag dengan atau tanpa '#' di depan.

        FIX PENTING: halaman /explore/tags/<hashtag>/ Instagram TIDAK CUMA
        nampilin post ber-hashtag itu -- sering ada section lain (suggested/
        related content) yang ikut ke-load di halaman yang sama. Walker
        generik kita jalan ke SEMUA JSON yang lewat tanpa tahu section mana
        asalnya, jadi bisa kebocoran post yang sama sekali tidak relevan.

        Sebagai jaring pengaman, di sini di-filter: post HARUS punya caption
        yang mengandung kata hashtag-nya (case-insensitive). TRADE-OFF yang
        perlu diketahui: post yang di-tag #bareksa tapi kata "bareksa" tidak
        muncul literal di caption (jarang, tapi bisa terjadi) akan ikut
        terbuang. Kalau mau matikan filter ini, set strict_hashtag_filter:
        false di config.yaml (TIDAK disarankan, kebocoran section lain lebih
        berisiko daripada kehilangan sedikit post).

        limit=None (atau 0) berarti TANPA LIMIT -- ambil semua post yang ada
        (scroll sampai beneran mentok, bukan berhenti di angka tertentu).
        """
        hashtag = (hashtag or "").lstrip("#").strip()
        if not hashtag:
            return []

        effective_limit = int(limit) if limit else None
        if effective_limit is not None:
            effective_limit = max(1, effective_limit)

        tag_url = f"{self.web_base_url}/explore/tags/{quote(hashtag)}/"

        items = self._collect_with_playwright(url=tag_url, target_count=effective_limit)
        if self.dump_raw:
            try:
                self._dump_debug_html(name=f"hashtag_{hashtag}", html=self._last_html or "", payloads=self._last_payloads)
            except Exception:
                pass

        strict = bool(self.settings.get("strict_hashtag_filter", True))
        if strict:
            before = len(items)
            items = [it for it in items if self._caption_contains(it, hashtag)]
            filtered_out = before - len(items)
            if filtered_out:
                logger.warning(
                    f"[hashtag] {filtered_out} dari {before} item DIBUANG karena caption tidak "
                    f"mengandung kata '{hashtag}' -- kemungkinan itu kebocoran dari section lain "
                    f"di halaman (suggested/related content), bukan post asli #{hashtag}."
                )

        return items[:effective_limit] if effective_limit else items

    def _caption_contains(self, item: Dict[str, Any], keyword: str) -> bool:
        keyword_lower = keyword.lower()
        caption = item.get("caption")
        text = ""
        if isinstance(caption, dict):
            text = caption.get("text", "") or ""
        elif isinstance(caption, str):
            text = caption
        elif isinstance(item.get("text"), str):
            text = item.get("text")
        return keyword_lower in text.lower()

    # -----------------------------------------------------------------
    # 3) COMMENTS -- GraphQL doc_id (fragile) atau Playwright fallback
    # -----------------------------------------------------------------

    def fetch_post_comments(self, shortcode: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Ambil comment untuk 1 post berdasarkan shortcode (dari URL post,
        mis. instagram.com/p/<shortcode>/).

        JALUR 1 (kalau comments_doc_id diisi di config): coba GraphQL langsung,
        HTTP-only, cepat -- TAPI doc_id ini SERING BERUBAH (riset komunitas
        bilang siklus 2-4 minggu), jadi tidak dijamin selalu valid.
        CARA DAPAT doc_id: buka post di browser -> DevTools -> Network ->
        filter "graphql" -> scroll comments -> cari request POST -> lihat
        Payload -> copy nilai doc_id.

        JALUR 2 (fallback / default kalau doc_id kosong): Playwright, buka
        halaman post, scroll comment section.

        limit=None (atau 0) berarti TANPA LIMIT -- ambil semua comment yang
        ada di post ini."""
        effective_limit = int(limit) if limit else None
        if effective_limit is not None:
            effective_limit = max(1, effective_limit)

        if self.comments_doc_id:
            try:
                comments = self._fetch_comments_graphql(shortcode, self.comments_doc_id)
                if comments:
                    return comments[:effective_limit] if effective_limit else comments
                logger.info("GraphQL comments kosong/gagal, fallback ke Playwright.")
            except Exception as e:
                logger.info(f"GraphQL comments error: {e}. Fallback ke Playwright.")

        post_url = f"{self.web_base_url}/p/{shortcode}/"

        # --- GANTI STRATEGI TOTAL (root cause lama: "preview_comments" SELALU
        # kosong "[]" di embedded JSON, terverifikasi di 50/50 sample post --
        # bahkan dengan cookie/session login valid. Field ini sudah tidak
        # reliable dipakai lagi, apapun status login-nya.) ---
        #
        # TEMUAN: comment yang SEBENARNYA ada memang ke-render, tapi cuma di
        # DOM (React client-rendered HTML), TIDAK PERNAH lewat response JSON
        # yang bisa di-intercept (network payload yang ketangkep isinya cuma
        # request lain yang tidak relevan -- messaging inbox, share sheet,
        # promo interstitial). Klik selector lama juga terbukti gagal total:
        # tidak ada `div[role="dialog"]` SAMA SEKALI di 50 sample post,
        # padahal kode lama asumsi comment section itu modal dialog.
        #
        # STRATEGI BARU: ekstraksi DOM langsung lewat page.evaluate() SAAT
        # page masih terbuka (bukan regex ke HTML statis setelah-nya), pakai
        # anchor terstruktur yang stabil -- setiap comment/reply punya elemen
        # <time datetime="..."> berdampingan dengan <a href="/username/">,
        # ini terbukti konsisten muncul walau class CSS-nya di-obfuscate acak
        # (atomic CSS ala "x1lliihq..." yang gampang berubah tiap build).
        comment_click_selectors = [
            "text=/View all \\d+ comments/i",
            "text=/Lihat semua \\d+ komentar/i",
            "text=/Load more comments/i",
            "text=/Lihat komentar lainnya/i",
            'button:has-text("View all")',
            'svg[aria-label="Load more comments"]',
            'svg[aria-label="Lihat komentar lainnya"]',
        ]
        dom_comments = self._collect_comments_via_dom(
            url=post_url,
            shortcode=shortcode,
            target_count=(effective_limit + 1) if effective_limit else None,
            click_selectors=comment_click_selectors,
        )

        if self.dump_raw:
            try:
                self._dump_debug_html(
                    name=f"post_{shortcode}", html=self._last_html or "", payloads=self._last_payloads
                )
                self._diagnose_login_wall(html=self._last_html or "")
            except Exception:
                pass

        if not dom_comments:
            logger.warning(
                f"[comments] 0 comment ke-ekstrak untuk post {shortcode} lewat DOM. "
                "Kemungkinan: (a) comment section butuh interaksi tambahan yang belum "
                "ke-cover click_selectors, (b) post ini beneran tidak ada comment, atau "
                "(c) struktur DOM Instagram berubah lagi -- cek manual "
                f"data/raw/raw_post_{shortcode}_pw.html, cari elemen <time datetime=...>."
            )

        for c in dom_comments:
            c["_parent_shortcode"] = shortcode
            c["_is_comment"] = True
        return dom_comments[:effective_limit] if effective_limit else dom_comments

    @retry((requests.RequestException,), tries=3, delay=1.0, backoff=2.0)
    def _post_graphql(self, doc_id: str, variables: str) -> requests.Response:
        resp = self._session.post(
            f"{self.web_base_url}/graphql/query",
            headers={"Content-Type": "application/x-www-form-urlencoded", "X-IG-App-ID": X_IG_APP_ID},
            data={"variables": variables, "doc_id": doc_id},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp

    def _fetch_comments_graphql(self, shortcode: str, doc_id: str) -> List[Dict[str, Any]]:
        # Dulu request ini TIDAK di-retry (beda dari _get), jadi error jaringan
        # sesaat langsung dianggap gagal permanen & fallback ke Playwright.
        # Sekarang dibungkus @retry lewat _post_graphql, sama seperti _get.
        variables = json.dumps({"shortcode": shortcode, "first": 50}, ensure_ascii=False)
        resp = self._post_graphql(doc_id=doc_id, variables=variables)
        data = resp.json()
        comments: List[Dict[str, Any]] = []
        self._walk_find_comment_objects(data, comments)
        for c in comments:
            c["_parent_shortcode"] = shortcode
            c["_is_comment"] = True
        return comments

    def _walk_find_comment_objects(self, node: Any, found: List[Dict[str, Any]]) -> None:
        """Heuristik generik: cari objek yang punya 'text' + ('id' atau 'pk')
        dan BUKAN post utama (tidak ada 'edge_owner_to_timeline_media')."""
        if isinstance(node, dict):
            has_id = any(k in node for k in ("id", "pk"))
            has_text = isinstance(node.get("text"), str) and node.get("text")
            is_post_shaped = "edge_owner_to_timeline_media" in node
            if has_id and has_text and not is_post_shaped:
                found.append(node)
            for v in node.values():
                self._walk_find_comment_objects(v, found)
        elif isinstance(node, list):
            for v in node:
                self._walk_find_comment_objects(v, found)

    # -----------------------------------------------------------------
    # Playwright collector -- generik, dipakai search & comments fallback
    # -----------------------------------------------------------------

    def _ensure_playwright(self) -> None:
        """Lazy-start Playwright + 1 browser + 1 context, di-reuse untuk semua
        panggilan _collect_with_playwright berikutnya (search, hashtag, tiap
        post di --with-comments) sampai close() dipanggil. Sebelumnya tiap
        panggilan launch Chromium baru dari nol -- untuk --with-comments di
        banyak post ini jadi puluhan/ratusan browser launch yang sia-sia."""
        if self._context is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise RuntimeError(
                "Playwright dibutuhkan. Install: pip install playwright; "
                "lalu: playwright install chromium"
            ) from e

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=self.playwright_headless)
        self._context = self._browser.new_context(
            user_agent=self._session.headers.get("User-Agent"),
            viewport={"width": 1280, "height": 900},
        )
        cookie_header = self._session.headers.get("Cookie", "")
        if cookie_header:
            cookies = []
            for part in cookie_header.split(";"):
                if "=" not in part:
                    continue
                name, value = part.strip().split("=", 1)
                name, value = name.strip(), value.strip()
                cookies.append({"name": name, "value": value, "domain": ".instagram.com", "path": "/"})
            if cookies:
                self._context.add_cookies(cookies)
                logger.info(f"[cookie] {len(cookies)} cookie dipasang ke browser Playwright (.instagram.com).")

    def close(self) -> None:
        """Tutup browser/context/playwright kalau sedang aktif. Panggil ini
        sekali di akhir run (main.py), bukan setelah tiap post."""
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._context = None
        self._browser = None
        self._pw = None

    def _collect_with_playwright(
        self,
        url: str,
        target_count: Optional[int] = None,
        click_selectors: Optional[List[str]] = None,
        collector_mode: str = "media",
    ) -> List[Dict[str, Any]]:
        """target_count=None berarti TANPA LIMIT -- scroll terus sampai
        beneran mentok (tidak ada post baru lagi selama `stagnant_scrolls`
        putaran berturut-turut), bukan berhenti di angka tertentu. Ini yang
        dipakai buat mode "all-time" (ambil semua post yang ada, bukan cuma
        N post pertama)."""
        self._ensure_playwright()

        found_by_id: Dict[str, Dict[str, Any]] = {}
        json_payloads: List[Any] = []

        def is_media_like(d: Dict[str, Any]) -> bool:
            """Dipakai untuk deteksi POST (search/hashtag).

            REVISI ke-2 (fix "0 post kedetect" setelah fix pertama): mewajibkan
            field media_type/image_versions2 dkk TERNYATA terlalu ketat --
            kemungkinan field itu tidak selalu ada di level yang sama pada
            response GraphQL yang berbeda. Sekarang pakai OR: boleh lolos kalau
            (a) ADA indikator media, ATAU (b) shortcode/code-nya sendiri sudah
            match FORMAT shortcode IG asli (11 char alfanumerik) -- validasi
            format ini sendiri sudah cukup kuat buat nyaring objek acak yang
            kebetulan punya field 'code' (mis. locale code 'en_US' tidak akan
            pernah match format 11-char ini)."""
            if not any(k in d for k in ("id", "pk", "shortcode", "code")):
                return False
            has_media_indicator = any(
                k in d for k in ("media_type", "image_versions2", "video_versions", "product_type", "carousel_media")
            )
            candidate_code = d.get("shortcode") or d.get("code") or ""
            has_valid_shortcode_format = _looks_like_shortcode_format(candidate_code)
            if not (has_media_indicator or has_valid_shortcode_format):
                return False
            has_text = isinstance(d.get("text"), str) and d.get("text")
            has_caption = isinstance(d.get("caption"), (dict, str)) and d.get("caption")
            has_metrics = any(k in d for k in ("like_count", "comment_count", "edge_media_preview_like"))
            return bool(has_text or has_caption or has_metrics)

        def is_comment_like(d: Dict[str, Any]) -> bool:
            """Dipakai untuk deteksi COMMENT di halaman post. Comment TIDAK
            punya field media (media_type dsb) -- justru kalau ada, itu berarti
            objek post itu sendiri (bukan comment), jadi sengaja DIKECUALIKAN
            supaya tidak salah anggap post utama sebagai comment."""
            if not any(k in d for k in ("id", "pk")):
                return False
            has_media_indicator = any(
                k in d for k in ("media_type", "image_versions2", "video_versions", "product_type")
            )
            if has_media_indicator:
                return False  # ini post, bukan comment
            has_text = isinstance(d.get("text"), str) and bool(d.get("text").strip())
            has_author = isinstance(d.get("user"), dict) or isinstance(d.get("owner"), dict)
            return bool(has_text and has_author)

        is_post_like = is_comment_like if collector_mode == "comment" else is_media_like

        def walk(node: Any):
            if isinstance(node, dict):
                if is_post_like(node):
                    pid = str(node.get("id") or node.get("pk") or node.get("shortcode") or node.get("code"))
                    if pid not in found_by_id:
                        found_by_id[pid] = node
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        # Hanya buka/tutup TAB baru di sini -- browser + context di-reuse dari
        # _ensure_playwright(), tidak di-launch ulang tiap panggilan.
        page = self._context.new_page()
        try:
            def on_response(resp):
                try:
                    rurl = resp.url or ""
                    if "graphql" not in rurl and "/api/" not in rurl:
                        return
                    if resp.status != 200:
                        return
                    payload = resp.json()
                    if len(json_payloads) < 120:
                        json_payloads.append(payload)
                    walk(payload)
                except Exception:
                    return

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            page.wait_for_timeout(self.page_settle_ms)

            # Best-effort: coba klik tombol "View all comments" SEKALI di awal
            # (biasanya perlu buka comment panel dulu).
            if click_selectors:
                for sel in click_selectors:
                    try:
                        loc = page.locator(sel).first
                        if loc.is_visible(timeout=1000):
                            loc.click(timeout=1000)
                            page.wait_for_timeout(1500)
                            logger.info(f"[click] Berhasil klik selector: {sel}")
                            break
                    except Exception:
                        continue

            # BUG FIX: tombol "Load more comments" Instagram muncul BERULANG
            # kali (tiap habis 1 batch, bukan cuma sekali di awal), dan panel
            # comment ada di container scroll TERPISAH (div[role="dialog"]),
            # bukan ikut scroll halaman utama -- page.mouse.wheel() sebelumnya
            # cuma nge-scroll body, sering "mentok" duluan sebelum batch
            # berikutnya sempat ke-load, jadi loop berhenti dini gara-gara
            # stagnant_scrolls padahal sebenarnya masih ada comment lagi.
            # Sekarang tiap iterasi: (1) coba klik ulang tombol load-more kalau
            # muncul lagi, (2) scroll container comment via JS langsung
            # (scrollTop = scrollHeight), bukan cuma wheel di level halaman.
            comment_container_scroll_js = """
            () => {
                const candidates = Array.from(
                    document.querySelectorAll('div[role="dialog"] ul, div[role="dialog"], article ul, article')
                );
                let scrolled = false;
                for (const el of candidates) {
                    if (el.scrollHeight > el.clientHeight + 20) {
                        el.scrollTop = el.scrollHeight;
                        scrolled = true;
                    }
                }
                return scrolled;
            }
            """

            last_count = len(found_by_id)
            stagnant = 0
            # Mode "all-time" (target_count=None) butuh jauh lebih banyak
            # putaran scroll dibanding mode ber-limit -- pakai cap terpisah
            # yang jauh lebih besar (self.max_scrolls_unlimited), sementara
            # yang beneran nentuin kapan berhenti tetap stagnant_scrolls
            # (berhenti kalau beneran gak ada post baru lagi, bukan angka
            # sembarang), jadi ini cuma safety-net biar gak infinite loop.
            scroll_cap = self.max_scrolls if target_count else self.max_scrolls_unlimited
            for i in range(scroll_cap):
                if target_count and len(found_by_id) >= target_count:
                    break

                if click_selectors:
                    for sel in click_selectors:
                        try:
                            loc = page.locator(sel).first
                            if loc.is_visible(timeout=500):
                                loc.click(timeout=800)
                                page.wait_for_timeout(1200)
                                logger.info(f"[click] Load-more diklik ulang: {sel}")
                        except Exception:
                            continue

                try:
                    page.evaluate(comment_container_scroll_js)
                except Exception:
                    pass
                try:
                    page.mouse.wheel(0, 1600)
                except Exception:
                    pass
                page.wait_for_timeout(self.scroll_pause_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass
                current = len(found_by_id)
                if current <= last_count:
                    stagnant += 1
                else:
                    stagnant = 0
                    last_count = current
                if not target_count and i % 10 == 0 and i > 0:
                    logger.info(f"[scroll] Progress all-time scrape: {current} item ditemukan sejauh ini (scroll ke-{i})...")
                if stagnant >= self.stagnant_scrolls:
                    logger.info(
                        f"[scroll] Berhenti -- {stagnant} putaran berturut-turut tidak ada item baru "
                        f"(total {current} item, kemungkinan besar ini SEMUA data yang tersedia)."
                    )
                    break

            self._last_html = page.content()
        finally:
            page.close()

        self._last_payloads = json_payloads
        return list(found_by_id.values())

    # -----------------------------------------------------------------
    # Ekstraksi comment lewat DOM langsung (bukan JSON) -- GANTI TOTAL dari
    # pendekatan lama "preview_comments" yang terverifikasi SELALU kosong.
    #
    # ANCHOR YANG DIPAKAI: setiap comment/reply Instagram (dan caption post
    # itu sendiri) di-render sebagai <time datetime="..."> berdampingan
    # dengan <a href="/username/" role="link">. Ini terbukti konsisten di
    # sample nyata walau class CSS-nya atomic/acak (mis. "x1lliihq x1plvlek
    # ..." -- di-generate ulang tiap build Instagram, TIDAK BOLEH dipakai
    # sebagai selector karena paling gampang basi). datetime & href attribute
    # jauh lebih stabil karena itu DATA, bukan styling.
    #
    # KETERBATASAN YANG PERLU DIKETAHUI:
    #   - Item DOM pertama (dom_order == 0) hampir selalu CAPTION post itu
    #     sendiri, bukan comment -- dibuang lewat heuristik "author == post
    #     owner DAN dom_order == 0". Kalau owner post kebetulan comment
    #     PALING PERTAMA di comment section-nya sendiri, ini bisa salah
    #     buang -- edge case yang jarang, tapi dicatat di sini biar sadar.
    #   - Comment yang belum ke-load (butuh scroll/klik lebih lanjut) tetap
    #     tidak akan ke-capture -- makanya klik+scroll di
    #     _collect_comments_via_dom() tetap penting dijalankan dulu sebelum
    #     ekstraksi ini dipanggil.
    # -----------------------------------------------------------------

    # CATATAN VALIDASI: dua filter di bawah ini (PROFILE_HREF_RE +
    # SHORT_RELTIME_RE) awalnya TIDAK ada di draft pertama, tapi ternyata
    # wajib -- disimulasikan dulu terhadap HTML nyata sebelum dipasang:
    #   1) Tanpa PROFILE_HREF_RE ketat: heuristik "link pertama di ancestor"
    #      sering nyangkut ke link PERMALINK COMMENT (mis. "/p/<shortcode>/
    #      c/<comment_id>/"), BUKAN link profil username -- karena keduanya
    #      sama-sama <a role="link">. Makanya href divalidasi harus persis
    #      pola "/username/" (1 segment path), bukan sekadar diawali "/".
    #   2) Tanpa SHORT_RELTIME_RE: header post di atas artikel (avatar+nama
    #      akun+tanggal) ikut ke-match juga (dia juga punya <time> + link
    #      profil dalam radius 8 parent) -- tapi teksnya format tanggal
    #      penuh ("December 24, 2019"), beda dari comment yang selalu
    #      format relatif pendek ("3h", "2d", "5w", "1y", "now"). Filter ini
    #      buang entry yang bukan format pendek itu.
    _DOM_COMMENT_EXTRACTOR_JS = r"""
    () => {
        const results = [];
        const PROFILE_HREF_RE = /^\/([A-Za-z0-9_.]{1,30})\/?$/;
        const EXCLUDE_USERNAMES = new Set(['explore', 'reels', 'accounts', 'direct', 'stories']);
        const SHORT_RELTIME_RE = /^(now|\d+[smhdwy])$/i;

        function isProfileLink(a) {
            const href = a.getAttribute('href') || '';
            const m = href.match(PROFILE_HREF_RE);
            if (!m) return false;
            return !EXCLUDE_USERNAMES.has(m[1].toLowerCase());
        }

        const timeEls = Array.from(document.querySelectorAll('time[datetime]'));
        timeEls.forEach((timeEl, idx) => {
            // Cari ancestor terdekat yang juga punya link profil VALID --
            // itu kemungkinan besar "container" 1 comment/reply/caption.
            let node = timeEl;
            let container = null;
            let profileLink = null;
            for (let i = 0; i < 8 && node; i++) {
                node = node.parentElement;
                if (!node) break;
                const links = Array.from(node.querySelectorAll('a[role="link"][href]'));
                const match = links.find(isProfileLink);
                if (match) {
                    container = node;
                    profileLink = match;
                    break;
                }
            }
            if (!container || !profileLink) return;

            const relTime = (timeEl.innerText || '').trim();
            if (!SHORT_RELTIME_RE.test(relTime)) return;  // buang header/full-date

            const username = (profileLink.getAttribute('href') || '').replace(/\//g, '').trim();
            if (!username) return;

            // Teks comment: coba ambil span sibling yang sejajar dengan
            // wrapper time (pola paling umum di sample nyata), fallback ke
            // innerText container dikurangi username & waktu relatif.
            let commentText = '';
            const timeWrapper = timeEl.closest('span');
            const sib = timeWrapper && timeWrapper.parentElement
                ? timeWrapper.parentElement.nextElementSibling
                : null;
            if (sib && sib.innerText && sib.innerText.trim()) {
                commentText = sib.innerText.trim();
            } else {
                commentText = (container.innerText || '')
                    .replace(username, '')
                    .replace(relTime, '')
                    .trim();
            }
            if (!commentText) return;

            results.push({
                username: username,
                text: commentText,
                datetime: timeEl.getAttribute('datetime') || '',
                relative_time: relTime,
                dom_order: idx,
            });
        });
        return results;
    }
    """

    def _collect_comments_via_dom(
        self,
        url: str,
        shortcode: str,
        target_count: Optional[int],
        click_selectors: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Buka halaman post, buka comment section, scroll, lalu ekstrak
        comment LANGSUNG dari DOM lewat page.evaluate() (bukan dari network
        response atau dari HTML statis setelah page ditutup). Lihat catatan
        panjang di atas kelas ini soal kenapa strategi lama (network
        interception + "preview_comments") gagal total.

        target_count=None berarti TANPA LIMIT -- ambil semua comment yang
        ada di post ini (scroll sampai beneran mentok)."""
        self._ensure_playwright()

        page = self._context.new_page()
        raw_comments: List[Dict[str, Any]] = []
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            page.wait_for_timeout(self.page_settle_ms)

            # 1) Coba buka comment section (best-effort, boleh gagal semua --
            #    banyak post yang comment-nya sudah langsung ke-render tanpa
            #    perlu klik apapun, terbukti dari sample nyata).
            if click_selectors:
                for sel in click_selectors:
                    try:
                        loc = page.locator(sel).first
                        if loc.is_visible(timeout=1000):
                            loc.click(timeout=1000)
                            page.wait_for_timeout(1200)
                            logger.info(f"[click] Berhasil klik selector: {sel}")
                    except Exception:
                        continue

            # 2) Scroll SUMBER YANG BENAR. FIX PENTING: kode lama asumsi
            #    comment ada di `div[role="dialog"]` (modal) -- terverifikasi
            #    TIDAK PERNAH ADA di 50 sample post nyata. Comment ada di
            #    halaman utama (article), jadi scroll window/body langsung,
            #    plus tetap coba scroll container manapun yang overflow-nya
            #    besar (jaga-jaga kalau di sebagian post/device beda layout).
            scroll_js = """
            () => {
                let scrolled = false;
                window.scrollBy(0, window.innerHeight * 1.2);
                scrolled = true;
                const candidates = Array.from(
                    document.querySelectorAll('article, div[role="dialog"], main')
                );
                for (const el of candidates) {
                    if (el.scrollHeight > el.clientHeight + 20) {
                        el.scrollTop = el.scrollHeight;
                        scrolled = true;
                    }
                }
                return scrolled;
            }
            """
            last_count = 0
            stagnant = 0
            scroll_cap = self.max_scrolls if target_count else self.max_scrolls_unlimited
            for _ in range(scroll_cap):
                # Klik ulang tombol "load more" kalau muncul lagi tiap batch.
                if click_selectors:
                    for sel in click_selectors:
                        try:
                            loc = page.locator(sel).first
                            if loc.is_visible(timeout=400):
                                loc.click(timeout=600)
                                page.wait_for_timeout(1000)
                        except Exception:
                            continue
                try:
                    page.evaluate(scroll_js)
                except Exception:
                    pass
                page.wait_for_timeout(self.scroll_pause_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass

                try:
                    current = page.evaluate("document.querySelectorAll('time[datetime]').length")
                except Exception:
                    current = last_count

                if current <= last_count:
                    stagnant += 1
                else:
                    stagnant = 0
                    last_count = current
                if (target_count and current >= target_count) or stagnant >= self.stagnant_scrolls:
                    break

            # 3) Ekstraksi final langsung dari DOM live (page masih terbuka).
            try:
                raw_comments = page.evaluate(self._DOM_COMMENT_EXTRACTOR_JS) or []
            except Exception as e:
                logger.warning(f"[comments] DOM extraction JS gagal jalan: {e}")
                raw_comments = []

            self._last_html = page.content()
        finally:
            page.close()

        # Dedup + buang caption (heuristik: dom_order == 0 sering caption).
        deduped: Dict[str, Dict[str, Any]] = {}
        for c in raw_comments:
            key = f"{c.get('username')}|{c.get('datetime')}|{c.get('text')[:80]}"
            if key not in deduped:
                deduped[key] = c

        items = list(deduped.values())
        items.sort(key=lambda c: c.get("dom_order", 0))
        if items and items[0].get("dom_order") == 0:
            logger.info(
                f"[comments] Item DOM pertama (username={items[0].get('username')}) dibuang -- "
                "heuristik: kemungkinan besar itu caption post, bukan comment. "
                "Cek manual kalau post ini punya owner yang comment paling pertama di comment-nya sendiri."
            )
            items = items[1:]

        # Normalisasi ke bentuk field yang konsisten dengan sisa pipeline
        # (parser.py expects keys seperti text/username/created_at, dst).
        normalized: List[Dict[str, Any]] = []
        for c in items:
            normalized.append(
                {
                    "id": f"{shortcode}_{c.get('username')}_{c.get('dom_order')}",
                    "pk": f"{shortcode}_{c.get('username')}_{c.get('dom_order')}",
                    "username": c.get("username"),
                    "user": {"username": c.get("username")},
                    "text": c.get("text"),
                    "created_at": c.get("datetime"),
                    "_relative_time": c.get("relative_time"),
                    "_source": "dom_time_anchor",
                }
            )

        self._last_payloads = []
        return normalized[:target_count] if target_count else normalized

    # -----------------------------------------------------------------
    # Debug dump + diagnostik login
    # -----------------------------------------------------------------

    def _diagnose_login_wall(self, html: str) -> None:
        """Cek indikator umum kalau Instagram nampilin login-wall (bukan
        konten asli) untuk request ini. Beda dari Threads yang punya flag
        eksplisit 'is_logged_out' di HTML, Instagram tidak selalu punya
        flag sejelas itu -- jadi ini heuristik berbasis teks yang umum
        muncul di halaman login-wall Instagram."""
        if not html:
            logger.warning(
                "[diagnostik] HTML kosong sama sekali -- kemungkinan Playwright gagal load "
                "halaman (timeout/blocked), bukan soal login."
            )
            return

        indicators = [
            "Log in to see photos",
            "loginForm",
            '"require_login"',
            "Log In • Instagram",
            "accounts/login",
        ]
        matched = [ind for ind in indicators if ind.lower() in html.lower()]
        if matched:
            logger.warning(
                f"[diagnostik] Terindikasi LOGIN-WALL (ketemu: {matched}). "
                "Comment section kemungkinan tidak pernah ke-render untuk visitor anonim. "
                "Coba isi cookie di config.yaml (akun sekunder)."
            )
        elif '"edge_media_to_parent_comment"' in html or '"edge_media_to_comment"' in html:
            logger.info(
                "[diagnostik] Struktur data comment TERDETEKSI di HTML, tapi heuristik parsing "
                "kita mungkin tidak cocok. Cek manual raw_post_*_pw.html, cari "
                "'edge_media_to_parent_comment' untuk lihat struktur aslinya."
            )
        else:
            logger.warning(
                "[diagnostik] Tidak ketemu indikator login-wall MAUPUN struktur comment yang "
                "dikenal. Kemungkinan comment section butuh interaksi tambahan (klik 'View all "
                "comments') yang belum di-handle scroll otomatis kita."
            )

    def _dump_debug(self, name: str, payload: Any) -> None:
        try:
            safe = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-")) or "dump"
            path = self.raw_dir / f"raw_{safe}.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.info(f"Wrote raw dump -> {path}")
        except Exception as e:
            logger.warning(f"Failed to write raw dump: {e}")

    def _dump_debug_html(self, name: str, html: str, payloads: List[Any]) -> None:
        try:
            safe = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-")) or "dump"
            html_path = self.raw_dir / f"raw_{safe}_pw.html"
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html or "")
            json_path = self.raw_dir / f"raw_{safe}_pw.json"
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(payloads or [], f, ensure_ascii=False, indent=2)
            logger.info(f"Wrote raw dump -> {json_path}")
        except Exception as e:
            logger.warning(f"Failed to write raw dump: {e}")

    @retry((requests.RequestException,), tries=3, delay=1.0, backoff=2.0)
    def _get(self, url: str, headers: Optional[Dict[str, str]] = None) -> requests.Response:
        if headers:
            merged = {**self._session.headers, **headers}
            resp = self._session.get(url, timeout=self.timeout, headers=merged)
        else:
            resp = self._session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        time.sleep(0.1)
        return resp