"""Smart-money data: famous investors' 13F holdings, insider trades (Form 4), House trades,
and market-wide news.

All sources are official/free:
- 13F and Form 4: SEC EDGAR (needs SEC_USER_AGENT, i.e. your name + email, per SEC policy)
- CUSIP -> ticker: OpenFIGI (free, no key, ~25 requests/minute)
- Congress: House Clerk periodic transaction reports (PDF). The Senate's site blocks
  automated access, so Senate trades are not covered. Scanned (handwritten) House reports
  have no text and are skipped.
Everything is delayed by law: 13F up to 45 days after quarter end, Form 4 two business
days, congressional reports up to 45 days.
"""
from __future__ import annotations

import io
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import Callable

import requests
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from config import env
from db.models import (
    CongressDoc,
    CongressTrade,
    CusipMap,
    FundFiling,
    FundHolding,
    InsiderTrade,
    News,
    SyncState,
    UniverseMember,
    utcnow,
)
from providers.base import NotConfigured, ProviderError
from providers.ratelimit import RateLimiter, with_retries

log = logging.getLogger(__name__)

Progress = Callable[[str], None]
_noop: Progress = lambda msg: None  # noqa: E731

SEC_LIMIT = RateLimiter.for_provider("sec_edgar", 300)
FIGI_LIMIT = RateLimiter.for_provider("openfigi", 20)
HOUSE_UA = {"User-Agent": "Mozilla/5.0 (personal stock research dashboard)"}


# ---------------------------------------------------------------- helpers
def sec_headers() -> dict:
    ua = env("SEC_USER_AGENT")
    if not ua:
        raise NotConfigured("set SEC_USER_AGENT (your name and email) in Settings > API keys - "
                            "SEC requires it for 13F and insider data")
    return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}


def sec_get(url: str, **params) -> requests.Response:
    def do():
        SEC_LIMIT.acquire()
        r = requests.get(url, headers=sec_headers(), params=params or None, timeout=30)
        if r.status_code == 429:
            raise ProviderError("SEC rate limit")
        if r.status_code >= 400:
            raise ProviderError(f"SEC HTTP {r.status_code} for {url}")
        return r
    return with_retries(do, retries=2, no_retry=(NotConfigured,))


