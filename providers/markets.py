"""Market routing (DS-5): derive a market code from a Yahoo-style symbol suffix."""
from __future__ import annotations

import re
from datetime import date
from functools import lru_cache

SUFFIX_MARKETS = {
    "SI": "SGX",
    "HK": "HKEX",
    "L": "LSE",
    "AX": "ASX",
    "T": "TSE",
    "TO": "TSX",
    "V": "TSXV",
    "NS": "NSE",
    "BO": "BSE",
    "KL": "BURSA",
    "JK": "IDX",
    "BK": "SET",
    "SS": "SSE",
    "SZ": "SZSE",
    "KS": "KRX",
    "TW": "TWSE",
    "DE": "XETRA",
    "PA": "EPA",
    "AS": "AEX",
    "SW": "SIX",
    "CM": "CSE",  # Colombo Stock Exchange, Yahoo form JKH-N0000.CM
}

ALL = "ALL"

# Listing currency and exchange holiday calendar for the markets the app screens
MARKET_CURRENCY = {"US": "USD", "SGX": "SGD", "HKEX": "HKD", "CSE": "LKR", "TSX": "CAD", "TSXV": "CAD"}
# Markets shown in the per-market pickers (Industries, Hidden gems), in display order
MARKETS = ("US", "TSX", "TSXV", "SGX", "HKEX", "CSE")
MARKET_NAMES = {"US": "United States", "TSX": "Canada", "TSXV": "Canada (Venture)", "SGX": "Singapore",
                "HKEX": "Hong Kong", "CSE": "Sri Lanka", "LSE": "United Kingdom", "XETRA": "Germany",
                "EPA": "France", "AEX": "Netherlands", "SIX": "Switzerland", "ASX": "Australia", "TSE": "Japan",
                "NSE": "India", "BSE": "India (BSE)", "BURSA": "Malaysia", "IDX": "Indonesia",
                "SET": "Thailand", "SSE": "China (Shanghai)", "SZSE": "China (Shenzhen)", "KRX": "South Korea",
                "TWSE": "Taiwan"}
# Usual listing currency of other markets (portfolio per-market totals)
OTHER_CURRENCY = {"LSE": "GBP", "XETRA": "EUR", "EPA": "EUR", "AEX": "EUR", "SIX": "CHF", "ASX": "AUD",
                  "TSE": "JPY", "NSE": "INR", "BSE": "INR", "BURSA": "MYR", "IDX": "IDR", "SET": "THB",
                  "SSE": "CNY", "SZSE": "CNY", "KRX": "KRW", "TWSE": "TWD"}
_HK_INPUT = re.compile(r"^(?:(?:SEHK|HKEX|HKG|HK)\s*:\s*)?0*(\d{1,5})(?:\s*\.?\s*HK)?$")
# Canada: "TSX:RY", "TSE:RY", "RY TSX", "TSXV:XYZ", "CVE:XYZ", "BBD.B.TO". Yahoo writes share
# classes and units with "-" (BBD-B.TO, BIP-UN.TO).
_CA_PREFIX = re.compile(r"^(?P<ex>TSXV|TSX|TSE|CVE)\s*:\s*(?P<code>[A-Z0-9][A-Z0-9.\-]*)$")
_CA_TAG = re.compile(r"^(?P<code>[A-Z0-9][A-Z0-9.\-]*)\s+(?P<ex>TSXV|TSX)$")
_CA_SUFFIX = re.compile(r"^(?P<code>[A-Z0-9][A-Z0-9.\-]*)\.(?P<sfx>TO|V)$")
_CA_EXCHANGE = {"TSX": "TO", "TSE": "TO", "TSXV": "V", "CVE": "V"}
# CSE: "JKH.N0000", "JKH-N0000.CM", "JKH.CM", "JKH CSE", "CSE:JKH". N0000 = voting shares,
# X0000 = non-voting; a bare code needs the CSE tag, otherwise it is read as a US ticker.
_CSE_INPUT = re.compile(r"^(?P<pre>CSE\s*:\s*)?(?P<code>[A-Z0-9]{1,8})(?:[.\-](?P<cls>[NXRWPZ]\d{4}))?"
                        r"(?:(?:\s+|\s*\.\s*)(?P<tag>CM|CSE))?$")


def market_for_symbol(symbol: str) -> str:
    symbol = symbol.upper().strip()
    if "." in symbol:
        suffix = symbol.rsplit(".", 1)[1]
        # US share classes like BRK.B have one-letter suffixes that are not exchanges
        if suffix in SUFFIX_MARKETS:
            return SUFFIX_MARKETS[suffix]
    return "US"


def normalize_symbol(text: str) -> str:
    """Upper-case a typed symbol and bring HKEX codes into Yahoo form (FR-41).

    "700", "0700", "0700 HK", "700.hk", "HKG:700" and "SEHK : 5" become 0700.HK / 0005.HK;
    Yahoo pads HK codes to four digits. Anything else is only upper-cased and trimmed.
    """
    symbol = text.strip().upper()
    m = _HK_INPUT.match(symbol)
    if m and (symbol[0].isdigit() or ":" in symbol):
        return f"{int(m.group(1)):04d}.HK"
    m = _CA_PREFIX.match(symbol) or _CA_TAG.match(symbol)
    if m:
        return f"{m['code'].replace('.', '-')}.{_CA_EXCHANGE[m['ex']]}"
    m = _CA_SUFFIX.match(symbol)
    if m:
        return f"{m['code'].replace('.', '-')}.{m['sfx']}"
    m = _CSE_INPUT.match(symbol)
    if m and (m["pre"] or m["cls"] or m["tag"]):
        return f"{m['code']}-{m['cls'] or 'N0000'}.CM"
    return symbol


def cse_code(symbol: str) -> str:
    """Stored symbol -> the CSE's own code, e.g. JKH-N0000.CM -> JKH.N0000."""
    return base_symbol(symbol).replace("-", ".")


@lru_cache(maxsize=None)
def _holidays(market: str, year: int) -> frozenset[date]:
    import holidays

    if market == "US":
        cal = holidays.financial_holidays("NYSE", years=year)
    elif market == "HKEX":
        cal = holidays.HK(years=year)
    elif market == "SGX":
        cal = holidays.SG(years=year)
    elif market == "CSE":
        cal = holidays.LK(years=year)  # includes the monthly Poya days, when the CSE is closed
    elif market in ("TSX", "TSXV"):
        cal = holidays.financial_holidays("XTSE", years=year)  # Toronto Stock Exchange calendar
    else:
        return frozenset()
    return frozenset(cal)


def market_holidays(market: str, start: date, end: date) -> list[date]:
    """Exchange holidays between two dates (public holidays for HKEX/SGX/CSE, NYSE calendar for US,
    TSX calendar for TSX/TSXV)."""
    days: set[date] = set()
    for y in range(start.year, end.year + 1):
        days |= _holidays(market, y)
    return sorted(d for d in days if start <= d <= end)


def base_symbol(symbol: str) -> str:
    """Symbol without the exchange suffix, e.g. D05.SI -> D05."""
    symbol = symbol.upper().strip()
    if "." in symbol and symbol.rsplit(".", 1)[1] in SUFFIX_MARKETS:
        return symbol.rsplit(".", 1)[0]
    return symbol


def covers(markets: list[str] | None, market: str) -> bool:
    if not markets:
        return True
    m = {str(x).upper() for x in markets}
    return ALL in m or market.upper() in m
