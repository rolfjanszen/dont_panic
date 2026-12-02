import glob
import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from xxlimited import new
import json
import feedparser

import pandas as pd
import requests
import ollama
import yfinance as yf
from bs4 import BeautifulSoup

# from get_news import search_google_news, fetch_article_text
# from research_store_news import scrape_news
from .ticker_db import TickerDB
# from get_news import search_news, fetch_article_text
from .research_store_news import scrape_news

ticker_db_inst = TickerDB()  # Initialize the TickerDB instance for use in research functions   

period_days = 180
start_dt = datetime.now() - timedelta(days=period_days)
end_dt = datetime.now()

start = start_dt.strftime("%Y-%m-%d")
end = end_dt.strftime("%Y-%m-%d")

result = ticker_db_inst.get_ticker_range("NVDA", start, end)

MODEL = os.getenv("OLLAMA_MODEL", "qwen3.8:27b-mtp-q4_K_M")
BLOOMBERG_DIR = "./bloomberg_inbox"
OUTPUT_DIR = "./research_output"

# ---------------------------------------------------------------------------
# 1. Tools
# ---------------------------------------------------------------------------

def analyze_time_series(ticker: str, period_days: int = 180, interval: str = "1d") -> str:
    """Fetch OHLCV data and compute deterministic statistics & technical signals."""
    # try:
    #start are dates yyyy-mm-dd, end are dates yyyy-mm-dd
    # 
    start_dt = datetime.now() - timedelta(days=period_days)
    end_dt = datetime.now()

    start = start_dt.strftime("%Y-%m-%d")
    end = end_dt.strftime("%Y-%m-%d")

    result = ticker_db_inst.get_ticker_range(ticker, start, end)
    close = [x["close"] for x in result if x is not None]
    # df = yf.download(ticker.upper(), period="60m", interval=interval, progress=False, auto_adjust=True)
    # if df is None or df.empty:
    #     return json.dumps({"error": f"No price data found for {ticker}"})

    # if isinstance(df.columns, pd.MultiIndex):
    #     df.columns = df.columns.get_level_values(0)

    # close = df["Close"].dropna()
    if len(close) < 20:
        return json.dumps({"error": f"Insufficient data points ({len(close)}) for {ticker}"})
    close = pd.Series(close, index=pd.date_range(start=start, periods=len(close), freq='D'))
    daily_ret = close.pct_change().dropna()
    #drop lower than 0.000001 to remove weekends
    daily_ret = daily_ret[daily_ret.abs() > 0.0001]
    total_return_pct = float((close.iloc[-1] / close.iloc[0] - 1.0) * 100)
    ann_vol_pct = float(daily_ret.std() * (252 ** 0.5) * 100)

    rolling_max = close.cummax()
    drawdown = (close - rolling_max) / rolling_max
    max_drawdown_pct = float(drawdown.min() * 100)
    current_drawdown_pct = float(drawdown.iloc[-1] * 100)

    sma_20 = float(close.rolling(20).mean().iloc[-1])
    sma_50 = float(close.rolling(50).mean().iloc[-1]) if len(close) >= 50 else None

    # 14-period RSI
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, pd.NA)
    rsi_14_series = 100 - (100 / (1 + rs))
    rsi_14 = float(rsi_14_series.iloc[-1]) if pd.notna(rsi_14_series.iloc[-1]) else None
    df = pd.DataFrame(result)
    recent_tail = (
        df[["open", "high", "low", "close", "volume"]]
        .tail(5)
        .round(2)
        .reset_index()
    )
    recent_tail.iloc[:, 0] = recent_tail.iloc[:, 0].astype(str)
    period = f"{period_days} days" if period_days < 365 else f"{period_days // 365} year(s)"   
    summary = {
        "ticker": ticker.upper(),
        "period": period,
        "interval": interval,
        "start_date": str(close.index[0].date()),
        "end_date": str(close.index[-1].date()),
        "latest_close": round(float(close.iloc[-1]), 2),
        "total_return_pct": round(total_return_pct, 2),
        "annualized_volatility_pct": round(ann_vol_pct, 2),
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "current_drawdown_from_peak_pct": round(current_drawdown_pct, 2),
        "sma_20": round(sma_20, 2),
        "sma_50": round(sma_50, 2) if sma_50 is not None else None,
        "price_vs_sma20": "above" if close.iloc[-1] > sma_20 else "below",
        "price_vs_sma50": (
            ("above" if close.iloc[-1] > sma_50 else "below") if sma_50 is not None else "n/a"
        ),
        "rsi_14": round(rsi_14, 1) if rsi_14 is not None else None,
        "last_5_bars": recent_tail.to_dict(orient="records"),
    }
    return json.dumps(summary, indent=2)
    # except Exception as exc:
    #     return json.dumps({"error": f"Time series error for {ticker}: {exc}"})