def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _txt(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    found = el.find(path)
    if found is None:
        return None
    v = found.find("value")
    text = (v.text if v is not None else found.text) or ""
    return text.strip() or None


def _num(v: str | None) -> float | None:
    try:
        return float(str(v).replace(",", "")) if v not in (None, "") else None
    except ValueError:
        return None


def _state(s: Session, key: str) -> str | None:
    row = s.get(SyncState, key)
    return row.value if row else None


def _set_state(s: Session, key: str, value: str) -> None:
    row = s.get(SyncState, key) or SyncState(key=key)
    row.value, row.updated_at = value, utcnow()
    s.merge(row)


def yahoo_symbol(ticker: str | None) -> str | None:
    return ticker.strip().upper().replace("/", "-").replace(".", "-") if ticker else None


# ---------------------------------------------------------------- 13F
def update_funds(s: Session, funds: list[dict], quarters: int = 2, progress: Progress = _noop) -> dict:
    """Load the latest `quarters` 13F-HR filings for each tracked fund."""
    added, errors = 0, {}
    for f in funds:
        cik, name = int(f["cik"]), str(f["name"])
        progress(f"13F: {name}")
        try:
            subs = sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()
            rec = subs["filings"]["recent"]
            seen_periods, wanted = set(), []
            for i, form in enumerate(rec["form"]):
                if form != "13F-HR":
                    continue
                period = rec["reportDate"][i]
                if period in seen_periods:
                    continue
                seen_periods.add(period)
                wanted.append((rec["accessionNumber"][i], period, rec["filingDate"][i]))
                if len(wanted) >= quarters:
                    break
            for acc, period, filed in wanted:
                if s.get(FundFiling, acc):
                    continue
                rows = _infotable(cik, acc)
                s.add(FundFiling(accession=acc, cik=cik, fund=name, period=date.fromisoformat(period),
                                 filed_at=date.fromisoformat(filed)))
                for r in rows:
                    s.add(FundHolding(accession=acc, cik=cik, period=date.fromisoformat(period), **r))
                s.commit()
                added += 1
        except Exception as exc:  # noqa: BLE001 - one fund failing must not stop the rest
            if isinstance(exc, NotConfigured):
                raise
            errors[name] = str(exc)
            log.warning("13F load failed", extra={"fund": name, "error": str(exc)})
    progress("13F: mapping CUSIPs to tickers")
    mapped = map_cusips(s, progress)
    return {"filings_added": added, "cusips_mapped": mapped, "errors": errors}


def _infotable(cik: int, accession: str) -> list[dict]:
    folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
    items = sec_get(f"{folder}/index.json").json()["directory"]["item"]
    xml_files = [i["name"] for i in items if i["name"].lower().endswith(".xml")
                 and i["name"].lower() != "primary_doc.xml"]
    if not xml_files:
        raise ProviderError(f"no information table in {accession}")
    root = _strip_ns(ET.fromstring(sec_get(f"{folder}/{xml_files[0]}").content))
    agg: dict[tuple, dict] = {}
    for it in root.iter("infoTable"):
        cusip = (_txt(it, "cusip") or "").upper()
        if not cusip:
            continue
        put_call = _txt(it, "putCall")
        key = (cusip, put_call)
        row = agg.setdefault(key, {"cusip": cusip, "put_call": put_call, "issuer": _txt(it, "nameOfIssuer"),
                                   "title_class": _txt(it, "titleOfClass"), "shares": 0.0, "value": 0.0})
        row["shares"] += _num(_txt(it, "shrsOrPrnAmt/sshPrnamt")) or 0.0
        row["value"] += _num(_txt(it, "value")) or 0.0
    return list(agg.values())


NAME_NOISE = re.compile(
    r"\b(INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|HLDGS?|HOLDINGS?|GROUP|GRP|"
    r"CL|CLASS|COM|COMMON|NEW|DEL|THE|SHS|ORD|SA|NV|AG|LP|LLC|ADR|SPONSORED|STK|CAP|[A-Z])\b")


def norm_name(name: str | None) -> str:
    text = re.sub(r"[^A-Z0-9 ]", " ", (name or "").upper().replace("&", " AND "))
    return " ".join(NAME_NOISE.sub(" ", text).split())


def _figi_batch(chunk: list[str]) -> list:
    def do():
        FIGI_LIMIT.acquire()
        r = requests.post("https://api.openfigi.com/v3/mapping", timeout=(15, 60),
                          json=[{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in chunk])
        if r.status_code == 429:
            import time

            time.sleep(min(float(r.headers.get("ratelimit-reset") or 30), 90))
            raise ProviderError("OpenFIGI rate limited")
        r.raise_for_status()
        return r.json()
    return with_retries(do, retries=3, base_delay=5)


def map_cusips(s: Session, progress: Progress = _noop) -> int:
    """Resolve CUSIPs to tickers: OpenFIGI first, then an exact (normalised) company-name
    match against the screening universe for anything OpenFIGI could not answer."""
    known = set(s.scalars(select(CusipMap.cusip).where(CusipMap.symbol.is_not(None))))
    tried = set(s.scalars(select(CusipMap.cusip)))
    todo = sorted(set(s.scalars(select(FundHolding.cusip).where(FundHolding.symbol.is_(None)))) - tried)
    for i in range(0, len(todo), 10):
        chunk = todo[i:i + 10]
        progress(f"13F: mapping CUSIPs {i + len(chunk)}/{len(todo)}")
        try:
            answers = _figi_batch(chunk)
        except Exception as exc:  # noqa: BLE001 - unanswered CUSIPs are retried next run
            log.warning("openfigi unavailable", extra={"error": str(exc)})
            break
        for cusip, ans in zip(chunk, answers):
            data = (ans or {}).get("data") or []
            best = next((d for d in data if d.get("marketSector") == "Equity"), data[0] if data else None)
            s.merge(CusipMap(cusip=cusip, symbol=yahoo_symbol(best.get("ticker")) if best else None,
                             name=best.get("name") if best else None, updated_at=utcnow()))
        s.commit()

    # name fallback (only unique exact matches, so nothing is guessed)
    by_name: dict[str, set[str]] = {}
    for sym, name in s.execute(select(UniverseMember.symbol, UniverseMember.name)):
        if name and not sym.endswith(".SI"):
            by_name.setdefault(norm_name(name), set()).add(sym)
    known = set(s.scalars(select(CusipMap.cusip).where(CusipMap.symbol.is_not(None))))
    for cusip, issuer in s.execute(select(FundHolding.cusip, FundHolding.issuer)
                                   .where(FundHolding.symbol.is_(None)).distinct()):
        if cusip in known:
            continue
        hits = by_name.get(norm_name(issuer))
        if hits and len(hits) == 1:
            s.merge(CusipMap(cusip=cusip, symbol=next(iter(hits)), name=issuer, updated_at=utcnow()))
            known.add(cusip)
    s.commit()

    n = 0
    for cusip, sym in s.execute(select(CusipMap.cusip, CusipMap.symbol).where(CusipMap.symbol.is_not(None))):
        n += s.execute(update(FundHolding).where(FundHolding.cusip == cusip, FundHolding.symbol.is_(None))
                       .values(symbol=sym)).rowcount or 0
    s.commit()
    return n


def fund_changes(s: Session, symbol: str | None = None) -> list[dict]:
    """Latest quarter vs the previous one, per fund and holding (common stock, no options)."""
    out = []
    for cik, fund in s.execute(select(FundFiling.cik, FundFiling.fund).distinct()):
        periods = list(s.scalars(select(FundFiling.period).where(FundFiling.cik == cik)
                                 .order_by(FundFiling.period.desc()).limit(2)))
        if not periods:
            continue
        cur_p, prev_p = periods[0], periods[1] if len(periods) > 1 else None

        def load(period):
            q = select(FundHolding).where(FundHolding.cik == cik, FundHolding.period == period,
                                          FundHolding.put_call.is_(None))
            if symbol:
                q = q.where(FundHolding.symbol == symbol)
            return {h.cusip: h for h in s.scalars(q)}

        cur, prev = load(cur_p), load(prev_p) if prev_p else {}
        total = s.scalar(select(func.sum(FundHolding.value)).where(FundHolding.cik == cik,
                                                                   FundHolding.period == cur_p)) or 0
        for cusip in set(cur) | set(prev):
            c, p = cur.get(cusip), prev.get(cusip)
            sh_c, sh_p = (c.shares if c else 0.0), (p.shares if p else 0.0)
            if prev_p is None:
                action = "held"
            elif sh_p == 0:
                action = "new"
            elif sh_c == 0:
                action = "sold out"
            elif sh_c > sh_p * 1.02:
                action = "added"
            elif sh_c < sh_p * 0.98:
                action = "reduced"
            else:
                action = "unchanged"
            h = c or p
            out.append({"fund": fund, "cik": cik, "period": cur_p, "prev_period": prev_p, "symbol": h.symbol,
                        "issuer": h.issuer, "action": action, "shares": sh_c, "prev_shares": sh_p,
                        "change_pct": (sh_c / sh_p - 1) if sh_p else None, "value": c.value if c else 0.0,
                        "weight": (c.value / total) if c and total else None})
    return out


# ---------------------------------------------------------------- Form 4 (insiders)
def update_insiders(s: Session, backfill_days: int, people: list[str],
                    progress: Progress = _noop, max_days: int = 45,
                    should_cancel: Callable[[], bool] = lambda: False) -> dict:
    """Fetch Form 4 filings day by day (EDGAR full-text search), keeping filings whose issuer is
    in the screening universe or watchlist, or whose reporting person matches `people`."""
    from db.models import Ticker
    from providers.sec_edgar import SecEdgarProvider

    issuer_ciks = {c: sym for sym, c in s.execute(select(UniverseMember.symbol, UniverseMember.cik)
                                                  .where(UniverseMember.cik.is_not(None)))}
    # watchlist US tickers: resolve CIK through the SEC ticker map
    try:
        prov = SecEdgarProvider({"user_agent_env": "SEC_USER_AGENT", "retries": 1})
        for sym in s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True), Ticker.market == "US")):
            try:
                issuer_ciks.setdefault(prov._cik(sym), sym)
            except ProviderError:
                pass
    except NotConfigured:
        raise
    patterns = [p.lower() for p in people if p]
    last = _state(s, "form4_last_day")
    start = (date.fromisoformat(last) + timedelta(days=1)) if last else date.today() - timedelta(days=backfill_days)
    days = [start + timedelta(days=i) for i in range((date.today() - start).days + 1)][:max_days]
    stored = 0
    for day in days:
        if should_cancel():
            break
        if day.weekday() >= 5:
            _set_state(s, "form4_last_day", day.isoformat())
            s.commit()  # an open write would block the progress update below (another connection)
            continue
        progress(f"Insiders: {day:%Y-%m-%d}")
        hits, offset = [], 0
        while True:
            data = sec_get("https://efts.sec.gov/LATEST/search-index", forms="4", dateRange="custom",
                           startdt=day.isoformat(), enddt=day.isoformat(), **{"from": offset}).json()
            page = data["hits"]["hits"]
            hits += page
            offset += len(page)
            if not page or offset >= data["hits"]["total"]["value"] or offset >= 10000:
                break
        for h in hits:
            src = h["_source"]
            ciks = [int(c) for c in src.get("ciks") or []]
            names = " | ".join(src.get("display_names") or []).lower()
            relevant = any(c in issuer_ciks for c in ciks) or any(p in names for p in patterns)
            if not relevant:
                continue
            adsh, _, filename = h["_id"].partition(":")
            if s.scalar(select(InsiderTrade.id).where(InsiderTrade.accession == adsh).limit(1)):
                continue
            try:
                rows = parse_form4(sec_get(f"https://www.sec.gov/Archives/edgar/data/{ciks[0]}/"
                                           f"{adsh.replace('-', '')}/{filename}").content)
            except Exception as exc:  # noqa: BLE001
                log.info("form4 parse failed", extra={"accession": adsh, "error": str(exc)})
                continue
            url = f"https://www.sec.gov/Archives/edgar/data/{ciks[0]}/{adsh.replace('-', '')}/"
            for seq, r in enumerate(rows):
                sym = r.pop("symbol") or issuer_ciks.get(r.get("issuer_cik") or -1)
                s.add(InsiderTrade(accession=adsh, seq=seq, symbol=yahoo_symbol(sym), filed_at=day, url=url, **r))
            stored += len(rows)
        _set_state(s, "form4_last_day", day.isoformat())
        s.commit()
    return {"days": len(days), "trades": stored}


