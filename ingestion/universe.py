"""Screening universe: index constituents (S&P 500, Nasdaq-100, S&P/TSX 60, STI 30, Hang Seng, the
30 largest CSE companies) and benchmarks.

Universe stocks are stored as tickers with on_watchlist=False and get only prices
and fundamentals (no news/filings/social), so the Ideas page can screen them
without cluttering the watchlist. Adding one to the watchlist promotes it.
"""
from __future__ import annotations

import logging

import bs4
import requests
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from config import ca_bundle, env
from db.models import Ticker, UniverseMember, utcnow
from providers.markets import MARKET_CURRENCY, market_for_symbol, normalize_symbol

log = logging.getLogger(__name__)

UNIVERSES = {"SP500": "S&P 500", "NDX100": "Nasdaq-100", "SP400": "S&P MidCap 400", "SP600": "S&P SmallCap 600",
             "TSX60": "S&P/TSX 60 (Canada)", "STI30": "STI 30", "HSI": "Hang Seng Index",
             "CSE30": "CSE 30 largest (Sri Lanka)", "WATCHLIST": "My watchlist"}
BENCHMARKS = {"SPY": "SPDR S&P 500 ETF (US benchmark)", "QQQ": "Invesco QQQ (Nasdaq-100 benchmark)",
              "XIU.TO": "iShares S&P/TSX 60 ETF (Canada benchmark)",
              "ES3.SI": "SPDR STI ETF (Singapore benchmark)",
              "2800.HK": "Tracker Fund of Hong Kong (Hang Seng benchmark)",
              "^ASPI.CM": "All Share Price Index (Sri Lanka benchmark)"}
# Relative performance per market. The ASPI is a price index (no dividends) with about a year of
# history at first; it grows as the app keeps the daily values.
MARKET_BENCHMARKS = {"US": "SPY", "TSX": "XIU.TO", "TSXV": "XIU.TO", "SGX": "ES3.SI", "HKEX": "2800.HK",
                     "CSE": "^ASPI.CM"}


def benchmark_for(symbol: str) -> str:
    return MARKET_BENCHMARKS.get(market_for_symbol(symbol), "SPY")
WIKI_UA = {"User-Agent": "Mozilla/5.0 (personal stock research dashboard)"}


def _yahoo_us(sym: str) -> str:
    return sym.strip().upper().replace(".", "-").replace("/", "-")


def _fetch_wiki_sp(page: str, label: str, min_rows: int) -> list[dict]:
    """S&P index constituents from Wikipedia's "constituents" table (symbol, name, GICS sector and
    sub-industry, and a CIK column where the table has one)."""
    r = requests.get(f"https://en.wikipedia.org/wiki/{page}", headers=WIKI_UA, timeout=30)
    r.raise_for_status()
    table = bs4.BeautifulSoup(r.text, "html.parser").find("table", id="constituents")
    if table is None:
        raise ValueError(f"{label} constituents table not found")
    head = [h.get_text(" ", strip=True).lower() for h in table.find("tr").find_all(["th", "td"])]
    cik_col = next((i for i, h in enumerate(head) if h == "cik"), None)
    out = []
    for tr in table.find_all("tr")[1:]:
        td = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(td) >= 4 and td[0]:
            cik = td[cik_col] if cik_col is not None and cik_col < len(td) else ""
            out.append({"symbol": _yahoo_us(td[0]), "name": td[1], "sector": td[2], "sub_industry": td[3],
                        "cik": int(cik) if cik.isdigit() else None})
    if len(out) < min_rows:
        raise ValueError(f"{label} table looks wrong ({len(out)} rows)")
    return out


def fetch_sp500() -> list[dict]:
    return _fetch_wiki_sp("List_of_S%26P_500_companies", "S&P 500", 450)


def fetch_sp400() -> list[dict]:
    return _fetch_wiki_sp("List_of_S%26P_400_companies", "S&P MidCap 400", 350)


def fetch_sp600() -> list[dict]:
    return _fetch_wiki_sp("List_of_S%26P_600_companies", "S&P SmallCap 600", 520)


