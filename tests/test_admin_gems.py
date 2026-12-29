from datetime import date

import pandas as pd
import pytest
from sqlalchemy import select

from analytics.gems import GemRules, screen
from analytics.industries import attention_scores
from analytics.signals import rules
from db.models import GovDoc, GovTrade, Ticker
from db.session import session_scope
from ingestion import oge
from ingestion.smart_money import smart_facts

ELECTRONIC = """Lutnick, Howard - Page 2
Transactions
# DESCRIPTION TYPE DATE NOTIFICATION
RECEIVED OVER
30 DAYS AGO
AMOUNT
1 Cantor Fitzgerald, L.P See Endnote Sale 10/06/2025 No Over $50,000,000
3 BGC Group, Inc. (BGC) Class B See Endnote Sale 10/06/2025 No Over $50,000,000
4 Tangible Benefits, LLC See Endnote Sale (partial) 10/06/2025 No $250,001 -
$500,000
5 Apple Inc. Purchase 09/30/2025 Yes $15,001 - $50,000
PART # ENDNOTE
Transactions 1 This transaction was entered into May 16, 2025, in accordance with my Ethics Agreement
"""

# lines as OCR'd from a scanned report
SCANNED = """Tranuctlons
33 PENNSYLVANIA ST 1ST RFDG 2025 B BIE 5.00 % Duo Au<> 15 2027 lourchaso 8/312026 Yes $15,001 - SS0.000
OGE Form 278-T (Updated February 2024)
Donald J Trump Page 03 of 18
34 COPPERAS COVE TX COMB TAX REV CTF PARTN 08 8/E 8/0 5.00 % Duo Aue 15 2027 lourchaso 81412026 Yes $15 001 - $50 000
35 ELECTRONIC ARTS INC salo 8/512026 Yos $15 001 • $50 000
36 VOLUSIA CNTY FL SCH BRO CTF PARTN RFDG REV BIE 5.00 % Duo Au<> 1, 2027
\"\"\"\"\"\"
8/4/2026 Yos $50 001 - $100 000
37 VANGUARD SHORT-TERM BOND INDEX FUND ETF SHARES sale 8/10h026 Yos $1 000 D01 • $5 000,0D0
38 MICROSOFT CORP lourchaso 8/1017026 Yos $1 000 001 • $5 000 000
"""


def test_parse_electronic_278t():
    rows = oge.parse_rows(ELECTRONIC, date(2025, 12, 10))
    assert [r["n"] for r in rows] == [1, 3, 4, 5]
    assert rows[0] == {"n": 1, "asset": "Cantor Fitzgerald, L.P", "tx_type": "Sale", "tx_date": date(2025, 10, 6),
                       "amount_min": 50_000_001.0, "amount_max": None}
    assert rows[2]["tx_type"] == "Sale (partial)" and (rows[2]["amount_min"], rows[2]["amount_max"]) == (250_001, 500_000)
    assert rows[3]["asset"] == "Apple Inc." and rows[3]["tx_type"] == "Purchase"


def test_parse_scanned_278t_best_effort():
    rows = {r["n"]: r for r in oge.parse_rows(SCANNED, date(2026, 10, 8))}
    assert sorted(rows) == [33, 34, 35, 36, 37, 38]
    assert rows[33]["tx_date"] == date(2026, 8, 31) and rows[33]["amount_max"] == 50_000  # "SS0.000"
    assert rows[34]["tx_date"] == date(2026, 8, 4)  # "81412026": both slashes read as 1
    assert rows[35]["tx_type"] == "Sale" and rows[35]["amount_min"] == 15_001  # "•" as the dash
    assert rows[36]["tx_date"] == date(2026, 8, 4) and rows[36]["tx_type"] == "Unknown"  # date on a wrapped line
    assert rows[37]["tx_date"] == date(2026, 8, 10) and rows[37]["amount_min"] == 1_000_001  # "8/10h026"
    assert rows[38]["tx_type"] == "Purchase" and rows[38]["tx_date"] == date(2026, 8, 10)  # "8/1017026"
    assert oge.asset_class(rows[33]["asset"]) == "Bond" and oge.asset_class(rows[38]["asset"]) == "Stock / other"


