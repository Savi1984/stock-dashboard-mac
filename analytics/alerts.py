"""Price alerts near my saved levels, and exit rules on open positions (v2 FR-58..FR-62).

Checked against the latest daily close after each update. An alert fires once when its
condition becomes true and re-arms when the condition clears, so a price hovering below a
stop does not raise a new alert every day.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from analytics.adjust import adjust
from analytics.data import load_prices, load_splits
from config import load_settings
from db.models import Alert, AlertCondition, ExitRule, PriceDaily, Target, Ticker, Transaction, utcnow

log = logging.getLogger(__name__)

RULE_TYPES = {"target": "Target price", "stop": "Stop-loss price", "trailing": "Trailing stop (% below peak)",
              "time": "Time stop (days held)", "signal": "Signal turns Sell"}
KIND_LABELS = {"near_buy": "Near my buy price", "cross_buy": "At/below my buy price",
               "near_sell": "Near my sell price", "cross_sell": "At/above my sell price",
               "near_stop": "Near my stop-loss", "cross_stop": "Stop-loss hit",
               "exit_target": "Exit rule: target", "exit_stop": "Exit rule: stop", "exit_trailing": "Exit rule: trailing stop",
               "exit_time": "Exit rule: time stop", "exit_signal": "Exit rule: signal"}


@dataclass
class Condition:
    key: str
    symbol: str
    kind: str
    met: bool
    message: str
    price: float | None
    level: float | None
    price_date: date | None


def open_since(s: Session) -> dict[str, date]:
    """For each open position: the date it was opened (last time the holding went from zero to positive)."""
    out: dict[str, date] = {}
    qty: dict[str, float] = {}
    rows = s.execute(select(Transaction.symbol, Transaction.trade_date, Transaction.side, Transaction.quantity)
                     .order_by(Transaction.symbol, Transaction.trade_date, Transaction.id)).all()
    for sym, d, side, q in rows:
        before = qty.get(sym, 0.0)
        after = before + q if side == "BUY" else max(0.0, before - q)
        if before <= 1e-9 < after:
            out[sym] = d
        if after <= 1e-9:
            out.pop(sym, None)
        qty[sym] = after
    return out


def _last_closes(s: Session, symbols: set[str]) -> dict[str, tuple[date, float]]:
    last = dict(s.execute(select(PriceDaily.symbol, func.max(PriceDaily.date))
                          .where(PriceDaily.symbol.in_(symbols)).group_by(PriceDaily.symbol)).all())
    out = {}
    for sym, d in last.items():
        close = s.scalar(select(PriceDaily.close).where(PriceDaily.symbol == sym, PriceDaily.date == d))
        if close is not None:
            out[sym] = (d, float(close))
    return out


def _fmt(v: float) -> str:
    return f"{v:,.3f}".rstrip("0").rstrip(".")


def target_conditions(t: Target, price: float, d: date, near: float) -> list[Condition]:
    out = []
    sym = t.symbol

    def add(kind, met, level, msg):
        out.append(Condition(f"{sym}|{kind}|{level:.6g}", sym, kind, met, msg, price, level, d))

    if t.buy_below:
        b = t.buy_below
        add("cross_buy", price <= b, b, f"{sym} at {_fmt(price)} is at or below your buy price {_fmt(b)}.")
        add("near_buy", b < price <= b * (1 + near), b,
            f"{sym} at {_fmt(price)} is within {(price / b - 1) * 100:.1f}% of your buy price {_fmt(b)}.")
    if t.sell_above:
        x = t.sell_above
        add("cross_sell", price >= x, x, f"{sym} at {_fmt(price)} is at or above your sell price {_fmt(x)}.")
        add("near_sell", x * (1 - near) <= price < x, x,
            f"{sym} at {_fmt(price)} is within {(1 - price / x) * 100:.1f}% of your sell price {_fmt(x)}.")
    if t.stop_loss:
        x = t.stop_loss
        add("cross_stop", price <= x, x, f"{sym} at {_fmt(price)} hit your stop-loss {_fmt(x)}.")
        add("near_stop", x < price <= x * (1 + near), x,
            f"{sym} at {_fmt(price)} is within {(price / x - 1) * 100:.1f}% of your stop-loss {_fmt(x)}.")
    return out


def peak_since(s: Session, symbol: str, since: date) -> tuple[float, float] | None:
    """(highest close since `since`, latest close), both in today's share terms (split-adjusted)."""
    prices = load_prices(s, symbol, since)
    if prices.empty:
        return None
    adj = adjust(prices, None, load_splits(s, symbol, since))
    return float(adj["split_close"].max()), float(adj["split_close"].iloc[-1])


