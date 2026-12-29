"""Emerging trends: theme momentum from news mentions and basket returns, and rising terms
in the news (v2 FR-76..FR-79, FR-87).

Mentions are counted in every stored headline (company and market news) as a share of that
week's headlines, so a busier news week doesn't look like a hotter theme. Weekly statistics are
kept even after old news is pruned. Basket returns are equal-weight total returns versus SPY.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from analytics.adjust import adjust
from analytics.data import load_dividends, load_prices, load_splits
from db.models import News, ThemeStat

BENCH = "SPY"
STOPWORDS = set("""a an and are as at be been but by can could did do does for from had has have he her his how i if in
into is it its just may more most new no not now of on one or our out over says said she so than that the their them
then there these they this to up us was we were what when which who why will with would you your after amid about
again against all also any back before being below between both down during each few further here off once only other
own same some such too under until very via vs while year years week weeks month months today stock stocks shares share
market markets inc corp co ltd plc company companies price prices report reports quarter q1 q2 q3 q4 first second third
investors investor analyst analysts buy sell rating ratings target time get got make makes made big top best higher
lower high low rise rises rose fall falls fell gain gains jump jumps drop drops surge surges rally rallies slump news
update live day days says could set sets see sees look looks what's here's it's""".split())


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def keyword_pattern(keywords: list[str]) -> re.Pattern | None:
    words = [re.escape(k.strip()) for k in keywords if k and k.strip()]
    if not words:
        return None
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(words, key=len, reverse=True)) + r")(?![A-Za-z0-9])", re.I)


def load_headlines(s: Session, since: datetime) -> pd.DataFrame:
    rows = s.execute(select(News.published_at, News.headline, News.summary, News.symbol, News.url)
                     .where(News.published_at >= since)).all()
    df = pd.DataFrame(rows, columns=["published_at", "headline", "summary", "symbol", "url"])
    if not df.empty:
        df = df.drop_duplicates("headline")
        df["text"] = df["headline"].fillna("") + " " + df["summary"].fillna("")
        df["week"] = pd.to_datetime(df["published_at"]).dt.date.map(_monday)
    return df


def _weekly_returns(s: Session, symbols: list[str], since: date) -> pd.DataFrame:
    """Weekly (Friday-to-Friday) total returns per symbol, indexed by the week's Monday."""
    out = {}
    for sym in symbols:
        prices = load_prices(s, sym, since - timedelta(days=10))
        if len(prices) < 5:
            continue
        tr = adjust(prices, load_dividends(s, sym), load_splits(s, sym))["adj_close"]
        wk = tr.resample("W-FRI").last().pct_change().dropna()
        wk.index = [_monday(d.date()) for d in wk.index]
        out[sym] = wk
    return pd.DataFrame(out)


def update_theme_stats(s: Session, themes: list[dict], weeks: int = 13, today: date | None = None) -> int:
    """Recompute the last `weeks` weeks of mentions and basket returns for every theme."""
    today = today or date.today()
    start = _monday(today) - timedelta(weeks=weeks - 1)
    news = load_headlines(s, datetime.combine(start, datetime.min.time()))
    totals = news.groupby("week").size() if not news.empty else pd.Series(dtype=int)
    bench = _weekly_returns(s, [BENCH], start).get(BENCH, pd.Series(dtype=float))
    written = 0
    for t in themes:
        pat = keyword_pattern(t["keywords"])
        hits = news[news["text"].str.contains(pat)] if pat is not None and not news.empty else news.iloc[0:0]
        counts = hits.groupby("week").size() if not hits.empty else pd.Series(dtype=int)
        rets = _weekly_returns(s, t["tickers"], start)
        basket = rets.mean(axis=1) if not rets.empty else pd.Series(dtype=float)
        for i in range(weeks):
            wk = start + timedelta(weeks=i)
            s.merge(ThemeStat(theme=t["name"], week=wk, mentions=int(counts.get(wk, 0)),
                              headlines=int(totals.get(wk, 0)),
                              basket_return=float(basket[wk]) if wk in basket.index and pd.notna(basket[wk]) else None,
                              bench_return=float(bench[wk]) if wk in bench.index and pd.notna(bench[wk]) else None,
                              members=int(rets.loc[wk].notna().sum()) if wk in rets.index else 0))
            written += 1
    return written


def theme_frame(s: Session) -> pd.DataFrame:
    rows = s.execute(select(ThemeStat)).scalars().all()
    cols = ["theme", "week", "mentions", "headlines", "basket_return", "bench_return", "members"]
    return pd.DataFrame([{c: getattr(r, c) for c in cols} for r in rows], columns=cols)


def _compound(x: pd.Series) -> float | None:
    x = x.dropna()
    return float((1 + x).prod() - 1) if len(x) else None


