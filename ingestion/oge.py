"""Administration officials' trades from OGE Form 278-T reports (v2 FR-69, FR-73, FR-75).

The Office of Government Ethics lists officials' disclosures through a JSON API behind its
"Officials' Individual Disclosures" search. Many reports are direct PDF downloads; others are
only available by request (OGE Form 201) and are recorded as such. Electronic reports
(Integrity.gov) have clean text; scanned ones (e.g. the President's) are OCR'd and noisy, so
rows are parsed best-effort and unreadable fields are left empty rather than guessed.
"""
from __future__ import annotations

import io
import logging
import re
from datetime import date, datetime, timedelta
from typing import Callable

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import ca_bundle
from db.models import GovDoc, GovTrade, Ticker, UniverseMember, utcnow

log = logging.getLogger(__name__)

API = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
REQUEST_FORM = "https://www.oge.gov/web/OGE.nsf/Officials%20Individual%20Disclosures%20Search%20Collection?OpenForm"
UA = {"User-Agent": "Mozilla/5.0 (personal stock research dashboard)"}
PROVIDER = "oge"

# Standard OGE value ranges (lower bounds); OCR'd amounts are snapped to the nearest one
RANGES = [(1_001, 15_000), (15_001, 50_000), (50_001, 100_000), (100_001, 250_000), (250_001, 500_000),
          (500_001, 1_000_000), (1_000_001, 5_000_000), (5_000_001, 25_000_000), (25_000_001, 50_000_000),
          (50_000_001, None)]
DATE = re.compile(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})\s*/?\s*(\d{4})(?!\d)")
DATE_OCR = re.compile(r"(?<![\d/])([1-9])1([0-3]?\d)/(\d{4})(?!\d)")  # "813/2026": the first slash read as 1
ROW_START = re.compile(r"^\s*(\d{1,4})\s+(?=\S)")
TICKER_IN_PARENS = re.compile(r"\(([A-Z]{1,5}(?:[.-][A-Z])?)\)")
BOND = re.compile(r"\d+\.\d+\s*%|\bDu[eo]\b|\bREV\b|\bBIE\b|\bB/E\b|\bBONDS?\b|\bNOTES?\b", re.I)
SECTION_END = re.compile(r"^\s*(PART\s+#|Endnotes|Summary of Contents|Privacy Act|OGE Form|Filer'?s? Name|"
                         r"Notification|Page \d+ of)", re.I)


# ---------------------------------------------------------------- listing
def list_documents(search: str, timeout: float = 30) -> list[dict]:
    """Disclosures matching a name search: [{name, title, agency, doc_date, kind, url, doc_id}]."""
    r = requests.get(API, params={"draw": 1, "start": 0, "length": 500, "search[value]": search},
                     headers=UA, timeout=timeout, verify=ca_bundle() or True)
    r.raise_for_status()
    out = []
    for row in r.json().get("data") or []:
        # "<a href='...pdf'>278 Transaction</a>" or "278 Transaction (<a href='...201 Request...'>Request this Document</a>)"
        cell = row.get("type") or ""
        plain = re.sub(r"<[^>]+>", "", cell).strip()
        on_request = "request" in plain.lower()
        kind = plain.split("(")[0].strip() or plain
        m = re.search(r"href='([^']+)'", cell)
        url = m.group(1).replace("\\/", "/") if m and not on_request else None
        found = re.search(r"/([0-9A-F]{32})/", url or "")
        doc_id = found.group(1) if found else f"req|{row.get('name')}|{row.get('docDate')}|{len(out)}"
        out.append({"name": row.get("name"), "title": row.get("title"), "agency": row.get("agency"),
                    "doc_date": (row.get("docDate") or "")[:10] or None, "kind": kind, "url": url,
                    "on_request": on_request, "doc_id": doc_id})
    return out


