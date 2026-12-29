"""Hidden gems: good, reasonably priced companies that few people follow (v2 FR-64..FR-68).

Works on the daily valuation snapshot (analytics.industries), which stores each stock's
attention score (analyst coverage, traded value, institutional ownership and size, ranked
within its market) and quality inputs. Every check is shown, passed or failed.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

FINANCIAL_SECTORS = ("Financials", "Real Estate")  # debt/equity is not meaningful here


@dataclass
class GemRules:
    max_attention: float = 0.35  # 0 = least followed in its market
    min_dollar_volume: float = 1_000_000  # median 20-day traded value, listing currency (FR-67)
    min_coverage: float = 0.6  # share of inputs with data (FR-68)
    min_roe: float = 0.10
    max_debt_to_equity: float = 150.0  # percent
    max_peer_pct: float = 0.5  # P/E percentile within industry peers
    max_own_pct: float = 0.5  # P/E percentile within its own history
    max_peg: float = 1.5


def _checks(r: pd.Series, rules: GemRules) -> list[tuple[str, str, bool | None]]:
    """(group, text, passed) for each check; passed None when there is no data."""
    def val(k):
        v = r.get(k)
        return None if v is None or pd.isna(v) else float(v)

    roe, pm, de, fcf = val("roe"), val("profit_margin"), val("debt_to_equity"), val("fcf")
    pe, peer, own, peg = val("pe"), val("pe_pct_industry"), val("pe_pct_own"), val("peg")
    out = [
        ("quality", f"Return on equity {roe * 100:.0f}% (needs {rules.min_roe * 100:.0f}%+)" if roe is not None
         else "Return on equity: no data", None if roe is None else roe >= rules.min_roe),
        ("quality", f"Profit margin {pm * 100:.1f}%" if pm is not None else "Profit margin: no data",
         None if pm is None else pm > 0),
        ("quality", f"Free cash flow {'positive' if fcf and fcf > 0 else 'negative'}" if fcf is not None
         else "Free cash flow: no data", None if fcf is None else fcf > 0),
    ]
    if r.get("sector") not in FINANCIAL_SECTORS:
        out.append(("quality", f"Debt/equity {de:.0f}% (max {rules.max_debt_to_equity:.0f}%)" if de is not None
                    else "Debt/equity: no data", None if de is None else de <= rules.max_debt_to_equity))
    out += [
        ("value", "Positive earnings" if pe else "Negative or no earnings", bool(pe)),
        ("value", f"P/E cheaper than {(1 - peer) * 100:.0f}% of industry peers" if peer is not None
         else "P/E vs peers: no data", None if peer is None else peer <= rules.max_peer_pct),
        ("value", f"P/E at the {own * 100:.0f}th percentile of its own history" if own is not None
         else "P/E vs own history: no data", None if own is None else own <= rules.max_own_pct),
        ("value", f"PEG {peg:.2f}" if peg is not None else "PEG: no data",
         None if peg is None else peg <= rules.max_peg),
    ]
    return out


def screen(val: pd.DataFrame, rules: GemRules | None = None) -> pd.DataFrame:
    """Stocks passing the attention, liquidity and coverage filters, ranked by checks passed."""
    rules = rules or GemRules()
    if val.empty:
        return val.assign(gem_score=[], quality=[], value=[], checks=[], thin=[])
    df = val[(val["attention"].notna()) & (val["attention"] <= rules.max_attention)
             & (val["dollar_volume"].fillna(0) >= rules.min_dollar_volume)
             & (val["coverage"].fillna(0) >= rules.min_coverage)].copy()
    rows = []
    for _, r in df.iterrows():
        checks = _checks(r, rules)
        q = [c for c in checks if c[0] == "quality"]
        v = [c for c in checks if c[0] == "value"]
        q_pass, v_pass = sum(c[2] is True for c in q), sum(c[2] is True for c in v)
        rows.append({"quality": f"{q_pass}/{len(q)}", "value": f"{v_pass}/{len(v)}",
                     "gem_score": round(q_pass / len(q) + v_pass / len(v) + (1 - float(r["attention"])) * 0.5, 3),
                     "checks": checks, "q_ok": q_pass == len(q) and len(q) > 0, "v_ok": v_pass >= 2,
                     "thin": float(r["dollar_volume"]) < rules.min_dollar_volume * 2})
    extra = pd.DataFrame(rows, index=df.index)
    return pd.concat([df, extra], axis=1).sort_values(["gem_score", "symbol"], ascending=[False, True])


__all__ = ["GemRules", "screen"]