def momentum(stats: pd.DataFrame, today: date | None = None) -> pd.DataFrame:
    """Per theme: 12- and 4-week basket return vs SPY, mention share now vs before, and whether
    momentum is speeding up or fading (FR-77, FR-87)."""
    if stats.empty:
        return pd.DataFrame()
    today = today or date.today()
    this_week = _monday(today)
    rows = []
    for theme, g in stats.groupby("theme"):
        g = g[g["week"] < this_week].sort_values("week")  # complete weeks only
        last12, last4, prev8 = g.tail(12), g.tail(4), g.tail(12).head(8)
        b12, s12 = _compound(last12["basket_return"]), _compound(last12["bench_return"])
        b4, s4 = _compound(last4["basket_return"]), _compound(last4["bench_return"])
        ex12 = b12 - s12 if b12 is not None and s12 is not None else None
        ex4 = b4 - s4 if b4 is not None and s4 is not None else None
        share_now = last4["mentions"].sum() / last4["headlines"].sum() if last4["headlines"].sum() else None
        share_before = prev8["mentions"].sum() / prev8["headlines"].sum() if prev8["headlines"].sum() else None
        buzz = ((share_now + 0.002) / (share_before + 0.002)) if share_now is not None and share_before is not None else None
        # acceleration: last 4 weeks' excess return versus the 12-week pace (a third of it)
        accel = ex4 - ex12 / 3 if ex4 is not None and ex12 is not None else None
        if accel is None:
            outlook = None
        elif accel > 0.01 and (buzz is None or buzz >= 0.9):
            outlook = "Accelerating"
        elif accel < -0.01 or (buzz is not None and buzz < 0.6):
            outlook = "Fading"
        else:
            outlook = "Steady"
        rows.append({"theme": theme, "excess_12w": ex12, "excess_4w": ex4, "basket_12w": b12,
                     "mentions_4w": int(last4["mentions"].sum()), "share_4w": share_now, "share_prev8w": share_before,
                     "buzz": buzz, "acceleration": accel, "outlook": outlook,
                     "members": int(g["members"].max()) if len(g) else 0})
    df = pd.DataFrame(rows)
    return df.sort_values("excess_12w", ascending=False, na_position="last")


def _terms(text: str) -> set[str]:
    words = [w for w in re.findall(r"[a-z][a-z0-9'\-]+", text.lower()) if len(w) >= 3]
    words = [w.strip("'-") for w in words]
    uni = {w for w in words if w not in STOPWORDS and not w.isdigit()}
    bi = {f"{a} {b}" for a, b in zip(words, words[1:]) if a not in STOPWORDS and b not in STOPWORDS}
    return uni | bi


def rising_terms(s: Session, themes: list[dict], recent_days: int = 7, base_days: int = 56,
                 min_count: int = 3, top: int = 25, today: date | None = None) -> pd.DataFrame:
    """Words and phrases appearing in many more headlines lately than in the 8 weeks before (FR-78)."""
    today = today or date.today()
    cut = datetime.combine(today - timedelta(days=recent_days), datetime.min.time())
    news = load_headlines(s, cut - timedelta(days=base_days))
    if news.empty:
        return pd.DataFrame(columns=["term", "recent", "baseline", "lift", "examples"])
    news["published_at"] = pd.to_datetime(news["published_at"])
    recent, base = news[news["published_at"] >= cut], news[news["published_at"] < cut]
    if recent.empty:
        return pd.DataFrame(columns=["term", "recent", "baseline", "lift", "examples"])
    known = {k.lower() for t in themes for k in t["keywords"]} | {t["name"].lower() for t in themes}
    rc = Counter(term for h in recent["headline"].fillna("") for term in _terms(h))
    bc = Counter(term for h in base["headline"].fillna("") for term in _terms(h))
    nr, nb = max(len(recent), 1), max(len(base), 1)
    rows = []
    for term, c in rc.items():
        if c < min_count or term in known:
            continue
        expected = bc.get(term, 0) / nb * nr
        lift = (c + 1) / (expected + 1)
        if lift < 2:
            continue
        ex = [h for h in recent["headline"] if term in h.lower()][:3]
        rows.append({"term": term, "recent": c, "baseline": int(bc.get(term, 0)), "lift": round(lift, 1),
                     "examples": ex})
    df = pd.DataFrame(rows, columns=["term", "recent", "baseline", "lift", "examples"])
    if df.empty:
        return df
    # drop single words that only appear inside a listed phrase
    phrases = [t for t in df["term"] if " " in t]
    df = df[~df["term"].map(lambda t: " " not in t and any(t in p.split() and rc[p] >= rc[t] * 0.8 for p in phrases))]
    return df.sort_values(["lift", "recent"], ascending=False).head(top)


def theme_headlines(s: Session, theme: dict, days: int = 30, limit: int = 30) -> pd.DataFrame:
    news = load_headlines(s, datetime.combine(date.today() - timedelta(days=days), datetime.min.time()))
    pat = keyword_pattern(theme["keywords"])
    if news.empty or pat is None:
        return news
    hits = news[news["text"].str.contains(pat)].sort_values("published_at", ascending=False)
    return hits.head(limit)


__all__ = ["update_theme_stats", "theme_frame", "momentum", "rising_terms", "theme_headlines", "keyword_pattern"]