def parse_form4(xml: bytes) -> list[dict]:
    root = _strip_ns(ET.fromstring(xml))
    issuer = root.find("issuer")
    owner = root.find("reportingOwner")
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    roles = []
    if rel is not None:
        if (_txt(rel, "isDirector") or "").lower() in ("1", "true"):
            roles.append("Director")
        if (_txt(rel, "isOfficer") or "").lower() in ("1", "true"):
            roles.append(_txt(rel, "officerTitle") or "Officer")
        if (_txt(rel, "isTenPercentOwner") or "").lower() in ("1", "true"):
            roles.append("10% owner")
        if (_txt(rel, "isOther") or "").lower() in ("1", "true"):
            roles.append(_txt(rel, "otherText") or "Other")
    base = {
        "symbol": _txt(issuer, "issuerTradingSymbol"),
        "issuer_cik": int(_txt(issuer, "issuerCik") or 0) or None,
        "issuer_name": _txt(issuer, "issuerName"),
        "owner_name": _txt(owner, "reportingOwnerId/rptOwnerName") or "?",
        "owner_cik": int(_txt(owner, "reportingOwnerId/rptOwnerCik") or 0) or None,
        "relationship": ", ".join(roles) or None,
    }
    out = []
    for t in root.iter("nonDerivativeTransaction"):
        shares = _num(_txt(t, "transactionAmounts/transactionShares"))
        price = _num(_txt(t, "transactionAmounts/transactionPricePerShare"))
        d = _txt(t, "transactionDate")
        out.append(base | {
            "trade_date": date.fromisoformat(d[:10]) if d else None,
            "code": _txt(t, "transactionCoding/transactionCode"),
            "shares": shares, "price": price,
            "value": shares * price if shares and price else None,
            "acquired": _txt(t, "transactionAmounts/transactionAcquiredDisposedCode") == "A",
            "shares_after": _num(_txt(t, "postTransactionAmounts/sharesOwnedFollowingTransaction")),
        })
    return out