TOOLS: list[Callable[..., str]] = [
    analyze_time_series,
    scrape_news,
]
TOOL_MAP: dict[str, Callable[..., str]] = {fn.__name__: fn for fn in TOOLS}


# ---------------------------------------------------------------------------
# 2. Agent Loop (Plan -> Gather -> Follow-up -> Report)
# ---------------------------------------------------------------------------

def run_tool_loop(messages: list[dict[str, Any]], max_steps: int = 6) -> list[dict[str, Any]]:
    """Execute Ollama chat with tool calling until the model finishes or max_steps is reached."""
    for _ in range(max_steps):
        resp = ollama.chat(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            options={"temperature": 0.2, "num_ctx": 16384},
        )
        msg = resp.message
        print(f"\n[assistant] {msg.content}\n")
        messages.append(msg.model_dump() if hasattr(msg, "model_dump") else dict(msg))

        tool_calls = getattr(msg, "tool_calls", None) or []
        if not tool_calls:
            break

        for call in tool_calls:
            fn_name = call.function.name
            raw_args = call.function.arguments
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")

            handler = TOOL_MAP.get(fn_name)
            if handler is None:
                tool_output = json.dumps({"error": f"Unknown tool: {fn_name}"})
            else:
                print(f"  [tool] {fn_name}({args})")
                tool_output = handler(**args)

            messages.append({
                "role": "tool",
                "tool_name": fn_name,
                "content": tool_output,
            })

    return messages


def deep_research(topic: str) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    system_prompt = (
        f"You are an equity research analyst running locally on {today}. "
        "Ground every factual claim in tool outputs. Never invent numbers, prices, or quotes. "
        "Clearly separate quantitative price metrics, retail Reddit sentiment (with bias/noise caveats), "
        "and subscriber Bloomberg notes (if available). State clearly if a data source has gaps."
    )

    # Pass 1: Initial research plan & data gathering
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Research topic: {topic}\n\n"
                "Step 1: Briefly outline 2-3 focused angles to investigate.\n"
                "Step 2: Call your tools to gather price/time-series metrics, r/stocks sentiment, "
                "and any relevant local Bloomberg notes."
            ),
        },
    ]
    messages = run_tool_loop(messages, max_steps=6)

    # Pass 2: Gap check & targeted follow-up before final report
    messages.append({
        "role": "user",
        "content": (
            "Review what you gathered against the research topic. If any key ticker time-series, "
            "Reddit angle, or Bloomberg note keyword is still missing, call tools now; otherwise "
            "write a structured markdown research memo with:\n"
            "1. Executive Summary\n"
            "2. Time-Series & Technical Snapshot\n"
            "3. r/stocks Sentiment & Key Themes\n"
            "4. Bloomberg Notes & Catalysts\n"
            "5. Risks, Contradictions & Data Gaps"
        ),
    })
    messages = run_tool_loop(messages, max_steps=4)

    final_content = ""
    for m in reversed(messages):
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if role == "assistant" and content:
            final_content = content
            break

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", topic.strip().lower())[:50]
    out_path = os.path.join(OUTPUT_DIR, f"{today}_{slug}.md")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(final_content)
    print(f"\nSaved report to {out_path}")
    return final_content