def test_update_officials_maps_tickers_and_records_request_only(db_path, monkeypatch):
    with session_scope(db_path) as s:
        s.add_all([Ticker(symbol="BGC", name="BGC Group, Inc.", market="US"),
                   Ticker(symbol="AAPL", name="Apple Inc.", market="US")])
    listed = [
        {"name": "Lutnick, Howard", "title": "Secretary", "agency": "Commerce", "doc_date": "2025-12-10",
         "kind": "278 Transaction", "url": "https://x/ABC.pdf", "doc_id": "A" * 32},
        {"name": "Lutnick, Howard", "title": "Secretary", "agency": "Commerce", "doc_date": "2025-11-01",
         "kind": "278 Transaction", "url": None, "on_request": True, "doc_id": "req|Lutnick|2025-11-01|1"},
        {"name": "Lutnick, Howardine", "title": "Other", "agency": "X", "doc_date": "2025-11-01",
         "kind": "278 Transaction", "url": "https://x/other.pdf", "doc_id": "B" * 32},  # different person
    ]

    class Resp:
        content = b"pdf"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(oge, "list_documents", lambda search, timeout=30: listed)
    monkeypatch.setattr(oge.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(oge, "pdf_text", lambda content: ELECTRONIC)
    people = [{"oge_name": "Lutnick, Howard", "role": "Commerce Secretary", "group": "Cabinet", "enabled": True}]
    with session_scope(db_path) as s:
        r = oge.update_officials(s, people)
        assert r == {"documents": 2, "trades": 4, "request_only": 1, "errors": {}}
        assert oge.update_officials(s, people)["documents"] == 0  # already processed
        mapped = dict(s.execute(select(GovTrade.asset, GovTrade.symbol)).all())
        assert mapped["BGC Group, Inc. (BGC) Class B"] == "BGC" and mapped["Apple Inc."] == "AAPL"
        assert mapped["Cantor Fitzgerald, L.P"] is None
        assert s.get(GovDoc, "req|Lutnick|2025-11-01|1").status == "request_only"


def test_official_purchase_becomes_signal_reason(db_path):
    with session_scope(db_path) as s:
        s.add(GovTrade(doc_id="d", person="Bessent, Scott", group="Cabinet", asset="Apple Inc.", symbol="AAPL",
                       tx_type="Purchase", tx_date=date.today(), filed_at=date.today(), provider="oge"))
    with session_scope(db_path) as s:
        facts = smart_facts(s, "AAPL")
    assert facts["gov_buys"] and "Bessent" in facts["gov_buys"][0]
    names = {sg.name for sg in rules({"symbol": "AAPL", "price": 1.0, "smart": facts, "peers": {}})}
    assert "Administration officials buying" in names


def test_attention_and_gems_screen():
    df = pd.DataFrame([
        # small, ignored, profitable and cheap
        {"symbol": "GEM", "market": "US", "sector": "Industrials", "analysts": 2, "dollar_volume": 3e6, "inst_pct": 0.3,
         "market_cap": 5e8, "roe": 0.18, "profit_margin": 0.12, "fcf": 4e7, "debt_to_equity": 40, "pe": 11.0,
         "pe_pct_industry": 0.2, "pe_pct_own": 0.3, "peg": 0.9, "coverage": 1.0},
        # popular giant
        {"symbol": "BIG", "market": "US", "sector": "Industrials", "analysts": 40, "dollar_volume": 2e9, "inst_pct": 0.8,
         "market_cap": 9e11, "roe": 0.3, "profit_margin": 0.2, "fcf": 1e10, "debt_to_equity": 50, "pe": 25.0,
         "pe_pct_industry": 0.6, "pe_pct_own": 0.7, "peg": 2.0, "coverage": 1.0},
        # ignored but losing money and thinly traded
        {"symbol": "TRAP", "market": "US", "sector": "Industrials", "analysts": 1, "dollar_volume": 1.2e6,
         "inst_pct": 0.1, "market_cap": 2e8, "roe": -0.1, "profit_margin": -0.05, "fcf": -1e6, "debt_to_equity": 300,
         "pe": None, "pe_pct_industry": None, "pe_pct_own": None, "peg": None, "coverage": 0.7},
    ])
    df["attention"] = attention_scores(df)
    assert df.set_index("symbol")["attention"].idxmax() == "BIG"
    res = screen(df, GemRules(max_attention=0.7, min_dollar_volume=1e6, min_coverage=0.6))
    assert list(res["symbol"]) == ["GEM", "TRAP"]  # BIG is too well followed
    gem, trap = res.iloc[0], res.iloc[1]
    assert gem["q_ok"] and gem["v_ok"] and not trap["q_ok"]
    assert trap["thin"] and not gem["thin"]
    assert any("Debt/equity 300%" in c[1] and c[2] is False for c in trap["checks"])


@pytest.mark.parametrize("text,expected", [("$1,000,001 - $5,000,000", (1_000_001, 5_000_000)),
                                           ("Over $1,000,000", (1_000_001, None)),
                                           ("$1000001-$5 000 000", (1_000_001, 5_000_000)),
                                           ("$100 001 -$250 000", (100_001, 250_000))])
def test_amount_ranges(text, expected):
    assert oge._amount(text) == expected