# ---------------------------------------------------------------- Congress (House)
PTR_TX = re.compile(
    r"(?P<asset>[^\[\]]{2,250}?)\s*\[(?P<atype>[A-Z]{2,3})\]\s*"
    r"(?P<tx>S \(partial\)|P|S|E)\s+(?P<d1>\d{2}/\d{2}/\d{4})\s+(?P<d2>\d{2}/\d{2}/\d{4})\s+"
    r"(?P<amt>\$[\d,]+\s*-\s*\$[\d,]+|Over \$[\d,]+|\$[\d,]+)")
TX_NAMES = {"P": "Purchase", "S": "Sale", "S (partial)": "Sale (partial)", "E": "Exchange"}
JUNK = re.compile(r"(F\s+S\s*:\s*\w+|S?\s*O\s*:\s*|Filing Status:\s*\w+|Subholding Of:|Description:|\b\d{6,}\b)")


def parse_ptr_text(text: str) -> list[dict]:
    flat = re.sub(r"\s+", " ", text)
    body = flat.split("Cap. Gains > $200?", 1)[-1]
    out = []
    for m in PTR_TX.finditer(body):
        asset = m["asset"].strip()
        owner = None
        owners = re.findall(r"(?:^|\s)(SP|JT|DC)(?=\s)", " " + asset + " ")
        if owners:
            owner = owners[-1]
        clean = JUNK.sub(" ", asset)
        tick = re.findall(r"\(([A-Z][A-Z.\-]{0,6})\)", clean)
        name = clean
        if tick:
            name = clean[:clean.rfind(f"({tick[-1]})")]
        name = re.sub(r"\s+", " ", re.sub(r"(?:^|\s)(SP|JT|DC)(?=\s)", " ", name)).strip(" -:>")
        name = name.split(" > ")[-1][-120:].strip()
        amt = [float(x.replace(",", "")) for x in re.findall(r"\$([\d,]+)", m["amt"])]
        out.append({
            "owner": owner, "asset": name or clean[-120:], "asset_type": m["atype"],
            "symbol": yahoo_symbol(tick[-1]) if tick and m["atype"] in ("ST", "OP", "EF") else None,
            "tx_type": TX_NAMES.get(m["tx"], m["tx"]),
            "tx_date": datetime.strptime(m["d1"], "%m/%d/%Y").date(),
            "notified_at": datetime.strptime(m["d2"], "%m/%d/%Y").date(),
            "amount_min": amt[0] if amt else None,
            "amount_max": (amt[1] if len(amt) > 1 else (None if m["amt"].startswith("Over") else amt[0])) if amt else None,
        })
    return out