import json
import os
import re
from datetime import datetime
from typing import Any, Generator


def deep_research_stream(topic: str) -> Generator[dict[str, Any], None, None]:
    today = datetime.now().strftime("%Y-%m-%d")
    system_prompt = (
        f"You are an equity research analyst running locally on {today}. "
        "Ground every factual claim in tool outputs. Never invent numbers, prices, or quotes. "
        "Clearly separate quantitative price metrics, retail/news sentiment (with bias/noise caveats), "
        "and subscriber Bloomberg notes (if available). State clearly if a data source has gaps."
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Research topic: {topic}\n\n"
                "Step 1: Briefly outline 2-3 focused angles to investigate.\n"
                "Step 2: Call your tools to gather price/time-series metrics, recent news/sentiment, "
                "and any relevant local Bloomberg notes."
            ),
        },
    ]

    yield {"type": "status", "message": f"Starting research on '{topic}' ({today})..."}

    # Pass 1: Initial research plan & data gathering
    # Adapt run_tool_loop if it can yield step/message events; here we show both step updates & message snapshots
    messages = run_tool_loop(messages, max_steps=6)
    latest_msg_pass1 = _latest_assistant_or_log(messages)
    if latest_msg_pass1:
        yield {"type": "message", "pass": 1, "content": latest_msg_pass1}

    # Pass 2: Gap check & targeted follow-up before final report
    yield {"type": "status", "message": "Checking data gaps and drafting final research memo..."}
    messages.append({
        "role": "user",
        "content": (
            "Review what you gathered against the research topic. If any key ticker time-series, "
            "news angle, or Bloomberg note keyword is still missing, call tools now; otherwise "
            "write a structured markdown research memo with:\n"
            "1. Executive Summary\n"
            "2. Time-Series & Technical Snapshot\n"
            "3. News & Sentiment Themes\n"
            "4. Bloomberg Notes & Catalysts\n"
            "5. Risks, Contradictions & Data Gaps"
        ),
    })
    messages = run_tool_loop(messages, max_steps=4)

    final_content = ""
    for m in reversed(messages):
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if role == "assistant" and content:
            final_content = content
            break

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", topic.strip().lower())[:50]
    out_path = os.path.join(OUTPUT_DIR, f"{today}_{slug}.md")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(final_content)

    yield {"type": "message", "pass": 2, "content": final_content}
    yield {"type": "done", "saved_to": out_path, "report": final_content}


def _latest_assistant_or_log(messages: list[dict[str, Any]]) -> str:
    parts = []
    for m in messages:
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", "")
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if role in ("assistant", "tool") and content:
            parts.append(f"[{role}] {content}")
    return "\n\n".join(parts)

if __name__ == "__main__":

    stream = deep_research_stream("What is going on in the world")
    print("\nStreaming research output:\n")
    for event in stream:
        if event["type"] == "status":
            print(f"[STATUS] {event['message']}")
        elif event["type"] == "message":
            print(f"\n[PASS {event['pass']}] {event['content']}\n")
        elif event["type"] == "done":
            print(f"\n[COMPLETED] Report saved to: {event['saved_to']}\n")

# def search_reddit_stocks(query: str, subreddit: str = "stocks", limit: int = 8) -> str:
#     """Search a stock subreddit via public JSON API and return posts + top comments."""
#     headers = {"User-Agent": "LocalStockResearchAgent/0.1 (research script)"}
#     url = f"https://www.old.reddit.com/r/{subreddit}/search.json"
#     params = {"q": query, "restrict_sr": "on", "sort": "new", "limit": min(max(limit, 1), 15)}

#     try:
#         resp = requests.get(url, headers=headers, params=params)
#         resp.raise_for_status()
#         children = resp.json().get("data", {}).get("children", [])
#     except Exception as exc:
#         return json.dumps({"error": f"Reddit search failed: {exc}"})

