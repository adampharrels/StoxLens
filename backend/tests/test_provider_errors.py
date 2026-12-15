import traceback

import pytest
import requests

from app.services import market_data, news
from app.services.market_data import MarketDataError, provider_request_error

KEY = "SECRETKEY123"
URL = f"https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol=MSFT&apikey={KEY}"


def _failing_get(*args, **kwargs):
    # What requests raises when Alpha Vantage is unreachable: the message includes the full URL, key and all.
    raise requests.ConnectionError(f"HTTPSConnectionPool(host='www.alphavantage.co', port=443): Max retries exceeded with url: {URL}")


def _printed(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


@pytest.mark.parametrize(
    "fetch",
    [
        lambda: market_data._get_alphavantage_payload({"function": "TIME_SERIES_DAILY", "symbol": "MSFT", "apikey": KEY}),
        lambda: news._fetch_alphavantage_news("MSFT", lookback=news.timedelta(days=3)),
    ],
    ids=["prices", "news"],
)
def test_a_failed_alpha_vantage_request_never_prints_the_api_key(monkeypatch: pytest.MonkeyPatch, fetch) -> None:
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", KEY)
    monkeypatch.setattr(requests, "get", _failing_get)

    with pytest.raises(MarketDataError) as caught:
        fetch()

    printed = _printed(caught.value)
    assert KEY not in printed
    assert "apikey=***" in printed  # the reason is still there for debugging, minus the key
    assert "ConnectionError" in printed


def test_http_error_messages_are_masked_too() -> None:
    error = requests.HTTPError(f"429 Client Error: Too Many Requests for url: {URL}")
    assert str(provider_request_error(error)) == (
        "HTTPError: 429 Client Error: Too Many Requests for url: "
        "https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol=MSFT&apikey=***"
    )