def fetch_ndx100() -> list[dict]:
    from curl_cffi import requests as curl_requests

    with curl_requests.Session(impersonate="chrome", verify=ca_bundle() or True) as sess:
        r = sess.get("https://api.nasdaq.com/api/quote/list-type/nasdaq100", timeout=30)
    rows = ((r.json().get("data") or {}).get("data") or {}).get("rows") or []
    out = [{"symbol": _yahoo_us(x["symbol"]), "name": (x.get("companyName") or "").replace(" Common Stock", "")
            .replace(" Class A", "").strip(), "sector": x.get("sector") or None, "cik": None} for x in rows]
    if len(out) < 90:
        raise ValueError(f"Nasdaq-100 list looks wrong ({len(out)} rows)")
    return out


def fetch_sti30() -> list[dict]:
    r = requests.get("https://en.wikipedia.org/wiki/Straits_Times_Index", headers=WIKI_UA, timeout=30)
    r.raise_for_status()
    soup = bs4.BeautifulSoup(r.text, "html.parser")
    for table in soup.find_all("table", class_="wikitable"):
        head = [h.get_text(" ", strip=True).lower() for h in table.find("tr").find_all(["th", "td"])]
        if head and "symbol" in head[0]:
            out = []
            for tr in table.find_all("tr")[1:]:
                td = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                if len(td) >= 2 and ":" in td[0]:
                    code = td[0].split(":", 1)[1].strip().upper()
                    out.append({"symbol": f"{code}.SI", "name": td[1], "sector": None, "cik": None})
            if len(out) >= 25:
                return out
    raise ValueError("STI constituents table not found")


def fetch_hsi() -> list[dict]:
    """Hang Seng Index constituents (FR-43). Wikipedia lists codes as "SEHK : 5" -> 0005.HK."""
    r = requests.get("https://en.wikipedia.org/wiki/Hang_Seng_Index", headers=WIKI_UA, timeout=30)
    r.raise_for_status()
    table = bs4.BeautifulSoup(r.text, "html.parser").find("table", id="constituents")
    if table is None:
        raise ValueError("Hang Seng constituents table not found")
    out = []
    for tr in table.find_all("tr")[1:]:
        td = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(td) >= 2 and ":" in td[0]:
            sym = normalize_symbol(td[0])
            if sym.endswith(".HK"):
                out.append({"symbol": sym, "name": td[1], "sector": None, "cik": None})
    if len(out) < 50:
        raise ValueError(f"Hang Seng list looks wrong ({len(out)} rows)")
    return out


def fetch_tsx60() -> list[dict]:
    """S&P/TSX 60 constituents from Wikipedia (Symbol, Company, Sector). "RCI.B" -> RCI-B.TO."""
    r = requests.get("https://en.wikipedia.org/wiki/S%26P/TSX_60", headers=WIKI_UA, timeout=30)
    r.raise_for_status()
    soup = bs4.BeautifulSoup(r.text, "html.parser")
    for table in soup.find_all("table", class_="wikitable"):
        head = [h.get_text(" ", strip=True).lower() for h in table.find("tr").find_all(["th", "td"])]
        if len(head) < 2 or "symbol" not in head[0]:
            continue
        sector_col = next((i for i, h in enumerate(head) if "sector" in h), None)
        out = []
        for tr in table.find_all("tr")[1:]:
            td = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(td) >= 2 and td[0]:
                code = td[0].split(":")[-1].strip().upper().replace(".", "-")
                out.append({"symbol": f"{code}.TO", "name": td[1],
                            "sector": td[sector_col] if sector_col is not None and sector_col < len(td) else None,
                            "cik": None})
        if len(out) >= 50:
            return out
    raise ValueError("S&P/TSX 60 constituents table not found")


def fetch_cse30() -> list[dict]:
    """The 30 largest CSE companies by market cap (voting shares), from the CSE's trade summary.
    Not an official index: the S&P Sri Lanka 20 member list isn't published in a usable form."""
    from providers.cse import largest_listings

    return largest_listings(30)