def update_congress(s: Session, backfill_days: int, progress: Progress = _noop, max_docs: int = 400,
                    should_cancel: Callable[[], bool] = lambda: False) -> dict:
    from pypdf import PdfReader

    cutoff = date.today() - timedelta(days=backfill_days)
    docs: list[dict] = []
    for year in sorted({cutoff.year, date.today().year}):
        progress(f"Congress: House index {year}")
        r = requests.get(f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip",
                         headers=HOUSE_UA, timeout=60)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        xml = z.read(next(n for n in z.namelist() if n.lower().endswith(".xml"))).decode("utf-8", "ignore")
        for m in re.findall(r"<Member>(.*?)</Member>", xml, re.S):
            if "<FilingType>P</FilingType>" not in m:
                continue
            get = lambda tag: (re.search(f"<{tag}>(.*?)</{tag}>", m, re.S) or [None, None])[1]  # noqa: E731
            filed = datetime.strptime(get("FilingDate"), "%m/%d/%Y").date() if get("FilingDate") else None
            if filed and filed < cutoff:
                continue
            docs.append({"doc_id": get("DocID"), "year": get("Year"), "filed_at": filed,
                         "member": " ".join(x for x in (get("Prefix"), get("First"), get("Last"), get("Suffix")) if x)
                         .replace("Hon. ", ""), "state_district": get("StateDst")})
    done = set(s.scalars(select(CongressDoc.doc_id)))
    todo = [d for d in docs if d["doc_id"] and d["doc_id"] not in done][:max_docs]
    trades = 0
    for i, d in enumerate(todo):
        if should_cancel():
            break
        progress(f"Congress: report {i + 1}/{len(todo)} ({d['member']})")
        url = f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{d['year']}/{d['doc_id']}.pdf"
        status, rows = "ok", []
        try:
            pdf = requests.get(url, headers=HOUSE_UA, timeout=60)
            pdf.raise_for_status()
            text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf.content)).pages)
            if len(text.strip()) < 200:
                status = "no_text"  # scanned paper filing
            else:
                rows = parse_ptr_text(text)
                status = "ok" if rows else "no_trades"
        except Exception as exc:  # noqa: BLE001
            status = "error"
            log.info("ptr failed", extra={"doc": d["doc_id"], "error": str(exc)})
        for r in rows:
            dup = s.scalar(select(CongressTrade.id).where(
                CongressTrade.member == d["member"], CongressTrade.asset == r["asset"],
                CongressTrade.tx_type == r["tx_type"], CongressTrade.tx_date == r["tx_date"],
                CongressTrade.amount_min == r["amount_min"]).limit(1))
            if dup:
                continue  # amended report repeating a trade
            s.add(CongressTrade(doc_id=d["doc_id"], chamber="House", member=d["member"],
                                state_district=d["state_district"], url=url, **r))
            trades += 1
        s.add(CongressDoc(doc_id=d["doc_id"], member=d["member"], state_district=d["state_district"],
                          filed_at=d["filed_at"], status=status, n_trades=len(rows)))
        s.commit()
    return {"reports": len(todo), "trades": trades}


