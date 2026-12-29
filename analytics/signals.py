"""Rule-based signals per investing profile.

One set of indicators is computed per ticker; each rule turns an indicator into a
score from -2 (sell/avoid) to +2 (buy/accumulate) in a category. A profile
weights the categories differently, so the same data reads differently for a
dividend investor than for a short-term trader. Every signal carries the
numbers behind it. This is a research aid, not financial advice.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from analytics.adjust import adjust, split_adjusted_dividends
from analytics.data import load_dividends, load_fundamentals, load_prices, load_splits, latest_snapshot
from analytics.indicators import (
    annualised_volatility,
    atr,
    max_drawdown,
    pct_change_over,
    rsi,
    sma,
    week52,
)
from analytics.valuation import dividend_yield_series, eps_fx, key_numbers, pe_series
from db.models import SignalHistory, Ticker, utcnow


@dataclass(frozen=True)
class Profile:
    key: str
    label: str
    horizon: str
    description: str
    weights: dict[str, float]
    verdicts: tuple[str, str, str]  # (positive, neutral, negative)


PROFILES: dict[str, Profile] = {p.key: p for p in [
    Profile("dividend", "Dividend income", "years",
            "Buy when the yield is high versus the stock's own history and the dividend looks safe "
            "and growing; trim when the yield is unusually low or the dividend is at risk.",
            {"income": 3, "valuation": 2, "quality": 1.5, "position": 1, "trend": 0.5,
             "momentum": 0.25, "overextension": 0.5, "risk": 1, "smart_money": 0.75, "industry": 0.5},
            ("Accumulate", "Hold", "Trim / review")),
    Profile("long_term", "Long-term (value / growth)", "years",
            "Buy good businesses when they are cheap versus their own valuation history; "
            "review when valuation is stretched or quality deteriorates.",
            {"valuation": 3, "quality": 2, "position": 1, "trend": 1, "momentum": 0.5,
             "income": 0.5, "overextension": 0.5, "risk": 1, "smart_money": 1.5, "industry": 1},
            ("Accumulate", "Hold", "Trim / review")),
    Profile("medium", "Medium-term swing", "weeks to months",
            "Trade with the trend: buy pullbacks in uptrends, avoid or exit downtrends; "
            "valuation is only a filter.",
            {"trend": 3, "momentum": 2.5, "overextension": 1.5, "position": 0.5, "valuation": 0.75,
             "risk": 1, "quality": 0.25, "smart_money": 1, "industry": 1.5},
            ("Buy setup", "Wait", "Sell / avoid")),
    Profile("short", "Short-term / margin", "days to weeks",
            "Momentum and trend with strict risk control. Margin magnifies losses: every entry "
            "needs a stop-loss, and high volatility counts heavily against a trade.",
            {"momentum": 3, "trend": 2.5, "overextension": 2, "risk": 3, "position": 0.5, "smart_money": 0.5,
             "industry": 1},
            ("Buy setup", "Wait", "Sell / avoid")),
    Profile("contrarian", "Contrarian", "months to a few years",
            "Buy good companies while they are out of favour (well off their highs, oversold, cheap versus "
            "their own history) and sell as they recover. Quality guardrails cap likely value traps at Hold.",
            {"contrarian": 3, "valuation": 2.5, "quality": 1.5, "smart_money": 1, "income": 0.5, "risk": 0.5},
            ("Accumulate", "Wait", "Avoid / take profit")),
]}

# Contrarian value-trap guardrails (FR-55); overridden by settings "contrarian"
GUARDRAILS = {"require_profit_or_fcf": True, "max_debt_to_equity": 200.0, "no_dividend_cut": True}

THRESHOLD = 0.4  # weighted score needed for a buy/sell verdict (range -2..+2)


@dataclass
class Signal:
    category: str
    name: str
    score: float  # -2 .. +2
    detail: str


@dataclass
class Assessment:
    symbol: str
    profile: str
    verdict: str
    score: float  # weighted, -2 .. +2
    coverage: float  # share of the profile's weight that had data
    signals: list[Signal]
    levels: dict[str, float | None] = field(default_factory=dict)
    level_notes: list[str] = field(default_factory=list)
    capped: list[str] = field(default_factory=list)  # guardrails that held the verdict at neutral

    @property
    def stance(self) -> int:
        return 1 if self.score >= THRESHOLD else -1 if self.score <= -THRESHOLD else 0

    def reasons(self, n: int = 3) -> list[Signal]:
        w = PROFILES[self.profile].weights
        ranked = sorted((s for s in self.signals if s.score and w.get(s.category)),
                        key=lambda s: -abs(s.score) * w.get(s.category, 0))
        return ranked[:n]


# ---------------------------------------------------------------- indicators
def _f(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def percentile_of(series: pd.Series, value: float) -> float:
    return float((series < value).mean())


def compute_indicators(s: Session, symbol: str, years: int = 10, facts: dict | None = None,
                       peers: dict | None = None) -> dict | None:
    since = date.today() - timedelta(days=int(365.25 * years) + 30)
    prices = load_prices(s, symbol, since)
    if len(prices) < 30:
        return None
    divs, splits = load_dividends(s, symbol, since), load_splits(s, symbol, since)
    fund = load_fundamentals(s, symbol)
    snap = latest_snapshot(s, symbol)
    k = key_numbers(s, symbol)
    t = s.get(Ticker, symbol)
    adj = adjust(prices, divs, splits)
    tr, sc = adj["adj_close"], adj["split_close"]
    scale = float(adj["close"].iloc[-1] / tr.iloc[-1])  # total-return series -> today's price units

    ind: dict = {"symbol": symbol, "sector": t.sector if t else None, "currency": t.currency if t else None,
                 "price": float(adj["close"].iloc[-1]), "price_date": adj.index[-1].date().isoformat(),
                 "bars": len(adj)}
    s50, s200 = sma(sc, 50), sma(sc, 200)
    ind["sma50"], ind["sma200"] = _f(s50.iloc[-1]), _f(s200.iloc[-1])
    if ind["sma200"]:
        ind["dist_sma200"] = ind["price"] / ind["sma200"] - 1
        cross = (s50 > s200).dropna()
        ind["golden"] = bool(cross.iloc[-1]) if not cross.empty else None
        changes = cross.ne(cross.shift()).iloc[1:]
        last_change = changes[changes].index.max() if changes.any() else None
        ind["cross_days"] = int((cross.index[-1] - last_change).days) if last_change is not None else None
    ind["rsi14"] = _f(rsi(sc).iloc[-1])
    a = atr(adj["adj_high"] * scale, adj["adj_low"] * scale, tr * scale)
    ind["atr14"] = _f(a.iloc[-1])
    ind["ret_1m"] = pct_change_over(tr, 30)
    ind["ret_3m"] = pct_change_over(tr, 91)
    ind["ret_12m"] = pct_change_over(tr, 365)
    month_ago = tr[tr.index <= tr.index[-1] - pd.Timedelta(days=30)]
    year_ago = tr[tr.index <= tr.index[-1] - pd.Timedelta(days=365)]
    ind["mom_12_1"] = (float(month_ago.iloc[-1] / year_ago.iloc[-1] - 1)
                       if len(month_ago) and len(year_ago) else None)
    ind["vol20"] = annualised_volatility(tr, 20)
    ind["maxdd_1y"] = max_drawdown(tr, 365)
    ind["w52_low"], ind["w52_high"], ind["w52_pos"] = week52(sc)
    vol = adj["volume"].dropna()
    ind["volume_ratio"] = (float(vol.tail(5).mean() / vol.tail(50).mean())
                           if len(vol) >= 50 and vol.tail(50).mean() else None)

    # valuation vs own history
    ind["pe"] = k.pe
    pe = pe_series(adj, fund, eps_fx(s, symbol)).dropna()
    if len(pe) >= 250:
        ind["pe_median"] = float(pe.median())
        ind["pe_hist_years"] = round(len(pe) / 252, 1)
        ind["pe_pct"] = percentile_of(pe, float(pe.iloc[-1]))
        ind["pe_p30"], ind["pe_p80"] = float(pe.quantile(0.3)), float(pe.quantile(0.8))
        ind["pe_hist_now"] = float(pe.iloc[-1])
    ind["forward_pe"] = _f(snap.get("forwardPE"))
    ind["eps_negative"] = k.pe_nm

    # income
    dy = dividend_yield_series(adj, divs, splits)
    ind["yield"] = k.dividend_yield
    ind["pays_dividend"] = bool(len(divs) and divs.index[-1] >= adj.index[-1] - pd.Timedelta(days=400))
    if ind["pays_dividend"] and not dy.empty:
        valid = dy[dy.index >= divs.index[0] + pd.Timedelta(days=365)]
        valid = valid[valid > 0]
        if len(valid) >= 250:
            ind["yield_hist_years"] = round(len(valid) / 252, 1)
            ind["yield_pct"] = percentile_of(valid, float(dy.iloc[-1]))
            ind["yield_p20"], ind["yield_p70"] = float(valid.quantile(0.2)), float(valid.quantile(0.7))
        ind["ttm_div"] = float(dy.iloc[-1] * sc.iloc[-1])
        yearly = split_adjusted_dividends(divs, splits)
        yearly = yearly.groupby(yearly.index.year).sum()
        full = yearly[yearly.index < adj.index[-1].year]
        if len(full) >= 2:
            ind["div_cut"] = bool(full.iloc[-1] < 0.9 * full.iloc[-2])
        if len(full) >= 6 and full.iloc[-6] > 0:
            ind["div_cagr5"] = float((full.iloc[-1] / full.iloc[-6]) ** (1 / 5) - 1)

    # quality
    for m in ("payoutRatio", "debtToEquity", "returnOnEquity", "profitMargins"):
        ind[m] = _f(snap.get(m))
    ind["fcf"] = _f(snap.get("freeCashflow"))
    ind["short_pct"] = _f(snap.get("shortPercentOfFloat"))
    from config import load_settings

    ind["guardrails"] = {**GUARDRAILS, **(load_settings().get("contrarian") or {})}

    # smart money (insiders, famous investors' 13F, Congress)
    if facts is None:
        from ingestion.smart_money import smart_facts

        facts = smart_facts(s, symbol)
    ind["smart"] = facts

    # industry peers and sector cycle (latest daily snapshot)
    if peers is None:
        from analytics.industries import peer_context

        peers = peer_context(s, symbol)
    ind["peers"] = peers
    return ind


# ---------------------------------------------------------------- rules
def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:+.1f}%"


def rules(ind: dict) -> list[Signal]:
    out: list[Signal] = []
    add = lambda cat, name, score, detail: out.append(Signal(cat, name, float(score), detail))  # noqa: E731
    is_financial = (ind.get("sector") or "").lower().startswith("financial")

    # valuation
    if ind.get("pe_pct") is not None:
        p = ind["pe_pct"]
        score = 2 if p <= 0.2 else 1 if p <= 0.35 else -2 if p >= 0.8 else -1 if p >= 0.65 else 0
        add("valuation", "P/E vs own history", score,
            f"P/E {ind['pe_hist_now']:.1f} is at the {p * 100:.0f}th percentile of its "
            f"{ind['pe_hist_years']}-year range (30th pct {ind['pe_p30']:.1f}, 80th {ind['pe_p80']:.1f}).")
    elif ind.get("eps_negative"):
        add("valuation", "Earnings", -1, "Trailing earnings per share are negative, so the price is not "
                                         "supported by profits.")
    pc = ind.get("peers") or {}
    group = f"{pc.get('group')} ({pc.get('market')})" if pc else ""
    if pc.get("pe_pct") is not None:
        p = pc["pe_pct"]
        score = 1.5 if p <= 0.2 else 0.5 if p <= 0.35 else -1.5 if p >= 0.8 else -0.5 if p >= 0.65 else 0
        add("valuation", "P/E vs industry peers", score,
            f"P/E {pc['pe']:.1f} vs a median of {pc['median_pe']:.1f} across {pc['pe_peers']} {group} stocks: "
            f"cheaper than {(1 - p) * 100:.0f}% of them.")
    if pc.get("pb_pct") is not None and pc.get("sector") in ("Financials", "Real Estate"):
        p = pc["pb_pct"]
        score = 1.5 if p <= 0.2 else 0.5 if p <= 0.35 else -1.5 if p >= 0.8 else -0.5 if p >= 0.65 else 0
        add("valuation", "Price/book vs industry peers", score,
            f"P/B {pc['pb']:.2f} vs a median of {pc['median_pb']:.2f} across {pc['pb_peers']} {group} stocks "
            f"(book value matters more than earnings for banks, insurers and REITs).")
    if ind.get("pe") and ind.get("forward_pe"):
        if ind["forward_pe"] < ind["pe"] * 0.85:
            add("valuation", "Expected earnings growth", 0.5,
                f"Forward P/E {ind['forward_pe']:.1f} vs trailing {ind['pe']:.1f}: analysts expect earnings to rise.")
        elif ind["forward_pe"] > ind["pe"] * 1.15:
            add("valuation", "Expected earnings decline", -0.5,
                f"Forward P/E {ind['forward_pe']:.1f} vs trailing {ind['pe']:.1f}: earnings expected to fall.")

    # income
    if not ind.get("pays_dividend"):
        add("income", "No dividend", -2, "Pays no regular dividend.")
    else:
        if ind.get("yield_pct") is not None:
            p = ind["yield_pct"]
            score = 2 if p >= 0.8 else 1 if p >= 0.65 else -2 if p <= 0.1 else -1 if p <= 0.25 else 0
            add("income", "Yield vs own history", score,
                f"Yield {ind['yield'] * 100:.2f}% is at the {p * 100:.0f}th percentile of its "
                f"{ind['yield_hist_years']}-year range (20th pct {ind['yield_p20'] * 100:.2f}%, "
                f"70th {ind['yield_p70'] * 100:.2f}%).")
        if ind.get("div_cut"):
            add("income", "Dividend cut", -2, "Last full year's dividends were more than 10% below the year before.")
        if ind.get("div_cagr5") is not None:
            g = ind["div_cagr5"]
            add("income", "Dividend growth (5y)", 1 if g > 0.05 else -1 if g < 0 else 0,
                f"Dividends per share grew {_pct(g)} a year over 5 years.")
        pr = ind.get("payoutRatio")
        if pr is not None and pr > 0:
            add("income", "Payout ratio", -1 if pr > 0.9 else 0.5 if pr < 0.6 else 0,
                f"Pays out {pr * 100:.0f}% of earnings" + (" - little room if profits dip." if pr > 0.9 else "."))

    # quality
    roe, pm, de = ind.get("returnOnEquity"), ind.get("profitMargins"), ind.get("debtToEquity")
    if roe is not None:
        add("quality", "Return on equity", 1 if roe > 0.15 else -1 if roe < 0.05 else 0, f"ROE {roe * 100:.1f}%.")
    if pm is not None and pm < 0:
        add("quality", "Profit margin", -1, f"Loss-making: margin {pm * 100:.1f}%.")
    if de is not None and not is_financial:
        add("quality", "Debt", -1 if de > 200 else 0.5 if de < 50 else 0, f"Debt/equity {de:.0f}%.")

    # trend
    if ind.get("sma200"):
        above = ind["price"] > ind["sma200"]
        add("trend", "Price vs 200-day average", 1 if above else -1,
            f"Price is {abs(ind['dist_sma200']) * 100:.1f}% {'above' if above else 'below'} its 200-day average "
            f"({ind['sma200']:.2f}).")
        if ind.get("golden") is not None:
            fresh = ind.get("cross_days") is not None and ind["cross_days"] <= 30
            label = "Golden cross" if ind["golden"] else "Death cross"
            add("trend", label, (1.5 if fresh else 1) * (1 if ind["golden"] else -1),
                f"50-day average is {'above' if ind['golden'] else 'below'} the 200-day"
                + (f", crossed {ind['cross_days']} days ago." if fresh else "."))

    # momentum
    if ind.get("mom_12_1") is not None:
        m = ind["mom_12_1"]
        add("momentum", "12-month momentum", 1 if m > 0.1 else -1 if m < -0.1 else 0,
            f"Total return {_pct(m)} over the 12 months to a month ago.")
    if ind.get("ret_3m") is not None:
        m = ind["ret_3m"]
        add("momentum", "3-month return", 1 if m > 0.05 else -1 if m < -0.05 else 0, f"3-month total return {_pct(m)}.")
    if ind.get("volume_ratio") and ind.get("ret_1m") is not None and ind["volume_ratio"] > 1.8:
        down = ind["ret_1m"] < -0.05
        add("momentum", "Volume spike", -1 if down else 0.5,
            f"Last week's volume is {ind['volume_ratio']:.1f}x the 50-day average while the price "
            f"moved {_pct(ind['ret_1m'])} in a month ({'heavy selling' if down else 'strong interest'}).")

    # overextension
    if ind.get("rsi14") is not None:
        r = ind["rsi14"]
        add("overextension", "RSI (14)", 1 if r < 30 else -1 if r > 70 else 0,
            f"RSI {r:.0f}" + (" - oversold." if r < 30 else " - overbought." if r > 70 else " - neutral."))
    if ind.get("dist_sma200") is not None:
        d = ind["dist_sma200"]
        if d > 0.25:
            add("overextension", "Stretched above trend", -1, f"{d * 100:.0f}% above the 200-day average; "
                                                               "pullbacks are common from here.")
        elif d < -0.25:
            add("overextension", "Far below trend", 0.5, f"{-d * 100:.0f}% below the 200-day average.")

    # position in 52-week range
    if ind.get("w52_pos") is not None:
        p = ind["w52_pos"]
        add("position", "52-week range", 1 if p < 0.15 else -0.5 if p > 0.9 else 0,
            f"At {p * 100:.0f}% of the 52-week range ({ind['w52_low']:.2f} - {ind['w52_high']:.2f}).")

    # smart money
    sm = ind.get("smart") or {}
    if sm.get("insider_buyers"):
        n, v = sm["insider_buyers"], sm.get("insider_buy_value") or 0
        who = "1 insider" if n == 1 else f"{n} insiders"
        add("smart_money", "Insider buying", 2 if n >= 3 else 1,
            f"{who} bought shares on the open market in the last 90 days (about ${v:,.0f}).")
    elif sm.get("insider_sell_value", 0) > 10_000_000:
        add("smart_money", "Insider selling", -0.5,
            f"Insiders sold about ${sm['insider_sell_value']:,.0f} in 90 days and none bought "
            "(selling is often routine, so this is a weak signal).")
    adding, cutting = sm.get("funds_adding") or [], sm.get("funds_cutting") or []
    if adding:
        add("smart_money", "Famous investors adding", 1.5 if len(adding) >= 2 else 1,
            "Added or opened a position last quarter: " + ", ".join(adding) + " (13F, delayed up to 45 days).")
    if cutting and not adding:
        add("smart_money", "Famous investors cutting", -1 if len(cutting) >= 2 else -0.5,
            "Reduced or sold last quarter: " + ", ".join(cutting) + ".")
    if sm.get("gov_buys"):
        add("smart_money", "Administration officials buying", 0.5,
            "Bought by " + "; ".join(sm["gov_buys"][:4]) + " (OGE 278-T reports, filed up to 45 days after the "
            "trade; often managed accounts, so a weak signal).")
    elif sm.get("gov_sells") and len(sm["gov_sells"]) >= 2:
        add("smart_money", "Administration officials selling", -0.25,
            "Sold by " + "; ".join(sm["gov_sells"][:4]) + " (OGE 278-T; sales are often for ethics divestment).")
    if len(sm.get("congress_buys") or []) >= 2:
        add("smart_money", "Congress buying", 0.5,
            f"Bought by {len(sm['congress_buys'])} House members in 90 days: "
            + ", ".join(sm["congress_buys"][:4]) + ".")

    # industry
    if pc.get("ret6_pct") is not None:
        p = pc["ret6_pct"]
        add("industry", "Strength within industry", 1 if p >= 0.8 else -1 if p <= 0.2 else 0,
            f"6-month return {_pct(pc['ret_6m'])} beats {p * 100:.0f}% of {pc['ret6_peers']} {group} stocks.")
    if pc.get("phase") in ("Early", "Mid", "Late", "Downturn"):
        ph = pc["phase"]
        top = max(pc.get("phase_reasons") or [], key=lambda r: r["points"] if r["supports"] == ph else -1,
                  default=None)
        add("industry", "Sector cycle", {"Early": 1, "Mid": 0.5, "Late": -0.5, "Downturn": -1}[ph],
            f"{pc['sector']} ({pc['market']}) looks {ph.lower()}-cycle"
            + (f": {top['text'][0].lower()}{top['text'][1:]}" if top else "."))

    # contrarian: out of favour, judged with the opposite sign to trend and momentum
    if ind.get("w52_high") and ind.get("price"):
        dd = ind["price"] / ind["w52_high"] - 1
        add("contrarian", "Fall from 52-week high", 2 if dd <= -0.4 else 1.5 if dd <= -0.25 else 0.5 if dd <= -0.15
            else -1 if dd >= -0.05 else 0, f"{dd * 100:+.0f}% from the 52-week high ({ind['w52_high']:.2f}).")
    if ind.get("rsi14") is not None:
        r = ind["rsi14"]
        add("contrarian", "Oversold", 1 if r < 30 else 0.5 if r < 40 else -1 if r > 70 else 0,
            f"RSI {r:.0f}" + (" - heavily sold." if r < 30 else " - weak." if r < 40 else
                             " - overbought: little left to recover." if r > 70 else "."))
    if ind.get("dist_sma200") is not None:
        d = ind["dist_sma200"]
        add("contrarian", "Below long-term trend", 1 if d < -0.15 else 0.5 if d < -0.05 else -1 if d > 0.15 else 0,
            f"{abs(d) * 100:.0f}% {'below' if d < 0 else 'above'} the 200-day average.")
    if sm.get("insider_buyers") and ind.get("w52_high") and ind["price"] / ind["w52_high"] - 1 <= -0.15:
        add("contrarian", "Insiders buying the fall", 1.5,
            f"{sm['insider_buyers']} insider(s) bought in the last 90 days while the price was well off its high.")
    if pc.get("ret6_pct") is not None and pc["ret6_pct"] <= 0.2:
        add("contrarian", "Industry laggard", 1,
            f"6-month return {_pct(pc['ret_6m'])} is in the bottom {max(pc['ret6_pct'], 0.01) * 100:.0f}% of "
            f"{pc['ret6_peers']} {group} stocks.")
    if ind.get("short_pct") is not None and ind["short_pct"] > 0.15:
        add("contrarian", "Heavily shorted", 0.5,
            f"{ind['short_pct'] * 100:.0f}% of the float is sold short: widely disliked (a squeeze is possible, "
            "but short sellers may also be right).")

    # risk
    if ind.get("vol20") is not None:
        v = ind["vol20"]
        add("risk", "Volatility", -2 if v > 0.6 else -1 if v > 0.4 else 0.5 if v < 0.2 else 0,
            f"Annualised volatility {v * 100:.0f}% over 20 days.")
    if ind.get("maxdd_1y") is not None and ind["maxdd_1y"] < -0.35:
        add("risk", "Drawdown", -1, f"Fell {ind['maxdd_1y'] * 100:.0f}% peak-to-trough in the last year.")
    return out


# ---------------------------------------------------------------- scoring
def assess(ind: dict, profile_key: str, sigs: list[Signal] | None = None) -> Assessment:
    prof = PROFILES[profile_key]
    sigs = sigs if sigs is not None else rules(ind)
    by_cat: dict[str, list[float]] = {}
    for sg in sigs:
        by_cat.setdefault(sg.category, []).append(sg.score)
    total_w = sum(prof.weights.values())
    used_w = sum(w for c, w in prof.weights.items() if c in by_cat and w)
    score = (sum(w * (sum(by_cat[c]) / len(by_cat[c])) for c, w in prof.weights.items() if c in by_cat and w)
             / used_w) if used_w else 0.0
    capped = guardrail_failures(ind) if profile_key == "contrarian" else []
    if capped and score >= THRESHOLD:
        score = THRESHOLD - 0.01  # held at neutral: likely value trap
    verdict = prof.verdicts[0 if score >= THRESHOLD else 2 if score <= -THRESHOLD else 1]
    a = Assessment(ind["symbol"], profile_key, verdict, round(score, 2),
                   round(used_w / total_w, 2) if total_w else 0.0,
                   [sg for sg in sigs if prof.weights.get(sg.category)], capped=capped)
    a.levels, a.level_notes = suggest_levels(ind, profile_key)
    if capped:
        a.level_notes.insert(0, "Held at " + prof.verdicts[1] + " by the value-trap guardrails: " + "; ".join(capped))
    return a


def guardrail_failures(ind: dict) -> list[str]:
    """Contrarian value-trap checks (FR-55); each failure is a reason the buy is withheld."""
    g = ind.get("guardrails") or GUARDRAILS
    out = []
    fcf = ind.get("fcf")
    if g.get("require_profit_or_fcf") and ind.get("eps_negative") and not (fcf is not None and fcf > 0):
        out.append("losing money with no positive free cash flow")
    de, limit = ind.get("debtToEquity"), g.get("max_debt_to_equity")
    if limit and de is not None and de > float(limit) and not (ind.get("sector") or "").lower().startswith("financial"):
        out.append(f"debt/equity {de:.0f}% above {float(limit):.0f}%")
    if g.get("no_dividend_cut") and ind.get("div_cut"):
        out.append("cut its dividend in the last full year")
    return out


def suggest_levels(ind: dict, profile_key: str) -> tuple[dict[str, float | None], list[str]]:
    price, notes = ind["price"], []
    lv: dict[str, float | None] = {"buy_below": None, "sell_above": None, "stop": None, "target": None}
    if profile_key == "dividend" and ind.get("ttm_div") and ind.get("yield_p70"):
        lv["buy_below"] = ind["ttm_div"] / ind["yield_p70"]
        lv["sell_above"] = ind["ttm_div"] / ind["yield_p20"]
        notes.append(f"Buy below: price where the trailing dividend ({ind['ttm_div']:.3f}) yields "
                     f"{ind['yield_p70'] * 100:.2f}% (70th percentile of its history). Sell above: yield "
                     f"falls to {ind['yield_p20'] * 100:.2f}% (20th percentile).")
    elif profile_key == "long_term" and ind.get("pe_p30") and ind.get("pe_hist_now"):
        lv["buy_below"] = price * ind["pe_p30"] / ind["pe_hist_now"]
        lv["sell_above"] = price * ind["pe_p80"] / ind["pe_hist_now"]
        notes.append(f"Buy below: price at which P/E falls to {ind['pe_p30']:.1f} (30th percentile of its "
                     f"history) on current earnings. Sell above: P/E reaches {ind['pe_p80']:.1f} (80th).")
    elif profile_key in ("medium", "short") and ind.get("atr14"):
        a = ind["atr14"]
        mult, reward = (2.0, 2.0) if profile_key == "medium" else (1.5, 2.0)
        stop = price - mult * a
        if profile_key == "medium" and ind.get("sma50") and ind["sma50"] < price:
            lv["buy_below"] = ind["sma50"]
            notes.append(f"Buy below: pullback to the 50-day average ({ind['sma50']:.2f}).")
        lv["stop"] = stop
        lv["target"] = price + reward * (price - stop)
        notes.append(f"Stop: {mult:g} x ATR ({a:.2f}) below the price. Target: {reward:g}:1 reward to risk. "
                     f"Risk per share {price - stop:.2f} ({(price - stop) / price * 100:.1f}%).")
        if profile_key == "short":
            notes.append("On margin, size the position so a stop-out loses no more than 1-2% of your "
                         "capital; leverage multiplies that loss.")
    elif profile_key == "contrarian":
        lv["buy_below"] = price
        targets = []
        if ind.get("sma200") and ind["sma200"] > price:
            targets.append((ind["sma200"], f"back to the 200-day average ({ind['sma200']:.2f})"))
        if ind.get("pe_median") and ind.get("pe_hist_now") and ind["pe_hist_now"] < ind["pe_median"]:
            targets.append((price * ind["pe_median"] / ind["pe_hist_now"],
                            f"P/E back to its median ({ind['pe_median']:.1f})"))
        if targets:
            lv["target"], why = min(targets)
            notes.append(f"Recovery target: {why}, the nearer of the recovery levels.")
        stop = price * 0.75
        if ind.get("atr14"):
            stop = max(stop, price - 3 * ind["atr14"])
        lv["stop"] = stop
        notes.append(f"Buy zone: at or below today's price. Hard stop {stop:.2f} ({(stop / price - 1) * 100:.0f}%, "
                     "3 x ATR, at most 25%). Time stop: review if the target is not reached within 12 months.")
    if not any(lv.values()):
        notes.append("Not enough history to suggest levels for this profile.")
    return lv, notes


def evaluate(s: Session, symbol: str, facts: dict | None = None,
             years: int = 10, peers: dict | None = None) -> dict[str, Assessment] | None:
    """Assessments for every profile (indicators computed once)."""
    ind = compute_indicators(s, symbol, years=years, facts=facts, peers=peers)
    if ind is None:
        return None
    sigs = rules(ind)
    return {k: assess(ind, k, sigs) for k in PROFILES}


def record_history(s: Session, results: dict[str, Assessment]) -> int:
    """Store a row whenever a ticker's verdict for a profile changes."""
    added = 0
    for key, a in results.items():
        last = s.scalar(select(SignalHistory).where(SignalHistory.symbol == a.symbol,
                                                    SignalHistory.profile == key)
                        .order_by(SignalHistory.id.desc()).limit(1))
        if last is None or last.verdict != a.verdict:
            s.add(SignalHistory(symbol=a.symbol, profile=key, verdict=a.verdict, score=a.score,
                                recorded_at=utcnow()))
            added += 1
    return added


def assessment_dict(a: Assessment) -> dict:
    d = asdict(a)
    d["stance"] = a.stance
    return d
