"""SEC EDGAR filings for US listings (free; requires a descriptive User-Agent)."""
from __future__ import annotations

import threading
from datetime import datetime

from providers.base import FilingItem, FilingsProvider, NotConfigured, NotCovered, Provider
from providers.markets import base_symbol
from providers.registry import register

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"


@register("sec_edgar")
class SecEdgarProvider(Provider, FilingsProvider):
    _cik_map: dict[str, int] | None = None
    _cik_lock = threading.Lock()

    def _headers(self) -> dict:
        ua = self.secret("user_agent")
        if not ua:
            raise NotConfigured(
                f"sec_edgar: set {self.cfg.get('user_agent_env', 'SEC_USER_AGENT')} in .env "
                "(e.g. 'Your Name you@example.com')")
        return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}

    def _cik(self, symbol: str) -> int:
        with self._cik_lock:
            if SecEdgarProvider._cik_map is None:
                data = self.http_get(TICKERS_URL, headers=self._headers()).json()
                SecEdgarProvider._cik_map = {
                    str(v["ticker"]).upper(): int(v["cik_str"]) for v in data.values()
                }
        sym = base_symbol(symbol).replace(".", "-")
        cik = SecEdgarProvider._cik_map.get(sym)
        if cik is None:
            raise NotCovered(f"sec_edgar: no CIK for {symbol}")
        return cik

    def get_filings(self, symbol: str, since: datetime) -> list[FilingItem]:
        cik = self._cik(symbol)
        data = self.http_get(SUBMISSIONS_URL.format(cik=cik), headers=self._headers()).json()
        recent = (data.get("filings") or {}).get("recent") or {}
        forms = {str(f).upper() for f in (self.cfg.get("forms") or [])}
        out = []
        for i, acc in enumerate(recent.get("accessionNumber", [])):
            form = recent["form"][i]
            if forms and form.upper() not in forms:
                continue
            filed = datetime.fromisoformat(recent["filingDate"][i])
            if filed < since:
                continue
            doc = recent.get("primaryDocument", [""] * (i + 1))[i]
            desc = recent.get("primaryDocDescription", [""] * (i + 1))[i]
            url = ARCHIVE_URL.format(cik=cik, acc=acc.replace("-", ""), doc=doc) if doc else \
                f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/"
            out.append(FilingItem(
                title=f"{form} {desc}".strip() if desc and desc.upper() != form.upper() else form,
                url=url, type=form, filed_at=filed, provider_item_id=acc,
            ))
        return out

    def health_check(self) -> str:
        n = len(self.get_filings("AAPL", datetime(2020, 1, 1)))
        return f"OK - {n} AAPL filings since 2020"
