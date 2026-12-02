import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote_plus
from dotenv import load_dotenv
import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup
from playwright.sync_api import Frame, Page, sync_playwright

CAPTCHA_SIGNALS = re.compile(
    r"\b(captcha|unusual traffic|verify you are human|are you a robot|security check|access denied|not a robot)\b",
    re.IGNORECASE,
)
CAPTCHA_FRAMES = re.compile(
    r"(recaptcha|hcaptcha|challenges\.cloudflare\.com|turnstile|perimeterx|datadome)",
    re.IGNORECASE,
)
ACCEPT_WORDS = re.compile(
    r"\b(accept|allow|agree|akkoord|toestaan|accepteren)\b",
    re.IGNORECASE,
)
AVOID_WORDS = re.compile(
    r"\b(reject|decline|refuse|deny|manage|settings|preferences|options|weigeren|instellingen)\b",
    re.IGNORECASE,
)
BANNER_SIGNAL_WORDS = re.compile(
    r"\b(cookie|cookies|consent|privacy|gdpr|toestemming|cookies?)\b",
    re.IGNORECASE,
)
load_dotenv()

def clean_title_text(raw_title: str, source: str = "") -> str:
    """Normalize whitespace and strip trailing ' - Source' suffixes."""
    title = re.sub(r"\s+", " ", (raw_title or "").strip())
    if source:
        suffix = f" - {source.strip()}"
        if title.lower().endswith(suffix.lower()):
            title = title[: -len(suffix)].strip()
    else:
        title = re.sub(r"\s+-\s+[^-]{2,40}$", "", title).strip()
    return title


