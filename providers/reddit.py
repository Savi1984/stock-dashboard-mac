"""Reddit posts mentioning a ticker. Uses OAuth app credentials when configured.

Per-ticker keywords (DS-8): plain words are added to the search query, entries
like "r/singaporefi" add a subreddit for that ticker.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import requests

from providers.base import Provider, ProviderError, SocialItem, SocialProvider
from providers.markets import base_symbol
from providers.registry import register

USER_AGENT = "windows:stock-research-dashboard:0.1 (personal use)"


@register("reddit")
class RedditProvider(Provider, SocialProvider):
    _token: tuple[str, float] | None = None
    _token_lock = threading.Lock()

    def _auth_headers(self) -> tuple[str, dict]:
        cid, secret = self.secret("client_id"), self.secret("client_secret")
        if not (cid and secret):
            return "https://www.reddit.com", {"User-Agent": USER_AGENT}
        with self._token_lock:
            tok = RedditProvider._token
            if not tok or tok[1] < time.time() + 60:
                r = requests.post("https://www.reddit.com/api/v1/access_token",
                                  auth=(cid, secret), data={"grant_type": "client_credentials"},
                                  headers={"User-Agent": USER_AGENT}, timeout=self.timeout)
                if r.status_code != 200:
                    raise ProviderError(f"reddit: auth failed (HTTP {r.status_code})")
                body = r.json()
                tok = RedditProvider._token = (body["access_token"],
                                               time.time() + float(body.get("expires_in", 3600)))
        return "https://oauth.reddit.com", {"User-Agent": USER_AGENT, "Authorization": f"bearer {tok[0]}"}

    def get_posts(self, symbol: str, keywords: list[str], since: datetime) -> list[SocialItem]:
        subs = [str(s) for s in self.cfg.get("subreddits") or []]
        terms = [base_symbol(symbol)]
        for k in keywords or []:
            if k.lower().startswith("r/"):
                subs.append(k[2:])
            else:
                terms.append(k)
        if not subs:
            raise ProviderError("reddit: no subreddits configured")
        base, headers = self._auth_headers()
        q = " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))
        r = self.http_get(f"{base}/r/{'+'.join(dict.fromkeys(subs))}/search"
                          + ("" if "oauth" in base else ".json"),
                          params={"q": q, "restrict_sr": 1, "sort": "new", "t": "month", "limit": 100},
                          headers=headers)
        out = []
        for child in (r.json().get("data") or {}).get("children", []):
            d = child.get("data") or {}
            posted = datetime.fromtimestamp(d.get("created_utc", 0), timezone.utc).replace(tzinfo=None)
            if posted < since or not d.get("permalink"):
                continue
            text = (d.get("title") or "") + ("\n" + d["selftext"] if d.get("selftext") else "")
            out.append(SocialItem(
                url="https://www.reddit.com" + d["permalink"], platform=f"reddit/r/{d.get('subreddit')}",
                text_excerpt=text[:500], score=float(d.get("score") or 0), sentiment=None,
                posted_at=posted, provider_item_id=d.get("name"),
            ))
        return out

    def health_check(self) -> str:
        base, headers = self._auth_headers()
        r = self.http_get(f"{base}/r/stocks/about" + ("" if "oauth" in base else ".json"), headers=headers)
        return f"OK - r/stocks reachable ({'OAuth' if 'oauth' in base else 'public JSON'})" if r.ok else "?"