FETCHERS = {"SP500": fetch_sp500, "NDX100": fetch_ndx100, "SP400": fetch_sp400, "SP600": fetch_sp600,
            "TSX60": fetch_tsx60, "STI30": fetch_sti30, "HSI": fetch_hsi, "CSE30": fetch_cse30}


def sec_cik_map() -> dict[str, int]:
    ua = env("SEC_USER_AGENT")
    if not ua:
        return {}
    data = requests.get("https://www.sec.gov/files/company_tickers.json",
                        headers={"User-Agent": ua}, timeout=30).json()
    return {_yahoo_us(v["ticker"]): int(v["cik_str"]) for v in data.values()}


def theme_members() -> list[dict]:
    """Theme basket stocks (config/themes.yaml): stored so their prices update with the universe."""
    from config import load_themes

    syms = sorted({x for t in load_themes() for x in t["tickers"]} - set(BENCHMARKS))
    return [{"symbol": x, "name": None, "sector": None, "cik": None} for x in syms]


def refresh_constituents(s: Session, universes: list[str]) -> dict[str, int | str]:
    """Replace stored members of each index; create hidden tickers for new symbols."""
    result: dict[str, int | str] = {}
    lists: dict[str, list[dict]] = {}
    for u in universes:
        if u not in FETCHERS:
            continue
        try:
            lists[u] = FETCHERS[u]()
            result[u] = len(lists[u])
        except Exception as exc:  # noqa: BLE001 - keep the previous list on failure
            log.warning("universe fetch failed", extra={"universe": u, "error": str(exc)})
            result[u] = f"failed: {exc}"
    lists["BENCH"] = [{"symbol": k, "name": v, "sector": "Benchmark", "cik": None} for k, v in BENCHMARKS.items()]
    lists["THEMES"] = theme_members()
    ciks = {}
    try:
        ciks = sec_cik_map()
    except Exception:  # noqa: BLE001 - CIKs only help insider lookups
        log.info("sec cik map unavailable")
    from analytics.industries import normalize_sector

    for u, members in lists.items():
        s.execute(delete(UniverseMember).where(UniverseMember.universe == u))
        for m in members:
            cik = m.get("cik") or ciks.get(m["symbol"])
            m["sector"] = m["sector"] if m["sector"] == "Benchmark" else normalize_sector(m["sector"])
            s.add(UniverseMember(universe=u, symbol=m["symbol"], name=m["name"], sector=m["sector"], cik=cik,
                                 updated_at=utcnow()))
            t = s.get(Ticker, m["symbol"])
            if t is None:
                market = market_for_symbol(m["symbol"])
                s.add(Ticker(symbol=m["symbol"], name=m["name"], sector=m["sector"], market=market,
                             currency=MARKET_CURRENCY.get(market), gics_sub_industry=m.get("sub_industry"),
                             on_watchlist=False, added_at=utcnow()))
            elif m.get("sub_industry"):  # index lists carry official GICS classification
                t.sector, t.gics_sub_industry = m["sector"], m["sub_industry"]
        s.flush()
    return result


def universe_symbols(s: Session, universes: list[str], include_benchmarks: bool = True) -> list[str]:
    """Symbols to screen: index members plus (if 'WATCHLIST' is selected) watchlist tickers."""
    syms: set[str] = set()
    idx = [u for u in universes if u in FETCHERS] + (["BENCH", "THEMES"] if include_benchmarks else [])
    if idx:
        syms |= set(s.scalars(select(UniverseMember.symbol).where(UniverseMember.universe.in_(idx))))
    if "WATCHLIST" in universes:
        syms |= set(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))))
    return sorted(syms)


def memberships(s: Session) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for u, sym in s.execute(select(UniverseMember.universe, UniverseMember.symbol)):
        out.setdefault(sym, []).append(u)
    for sym in s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))):
        out.setdefault(sym, []).append("WATCHLIST")
    return out
