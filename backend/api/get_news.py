import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus
import json
import trafilatura
from playwright.sync_api import sync_playwright
import re

import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup

import re
from playwright.sync_api import Page, Frame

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


def _wait_for_human_solve(page: Page, timeout_sec: int = 120) -> None:
    """Pause while user solves CAPTCHA in the visible browser window."""
    print("\n[CAPTCHA detected] Solve the challenge in the opened browser window.")
    print(f"Waiting up to {timeout_sec}s for the page to clear (or press Enter here once done)...")
    try:
        # Poll until challenge clears or timeout expires
        elapsed = 0
        step = 2
        while elapsed < timeout_sec:
            page.wait_for_timeout(step * 1000)
            elapsed += step
            if not _looks_like_captcha(page):
                page.wait_for_timeout(1500)
                return
    except Exception:
        pass


def _click_consent_in_scope(scope: Page | Frame) -> bool:
    """Try clicking an accept/allow button inside a Page or Frame. Returns True if clicked."""
    # 1. Exact/common button labels first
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
        "robot",
    ]
    for phrase in priority_phrases:
        try:
            loc = scope.get_by_role("button", name=re.compile(rf"^{re.escape(phrase)}$", re.I)).first
            if loc.is_visible(timeout=500):
                loc.click(timeout=1500)
                return True
        except Exception:
            continue

    # 2. Scan visible buttons/links matching accept/allow without avoid words
    for role in ("button", "link"):
        try:
            candidates = scope.get_by_role(role)
            count = candidates.count()
            for i in range(min(count, 25)):  # cap scan for speed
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


def handle_cookie_wall(page: Page) -> bool:
    """
    Check if page text suggests a cookie/consent prompt; if so, attempt to click
    an accept/allow control on the main page or embedded frames.
    """
    try:
        body_text = (page.locator("body").inner_text(timeout=1500) or "")
    except Exception:
        body_text = ""

    # Only spend time scanning buttons if consent/cookie wording appears on the page
    if not BANNER_SIGNAL_WORDS.search(body_text):
        return False

    # Try main page first
    if _click_consent_in_scope(page):
        page.wait_for_timeout(1000)
        return True

    # Consent walls (like Sourcepoint / Quantcast / OneTrust) often live inside an <iframe>
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        if _click_consent_in_scope(frame):
            page.wait_for_timeout(1000)
            return True

    return False


def search_google_news(query: str, days_back: int = 7, max_results: int = 8) -> str:
    """Search Google News RSS and return recent headlines + summaries."""
    encoded_q = quote_plus(f"{query} when:{days_back}d")
    rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"

    feed = feedparser.parse(rss_url)
    items = []

    for entry in feed.entries:
        pub_raw = entry.get("published", "")
        try:
            pub_dt = parsedate_to_datetime(pub_raw)
        except Exception:
            pub_dt = datetime.min.replace(tzinfo=timezone.utc)

        summary_html = entry.get("summary", "")
        summary_text = BeautifulSoup(summary_html, "html.parser").get_text(" ", strip=True)
        source = entry.get("source", {}).get("title", "")

        items.append({
            "title": entry.get("title", ""),
            "source": source,
            "published": pub_dt.strftime("%Y-%m-%d %H:%M UTC") if pub_dt.year > 1 else pub_raw,
            "timestamp": pub_dt.timestamp(),
            "summary": summary_text[:400],
            "url": entry.get("link", ""),
        })

    items.sort(key=lambda x: x["timestamp"], reverse=True)
    for item in items:
        item.pop("timestamp", None)

    return json.dumps({"query": query, "articles": items[:max_results]}, indent=2)

def _accept_consent_if_present(page) -> None:
    """Click common consent/accept buttons if a banner or consent page appears."""
    labels = [
        "Accept all",
        "I agree",
        "Agree",
        "Accept cookies",
        "Allow all",
        "Akkoord",
        "Alles accepteren",
    ]
    for label in labels:
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=800):
                btn.click(timeout=1500)
                page.wait_for_timeout(1000)
                return
        except Exception:
            continue
