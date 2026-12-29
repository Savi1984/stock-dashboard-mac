"""Portfolio maths: positions (average cost), split-adjusted holdings, dividends, value history.

Quantities and prices are recorded as traded. If a stock splits after a trade, the
share count is multiplied from the split date on (cost basis is unchanged), so
holdings always line up with the raw prices and dividends we store.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from analytics.data import load_dividends, load_prices, load_splits
from db.models import FxRate, Ticker, Transaction

# Some exchanges quote in minor units (pence, agorot, cents).
MINOR_UNITS = {"GBp": ("GBP", 0.01), "GBX": ("GBP", 0.01), "ILA": ("ILS", 0.01), "ZAc": ("ZAR", 0.01)}


def major_currency(ccy: str | None) -> tuple[str | None, float]:
    """(ISO currency, multiplier to convert a quoted amount into it)."""
    if ccy in MINOR_UNITS:
        return MINOR_UNITS[ccy]
    return (ccy.upper() if ccy else None), 1.0


# ---------------------------------------------------------------- positions
@dataclass
class Position:
    symbol: str
    quantity: float = 0.0
    cost_basis: float = 0.0  # in the listing's quoted currency
    realized: float = 0.0
    fees: float = 0.0
    first_trade: date | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def avg_cost(self) -> float | None:
        return self.cost_basis / self.quantity if self.quantity > 1e-12 else None


def _splits_between(splits: pd.Series, after: pd.Timestamp, upto: pd.Timestamp) -> float:
    """Product of split ratios dated in (after, upto]."""
    if splits is None or splits.empty:
        return 1.0
    sel = splits[(splits.index > after) & (splits.index <= upto)]
    return float(sel.prod()) if not sel.empty else 1.0


def build_position(symbol: str, trades: pd.DataFrame, splits: pd.Series, as_of: date) -> Position:
    """Average-cost position from trades (columns: trade_date, side, quantity, price, fees).

    A split dated on a trade day applies before that day's trades (the trade is
    assumed to be at the post-split price), matching quantity_series().
    """
    pos = Position(symbol)
    last: pd.Timestamp | None = None
    order = ["trade_date", "id"] if "id" in trades else ["trade_date"]
    for t in trades.sort_values(order).itertuples():
        d = pd.Timestamp(t.trade_date)
        if last is not None:
            pos.quantity *= _splits_between(splits, last, d)
        last = d
        fees = float(t.fees or 0)
        pos.fees += fees
        pos.first_trade = pos.first_trade or d.date()
        if t.side == "BUY":
            pos.quantity += float(t.quantity)
            pos.cost_basis += float(t.quantity) * float(t.price) + fees
            continue
        qty = float(t.quantity)
        if qty > pos.quantity + 1e-9:
            pos.warnings.append(f"Sell of {qty:g} on {d.date()} exceeds the {pos.quantity:g} shares held.")
            qty = pos.quantity
        if pos.quantity > 0:
            cost_out = pos.cost_basis * qty / pos.quantity
            pos.realized += qty * float(t.price) - fees - cost_out
            pos.cost_basis -= cost_out
            pos.quantity -= qty
    if last is not None:
        pos.quantity *= _splits_between(splits, last, pd.Timestamp(as_of))
    if pos.quantity < 1e-9:
        pos.quantity, pos.cost_basis = 0.0, 0.0
    return pos


def quantity_series(trades: pd.DataFrame, splits: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Shares held at the close of each date in `index` (split-adjusted)."""
    if trades.empty or len(index) == 0:
        return pd.Series(0.0, index=index)
    events: list[tuple[pd.Timestamp, int, float, str]] = []
    for t in trades.itertuples():
        events.append((pd.Timestamp(t.trade_date), 1, float(t.quantity), t.side))
    for d, r in (splits if splits is not None else pd.Series(dtype=float)).items():
        events.append((pd.Timestamp(d), 0, float(r), "SPLIT"))  # split applies before same-day trades
    events.sort(key=lambda e: (e[0], e[1]))
    qty, points = 0.0, {}
    for d, _, v, kind in events:
        if kind == "SPLIT":
            qty *= v
        elif kind == "BUY":
            qty += v
        else:
            qty = max(0.0, qty - v)
        points[d] = qty
    steps = pd.Series(points).sort_index()
    return steps.reindex(steps.index.union(index)).ffill().fillna(0.0).reindex(index)


def dividends_received(trades: pd.DataFrame, splits: pd.Series, dividends: pd.Series,
                       price_index: pd.DatetimeIndex) -> pd.Series:
    """Estimated gross dividends: shares held the day before each ex-date x raw amount."""
    if dividends is None or dividends.empty or trades.empty:
        return pd.Series(dtype=float)
    held_before = {}
    for ex, amount in dividends.items():
        prior = price_index[price_index < ex]
        if len(prior) == 0:
            continue
        q = quantity_series(trades, splits, pd.DatetimeIndex([prior[-1]])).iloc[0]
        if q > 0:
            held_before[ex] = q * float(amount)
    return pd.Series(held_before, dtype=float)


