"""Finnhub company news (free tier: ~1 year of North American company news)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from providers.base import NewsItem, NewsProvider, Provider, ProviderError
from providers.markets import base_symbol
from providers.registry import register

BASE = "https://finnhub.io/api/v1"


@register("finnhub")
class FinnhubProvider(Provider, NewsProvider):

    def get_news(self, symbol: str, since: datetime, keywords: list[str] | None = None) -> list[NewsItem]:
        token = self.require_secret("api_key")
        r = self.http_get(f"{BASE}/company-news", params={
            "symbol": base_symbol(symbol),
            "from": since.date().isoformat(),
            "to": date.today().isoformat(),
            "token": token,
        })
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            raise ProviderError(f"finnhub: {data['error']}")
        items = []
        for d in data or []:
            if not d.get("url") or not d.get("headline"):
                continue
            ts = d.get("datetime")
            items.append(NewsItem(
                headline=d["headline"],
                url=d["url"],
                published_at=datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None) if ts else None,
                source=d.get("source"),
                summary=d.get("summary") or None,
                provider_item_id=str(d.get("id")) if d.get("id") else None,
            ))
        return items

    def health_check(self) -> str:
        token = self.require_secret("api_key")
        data = self.http_get(f"{BASE}/quote", params={"symbol": "AAPL", "token": token}).json()
        if not data or not data.get("c"):
            raise ProviderError(f"finnhub: unexpected response {str(data)[:120]}")
        return f"OK - AAPL last {data['c']}"
