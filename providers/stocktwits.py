"""StockTwits public symbol stream, with the poster's own Bullish/Bearish tag as sentiment."""
from __future__ import annotations

from datetime import datetime

from providers.base import Provider, ProviderError, SocialItem, SocialProvider
from providers.markets import base_symbol
from providers.registry import register

URL = "https://api.stocktwits.com/api/2/streams/symbol/{sym}.json"
SENTIMENT = {"Bullish": 1.0, "Bearish": -1.0}


@register("stocktwits")
class StockTwitsProvider(Provider, SocialProvider):

    def get_posts(self, symbol: str, keywords: list[str], since: datetime) -> list[SocialItem]:
        r = self.http_get(URL.format(sym=base_symbol(symbol)),
                          headers={"User-Agent": "Mozilla/5.0 (personal research dashboard)"})
        data = r.json()
        if (data.get("response") or {}).get("status") not in (200, None):
            raise ProviderError(f"stocktwits: {data.get('errors')}")
        out = []
        for m in data.get("messages") or []:
            posted = datetime.fromisoformat(m["created_at"].replace("Z", "+00:00")).replace(tzinfo=None)
            if posted < since:
                continue
            user = (m.get("user") or {}).get("username", "user")
            basic = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
            out.append(SocialItem(
                url=f"https://stocktwits.com/{user}/message/{m['id']}", platform="stocktwits",
                text_excerpt=(m.get("body") or "")[:500],
                score=float((m.get("likes") or {}).get("total") or 0),
                sentiment=SENTIMENT.get(basic), posted_at=posted, provider_item_id=str(m["id"]),
            ))
        return out

    def health_check(self) -> str:
        n = len(self.get_posts("AAPL", [], datetime(2000, 1, 1)))
        return f"OK - {n} AAPL messages"