# ---------------------------------------------------------------- parsing
def _amount(text: str) -> tuple[float | None, float | None]:
    text = re.sub(r"(?<=[\d\s$])[ODo](?=[\dODo\s,.]|$)", "0", text)  # OCR: "$5 000 ODO"
    if re.search(r"\bover\b", text, re.I):
        nums = [int(re.sub(r"\D", "", n)) for n in re.findall(r"\d[\d,. ]*\d", text)]
        return (float(nums[0]) + 1 if nums else None), None
    nums = []
    for part in re.split(r"\s*(?:[-–•·~]|\bto\b)\s*|\s+(?=[$S]\s?\d)", text):
        digits = re.sub(r"\D", "", part)
        if digits:
            nums.append(int(digits))
    if not nums:
        return None, None
    lo = nums[0]
    # snap to the standard range whose lower bound is closest (OCR drops or adds digits)
    best = min(RANGES, key=lambda r: abs(r[0] - lo) / r[0])
    if abs(best[0] - lo) / best[0] > 0.2:
        return float(lo), float(nums[1]) if len(nums) > 1 else None
    return float(best[0]), float(best[1]) if best[1] else None


def _tx_type(tokens: list[str]) -> tuple[str | None, int]:
    """Transaction type from the words just before the date, and how many words it used."""
    if len(tokens) >= 2 and "partial" in tokens[-1].lower():
        return "Sale (partial)", 2
    t = tokens[-1].lower() if tokens else ""
    if "exch" in t:
        return "Exchange", 1
    if re.search(r"[s5]a[l1ijt][eo]", t):
        return "Sale", 1
    if re.search(r"rc[hl]|ch[ae]s|urch|rchas", t):  # OCR: lourchase, IDUrchaso, DUrcl\aSD, N•rchaSO
        return "Purchase", 1
    if t and re.fullmatch(r"[^A-Za-z0-9]+", t):  # unreadable mark in the type column
        return None, 1
    return None, 0


YES_NO = re.compile(r"(?<![A-Za-z])(Yes|No|Y[o0]s|V[o0]s|N[o0])(?![A-Za-z])", re.I)
OCR_DIGITS = str.maketrans({"o": "0", "O": "0", "D": "0", "l": "1", "I": "1", "i": "1", "|": "1", "S": "5",
                            "s": "5", "B": "8", "Z": "2"})
DATE_TWO_ONES = re.compile(r"(?<!\d)(1[0-2]|[1-9])1([12]\d|3[01]|[1-9])1(20\d\d)(?!\d)")  # 81412026 = 8/4/2026


def _tx_type_before_date(tokens: list[str]) -> tuple[str | None, int]:
    """Type word within the last three tokens before Yes/No; returns (type, tokens from it to the end)."""
    for back in range(1, min(4, len(tokens) + 1)):
        typ, used = _tx_type(tokens[:len(tokens) - back + 1])
        if typ:
            return typ, back + used - 1
    # no readable type: the last token is the (garbled) date if it has digits
    return None, 1 if tokens and re.search(r"\d", tokens[-1]) else 0


def _plausible(d: date | None, around: date | None) -> bool:
    return d is not None and (around is None or around - timedelta(days=400) <= d <= around + timedelta(days=1))


def _salvage(text: str, around: date) -> date | None:
    """Last resort for garbled dates ("8/10h026", "8/617026"): strip the year suffix, then read month/day."""
    s = re.sub(r"[^0-9/]", "", text.translate(OCR_DIGITS))
    for year in (around.year, around.year - 1):
        suffix = str(year)[-3:]
        if not s.endswith(suffix):
            continue
        core = s[:-3]
        for _ in range(3):  # stray separator digits left from "/2" read as "17", "1", "7"...
            parts = [p for p in core.split("/") if p]
            cands = [parts] if len(parts) == 2 else ([[core[:1], core[1:]], [core[:2], core[2:]]] if len(parts) == 1 else [])
            for m, d in cands:
                if m.isdigit() and d.isdigit() and 1 <= int(m) <= 12 and 1 <= int(d) <= 31:
                    try:
                        found = date(year, int(m), int(d))
                    except ValueError:
                        continue
                    if _plausible(found, around):
                        return found
            if core and core[-1] in "/127":
                core = core[:-1]
    return None


