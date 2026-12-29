"""Colombo Stock Exchange (CSE, Sri Lanka): daily prices, dividends, announcements, listing details
and live market figures, plus the All Share Price Index (^ASPI.CM) as the market's benchmark.

Yahoo lists CSE stocks (e.g. JKH-N0000.CM) but stopped updating their prices after 18 Feb 2026;
its older prices, dividends, splits and its (still current) financial statements are used.
cse.lk has no documented API: this adapter uses the JSON endpoints the CSE's own website calls
(no key needed). They give about one year of daily high / low / close / volume (no open price),
current figures (market cap, 52-week range, shares in issue, beta) and every company
announcement; cash dividends come from the structured dividend announcements (amount per share
and XD date). Undocumented endpoints can change without notice; failures show in the fetch log.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import date, datetime
from urllib.parse import quote

import pandas as pd
import requests

from providers.base import (
    FilingItem,
    FilingsProvider,
    FundamentalRow,
    FundamentalsProvider,
    NotCovered,
    PriceHistory,
    PriceProvider,
    Provider,
    ProviderError,
    TickerInfo,
)
from providers.markets import cse_code, market_for_symbol
from providers.registry import register

log = logging.getLogger(__name__)

API = "https://www.cse.lk/api/"
HEADERS = {"User-Agent": "Mozilla/5.0", "Origin": "https://www.cse.lk", "Referer": "https://www.cse.lk/"}
ONE_YEAR = 5          # companyChartDataByStock period code: ~1 year of daily bars, the longest offered
COLOMBO = "Asia/Colombo"
CLOSE_TIME = (14, 45)  # trading ends 14:30 Colombo time; a bar for today before this is still partial
PRICE_COLUMNS = ["open", "high", "low", "close", "volume"]
# Indices the CSE site charts (chartData chartId). Yahoo has none of them.
INDICES = {"^ASPI.CM": (1, "All Share Price Index")}
# Yahoo's CSE dividends end with its prices (Feb 2026); from here on they come from announcements
ANNOUNCED_DIVIDENDS_FROM = date(2025, 11, 1)
DIVIDEND_LOOKBACK_DAYS = 120  # dividends are announced up to a few months before the XD date
SITE = "https://www.cse.lk/"
CDN = "https://cdn.cse.lk/"


def _key(name: str | None) -> str:
    return re.sub(r"[^a-z]", "", (name or "").lower())


# The CSE classifies companies by GICS industry group; the app groups stocks by GICS sector.
GROUP_TO_SECTOR = {_key(g): s for g, s in [
    ("Energy", "Energy"),
    ("Materials", "Materials"),
    ("Capital Goods", "Industrials"),
    ("Commercial & Professional Services", "Industrials"),
    ("Transportation", "Industrials"),
    ("Automobiles & Components", "Consumer Discretionary"),
    ("Consumer Durables & Apparel", "Consumer Discretionary"),
    ("Consumer Services", "Consumer Discretionary"),
    ("Retailing", "Consumer Discretionary"),
    ("Consumer Discretionary Distribution & Retail", "Consumer Discretionary"),
    ("Food & Staples Retailing", "Consumer Staples"),
    ("Consumer Staples Distribution & Retail", "Consumer Staples"),
    ("Food, Beverage & Tobacco", "Consumer Staples"),
    ("Household & Personal Products", "Consumer Staples"),
    ("Health Care Equipment & Services", "Health Care"),
    ("Pharmaceuticals, Biotechnology & Life Sciences", "Health Care"),
    ("Banks", "Financials"),
    ("Diversified Financials", "Financials"),
    ("Financial Services", "Financials"),
    ("Insurance", "Financials"),
    ("Software & Services", "Information Technology"),
    ("Technology Hardware & Equipment", "Information Technology"),
    ("Semiconductors & Semiconductor Equipment", "Information Technology"),
    ("Telecommunication Services", "Communication Services"),
    ("Media", "Communication Services"),
    ("Media & Entertainment", "Communication Services"),
    ("Utilities", "Utilities"),
    ("Real Estate", "Real Estate"),
    ("Real Estate Management & Development", "Real Estate"),
    ("Equity Real Estate Investment Trusts (REITs)", "Real Estate"),
]}

_ids: dict[str, int] = {}  # stored symbol -> CSE security id (needed for the price history call)
_details: dict[int, dict] = {}  # announcement id -> detail (announcements don't change)
_ids_lock = threading.Lock()


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(f) else f


def _title(name: str | None) -> str | None:
    """'JOHN KEELLS HOLDINGS PLC' -> 'John Keells Holdings PLC'."""
    if not name:
        return None
    return re.sub(r"\bPlc\b", "PLC", name.strip().title())


def _empty_prices() -> pd.DataFrame:
    return pd.DataFrame(columns=PRICE_COLUMNS, dtype=float)


def _between(series: pd.Series, lo: pd.Timestamp, hi: pd.Timestamp) -> pd.Series:
    if series is None or series.empty:
        return pd.Series(dtype=float)
    idx = pd.to_datetime(series.index)
    return series[(idx >= lo) & (idx <= hi)]


def _colombo_day(ms) -> pd.Timestamp:
    return pd.Timestamp(int(ms), unit="ms", tz="UTC").tz_convert(COLOMBO).normalize().tz_localize(None)


def _day(text: str | None) -> pd.Timestamp | None:
    """'12 Nov 2026' -> Timestamp, None when missing or unreadable."""
    try:
        return pd.Timestamp(datetime.strptime(str(text).strip(), "%d %b %Y"))
    except (TypeError, ValueError):
        return None


def _bars(points: list[dict], now: datetime | None = None) -> pd.DataFrame:
    """companyChartDataByStock points -> daily frame (dates in Colombo time, open left empty).

    Fields: t = time (ms), h/l = high/low, p = close, q = share volume, o = open (always null)."""
    rows = {}
    for p in points:
        if p.get("t") is None or _num(p.get("p")) is None:
            continue
        rows[_colombo_day(p["t"])] = [_num(p.get("o")), _num(p.get("h")), _num(p.get("l")), _num(p.get("p")),
                                      _num(p.get("q"))]
    return _final(pd.DataFrame.from_dict(rows, orient="index", columns=PRICE_COLUMNS, dtype=float), now)


def _index_bars(points: list[dict], now: datetime | None = None) -> pd.DataFrame:
    """chartData points (d = time in ms, v = index value; one per day) -> daily closes."""
    rows = {_colombo_day(p["d"]): [None, None, None, _num(p.get("v")), None]
            for p in points if p.get("d") is not None and _num(p.get("v")) is not None}
    return _final(pd.DataFrame.from_dict(rows, orient="index", columns=PRICE_COLUMNS, dtype=float), now)


def _final(df: pd.DataFrame, now: datetime | None) -> pd.DataFrame:
    """Sorted daily bars without today's bar while the session is still open."""
    if df.empty:
        return _empty_prices()
    df = df.sort_index()
    now = now or pd.Timestamp.now(tz=COLOMBO).to_pydatetime()
    today = pd.Timestamp(now.date())
    if (now.hour, now.minute) < CLOSE_TIME and today in df.index:
        df = df.drop(index=today)  # session still open: the bar is not final yet
    return df