def fetch_article_text(url: str, max_chars: int = 3500, allow_manual_captcha: bool = True) -> str:
    """
    Fetch article text using Playwright. If a CAPTCHA appears and allow_manual_captcha is True,
    reopen in a visible browser window so you can complete it manually.
    """
    ua = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            context = browser.new_context(user_agent=ua, locale="en-US")
            page = context.new_page()
            page.set_default_timeout(15000)
            _accept_consent_if_present(page)
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            _accept_consent_if_present(page)
            if _looks_like_captcha(page):
                current_url = page.url
                browser.close()

                if not allow_manual_captcha:
                    return json.dumps({
                        "url": current_url,
                        "error": "Blocked by CAPTCHA (manual solve disabled).",
                    })

                # Relaunch visibly so you can click/solve in the window
                visible_browser = p.chromium.launch(headless=False)
                visible_ctx = visible_browser.new_context(user_agent=ua, locale="en-US")
                visible_page = visible_ctx.new_page()
                visible_page.set_default_timeout(20000)
                visible_page.goto(current_url, wait_until="domcontentloaded")

                _wait_for_human_solve(visible_page, timeout_sec=120)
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
            return json.dumps({
                "url": final_url,
                "error": "Page loaded, but no article text could be extracted (paywall or empty body).",
            })

        return json.dumps({
            "url": final_url,
            "char_count": len(text),
            "content": text[:max_chars],
        }, indent=2)

    except Exception as exc:
        return json.dumps({"url": url, "error": f"Browser fetch failed: {exc}"})


def search_news(query: str, days_back: int = 7, max_results: int = 8) -> str:
    """Find news articles for a query, fetch their text, and return a JSON summary."""

    result = search_google_news(query, days_back=days_back, max_results=max_results)
    name =[]
    scored = []

    for article in json.loads(result)["articles"]:
        link = article.get("url", "")
        # link = "https://news.google.com/rss/articles/CBMitgFBVV95cUxOajRDYnpkT2kwWEdlR2REeG93cnBZdkdsYmo3dTFmaVp3enZYN3Jid0RYVWZwNXJvcE00OG5FNjdwd0MzQXpFV1gzeUxkdnhxTVNoaGVNRmpnRllMTGY4emNtNW9VYnc4RWZVX0I2WExQNy1Ha21aV0FNWWVUb0FacnFLM01rUWRudjBCdGJpbGxCVUx3dl9KMEtZb0pyYURCTG1iWW5xUmNpaDlnc0lsMVpldmV6QQ?oc=5&hl=en-US&gl=US&ceid=US:en"
        if link:
            text_result = fetch_article_text(link)
            jres = json.loads(text_result)
            new_name = jres.get("url")
            
            name = "/".join(new_name.split("/")[-2:])
            content = jres.get("content", "")
            excerpt = content[:2500] if content else ""
            if len(content) > 0:
                score = len(re.findall(r"\w+", excerpt.lower()))
                scored.append((score, name, excerpt))

                print(text_result)


    
    matches = [{"file": name, "relevance_hits": score, "excerpt": excerpt} for score, name, excerpt in scored]
    return json.dumps({"keywords": query, "matches": matches}, indent=2)

    
if __name__ == "__main__":
    query = "nvidia"

    link = 'https://news.google.com/rss/articles/CBMitgFBVV95cUxOajRDYnpkT2kwWEdlR2REeG93cnBZdkdsYmo3dTFmaVp3enZYN3Jid0RYVWZwNXJvcE00OG5FNjdwd0MzQXpFV1gzeUxkdnhxTVNoaGVNRmpnRllMTGY4emNtNW9VYnc4RWZVX0I2WExQNy1Ha21aV0FNWWVUb0FacnFLM01rUWRudjBCdGJpbGxCVUx3dl9KMEtZb0pyYURCTG1iWW5xUmNpaDlnc0lsMVpldmV6QQ?oc=5'
    text_result = fetch_article_text(link)
    result = search_news(query, days_back=7, max_results=5)
    
    print(result)