def _parse_date(text: str, around: date | None = None) -> date | None:
    """A transaction date from possibly OCR-garbled text; None if it cannot be read with confidence.
    `around` (the filing date) rejects impossible readings and fixes an OCR'd year."""
    if not text:
        return None
    for candidate in (text, text.translate(OCR_DIGITS)):
        for rx in (DATE, DATE_OCR, DATE_TWO_ONES):
            m = rx.search(candidate)
            if not m:
                continue
            mo, dy, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
            for y in ([yr] + ([around.year, around.year - 1] if around else [])):
                try:
                    d = date(y, mo, dy)
                except ValueError:
                    continue
                if _plausible(d, around):
                    return d
    return _salvage(text, around) if around else None


def _find_date(t: str):
    """(match, date) for the first transaction date in a row's text, or (None, None)."""
    for rx in (DATE, DATE_OCR):
        m = rx.search(t)
        if m:
            try:
                return m, date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            except ValueError:
                return m, None
    return None, None


def parse_rows(text: str, around: date | None = None) -> list[dict]:
    """Transaction rows from a 278-T's text: number, description, type, date, amount range.
    `around` is the filing date, used to reject or repair OCR'd dates."""
    rows, current, last_n = [], None, 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = ROW_START.match(line)
        # a new row: a numbered line with a date, or the next number in sequence (the date may wrap)
        if m and (_find_date(line[m.end():])[0] or int(m.group(1)) == last_n + 1):
            if current:
                rows.append(current)
            current = {"n": int(m.group(1)), "text": line[m.end():]}
            last_n = current["n"]
            continue
        if current is None:
            continue
        if SECTION_END.match(line):
            rows.append(current)
            current = None
        elif len(current["text"]) < 400:  # wrapped description, date or amount
            current["text"] += " " + line
    if current:
        rows.append(current)

    out = []
    for r in rows:
        t = r["text"].replace("See Endnote", " ")
        # every row ends "<type> <date> <Yes|No> <amount>": split on the Yes/No column before the amount
        money = re.search(r"\$|\bS\d|\bover\b", t, re.I)
        markers = [m for m in YES_NO.finditer(t[:money.start()] if money else t)]
        if markers:
            pre, after = t[:markers[-1].start()].split(), t[markers[-1].end():]
            tx_type, used = _tx_type_before_date(pre)
            date_tokens = pre[len(pre) - used + (1 if tx_type else 0):] if used else []
            desc_tokens = pre[:len(pre) - used]
            tx_date = _parse_date(" ".join(date_tokens), around)
        else:
            d, tx_date = _find_date(t)
            if d is None:
                continue
            tx_date = tx_date if _plausible(tx_date, around) else _parse_date(d.group(0), around)
            pre, after = t[:d.start()].split(), t[d.end():]
            tx_type, used = _tx_type(pre)
            desc_tokens = pre[:len(pre) - used]
        desc = " ".join(desc_tokens)
        lo, hi = _amount(after.strip())
        out.append({"n": r["n"], "asset": re.sub(r"\s*\.{2,}$", "", desc).strip(" -~•"), "tx_type": tx_type or "Unknown", "tx_date": tx_date,
                    "amount_min": lo, "amount_max": hi})
    return out


def asset_class(asset: str) -> str:
    return "Bond" if BOND.search(asset) else "Stock / other"