def _share_class(symbol: str) -> str:
    """'N' (voting) or 'X' (non-voting) from JKH-N0000.CM."""
    code = cse_code(symbol)
    return code.rsplit(".", 1)[1][:1] if "." in code else "N"


def dividend_from(detail: dict, share_class: str = "N") -> tuple[pd.Timestamp, float] | None:
    """(XD date, amount per share) from a cash dividend announcement, or None."""
    xd = _day(detail.get("xd"))
    amount = _num(detail.get("nonVotingDivPerShare" if share_class == "X" else "votingDivPerShare"))
    if not amount:
        amount = _num(detail.get("divPerShare"))
    return (xd, amount) if xd is not None and amount and amount > 0 else None


class _CseBase(Provider):
    """HTTP plumbing and announcement helpers shared by the CSE adapters."""

    def _post(self, endpoint: str, data: dict) -> dict:
        def do():
            try:
                r = requests.post(API + endpoint, data=data, headers=HEADERS, timeout=self.timeout)
            except requests.RequestException as exc:
                raise ProviderError(f"cse: {exc.__class__.__name__} calling {endpoint}") from exc
            if r.status_code == 429:
                raise ProviderError("cse: rate limited (HTTP 429)")
            if r.status_code >= 400:
                raise ProviderError(f"cse: HTTP {r.status_code} for {endpoint}")
            if r.status_code == 204 or not r.content.strip():
                return {}  # e.g. getAnnouncementById for a general announcement
            try:
                return r.json() or {}
            except ValueError as exc:
                raise ProviderError(f"cse: {endpoint} did not return JSON") from exc
        return self.call(do)

    def _check(self, symbol: str) -> None:
        if market_for_symbol(symbol) != "CSE":
            raise NotCovered(f"cse only covers Colombo listings, not {symbol}")
        if symbol in INDICES:
            raise NotCovered(f"{symbol} is an index")

    def _announcements(self, symbol: str, since: pd.Timestamp) -> list[dict]:
        """The company's announcements dated on or after `since`, newest first, each with a `_date`."""
        data = self._post("getAnnouncementByCompany", {"symbol": cse_code(symbol)})
        out = []
        for a in data.get("reqCompanyAnnouncement") or []:
            when = _day(a.get("dateOfAnnouncement"))
            if when is None and a.get("createdDate"):
                when = _colombo_day(a["createdDate"])
            if when is not None and when >= since:
                out.append(dict(a, _date=when))
        return out

    def _detail(self, a: dict) -> tuple[dict, list[dict]]:
        """(announcement fields, attached documents). Only the current announcement system
        (type "new") has structured details; older ones return ({}, [])."""
        aid = a.get("announcementId")
        if a.get("type") != "new" or not aid:
            return {}, []
        with _ids_lock:
            hit = _details.get(int(aid))
        if hit is None:
            try:
                data = self._post("getAnnouncementById", {"announcementId": aid})
                if not data.get("reqBaseAnnouncement"):  # disclosures, circulars: the "general" kind
                    data = self._post("getGeneralAnnouncementById", {"announcementId": aid})
            except ProviderError as exc:  # one unreadable announcement must not hide the others
                log.info("cse announcement detail failed", extra={"announcement": aid, "error": str(exc)})
                return {}, []
            hit = {"base": data.get("reqBaseAnnouncement") or {}, "docs": data.get("reqAnnouncementDocs") or []}
            with _ids_lock:
                _details[int(aid)] = hit
        return hit["base"], hit["docs"]