# ---------------------------------------------------------------- market news
MARKET = "MARKET"


def update_market_news(s: Session, topics: list[str], progress: Progress = _noop) -> int:
    from ingestion.service import Ingestor
    from providers.yfinance_provider import _parse_news, _session, _yf

    rows = []
    for topic in topics:
        progress(f"Market news: {topic}")
        try:
            found = _yf().Search(topic, max_results=1, news_count=25, include_cb=False,
                                 session=_session(), timeout=20).news or []
        except Exception as exc:  # noqa: BLE001
            log.info("market news search failed", extra={"topic": topic, "error": str(exc)})
            continue
        for r in found:
            item = _parse_news(r)
            if item:
                rows.append({"symbol": MARKET, "headline": item.headline, "url": item.url, "source": item.source,
                             "published_at": item.published_at, "summary": item.summary,
                             "provider_item_id": item.provider_item_id, "provider": "yfinance_news"})
    key = env("FINNHUB_KEY")
    if key:
        try:
            data = requests.get("https://finnhub.io/api/v1/news", params={"category": "general", "token": key},
                                timeout=20).json()
            for d in data if isinstance(data, list) else []:
                if d.get("url") and d.get("headline"):
                    rows.append({"symbol": MARKET, "headline": d["headline"], "url": d["url"],
                                 "source": d.get("source"), "summary": d.get("summary") or None,
                                 "published_at": datetime.fromtimestamp(d["datetime"], timezone.utc).replace(tzinfo=None)
                                 if d.get("datetime") else None,
                                 "provider_item_id": str(d.get("id")), "provider": "finnhub"})
        except Exception as exc:  # noqa: BLE001
            log.info("finnhub general news failed", extra={"error": str(exc)})
    return Ingestor().store_items(News, rows) if rows else 0


