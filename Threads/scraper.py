"""
scraper.py -- diadaptasi dari `ThreadsScraper` (repo KarlYu130/Meta-Threads-Scraper).

PERBEDAAN DARI ASLINYA:
    - Target: keyword search (`/search?q=...`), bukan profile (`/@username`).
      Method utamanya `fetch_keyword_threads(keyword, limit)` menggantikan
      `fetch_user_threads(username, limit)`.
    - Fitur reply/thread-detail, offline mode, dan proxy manager DIHAPUS
      (tidak relevan untuk kebutuhan search keyword; kalau perlu nanti
      tinggal ditambah lagi dengan pola yang sama).
    - TEKNIK EKSTRAKSI DIPERTAHANKAN PERSIS seperti aslinya:
        1. HTTP GET biasa -> `_extract_next_data_json` (script __NEXT_DATA__)
           + `_extract_sjs_json_payloads` (script type=application/json lain)
        2. `_find_post_like_objects` -- heuristik walk rekursif JSON cari
           objek yang mirip post (ada id/pk/code + text/caption/metrics)
        3. Kalau HTTP tidak menghasilkan apa-apa -> fallback Playwright
           (scroll + intercept response graphql/api), sama seperti aslinya.
    - TIDAK ADA filter/keyword-matching di level scraper -- semua objek
      post-like yang ketemu dikembalikan apa adanya (raw). Filtering
      relevansi (kalau mau) dilakukan di luar, bukan tanggung jawab scraper.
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


class ThreadsKeywordScraper:
    """Fetch raw Threads post-like items untuk sebuah keyword pencarian."""

    def __init__(self, settings: Optional[Dict[str, Any]] = None, data_dir: Optional[Path] = None):
        self.settings = settings or {}
        self.data_dir = Path(data_dir) if data_dir else Path("data")

        self.base_url = str(self.settings.get("base_url") or "https://www.threads.com").rstrip("/")
        self.timeout = int(self.settings.get("timeout") or 15)

        self.playwright_headless = bool(self.settings.get("playwright_headless", True))
        self.max_scrolls = int(self.settings.get("max_scrolls", 20) or 20)
        self.scroll_pause_ms = int(self.settings.get("scroll_pause_ms", 1200) or 1200)
        self.page_settle_ms = int(self.settings.get("page_settle_ms", 2500) or 2500)
        self.stagnant_scrolls = int(self.settings.get("stagnant_scrolls", 3) or 3)

        self.http_only = bool(self.settings.get("http_only", False))
        self.dump_raw = bool(self.settings.get("dump_raw", True))
        # Default true: search Threads terbukti tidak SSR, jadi HTTP-first
        # percuma untuk endpoint ini. Lihat catatan di fetch_keyword_threads().
        self.skip_http_for_search = bool(self.settings.get("skip_http_for_search", True))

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
                "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            }
        )
        if cookie:
            self._session.headers["Cookie"] = cookie
            n_pairs = len([p for p in cookie.split(";") if "=" in p])
            logger.info(f"[cookie] Cookie terdeteksi & di-load: {n_pairs} pasangan name=value.")
        else:
            logger.warning(
                "[cookie] TIDAK ADA cookie ter-load (settings['cookie'] kosong). "
                "Cek: apakah config.yaml ada di root folder & key 'cookie:' terisi?"
            )

        # debug helpers, sama seperti aslinya
        self._last_payloads: List[Any] = []
        self._last_html: Optional[str] = None

    # -----------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------

    def fetch_keyword_threads(self, keyword: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []

        effective_limit = int(limit) if limit else 100
        effective_limit = max(1, effective_limit)

        search_url = f"{self.base_url}/search?q={quote(keyword)}&serp_type=default"

        # -------------------------------------------------------------
        # CATATAN PENTING (hasil investigasi, bukan asumsi):
        # Halaman /search di Threads TIDAK di-SSR untuk request HTTP polos
        # -- dikonfirmasi dari payload __NEXT_DATA__ yang selalu berisi
        # "Barcelona404ErrorRoot.entrypoint" dan "ssrEnabled": false.
        # Beda dengan halaman profil (/@username) yang memang SSR.
        # Jadi HTTP-first PERCUMA untuk search -- selalu kosong, cuma
        # buang waktu (~beberapa detik) sebelum fallback Playwright.
        # Makanya di sini kita LANGSUNG ke Playwright, skip percobaan HTTP.
        #
        # Kalau suatu saat Threads mengubah search jadi SSR (Meta sering
        # ubah arsitektur tanpa pemberitahuan), set skip_http_for_search
        # ke False di config supaya coba HTTP-first lagi.
        # -------------------------------------------------------------
        items: List[Dict[str, Any]] = []

        if not self.skip_http_for_search:
            try:
                html = self._get(search_url).text
                items, payloads = self._extract_items_and_payloads_from_html(html, fallback_url=search_url)
                if self.dump_raw:
                    self._dump_debug(keyword=keyword, html=html, payloads=payloads, suffix="http")
                if items and (len(items) >= effective_limit or self.http_only):
                    return items[:effective_limit]
            except Exception as e:
                logger.info(f"HTTP parse gagal untuk keyword '{keyword}': {e}. Fallback ke Playwright.")
                items = []

        if self.http_only:
            logger.warning(
                "http_only=true tapi search Threads tidak SSR -- hasil kemungkinan kosong. "
                "Nonaktifkan http_only untuk search."
            )
            return items

        # Playwright wajib untuk search (lihat catatan di atas)
        pw_items = self._collect_with_playwright(
            url=search_url,
            target_count=effective_limit,
        )
        if self.dump_raw:
            try:
                self._dump_debug(keyword=keyword, html=self._last_html or "", payloads=self._last_payloads, suffix="pw")
            except Exception:
                pass

        merged = self._merge_unique_by_id((items or []) + pw_items, fallback_url=search_url)
        return merged[:effective_limit]

    def fetch_thread_replies(
        self,
        post_url: str,
        thread_id: str,
        limit: Optional[int] = None,
        expected: int = 0,
    ) -> List[Dict[str, Any]]:
        """Ambil reply/balasan untuk 1 post, diadaptasi dari
        `fetch_thread_replies` di repo asli.

        BEDA DARI ASLINYA: repo asli dipanggil untuk 1 thread yang dipilih
        manual. Di sini dipakai berulang untuk SETIAP post hasil search
        (dipanggil dari main.py, bukan bagian dari fetch_keyword_threads,
        supaya opsional & tidak memperlambat scraping search kalau tidak perlu).

        Method HTTP-first tetap dicoba dulu di sini (BEDA dari search) karena
        halaman POST INDIVIDUAL (bukan search) terbukti bisa SSR di repo asli
        (`replies_http_first`). Kalau kosong, fallback Playwright.
        """
        if not post_url or not thread_id:
            return []

        effective_limit = int(limit) if limit else 200
        effective_limit = max(1, effective_limit)

        # HTTP-first: post individual biasanya SSR (beda dari search)
        try:
            html = self._get(post_url).text
            items, _ = self._extract_items_and_payloads_from_html(html, fallback_url=post_url)
            replies = self._filter_reply_items(items=items, thread_id=thread_id)
            # expected: jumlah reply yang dilaporkan. HTTP hanya memuat halaman
            # pertama, jadi kalau kurang lanjut scroll dengan Playwright.
            if replies and len(replies) >= expected:
                return replies[:effective_limit]
        except Exception as e:
            logger.info(f"HTTP parse reply gagal untuk {post_url}: {e}. Fallback ke Playwright.")

        # Fallback Playwright: scroll halaman post, kumpulkan reply
        # Berhenti scroll begitu jumlah yang dilaporkan tercapai (+ post utama dan induknya).
        target_count = min(expected + 3, effective_limit + 1) if expected else effective_limit + 1
        pw_items = self._collect_with_playwright(url=post_url, target_count=target_count)
        replies = self._filter_reply_items(items=pw_items, thread_id=thread_id)
        return replies[:effective_limit]

    def _filter_reply_items(self, items: List[Dict[str, Any]], thread_id: str) -> List[Dict[str, Any]]:
        """Persis logika `_filter_reply_items` di repo asli: buang item yang
        merupakan post utama itu sendiri, sisakan yang punya sinyal reply."""
        replies: List[Dict[str, Any]] = []
        for obj in items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                continue
            if str(pid) == str(thread_id):
                continue  # ini post utamanya sendiri, bukan reply
            info = obj.get("text_post_app_info") or {}
            is_reply = bool(info.get("is_reply") or obj.get("is_reply"))
            has_reply_context = bool(
                info.get("reply_to_author")
                or info.get("root_post_author")
                or obj.get("reply_to_author")
                or obj.get("root_post_author")
            )
            if not (is_reply or has_reply_context):
                continue
            obj = dict(obj)
            obj["_parent_post_id"] = thread_id
            obj["_is_reply"] = True
            replies.append(obj)
        return replies

    # -----------------------------------------------------------------
    # HTTP + JSON-in-HTML extraction (persis pola repo asli)
    # -----------------------------------------------------------------

    def _extract_items_and_payloads_from_html(self, html: str, fallback_url: str):
        payloads: List[Any] = []

        next_data = self._extract_next_data_json(html)
        if next_data:
            payloads.append(next_data)

        payloads.extend(self._extract_sjs_json_payloads(html))

        if not payloads:
            return [], []

        return self._extract_items_from_json_payloads(payloads, fallback_url=fallback_url), payloads

    def _extract_next_data_json(self, html: str) -> Optional[Dict[str, Any]]:
        m = re.search(
            r"<script[^>]*id=\"__NEXT_DATA__\"[^>]*>(?P<json>\{.*?\})</script>",
            html,
            flags=re.DOTALL,
        )
        if not m:
            return None
        try:
            return json.loads(m.group("json"))
        except Exception:
            return None

    def _extract_sjs_json_payloads(self, html: str) -> List[Any]:
        payloads: List[Any] = []
        pattern = re.compile(r"<script[^>]*type=['\"]application/json['\"][^>]*>", re.IGNORECASE)
        for m in pattern.finditer(html):
            start = m.end()
            end = html.find("</script>", start)
            if end == -1:
                continue
            raw = html[start:end].strip()
            if not raw:
                continue
            try:
                payloads.append(json.loads(raw))
            except Exception:
                continue
        return payloads

    def _find_post_like_objects(self, node: Any) -> List[Dict[str, Any]]:
        """Heuristik sama persis dengan repo asli."""
        found: List[Dict[str, Any]] = []

        def is_post_dict(d: Dict[str, Any]) -> bool:
            if not any(k in d for k in ("id", "pk", "code")):
                return False
            text_val = d.get("text")
            if isinstance(text_val, str) and text_val.strip():
                return True
            caption = d.get("caption")
            if isinstance(caption, dict):
                cap_text = caption.get("text")
                if isinstance(cap_text, str) and cap_text.strip():
                    return True
            elif isinstance(caption, str) and caption.strip():
                return True
            has_ts = any(k in d and d.get(k) not in (None, "") for k in ("taken_at", "timestamp", "created_at"))
            has_metrics = any(
                k in d for k in ("like_count", "likes", "comment_count", "replies", "repost_count", "reposts")
            )
            return bool(has_ts or has_metrics)

        def walk(x: Any):
            if isinstance(x, dict):
                if "post" in x and isinstance(x.get("post"), dict) and is_post_dict(x["post"]):
                    found.append(x["post"])
                if is_post_dict(x):
                    found.append(x)
                for k, v in x.items():
                    if k == "post" and isinstance(v, dict) and is_post_dict(v):
                        continue
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)

        walk(node)
        return found

    def _extract_items_from_json_payloads(self, payloads: List[Any], fallback_url: str) -> List[Dict[str, Any]]:
        all_items: List[Dict[str, Any]] = []
        for p in payloads:
            try:
                all_items.extend(self._find_post_like_objects(p))
            except Exception:
                continue
        if not all_items:
            return []

        best_by_id: Dict[str, Dict[str, Any]] = {}
        for obj in all_items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                continue
            key = str(pid)
            candidate = self._ensure_item_url(obj, fallback_url=fallback_url)
            if key not in best_by_id or self._is_fuller(candidate, best_by_id[key]):
                best_by_id[key] = candidate
        return list(best_by_id.values())

    @staticmethod
    def _is_fuller(candidate: Dict[str, Any], existing: Dict[str, Any]) -> bool:
        """Fragmen GraphQL (mis. hanya like_count) berbagi id dengan post
        lengkap; post lengkap harus menang walau datang belakangan."""
        return "taken_at" in candidate and "taken_at" not in existing

    def _merge_unique_by_id(self, items: List[Dict[str, Any]], fallback_url: str) -> List[Dict[str, Any]]:
        seen: Dict[str, Dict[str, Any]] = {}
        for obj in items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                continue
            key = str(pid)
            if key not in seen or self._is_fuller(obj, seen[key]):
                seen[key] = self._ensure_item_url(obj, fallback_url=fallback_url)
        return list(seen.values())

    def _ensure_item_url(self, obj: Dict[str, Any], fallback_url: str) -> Dict[str, Any]:
        url = (obj.get("url") or obj.get("permalink") or obj.get("permalink_url") or "").strip()
        if url and ("/post/" in url or "/t/" in url):
            return {**obj, "url": url}

        username = obj.get("username")
        if not username:
            user_obj = obj.get("user") or {}
            username = user_obj.get("username") or user_obj.get("user_name")

        code = obj.get("code") or obj.get("shortcode") or obj.get("short_code") or obj.get("post_code")
        if code and username:
            return {**obj, "url": f"{self.base_url}/@{username}/post/{code}"}

        pid = obj.get("id") or obj.get("pk")
        if pid and username:
            return {**obj, "url": f"{self.base_url}/@{username}/post/{pid}"}

        return {**obj, "url": url or fallback_url}

    def _dump_debug(self, keyword: str, html: str, payloads: List[Any], suffix: str) -> None:
        try:
            safe = "".join(ch for ch in keyword if ch.isalnum() or ch in ("_", "-")) or "keyword"
            html_path = self.raw_dir / f"raw_search_{safe}_{suffix}.html"
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html or "")
            json_path = self.raw_dir / f"raw_search_{safe}_{suffix}.json"
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(payloads or [], f, ensure_ascii=False, indent=2)
            logger.info(f"Wrote raw dump -> {json_path}")

            # DIAGNOSTIK: cek apakah session dianggap logged-in atau tidak oleh Threads.
            # Cari langsung di HTML, ini indikator paling reliable dari sisi mereka.
            if html:
                if '"is_logged_out":true' in html:
                    logger.warning(
                        "[diagnostik] Threads menganggap session INI LOGGED-OUT "
                        "meskipun cookie sudah di-set. Kemungkinan: cookie expired/invalid, "
                        "atau format cookie salah. Cek raw_search_*_%s.html manual, cari "
                        "\"is_logged_out\" untuk konfirmasi." % suffix
                    )
                elif '"is_logged_out":false' in html:
                    logger.info(
                        "[diagnostik] Threads menganggap session ini LOGGED-IN. "
                        "Cookie valid & terpakai. Kalau hasil tetap sedikit, "
                        "kemungkinan itu memang batas volume/algoritma search, bukan soal auth."
                    )
                else:
                    logger.info(
                        "[diagnostik] Tidak ketemu flag is_logged_out di HTML "
                        "(mungkin field lain / struktur berbeda kali ini)."
                    )
        except Exception as e:
            logger.warning(f"Failed to write raw dump: {e}")

    # -----------------------------------------------------------------
    # Playwright fallback (sama pola dengan `_collect_posts_with_playwright` asli)
    # -----------------------------------------------------------------

    def _collect_with_playwright(self, url: str, target_count: int) -> List[Dict[str, Any]]:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise RuntimeError(
                "Playwright dibutuhkan untuk fallback online mode. Install: "
                "pip install playwright; lalu: playwright install chromium"
            ) from e

        posts_by_id: Dict[str, Dict[str, Any]] = {}
        json_payloads: List[Any] = []

        def ingest_payload(payload: Any):
            try:
                for obj in self._find_post_like_objects(payload):
                    pid = obj.get("id") or obj.get("pk") or obj.get("code")
                    if pid is None:
                        continue
                    key = str(pid)
                    if key not in posts_by_id or self._is_fuller(obj, posts_by_id[key]):
                        posts_by_id[key] = self._ensure_item_url(obj, fallback_url=url)
            except Exception:
                return

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.playwright_headless)
            context = browser.new_context(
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
                    if not name:
                        continue
                    # BUGFIX: sebelumnya domain di-hardcode ".threads.net" saja.
                    # Kalau cookie diambil dari threads.com atau base_url disetel
                    # ke domain lain, cookie tidak pernah ke-attach ke browser
                    # Playwright -> Threads tetap anggap logged-out walau cookie
                    # "sudah di-set" di level HTTP header. Sekarang dipasang ke
                    # KEDUA domain sekaligus supaya tidak bergantung sumbernya.
                    for dom in (".threads.net", ".threads.com"):
                        cookies.append({"name": name, "value": value, "domain": dom, "path": "/"})
                if cookies:
                    context.add_cookies(cookies)
                    logger.info(
                        f"[cookie] {len(cookies) // 2} cookie dipasang ke browser Playwright "
                        f"(domain .threads.net & .threads.com)."
                    )
                else:
                    logger.warning("[cookie] Cookie header ada tapi gagal di-parse jadi pasangan name=value.")

            page = context.new_page()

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
                    ingest_payload(payload)
                except Exception:
                    return

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            page.wait_for_timeout(self.page_settle_ms)

            last_count = len(posts_by_id)
            stagnant_loops = 0
            for _ in range(self.max_scrolls):
                if len(posts_by_id) >= target_count:
                    break
                try:
                    page.mouse.wheel(0, 1600)
                except Exception:
                    pass
                page.wait_for_timeout(self.scroll_pause_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass

                current = len(posts_by_id)
                if current <= last_count:
                    stagnant_loops += 1
                else:
                    stagnant_loops = 0
                    last_count = current
                if stagnant_loops >= self.stagnant_scrolls:
                    break

            html = page.content()
            context.close()
            browser.close()

        self._last_payloads = json_payloads
        self._last_html = html

        items: List[Dict[str, Any]] = list(posts_by_id.values())
        html_items, _ = self._extract_items_and_payloads_from_html(html, fallback_url=url)
        if html_items:
            items.extend(html_items)
        if json_payloads:
            items.extend(self._extract_items_from_json_payloads(json_payloads, fallback_url=url))

        return self._merge_unique_by_id(items, fallback_url=url)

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