def rule_condition(s: Session, r: ExitRule, price: float, d: date, opened: date, today: date,
                   signals_cache: dict) -> Condition | None:
    sym, key = r.symbol, f"{r.symbol}|exit_{r.rule_type}|rule{r.id}"
    if r.rule_type == "target" and r.value:
        return Condition(key, sym, "exit_target", price >= r.value,
                         f"{sym} at {_fmt(price)} reached your exit target {_fmt(r.value)}.", price, r.value, d)
    if r.rule_type == "stop" and r.value:
        return Condition(key, sym, "exit_stop", price <= r.value,
                         f"{sym} at {_fmt(price)} hit your exit stop {_fmt(r.value)}.", price, r.value, d)
    if r.rule_type == "trailing" and r.value:
        pk = peak_since(s, sym, opened)
        if pk is None:
            return None
        peak, last = pk
        level = peak * (1 - r.value)
        return Condition(key, sym, "exit_trailing", last <= level,
                         f"{sym} at {_fmt(last)} fell {(1 - last / peak) * 100:.1f}% from its high of {_fmt(peak)} "
                         f"since you bought (trailing stop {r.value * 100:.0f}%, level {_fmt(level)}).", last, level, d)
    if r.rule_type == "time" and r.value:
        held = (today - opened).days
        return Condition(key, sym, "exit_time", held >= r.value,
                         f"{sym} held for {held} days (time stop {r.value:.0f} days): review the position.",
                         price, r.value, d)
    if r.rule_type == "signal" and r.profile:
        from analytics.signals import PROFILES, evaluate

        if sym not in signals_cache:
            signals_cache[sym] = evaluate(s, sym)
        res = (signals_cache[sym] or {}).get(r.profile)
        if res is None:
            return None
        why = "; ".join(sg.name for sg in res.reasons(2))
        return Condition(key, sym, "exit_signal", res.stance < 0,
                         f"{sym}: {PROFILES[r.profile].label} signal is now {res.verdict} (score {res.score:+.2f})"
                         + (f": {why}." if why else "."), price, res.score, d)
    return None


def collect_conditions(s: Session, today: date | None = None, near: float | None = None) -> list[Condition]:
    today = today or date.today()
    near = float(near if near is not None else (load_settings().get("alerts") or {}).get("near_pct", 0.03))
    targets = list(s.scalars(select(Target)))
    rules_ = list(s.scalars(select(ExitRule).where(ExitRule.active.is_(True))))
    opened = open_since(s)
    symbols = {t.symbol for t in targets} | {r.symbol for r in rules_}
    closes = _last_closes(s, symbols) if symbols else {}
    out: list[Condition] = []
    for t in targets:
        if t.symbol in closes:
            d, price = closes[t.symbol]
            out += target_conditions(t, price, d, near)
    cache: dict = {}
    for r in rules_:
        if r.symbol not in closes or r.symbol not in opened:
            continue  # exit rules only apply while the position is open
        d, price = closes[r.symbol]
        try:
            c = rule_condition(s, r, price, d, opened[r.symbol], today, cache)
        except Exception:  # noqa: BLE001 - one bad rule must not stop the others
            log.exception("exit rule failed", extra={"symbol": r.symbol, "rule": r.id})
            continue
        if c:
            out.append(c)
    return out


def evaluate_alerts(s: Session, today: date | None = None, near: float | None = None) -> int:
    """Record new alerts for conditions that just became true. Returns how many were added."""
    added = 0
    for c in collect_conditions(s, today, near):
        state = s.get(AlertCondition, c.key)
        if c.met and not (state and state.active):
            s.add(Alert(symbol=c.symbol, kind=c.kind, message=c.message, price=c.price, level=c.level,
                        price_date=c.price_date, state="new", created_at=utcnow()))
            added += 1
        if state is None:
            s.add(AlertCondition(key=c.key, active=c.met, updated_at=utcnow()))
        elif state.active != c.met:
            state.active, state.updated_at = c.met, utcnow()
    s.flush()
    return added


def suggested_exits(results: dict, profile: str, price: float | None) -> dict:
    """Profile-based exit levels for a position with distance from the price (FR-62)."""
    a = (results or {}).get(profile)
    if not a or not price:
        return {}
    lv = a["levels"]
    out = {}
    for key, label in (("stop", "Stop"), ("target", "Target"), ("sell_above", "Sell above")):
        v = lv.get(key)
        if v:
            out[label] = (v, v / price - 1)
    return out


def ticker_names(s: Session, symbols: set[str]) -> dict[str, str]:
    return dict(s.execute(select(Ticker.symbol, Ticker.name).where(Ticker.symbol.in_(symbols))).all())


__all__ = ["evaluate_alerts", "collect_conditions", "open_since", "RULE_TYPES", "KIND_LABELS", "suggested_exits",
           "peak_since", "ticker_names"]