# ---------------------------------------------------------------- per-stock facts (for signals)
FACT_LISTS = ("funds_adding", "funds_cutting", "funds_holding", "congress_buys", "congress_sells",
              "gov_buys", "gov_sells")


def _empty_facts() -> dict:
    return {"insider_buyers": 0, "insider_buy_value": 0.0, "insider_sell_value": 0.0,
            **{k: [] for k in FACT_LISTS}}


def _finish(facts: dict[str, dict], buyers: dict[str, set]) -> dict[str, dict]:
    for sym, b in buyers.items():
        facts[sym]["insider_buyers"] = len(b)
    for f in facts.values():
        for k in FACT_LISTS:
            f[k] = sorted(set(f[k]))
    return facts


def _collect(s: Session, since: date, symbol: str | None) -> dict[str, dict]:
    facts: dict[str, dict] = {}
    buyers: dict[str, set] = {}

    def get(sym):
        return facts.setdefault(sym, _empty_facts())

    q = (select(InsiderTrade.symbol, InsiderTrade.owner_name, InsiderTrade.code, InsiderTrade.value)
         .where(InsiderTrade.trade_date >= since, InsiderTrade.code.in_(("P", "S")),
                InsiderTrade.symbol.is_not(None)))
    if symbol:
        q = q.where(InsiderTrade.symbol == symbol)
    for sym, owner, code, value in s.execute(q):
        f = get(sym)
        if code == "P":
            buyers.setdefault(sym, set()).add(owner)
            f["insider_buy_value"] += value or 0.0
        else:
            f["insider_sell_value"] += value or 0.0
    for c in fund_changes(s, symbol):
        if not c["symbol"]:
            continue
        f = get(c["symbol"])
        if c["action"] in ("new", "added"):
            f["funds_adding"].append(c["fund"])
        if c["action"] in ("reduced", "sold out"):
            f["funds_cutting"].append(c["fund"])
        if c["shares"] > 0:
            f["funds_holding"].append(c["fund"])
    q = (select(CongressTrade.symbol, CongressTrade.tx_type, CongressTrade.member)
         .where(CongressTrade.tx_date >= since, CongressTrade.symbol.is_not(None)))
    if symbol:
        q = q.where(CongressTrade.symbol == symbol)
    for sym, tx, member in s.execute(q):
        f = get(sym)
        (f["congress_buys"] if tx == "Purchase" else f["congress_sells"]).append(member)
    from db.models import GovTrade

    # administration officials (OGE 278-T); the trade date may be unreadable on scanned reports
    when = func.coalesce(GovTrade.tx_date, GovTrade.filed_at)
    q = (select(GovTrade.symbol, GovTrade.tx_type, GovTrade.person, when)
         .where(when >= since, GovTrade.symbol.is_not(None), GovTrade.tx_type.in_(("Purchase", "Sale", "Sale (partial)"))))
    if symbol:
        q = q.where(GovTrade.symbol == symbol)
    for sym, tx, person, d in s.execute(q):
        f = get(sym)
        (f["gov_buys"] if tx == "Purchase" else f["gov_sells"]).append(f"{person} ({d})")
    return _finish(facts, buyers)


def smart_facts_all(s: Session, days: int = 90) -> dict[str, dict]:
    """Smart-money facts for every symbol in one pass (used by the daily Ideas run)."""
    return _collect(s, date.today() - timedelta(days=days), None)


def smart_facts(s: Session, symbol: str, days: int = 90) -> dict:
    """Facts for one symbol (ticker detail / watchlist signals)."""
    return _collect(s, date.today() - timedelta(days=days), symbol).get(symbol) or _empty_facts()