# ---------------------------------------------------------------- loading
def load_transactions(s: Session, symbol: str | None = None) -> pd.DataFrame:
    q = select(Transaction).order_by(Transaction.trade_date, Transaction.id)
    if symbol:
        q = q.where(Transaction.symbol == symbol)
    rows = [{"id": t.id, "symbol": t.symbol, "trade_date": t.trade_date, "side": t.side,
             "quantity": t.quantity, "price": t.price, "fees": t.fees or 0.0, "currency": t.currency,
             "note": t.note, "missing": t.missing_details or ""} for t in s.scalars(q)]
    for r in rows:  # price not known yet: the market close on the trade date stands in for it
        if "price" in r["missing"].split(","):
            r["price"] = placeholder_price(s, r["symbol"], r["trade_date"]) or 0.0
    return pd.DataFrame(rows, columns=["id", "symbol", "trade_date", "side", "quantity", "price", "fees",
                                       "currency", "note", "missing"])


MISSING_FIELDS = ("date", "price", "fees")


def _missing_warning(trades: pd.DataFrame) -> list[str]:
    if "missing" not in trades:
        return []
    fields = sorted({f for m in trades["missing"] for f in str(m or "").split(",") if f})
    n = int((trades["missing"].fillna("") != "").sum())
    if not n:
        return []
    return [f"{n} trade(s) still missing {', '.join(fields)}: figures use placeholders "
            "(date recorded, market close that day, no fees) until you fill them in under Trades."]


def placeholder_price(s: Session, symbol: str, on: date) -> float | None:
    """Close on or before `on` (else the latest close): stands in for a price not known yet."""
    prices = load_prices(s, symbol)
    if prices.empty:
        return None
    before = prices[prices.index <= pd.Timestamp(on)]
    return float((before if not before.empty else prices)["close"].iloc[-1])


def fx_series(s: Session, ccy: str | None, home: str) -> pd.Series | None:
    """Units of `home` per 1 unit of the quoted currency, by date (minor units handled)."""
    major, mult = major_currency(ccy)
    if major is None:
        return None
    if major == home:
        return pd.Series({pd.Timestamp("1900-01-01"): mult})
    rows = s.execute(select(FxRate.date, FxRate.rate).where(FxRate.base == major, FxRate.quote == home)
                     .order_by(FxRate.date)).all()
    if not rows:
        return None
    return pd.Series([r[1] * mult for r in rows], index=pd.to_datetime([r[0] for r in rows]))


def fx_at(series: pd.Series | None, when: pd.Timestamp | None = None) -> float | None:
    if series is None or series.empty:
        return None
    if when is None:
        return float(series.iloc[-1])
    prior = series[series.index <= when]
    return float(prior.iloc[-1]) if not prior.empty else float(series.iloc[0])


@dataclass
class Holding:
    symbol: str
    name: str | None
    currency: str | None
    sector: str | None
    quantity: float
    avg_cost: float | None
    cost_basis: float
    price: float | None
    prev_close: float | None
    market_value: float | None
    unrealized: float | None
    unrealized_pct: float | None
    realized: float
    dividends: float
    fees: float
    fx: float | None  # home per 1 quoted unit, latest
    first_trade: date | None
    warnings: list[str]

    @property
    def total_return(self) -> float:
        return (self.unrealized or 0.0) + self.realized + self.dividends

    def home(self, value: float | None) -> float | None:
        return None if value is None or self.fx is None else value * self.fx

    def as_dict(self) -> dict:
        return asdict(self) | {"total_return": self.total_return}


def _only(tx: pd.DataFrame, symbols) -> pd.DataFrame:
    return tx if symbols is None else tx[tx["symbol"].isin(list(symbols))]


def holdings(s: Session, home: str, as_of: date | None = None, symbols=None) -> list[Holding]:
    """Positions with values converted into `home` (pass a market's currency for a per-market view).
    `symbols` limits the result to those stocks."""
    as_of = as_of or date.today()
    tx = _only(load_transactions(s), symbols)
    out: list[Holding] = []
    for sym, trades in tx.groupby("symbol"):
        t = s.get(Ticker, sym)
        prices = load_prices(s, sym, min(trades["trade_date"]) - pd.Timedelta(days=10))
        splits, divs = load_splits(s, sym), load_dividends(s, sym)
        pos = build_position(sym, trades, splits, as_of)
        price = float(prices["close"].iloc[-1]) if not prices.empty else None
        prev = float(prices["close"].iloc[-2]) if len(prices) > 1 else None
        mv = pos.quantity * price if price is not None else None
        unreal = (mv - pos.cost_basis) if mv is not None and pos.quantity else (0.0 if not pos.quantity else None)
        divs_in = dividends_received(trades, splits, divs, prices.index) if not prices.empty else pd.Series(dtype=float)
        ccy = t.currency if t else (trades["currency"].dropna().iloc[0] if trades["currency"].notna().any() else None)
        out.append(Holding(
            symbol=sym, name=t.name if t else None, currency=ccy, sector=t.sector if t else None,
            quantity=pos.quantity, avg_cost=pos.avg_cost, cost_basis=pos.cost_basis, price=price,
            prev_close=prev, market_value=mv, unrealized=unreal,
            unrealized_pct=(unreal / pos.cost_basis) if unreal is not None and pos.cost_basis else None,
            realized=pos.realized, dividends=float(divs_in.sum()) if not divs_in.empty else 0.0,
            fees=pos.fees, fx=fx_at(fx_series(s, ccy, home)), first_trade=pos.first_trade,
            warnings=pos.warnings + ([] if price is not None else ["No price data yet."])
            + _missing_warning(trades),
        ))
    return out