def _normalize_date(pub_date: str) -> str:
    raw = (pub_date or "").strip()
    if not raw:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    match = re.search(r"\d{4}-\d{2}-\d{2}", raw)
    if match:
        return match.group(0)
    return raw[:32]


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class ArticleStore:
    """Stores article text on disk and indexes metadata + URLs + cleaned titles + queries in SQLite."""

    def __init__(self, db_path: str = "./research_articles.db", articles_dir: str = "./articles_store"):
        self.db_path = db_path
        self.articles_dir = articles_dir
        os.makedirs(self.articles_dir, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    clean_title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    published_date TEXT NOT NULL DEFAULT '',
                    google_news_url TEXT NOT NULL DEFAULT '',
                    canonical_url TEXT NOT NULL DEFAULT '',
                    search_query TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL UNIQUE,
                    content_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                ) STRICT;

                CREATE TABLE IF NOT EXISTS query_cache_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    search_query TEXT NOT NULL,
                    queried_date TEXT NOT NULL,
                    results_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(provider, search_query, queried_date)
                ) STRICT;

                CREATE INDEX IF NOT EXISTS idx_articles_gnews_url ON articles(google_news_url);
                CREATE INDEX IF NOT EXISTS idx_articles_canonical_url ON articles(canonical_url);
                CREATE INDEX IF NOT EXISTS idx_articles_clean_title ON articles(clean_title);
                CREATE INDEX IF NOT EXISTS idx_articles_pub_date ON articles(published_date DESC);
                CREATE INDEX IF NOT EXISTS idx_articles_search_query ON articles(search_query);

                CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
                    clean_title,
                    source,
                    body,
                    article_id UNINDEXED
                );
                """
            )

            # Migrate existing DBs that predate `search_query`
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(articles)").fetchall()}
            if "search_query" not in cols:
                conn.execute("ALTER TABLE articles ADD COLUMN search_query TEXT NOT NULL DEFAULT ''")

    def has_queried_today(self, provider: str, search_query: str, day_str: Optional[str] = None) -> bool:
        """Check if a search_query was already run for `provider` on `day_str` (UTC YYYY-MM-DD)."""
        day = day_str or _today_utc()
        norm_q = re.sub(r"\s+", " ", (search_query or "").strip().lower())
        if not norm_q:
            return False

        with self._connect() as conn:
            logged = conn.execute(
                """
                SELECT 1 FROM query_cache_log
                WHERE provider = ? AND LOWER(search_query) = ? AND queried_date = ?
                LIMIT 1
                """,
                (provider, norm_q, day),
            ).fetchone()
            if logged:
                return True

            # Also check if articles with this search_query were saved/published today
            saved_today = conn.execute(
                """
                SELECT 1 FROM articles
                WHERE LOWER(search_query) = ?
                  AND (SUBSTR(created_at, 1, 10) = ? OR published_date = ?)
                LIMIT 1
                """,
                (norm_q, day, day),
            ).fetchone()
            return saved_today is not None

    def record_query_run(self, provider: str, search_query: str, results_count: int, day_str: Optional[str] = None) -> None:
        day = day_str or _today_utc()
        norm_q = re.sub(r"\s+", " ", (search_query or "").strip().lower())
        if not norm_q:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO query_cache_log (provider, search_query, queried_date, results_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, search_query, queried_date)
                DO UPDATE SET results_count = excluded.results_count
                """,
                (provider, norm_q, day, results_count),
            )

    def get_articles_for_query_today(
        self,
        search_query: str,
        day_str: Optional[str] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Retrieve articles matching `search_query` from today (by created_at or published_date)."""
        day = day_str or _today_utc()
        norm_q = re.sub(r"\s+", " ", (search_query or "").strip().lower())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM articles
                WHERE LOWER(search_query) = ?
                  AND (SUBSTR(created_at, 1, 10) = ? OR published_date = ?)
                ORDER BY published_date DESC, id DESC
                LIMIT ?
                """,
                (norm_q, day, day, limit),
            ).fetchall()

        out: list[dict[str, Any]] = []
        for row in rows:
            content = ""
            if os.path.exists(row["file_path"]):
                with open(row["file_path"], "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            out.append({
                "id": row["id"],
                "clean_title": row["clean_title"],
                "source": row["source"],
                "published_date": row["published_date"],
                "google_news_url": row["google_news_url"],
                "canonical_url": row["canonical_url"],
                "search_query": row["search_query"],
                "file_path": row["file_path"],
                "content": content,
            })
        return out

    def find_match(
        self,
        google_news_url: str = "",
        canonical_url: str = "",
        raw_title: str = "",
        source: str = "",
    ) -> Optional[dict[str, Any]]:
        """Look up an existing article by Google News URL, cleaned title, or canonical URL."""
        cleaned = clean_title_text(raw_title, source=source)

        with self._connect() as conn:
            row = None

            if google_news_url:
                row = conn.execute(
                    "SELECT * FROM articles WHERE google_news_url = ? ORDER BY id DESC LIMIT 1",
                    (google_news_url.strip(),),
                ).fetchone()

            if row is None and canonical_url:
                row = conn.execute(
                    "SELECT * FROM articles WHERE canonical_url = ? ORDER BY id DESC LIMIT 1",
                    (canonical_url.strip(),),
                ).fetchone()

            if row is None and cleaned:
                if source:
                    row = conn.execute(
                        """
                        SELECT * FROM articles
                        WHERE LOWER(clean_title) = LOWER(?) AND LOWER(source) = LOWER(?)
                        ORDER BY published_date DESC, id DESC LIMIT 1
                        """,
                        (cleaned, source.strip()),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT * FROM articles
                        WHERE LOWER(clean_title) = LOWER(?)
                        ORDER BY published_date DESC, id DESC LIMIT 1
                        """,
                        (cleaned,),
                    ).fetchone()

            if row is None:
                return None

            content = ""
            if os.path.exists(row["file_path"]):
                with open(row["file_path"], "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()

            return {
                "id": row["id"],
                "clean_title": row["clean_title"],
                "source": row["source"],
                "published_date": row["published_date"],
                "google_news_url": row["google_news_url"],
                "canonical_url": row["canonical_url"],
                "search_query": row["search_query"],
                "file_path": row["file_path"],
                "content": content,
            }

    def save_article(
        self,
        raw_title: str,
        body: str,
        source: str = "",
        published_date: str = "",
        google_news_url: str = "",
        canonical_url: str = "",
        search_query: str = "",
    ) -> dict[str, Any]:
        """Save article text to disk and record metadata + FTS entry in SQLite."""
        cleaned = clean_title_text(raw_title, source=source) or "untitled_article"
        norm_date = _normalize_date(published_date)
        clean_body = re.sub(r"\n{3,}", "\n\n", (body or "").strip())
        norm_query = re.sub(r"\s+", " ", (search_query or "").strip())

        digest = hashlib.sha256(
            f"{cleaned.lower()}|{clean_body[:2000]}".encode("utf-8", errors="ignore")
        ).hexdigest()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM articles WHERE content_hash = ?",
                (digest,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE articles
                    SET google_news_url = CASE WHEN google_news_url = '' THEN ? ELSE google_news_url END,
                        canonical_url = CASE WHEN canonical_url = '' THEN ? ELSE canonical_url END,
                        search_query = CASE WHEN search_query = '' THEN ? ELSE search_query END
                    WHERE id = ?
                    """,
                    (google_news_url.strip(), canonical_url.strip(), norm_query, existing["id"]),
                )
                content = ""
                if os.path.exists(existing["file_path"]):
                    with open(existing["file_path"], "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                return {
                    "id": existing["id"],
                    "clean_title": existing["clean_title"],
                    "source": existing["source"],
                    "published_date": existing["published_date"],
                    "google_news_url": existing["google_news_url"] or google_news_url.strip(),
                    "canonical_url": existing["canonical_url"] or canonical_url.strip(),
                    "search_query": existing["search_query"] or norm_query,
                    "file_path": existing["file_path"],
                    "content": content,
                    "from_cache": True,
                }

            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", cleaned.lower()).strip("_")[:60] or "article"
            filename = f"{norm_date}_{slug}_{digest[:8]}.md"
            file_path = os.path.join(self.articles_dir, filename)

            doc_text = (
                f"# {cleaned}\n\n"
                f"- **Source:** {source or 'Unknown'}\n"
                f"- **Date:** {norm_date}\n"
                f"- **Query:** {norm_query or 'N/A'}\n"
                f"- **Google News URL:** {google_news_url or 'N/A'}\n"
                f"- **Canonical URL:** {canonical_url or 'N/A'}\n\n"
                f"---\n\n"
                f"{clean_body}\n"
            )
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(doc_text)

            created_at = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                """
                INSERT INTO articles (
                    clean_title, source, published_date, google_news_url,
                    canonical_url, search_query, file_path, content_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned,
                    source.strip(),
                    norm_date,
                    google_news_url.strip(),
                    canonical_url.strip(),
                    norm_query,
                    file_path,
                    digest,
                    created_at,
                ),
            )
            article_id = cur.lastrowid

            conn.execute(
                "INSERT INTO articles_fts (clean_title, source, body, article_id) VALUES (?, ?, ?, ?)",
                (cleaned, source.strip(), clean_body, article_id),
            )

        return {
            "id": article_id,
            "clean_title": cleaned,
            "source": source.strip(),
            "published_date": norm_date,
            "google_news_url": google_news_url.strip(),
            "canonical_url": canonical_url.strip(),
            "search_query": norm_query,
            "file_path": file_path,
            "content": doc_text,
            "from_cache": False,
        }


class GoogleNewsFetcher:
    """Searches Google News RSS, checks ArticleStore first, and extracts missing articles."""

    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def __init__(self, store: ArticleStore, allow_manual_captcha: bool = True, headless: bool = False):
        self.store = store
        self.allow_manual_captcha = allow_manual_captcha
        self.headless = headless

    def search_rss(self, query: str, days_back: int = 7, max_results: int = 8) -> list[dict[str, str]]:
        encoded_q = quote_plus(f"{query} when:{days_back}d")
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"

        feed = feedparser.parse(rss_url)
        items: list[tuple[float, dict[str, str]]] = []

        for entry in feed.entries:
            pub_raw = entry.get("published", "")
            try:
                pub_dt = parsedate_to_datetime(pub_raw)
            except Exception:
                pub_dt = datetime.min.replace(tzinfo=timezone.utc)

            summary_html = entry.get("summary", "")
            summary_text = BeautifulSoup(summary_html, "html.parser").get_text(" ", strip=True)
            source_obj = entry.get("source", {})
            source = source_obj.get("title", "") if isinstance(source_obj, dict) else ""
            raw_title = entry.get("title", "")

            items.append((
                pub_dt.timestamp(),
                {
                    "raw_title": raw_title,
                    "clean_title": clean_title_text(raw_title, source=source),
                    "source": source,
                    "published": pub_dt.strftime("%Y-%m-%d %H:%M UTC") if pub_dt.year > 1 else pub_raw,
                    "summary": summary_text[:400],
                    "google_news_url": entry.get("link", ""),
                },
            ))

        items.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in items[:max_results]]

    @staticmethod
    def _looks_like_captcha(page: Page) -> bool:
        try:
            frame_urls = " ".join(f.url for f in page.frames if f.url)
            if CAPTCHA_FRAMES.search(frame_urls):
                return True
        except Exception:
            pass

        try:
            body_text = (page.locator("body").inner_text(timeout=1500) or "")[:4000]
            if CAPTCHA_SIGNALS.search(body_text):
                return True
        except Exception:
            pass

        return False

    def _wait_for_human_solve(self, page: Page, timeout_sec: int = 120) -> None:
        print("\n[CAPTCHA detected] Solve the challenge in the opened browser window.")
        print(f"Waiting up to {timeout_sec}s for the page to clear...")
        elapsed = 0
        step = 2
        while elapsed < timeout_sec:
            try:
                page.wait_for_timeout(step * 1000)
                elapsed += step
                if not self._looks_like_captcha(page):
                    page.wait_for_timeout(1500)
                    return
            except Exception:
                break

    @staticmethod
    def _click_consent_in_scope(scope: Page | Frame) -> bool:
        priority_phrases = [
            "Accept all",
            "Allow all",
            "Allow cookies",
            "Accept cookies",
            "I agree",
            "Agree and proceed",
            "Continue",
            "Alles accepteren",
            "Alles toestaan",
            "Akkoord",
        ]
        for phrase in priority_phrases:
            try:
                loc = scope.get_by_role("button", name=re.compile(rf"^{re.escape(phrase)}$", re.I)).first
                if loc.is_visible(timeout=500):
                    loc.click(timeout=1500)
                    return True
            except Exception:
                continue

        for role in ("button", "link"):
            try:
                candidates = scope.get_by_role(role)
                count = candidates.count()
                for i in range(min(count, 25)):
                    el = candidates.nth(i)
                    try:
                        if not el.is_visible(timeout=250):
                            continue
                        label = (el.inner_text(timeout=250) or "").strip()
                        if not label or len(label) > 60:
                            continue
                        if ACCEPT_WORDS.search(label) and not AVOID_WORDS.search(label):
                            el.click(timeout=1500)
                            return True
                    except Exception:
                        continue
            except Exception:
                continue

        return False

    def handle_cookie_wall(self, page: Page) -> bool:
        try:
            body_text = (page.locator("body").inner_text(timeout=1500) or "")
        except Exception:
            body_text = ""

        if not BANNER_SIGNAL_WORDS.search(body_text):
            return False

        if self._click_consent_in_scope(page):
            page.wait_for_timeout(1000)
            return True

        for frame in page.frames:
            if frame == page.main_frame:
                continue
            if self._click_consent_in_scope(frame):
                page.wait_for_timeout(1000)
                return True

        return False

    def fetch_page_text(self, url: str) -> dict[str, Any]:
        """Load a URL in Playwright, handle cookies/CAPTCHA, and extract text with trafilatura."""
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=self.headless)
                context = browser.new_context(user_agent=self.USER_AGENT, locale="en-US")
                page = context.new_page()
                page.set_default_timeout(15000)

                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
                self.handle_cookie_wall(page)

                page.wait_for_timeout(2000)
                self.handle_cookie_wall(page)

                if self._looks_like_captcha(page):
                    current_url = page.url
                    browser.close()

                    if not self.allow_manual_captcha:
                        return {
                            "url": current_url,
                            "error": "Blocked by CAPTCHA (manual solve disabled).",
                        }

                    visible_browser = p.chromium.launch(headless=False)
                    visible_ctx = visible_browser.new_context(user_agent=self.USER_AGENT, locale="en-US")
                    visible_page = visible_ctx.new_page()
                    visible_page.set_default_timeout(20000)
                    visible_page.goto(current_url, wait_until="domcontentloaded")
                    self._wait_for_human_solve(visible_page, timeout_sec=120)
                    final_url = visible_page.url
                    html = visible_page.content()
                    visible_browser.close()
                else:
                    final_url = page.url
                    html = page.content()
                    browser.close()

            text = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=False,
                favor_precision=True,
            )
            if not text:
                return {
                    "url": final_url,
                    "error": "Page loaded, but no article text could be extracted.",
                }

            return {"url": final_url, "text": text}
        except Exception as exc:
            return {"url": url, "error": f"Browser fetch failed: {exc}"}

    def search_and_collect(
        self,
        query: str,
        days_back: int = 7,
        max_results: int = 8,
        max_chars: int = 2500,
    ) -> str:
        """Search Google News, check SQLite first, fetch missing articles, and save new ones."""
        candidates = self.search_rss(query=query, days_back=days_back, max_results=max_results)
        matches = []

        for item in candidates:
            gnews_url = item["google_news_url"]
            raw_title = item["raw_title"]
            source = item["source"]
            published = item["published"]

            cached = self.store.find_match(
                google_news_url=gnews_url,
                raw_title=raw_title,
                source=source,
            )
            if cached:
                excerpt = cached["content"][:max_chars]
                matches.append({
                    "file": cached["file_path"],
                    "title": cached["clean_title"],
                    "source": cached["source"],
                    "published": cached["published_date"],
                    "from_cache": True,
                    "relevance_hits": len(re.findall(r"\w+", excerpt.lower())),
                    "excerpt": excerpt,
                })
                continue

            if not gnews_url:
                continue

            fetched = self.fetch_page_text(gnews_url)
            final_url = fetched.get("url") or gnews_url
            content = fetched.get("text", "")

            if not content:
                continue

            saved = self.store.save_article(
                raw_title=raw_title,
                body=content,
                source=source,
                published_date=published,
                google_news_url=gnews_url,
                canonical_url=final_url,
                search_query=query,
            )

            excerpt = saved["content"][:max_chars]
            matches.append({
                "file": saved["file_path"],
                "title": saved["clean_title"],
                "source": saved["source"],
                "published": saved["published_date"],
                "from_cache": False,
                "relevance_hits": len(re.findall(r"\w+", excerpt.lower())),
                "excerpt": excerpt,
            })

        return json.dumps({"keywords": query, "matches": matches}, indent=2)


class NewsApiFetcher:
    """
    Fetches articles from NewsAPI.org (/v2/everything) with daily per-query caching in ArticleStore.
    Skips calling the API if `query` was already queried today (UTC).
    """

    ENDPOINT = "https://newsapi.org/v2/everything"

    def __init__(
        self,
        store: ArticleStore,
        api_key: Optional[str] = None,
        language: str = "en",
        sort_by: str = "publishedAt",
    ):
        self.store = store
        self.api_key = (api_key or os.environ.get("NEWSAPI_API_KEY") or "").strip()
        self.language = language
        self.sort_by = sort_by

    def _request_articles(self, query: str, max_results: int = 10) -> list[dict[str, Any]]:
        if not self.api_key:
            raise ValueError("Missing NEWSAPI_API_KEY environment variable or api_key argument.")

        params = {
            "q": query,
            "language": self.language,
            "sortBy": self.sort_by,
            "pageSize": min(max(max_results, 1), 100),
            "apiKey": self.api_key,
        }
        resp = requests.get(self.ENDPOINT, params=params, timeout=15)
        resp.raise_for_status()
        payload = resp.json()

        if payload.get("status") != "ok":
            raise RuntimeError(f"NewsAPI error: {payload.get('message', 'unknown error')}")

        return payload.get("articles", [])

    def search_and_collect(
        self,
        query: str,
        max_results: int = 10,
        max_chars: int = 2500,
    ) -> str:
        """
        Return today's cached articles for `query` if available; otherwise query NewsAPI.org,
        save new articles to ArticleStore with `search_query`, and return JSON.
        """
        today = _today_utc()

        if self.store.has_queried_today(provider="newsapi", search_query=query, day_str=today):
            cached_rows = self.store.get_articles_for_query_today(
                search_query=query,
                day_str=today,
                limit=max_results,
            )
            matches = []
            for row in cached_rows:
                excerpt = row["content"][:max_chars]
                matches.append({
                    "file": row["file_path"],
                    "title": row["clean_title"],
                    "source": row["source"],
                    "published": row["published_date"],
                    "url": row["canonical_url"],
                    "from_cache": True,
                    "relevance_hits": len(re.findall(r"\w+", excerpt.lower())),
                    "excerpt": excerpt,
                })
            return json.dumps(
                {
                    "provider": "newsapi",
                    "keywords": query,
                    "cache_hit_today": True,
                    "matches": matches,
                },
                indent=2,
            )

        raw_articles = self._request_articles(query=query, max_results=max_results)
        self.store.record_query_run(
            provider="newsapi",
            search_query=query,
            results_count=len(raw_articles),
            day_str=today,
        )

        matches = []
        for art in raw_articles[:max_results]:
            raw_title = (art.get("title") or "").strip()
            if not raw_title or raw_title == "[Removed]":
                continue

            source_obj = art.get("source") or {}
            source_name = (source_obj.get("name") or "").strip() if isinstance(source_obj, dict) else ""
            published_at = (art.get("publishedAt") or "").strip()
            url = (art.get("url") or "").strip()
            description = (art.get("description") or "").strip()
            content_snip = (art.get("content") or "").strip()

            # Combine description + truncated content cleanly
            body_parts = [p for p in [description] if p]
            body = "\n\n".join(body_parts)
            if not body:
                continue

            existing = self.store.find_match(
                canonical_url=url,
                raw_title=raw_title,
                source=source_name,
            )
            if existing:
                excerpt = existing["content"][:max_chars]
                matches.append({
                    "file": existing["file_path"],
                    "title": existing["clean_title"],
                    "source": existing["source"],
                    "published": existing["published_date"],
                    "url": existing["canonical_url"] or url,
                    "from_cache": True,
                    "relevance_hits": len(re.findall(r"\w+", excerpt.lower())),
                    "excerpt": excerpt,
                })
                continue

            saved = self.store.save_article(
                raw_title=raw_title,
                body=body,
                source=source_name,
                published_date=published_at,
                canonical_url=url,
                search_query=query,
            )
            excerpt = saved["content"][:max_chars]
            matches.append({
                "file": saved["file_path"],
                "title": saved["clean_title"],
                "source": saved["source"],
                "published": saved["published_date"],
                "url": saved["canonical_url"] or url,
                "from_cache": False,
                "relevance_hits": len(re.findall(r"\w+", excerpt.lower())),
                "excerpt": excerpt,
            })

        return json.dumps(
            {
                "provider": "newsapi",
                "keywords": query,
                "cache_hit_today": False,
                "matches": matches,
            },
            indent=2,
        )

def scrape_news(query: str):
    store = ArticleStore(db_path="./research_articles.db", articles_dir="./articles_store")

    # 1. NewsAPI with daily per-query cache (skips API call on repeated runs today)
    newsapi = NewsApiFetcher(store=store)
    api_results = newsapi.search_and_collect(query=query, max_results=5)
    

    gnews = GoogleNewsFetcher(store=store, allow_manual_captcha=True, headless=False)
    # 2. Google News RSS + Playwright fallback
    gnews_results = gnews.search_and_collect(query=query, days_back=7, max_results=5)

    return json.dumps(api_results + gnews_results, indent=2)

if __name__ == "__main__":
    store = ArticleStore(db_path="./research_articles.db", articles_dir="./articles_store")

    # 1. NewsAPI with daily per-query cache (skips API call on repeated runs today)
    newsapi = NewsApiFetcher(store=store)
    results= newsapi.search_and_collect(query="nvidia stock", max_results=5)
    print(results)

    # 2. Google News RSS + Playwright fallback
    gnews = GoogleNewsFetcher(store=store, allow_manual_captcha=True, headless=False)
    print(gnews.search_and_collect(query="nvidia", days_back=7, max_results=5))