def map_symbols(s: Session, assets: list[str]) -> dict[str, str]:
    """Asset -> ticker: a "(TICKER)" that we store, else a unique exact company-name match (FR-73)."""
    from ingestion.smart_money import norm_name

    known = set(s.scalars(select(Ticker.symbol)))
    by_name: dict[str, set[str]] = {}
    for sym, name in s.execute(select(Ticker.symbol, Ticker.name)):
        if name:
            by_name.setdefault(norm_name(name), set()).add(sym)
    for sym, name in s.execute(select(UniverseMember.symbol, UniverseMember.name)):
        if name:
            by_name.setdefault(norm_name(name), set()).add(sym)
    out = {}
    for a in assets:
        m = TICKER_IN_PARENS.search(a)
        if m and m.group(1).replace(".", "-") in known:
            out[a] = m.group(1).replace(".", "-")
            continue
        hits = by_name.get(norm_name(re.sub(r"\(.*?\)|Class [A-Z]\b|Common Stock|Shares in .*", " ", a)))
        if hits and len(hits) == 1:
            out[a] = next(iter(hits))
    return out


def pdf_text(content: bytes) -> str:
    from pypdf import PdfReader

    return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(content)).pages)


# ---------------------------------------------------------------- update
def update_officials(s: Session, people: list[dict], progress: Callable[[str], None] = lambda m: None,
                     should_cancel: Callable[[], bool] = lambda: False) -> dict:
    """Fetch new 278-T reports for each configured official with `oge_name`."""
    known = set(s.scalars(select(GovDoc.doc_id)))
    docs_added = trades = request_only = 0
    errors: dict[str, str] = {}
    for person in people:
        if not person.get("enabled", True) or not person.get("oge_name"):
            continue
        if should_cancel():
            break
        name = person["oge_name"]
        progress(f"OGE: {name}")
        try:
            listed = [d for d in list_documents(person.get("search") or name.split(",")[0])
                      if d["name"] == name and "transaction" in d["kind"].lower()]
        except Exception as exc:  # noqa: BLE001 - one person failing must not stop the rest
            errors[name] = str(exc)
            log.warning("oge list failed", extra={"person": name, "error": str(exc)})
            continue
        for d in listed:
            if d["doc_id"] in known:
                continue
            filed = date.fromisoformat(d["doc_date"]) if d["doc_date"] else None
            doc = GovDoc(doc_id=d["doc_id"], person=name, title=d["title"], agency=d["agency"], filed_at=filed,
                         url=d["url"], status="request_only", n_trades=0, fetched_at=utcnow())
            if d["url"]:
                try:
                    r = requests.get(d["url"], headers=UA, timeout=60, verify=ca_bundle() or True)
                    r.raise_for_status()
                    text = pdf_text(r.content)
                    rows = parse_rows(text, filed) if len(text.strip()) > 200 else []
                    doc.status = "ok" if rows else ("no_text" if len(text.strip()) <= 200 else "no_trades")
                except Exception as exc:  # noqa: BLE001
                    log.info("oge report failed", extra={"doc": d["doc_id"], "error": str(exc)})
                    doc.status, rows = "error", []
                symbols = map_symbols(s, [x["asset"] for x in rows])
                for x in rows:
                    s.add(GovTrade(doc_id=d["doc_id"], person=name, role=person.get("role") or d["title"],
                                   group=person.get("group"), asset=x["asset"][:500], symbol=symbols.get(x["asset"]),
                                   asset_class=asset_class(x["asset"]), tx_type=x["tx_type"], tx_date=x["tx_date"],
                                   amount_min=x["amount_min"], amount_max=x["amount_max"], filed_at=filed,
                                   url=d["url"], provider=PROVIDER))
                doc.n_trades = len(rows)
                trades += len(rows)
            else:
                request_only += 1
            s.add(doc)
            known.add(d["doc_id"])
            docs_added += 1
            s.commit()  # progress is written from another connection
    return {"documents": docs_added, "trades": trades, "request_only": request_only, "errors": errors}


__all__ = ["list_documents", "parse_rows", "map_symbols", "update_officials", "asset_class", "REQUEST_FORM",
           "datetime"]
