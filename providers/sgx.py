"""SGX company announcements (EXPERIMENTAL).

SGX has no public API. sgx.com's own site calls api.sgx.com with an
`authorizationtoken` header, which returns 401 without it. Until the access
method is confirmed (see requirements, open question), this adapter only works
if you supply that token via SGX_AUTH_TOKEN in .env. Disabled by default.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from providers.base import FilingItem, FilingsProvider, Provider, ProviderError
from providers.markets import base_symbol
from providers.registry import register

URL = "https://api.sgx.com/announcements/v1.1/company"


@register("sgx_announcements")
class SgxAnnouncementsProvider(Provider, FilingsProvider):

    def _headers(self) -> dict:
        h = {"User-Agent": "Mozilla/5.0", "Origin": "https://www.sgx.com",
             "Referer": "https://www.sgx.com/"}
        token = self.secret("auth_token")
        if token:
            h["authorizationtoken"] = token
        return h

    def get_filings(self, symbol: str, since: datetime) -> list[FilingItem]:
        code = base_symbol(symbol)
        since = max(since, datetime.now() - timedelta(days=365))
        params = {
            "periodstart": since.strftime("%Y%m%d_000000"),
            "periodend": datetime.now().strftime("%Y%m%d_235959"),
            "value": code, "exactsearch": "true", "pagestart": 0, "pagesize": 250,
        }
        try:
            data = self.http_get(URL, params=params, headers=self._headers()).json()
        except ProviderError as exc:
            if "401" in str(exc) or "403" in str(exc):
                raise ProviderError("sgx_announcements: access denied - set SGX_AUTH_TOKEN "
                                    "(experimental, see providers/sgx.py)") from exc
            raise
        out = []
        for d in data.get("data") or []:
            codes = {str(i.get("stock_code", "")).upper() for i in d.get("issuers") or []}
            if codes and code not in codes:
                continue
            url = d.get("url")
            if not url:
                continue
            ts = d.get("submission_date") or d.get("broadcast_date_time")
            filed = None
            if ts:
                for fmt in ("%Y%m%d_%H%M%S", "%Y%m%d"):
                    try:
                        filed = datetime.strptime(str(ts)[:15], fmt)
                        break
                    except ValueError:
                        continue
            out.append(FilingItem(title=d.get("title") or d.get("category_name") or "Announcement",
                                  url=url, type=d.get("category_name"), filed_at=filed,
                                  provider_item_id=str(d.get("id") or d.get("ref_id") or "") or None))
        return out

    def health_check(self) -> str:
        n = len(self.get_filings("D05.SI", datetime.now() - timedelta(days=30)))
        return f"OK - {n} DBS announcements in the last 30 days"
