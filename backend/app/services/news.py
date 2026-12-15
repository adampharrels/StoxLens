import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services.market_data import ALPHAVANTAGE_URL, MarketDataError, RateLimitError, provider_request_error

NEWS_CACHE_TTL = timedelta(minutes=30)
NEWS_LOOKBACK = timedelta(hours=168)
_news_cache: dict[str, tuple[datetime, list["NewsArticle"]]] = {}


@dataclass
class NewsArticle:
    title: str
    url: str
    source: str
    published_at: datetime
    summary: str
    category: str
    impact: int


class NewsUnavailableError(RuntimeError):
    pass


class NewsProviderConfigError(MarketDataError):
    pass


KEYWORD_RULES: list[tuple[str, int, tuple[str, ...]]] = [
    ("earnings", 4, ("earnings", "results", "quarterly", "profit", "revenue", "eps")),
    ("guidance", 4, ("guidance", "forecast", "outlook", "warns", "warning", "cuts forecast", "raises forecast")),
    ("regulatory", 4, ("regulator", "regulatory", "lawsuit", "probe", "investigation", "antitrust", "sec", "ban", "restriction")),
    ("m&a", 3, ("m&a", "acquisition", "merger", "takeover", "buyout", "deal", "stake")),
    ("analyst", 2, ("upgrade", "downgrade", "price target", "initiates", "rating")),
    ("capital return", 2, ("buyback", "repurchase", "dividend", "split")),
    ("management", 2, ("ceo", "cfo", "resigns", "steps down", "appointed", "layoffs", "job cuts")),
    ("product", 1, ("launch", "unveils", "announces", "partnership", "contract", "order")),
]


def fetch_ticker_news(
    ticker: str,
    *,
    limit: int = 5,
    lookback: timedelta = NEWS_LOOKBACK,
    raise_on_error: bool = False,
) -> list[NewsArticle]:
    key = ticker.upper()
    cache_key = f"{key}:{int(lookback.total_seconds())}"
    now = datetime.now(UTC)
    _prune_expired_cache(now)

    cached = _news_cache.get(cache_key)
    if cached and now - cached[0] < NEWS_CACHE_TTL:
        return cached[1][:limit]

    try:
        articles = _fetch_alphavantage_news(key, lookback=lookback)
    except RateLimitError:
        # Triage should still work without news, but the direct news endpoint can opt into visible errors.
        if raise_on_error:
            raise
        articles = []
    except MarketDataError as exc:
        # Keep Today resilient; callers that need diagnostics pass raise_on_error=True.
        if raise_on_error:
            if isinstance(exc, NewsProviderConfigError):
                raise NewsUnavailableError(str(exc)) from exc
            raise NewsUnavailableError("News provider is unavailable. Try again later.") from exc
        articles = []

    _news_cache[cache_key] = (now, articles)
    return articles[:limit]


def _prune_expired_cache(now: datetime) -> None:
    for cache_key, (cached_at, _) in list(_news_cache.items()):
        if now - cached_at >= NEWS_CACHE_TTL:
            _news_cache.pop(cache_key, None)


def classify_news(title: str, summary: str = "") -> tuple[str, int]:
    text = _normalise_news_text(f"{title} {summary}")
    for category, impact, keywords in KEYWORD_RULES:
        # Whole-token matching avoids false positives like "sec" inside "seconds".
        if any(_normalise_news_text(keyword) in text for keyword in keywords):
            return category, impact
    return "general", 0


def _normalise_news_text(value: str) -> str:
    text = "".join(ch if ch.isalnum() else " " for ch in value.lower())
    return f" {' '.join(text.split())} "


def _fetch_alphavantage_news(ticker: str, *, lookback: timedelta) -> list[NewsArticle]:
    api_key = os.getenv("ALPHAVANTAGE_API_KEY") or os.getenv("ALPHA_VANTAGE_API_KEY")
    if not api_key:
        raise NewsProviderConfigError("Set ALPHAVANTAGE_API_KEY to enable ticker news.")

    try:
        import requests

        response = requests.get(
            ALPHAVANTAGE_URL,
            params={
                "function": "NEWS_SENTIMENT",
                "tickers": ticker,
                "sort": "LATEST",
                "limit": "20",
                "apikey": api_key,
            },
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        raise MarketDataError(f"Could not fetch news for {ticker}") from provider_request_error(exc)

    note = payload.get("Note") or payload.get("Information")
    if note:
        lowered = str(note).lower()
        if "rate limit" in lowered or "free api requests" in lowered:
            raise RateLimitError(str(note))
        raise MarketDataError(str(note))

    cutoff = datetime.now(UTC) - lookback
    articles: list[NewsArticle] = []
    for item in payload.get("feed", []):
        if not _article_matches_ticker(item, ticker):
            continue

        published_at = _parse_alphavantage_time(str(item.get("time_published", "")))
        if published_at is None or published_at < cutoff:
            continue

        title = str(item.get("title") or "").strip()
        summary = str(item.get("summary") or "").strip()
        if not title:
            continue

        category, impact = classify_news(title, summary)
        if impact <= 0:
            continue

        articles.append(
            NewsArticle(
                title=title,
                url=str(item.get("url") or ""),
                source=str(item.get("source") or "News"),
                published_at=published_at,
                summary=summary,
                category=category,
                impact=impact,
            )
        )

    return articles


def _article_matches_ticker(item: dict, ticker: str) -> bool:
    expected = ticker.upper()
    for sentiment in item.get("ticker_sentiment", []):
        if str(sentiment.get("ticker", "")).upper() == expected:
            return True

    text = f"{item.get('title', '')} {item.get('summary', '')}".upper()
    return f"${expected}" in text or f" {expected} " in f" {text} "


def _parse_alphavantage_time(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None