def value_history(s: Session, home: str, symbols=None) -> pd.DataFrame:
    """Daily portfolio market value and net amount invested, in the home currency."""
    tx = _only(load_transactions(s), symbols)
    if tx.empty:
        return pd.DataFrame(columns=["value", "invested"])
    start = pd.Timestamp(min(tx["trade_date"]))
    values, invested = [], []
    for sym, trades in tx.groupby("symbol"):
        t = s.get(Ticker, sym)
        prices = load_prices(s, sym, start.date())
        if prices.empty:
            continue
        fx = fx_series(s, t.currency if t else None, home)
        if fx is None:
            continue
        fx_daily = fx.reindex(fx.index.union(prices.index)).ffill().bfill().reindex(prices.index)
        q = quantity_series(trades, load_splits(s, sym), prices.index)
        values.append((q * prices["close"] * fx_daily).rename(sym))
        flows = {}
        for tr in trades.itertuples():
            d = pd.Timestamp(tr.trade_date)
            amt = tr.quantity * tr.price + (tr.fees or 0) if tr.side == "BUY" else -(tr.quantity * tr.price - (tr.fees or 0))
            flows[d] = flows.get(d, 0.0) + amt * (fx_at(fx, d) or 0.0)
        invested.append(pd.Series(flows).sort_index().cumsum().reindex(prices.index, method="ffill").fillna(0.0))
    if not values:
        return pd.DataFrame(columns=["value", "invested"])
    v = pd.concat(values, axis=1).ffill().fillna(0.0).sum(axis=1)
    inv = pd.concat(invested, axis=1).ffill().fillna(0.0).sum(axis=1)
    return pd.DataFrame({"value": v, "invested": inv}).loc[lambda d: d.index >= start]


def benchmark_shadow(s: Session, home: str, bench: str, symbols=None) -> pd.Series:
    """What the same cash flows would be worth in the benchmark: every buy puts its cost (in `home`)
    into the benchmark on the trade date, every sell takes its proceeds out. Total return (dividends
    reinvested). Empty when the benchmark has no stored prices or no FX rate into `home`."""
    from analytics.adjust import adjust

    tx = _only(load_transactions(s), symbols)
    if tx.empty:
        return pd.Series(dtype=float)
    start = pd.Timestamp(min(tx["trade_date"]))
    prices = load_prices(s, bench, (start - pd.Timedelta(days=10)).date())
    if prices.empty:
        return pd.Series(dtype=float)
    adj = adjust(prices, load_dividends(s, bench), load_splits(s, bench))["adj_close"]
    bt = s.get(Ticker, bench)
    bfx = fx_series(s, bt.currency if bt else home, home)
    if bfx is None:
        return pd.Series(dtype=float)
    bfx_daily = bfx.reindex(bfx.index.union(adj.index)).ffill().bfill().reindex(adj.index)
    bench_home = adj * bfx_daily
    units: dict[pd.Timestamp, float] = {}
    for sym, trades in tx.groupby("symbol"):
        t = s.get(Ticker, sym)
        ccy = t.currency if t else next(iter(trades["currency"].dropna()), None)
        fx = fx_series(s, ccy, home)
        if fx is None:
            continue
        for tr in trades.itertuples():
            d = pd.Timestamp(tr.trade_date)
            amt = tr.quantity * tr.price + (tr.fees or 0) if tr.side == "BUY" else -(tr.quantity * tr.price - (tr.fees or 0))
            on = bench_home[bench_home.index <= d]
            px_ = float(on.iloc[-1]) if not on.empty else float(bench_home.iloc[0])
            units[d] = units.get(d, 0.0) + amt * (fx_at(fx, d) or 0.0) / px_
    if not units:
        return pd.Series(dtype=float)
    held = pd.Series(units).sort_index().cumsum().clip(lower=0)
    held = held.reindex(held.index.union(bench_home.index)).ffill().fillna(0.0).reindex(bench_home.index)
    return (held * bench_home)[lambda x: x.index >= start]


def currencies_needed(s: Session, home: str) -> set[str]:
    out = set()
    for ccy in s.scalars(select(Ticker.currency).distinct()):
        major, _ = major_currency(ccy)
        if major and major != home:
            out.add(major)
    return out


def statement_pairs_needed(s: Session) -> set[tuple[str, str]]:
    """(statement currency, listing currency) pairs where a company reports in another currency."""
    out = set()
    for fin, ccy in s.execute(select(Ticker.financial_currency, Ticker.currency).distinct()):
        fin_major, _ = major_currency(fin)
        major, _ = major_currency(ccy)
        if fin_major and major and fin_major != major:
            out.add((fin_major, major))
    return out