#     posts = []
#     for item in children[:limit]:
#         d = item.get("data", {})
#         post_id = d.get("id")
#         permalink = d.get("permalink", "")
#         top_comments = []

#         if post_id and permalink:
#             try:
#                 c_resp = requests.get(
#                     f"https://www.reddit.com{permalink}.json",
#                     headers=headers,
#                     params={"limit": 5, "sort": "top"},
#                     timeout=10,
#                 )
#                 if c_resp.ok:
#                     c_data = c_resp.json()
#                     if len(c_data) > 1:
#                         for c in c_data[1].get("data", {}).get("children", [])[:4]:
#                             body = (c.get("data", {}).get("body") or "").strip()
#                             if body and body != "[deleted]":
#                                 top_comments.append(body[:350])
#             except Exception:
#                 pass

#         posts.append({
#             "title": d.get("title", ""),
#             "score": d.get("score", 0),
#             "num_comments": d.get("num_comments", 0),
#             "created_utc": datetime.fromtimestamp(d.get("created_utc", 0)).strftime("%Y-%m-%d")
#             if d.get("created_utc")
#             else "",
#             "selftext": (d.get("selftext") or "")[:500],
#             "top_comments": top_comments,
#         })

#     return json.dumps({"subreddit": f"r/{subreddit}", "query": query, "posts": posts}, indent=2)

# def get_news_articles(query: str, days_back: int = 7, max_results: int = 5) -> str:
#     """Search Google News RSS and return recent headlines + summaries."""
#     result = search_google_news(query, days_back=7, max_results=5)
#     print(result)
#     scored = []
#     name = []
#     max_files = max_results
#     for article in json.loads(result)["articles"]:
#         link = article.get("url", "")

#         if link:
#             text_result = fetch_article_text(link)
#             jres = json.loads(text_result)
#             new_name = jres.get("url")
            
#             name.append(new_name.split("/")[-1])
#             content = jres.get("content", "")
#             excerpt = content[:2500] if content else ""
#             score = len(re.findall(r"\w+", excerpt.lower()))
#             scored.append((score, new_name, excerpt))

#             print(text_result)


    
#     matches = [{"file": name, "relevance_hits": score, "excerpt": excerpt} for score, name, excerpt in scored[:max_files]]
#     return json.dumps({"keywords": query, "matches": matches}, indent=2)

# def read_bloomberg_notes(keywords: str, max_files: int = 5) -> str:
#     """Search local ./bloomberg_inbox (.txt, .md, .html) files for saved/exported Bloomberg items."""
#     os.makedirs(BLOOMBERG_DIR, exist_ok=True)
#     patterns = [f"{BLOOMBERG_DIR}/*.txt", f"{BLOOMBERG_DIR}/*.md", f"{BLOOMBERG_DIR}/*.html"]
#     files = []
#     for pat in patterns:
#         files.extend(glob.glob(pat))

#     if not files:
#         return json.dumps({
#             "matches": [],
#             "note": f"No files found in {BLOOMBERG_DIR}. Save Bloomberg articles/RSS exports as .txt, .md, or .html there."
#         })

#     terms = [t.lower() for t in re.findall(r"\w+", keywords) if len(t) > 2]
#     scored = []

#     for path in sorted(files, key=os.path.getmtime, reverse=True):
#         try:
#             with open(path, "r", encoding="utf-8", errors="ignore") as f:
#                 raw = f.read()
#             if path.lower().endswith(".html"):
#                 text = BeautifulSoup(raw, "html.parser").get_text("\n", strip=True)
#             else:
#                 text = raw

#             lower_text = text.lower()
#             score = sum(lower_text.count(term) for term in terms) if terms else 1
#             if score > 0 or not terms:
#                 scored.append((score, os.path.basename(path), text[:2500]))
#         except Exception:
#             continue

#     scored.sort(key=lambda x: x[0], reverse=True)
#     matches = [{"file": name, "relevance_hits": score, "excerpt": excerpt} for score, name, excerpt in scored[:max_files]]
#     return json.dumps({"keywords": keywords, "matches": matches}, indent=2)