@register("cse")
class CseProvider(_CseBase, PriceProvider, FundamentalsProvider):

    def _yahoo(self):
        """Yahoo adapter for the parts the CSE site doesn't have (older prices, dividends, statements)."""
        if getattr(self, "_yf", None) is None:
            from providers.yfinance_provider import YFinanceProvider
            self._yf = YFinanceProvider({"timeout": 30, "retries": 2, "rate_limit_per_min": 30})
        return self._yf

    # ------------------------------------------------------------------ listing
    def _summary(self, symbol: str) -> dict:
        self._check(symbol)
        data = self._post("companyInfoSummery", {"symbol": cse_code(symbol)})  # sic: the CSE's spelling
        info = data.get("reqSymbolInfo") or {}
        if not info.get("id"):
            raise NotCovered(f"cse: {cse_code(symbol)} is not listed on the CSE")
        with _ids_lock:
            _ids[symbol] = int(info["id"])
        return dict(info, _beta=(data.get("reqSymbolBetaInfo") or {}).get("triASIBetaValue"))

    def _security_id(self, symbol: str) -> int:
        with _ids_lock:
            sid = _ids.get(symbol)
        return sid if sid is not None else int(self._summary(symbol)["id"])

    def _profile(self, symbol: str, info: dict) -> TickerInfo:
        group = None
        try:
            prof = self._post("companyProfile", {"symbol": cse_code(symbol)})
            group = ((prof.get("reqComSumInfo") or [{}])[0] or {}).get("sector") or None
        except ProviderError as exc:  # the classification is optional
            log.warning("cse profile failed", extra={"symbol": symbol, "error": str(exc)})
        return TickerInfo(symbol=symbol, name=_title(info.get("name")), exchange="CSE", currency="LKR",
                          sector=GROUP_TO_SECTOR.get(_key(group)), industry=group, financial_currency="LKR")

    def validate(self, symbol: str) -> TickerInfo | None:
        if symbol in INDICES:
            return TickerInfo(symbol=symbol, name=INDICES[symbol][1], exchange="CSE", currency="LKR")
        try:
            info = self._summary(symbol)
        except NotCovered:
            return None
        return self._profile(symbol, info)

    def get_profile(self, symbol: str) -> TickerInfo | None:
        if symbol in INDICES:
            return self.validate(symbol)
        return self._profile(symbol, self._summary(symbol))

    # ------------------------------------------------------------------ prices
    def get_history(self, symbol: str, start: date, end: date) -> PriceHistory:
        lo, hi = pd.Timestamp(start), pd.Timestamp(end)
        if symbol in INDICES:  # about one year of closes; older values build up as the app keeps them
            if market_for_symbol(symbol) != "CSE":
                raise NotCovered(symbol)
            pts = self._post("chartData", {"chartId": INDICES[symbol][0], "period": ONE_YEAR})
            prices = _index_bars(pts if isinstance(pts, list) else [])
            return PriceHistory(prices=prices[(prices.index >= lo) & (prices.index <= hi)])

        sid = self._security_id(symbol)
        data = self._post("companyChartDataByStock", {"stockId": sid, "period": ONE_YEAR})
        recent = _bars(data.get("chartData") or [])
        first = recent.index.min() if not recent.empty else None
        older = _empty_prices()
        divs = splits = pd.Series(dtype=float)
        if first is None or lo < first:
            # Before the CSE's one-year window: Yahoo (cut at its last real trading day). Its
            # dividends and splits are used for the whole range. A Yahoo failure fails the call so
            # the next update retries, instead of storing a history with a hole in it.
            yh = self._yahoo().get_history(symbol, start, end)
            older = yh.prices if first is None else yh.prices[yh.prices.index < first]
            divs, splits = yh.dividends, yh.splits
        try:
            announced = self._announced_dividends(symbol, start)
        except ProviderError as exc:  # prices still count; the look-back catches these next time
            log.warning("cse dividend announcements failed", extra={"symbol": symbol, "error": str(exc)})
            announced = pd.Series(dtype=float)
        if not announced.empty:  # same XD date: the CSE's figure wins
            divs = pd.concat([divs[~pd.to_datetime(divs.index).isin(announced.index)], announced]).sort_index() \
                if not divs.empty else announced
        prices = pd.concat([df for df in (older, recent) if not df.empty]) if not (older.empty and recent.empty) \
            else _empty_prices()
        prices = prices[(prices.index >= lo) & (prices.index <= hi)]
        prices = prices[~prices.index.duplicated(keep="last")].sort_index()
        return PriceHistory(prices=prices, dividends=_between(divs, lo, hi), splits=_between(splits, lo, hi))

    def _announced_dividends(self, symbol: str, start: date) -> pd.Series:
        """Cash dividends (raw, per share) from the company's dividend announcements. Only
        announcements from late 2025 on are read: Yahoo has the earlier ones."""
        since = max(pd.Timestamp(start) - pd.Timedelta(days=DIVIDEND_LOOKBACK_DAYS),
                    pd.Timestamp(ANNOUNCED_DIVIDENDS_FROM))
        cls = _share_class(symbol)
        out: dict[pd.Timestamp, float] = {}
        for a in self._announcements(symbol, since):
            if "DIVIDEND" not in str(a.get("announcementCategory") or "").upper():
                continue
            div = dividend_from(self._detail(a)[0], cls)
            if div:
                out[div[0]] = div[1]
        return pd.Series(out, dtype=float).sort_index()

    # ------------------------------------------------------------------ fundamentals
    def get_fundamentals(self, symbol: str) -> list[FundamentalRow]:
        info = self._summary(symbol)
        today = date.today()
        live = [("marketCap", info.get("marketCap")), ("sharesOutstanding", info.get("quantityIssued")),
                ("fiftyTwoWeekHigh", info.get("p12HiPrice")), ("fiftyTwoWeekLow", info.get("p12LowPrice")),
                ("beta", info.get("_beta"))]
        rows = [FundamentalRow(today, "snapshot", m, _num(v)) for m, v in live if _num(v) is not None]
        mine = {r.metric for r in rows}
        try:  # statements (EPS, balance sheet...) are still current on Yahoo
            yahoo = self._yahoo().get_fundamentals(symbol)
        except NotCovered:
            yahoo = []
        except ProviderError as exc:
            log.warning("yahoo statements for CSE stock failed", extra={"symbol": symbol, "error": str(exc)})
            yahoo = []
        return rows + [r for r in yahoo if not (r.period_type == "snapshot" and r.metric in mine)]

    def health_check(self) -> str:
        info = self._summary("JKH-N0000.CM")
        return f"OK - John Keells last traded at LKR {info.get('lastTradedPrice')}"


@register("cse_announcements")
class CseAnnouncementsProvider(_CseBase, FilingsProvider):
    """Company announcements (financial statements, dividends, director dealings, AGMs...)."""

    def get_filings(self, symbol: str, since: datetime) -> list[FilingItem]:
        self._check(symbol)
        out = []
        for a in self._announcements(symbol, pd.Timestamp(since).normalize()):
            base, docs = self._detail(a)
            category = str(a.get("announcementCategory") or "Announcement").strip()
            remarks = str(base.get("remarks") or "").strip()
            doc = next((d for d in docs if d.get("fileUrl")), None)
            url = ((doc.get("baseUrl") or CDN) + quote(doc["fileUrl"], safe="/")) if doc else \
                f"{SITE}company-profile?symbol={cse_code(symbol)}&announcement={a.get('announcementId') or a.get('id')}"
            filed = (pd.Timestamp(int(a["createdDate"]), unit="ms").to_pydatetime() if a.get("createdDate")
                     else a["_date"].to_pydatetime())
            out.append(FilingItem(title=category.capitalize() + (f": {remarks}" if remarks else ""), url=url,
                                  type=category.capitalize(), filed_at=filed,
                                  provider_item_id=str(a.get("announcementId") or a.get("id") or "") or None))
        return out

    def health_check(self) -> str:
        n = len(self.get_filings("JKH-N0000.CM", datetime.now() - pd.Timedelta(days=90)))
        return f"OK - {n} John Keells announcements in the last 90 days"


def largest_listings(n: int = 30, timeout: float = 30) -> list[dict]:
    """The n largest CSE companies by market cap (voting shares), from the market's trade summary."""
    r = requests.post(API + "tradeSummary", headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    rows = [x for x in (r.json() or {}).get("reqTradeSummery") or []
            if str(x.get("symbol") or "").upper().endswith(".N0000") and _num(x.get("marketCap"))]
    rows.sort(key=lambda x: _num(x.get("marketCap")) or 0, reverse=True)
    out = [{"symbol": f"{x['symbol'].upper().replace('.', '-')}.CM", "name": _title(x.get("name")),
            "sector": None, "cik": None} for x in rows[:n]]
    if len(out) < min(n, 20):
        raise ValueError(f"CSE trade summary looks wrong ({len(out)} rows)")
    return out

