from datetime import date, timedelta

import pandas as pd
from sqlalchemy import select

from analytics.alerts import collect_conditions, evaluate_alerts, open_since
from db.models import Alert, ExitRule, PriceDaily, Target, Ticker, Transaction
from db.session import session_scope

TODAY = date(2026, 10, 16)


def _prices(s, sym, closes, end=TODAY):
    for d, c in zip(pd.bdate_range(end=end, periods=len(closes)), closes):
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c, low=c, close=c, volume=1e5, provider="t"))


def _set_last(s, sym, close):
    s.get(PriceDaily, (sym, TODAY)).close = close


def _alerts(s):
    return [(a.symbol, a.kind) for a in s.scalars(select(Alert).order_by(Alert.id))]


def test_target_alerts_fire_once_per_crossing(db_path):
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="X", market="US", currency="USD"))
        _prices(s, "X", [110.0] * 30)
        s.add(Target(symbol="X", buy_below=100.0, stop_loss=80.0))
    with session_scope(db_path) as s:
        assert evaluate_alerts(s, TODAY, near=0.03) == 0  # 110: nowhere near
    with session_scope(db_path) as s:
        _set_last(s, "X", 102.0)
    with session_scope(db_path) as s:
        assert evaluate_alerts(s, TODAY, near=0.03) == 1
        assert evaluate_alerts(s, TODAY, near=0.03) == 0  # still near: no repeat
    with session_scope(db_path) as s:
        _set_last(s, "X", 99.0)
    with session_scope(db_path) as s:
        assert evaluate_alerts(s, TODAY, near=0.03) == 1  # crossed the buy price
    with session_scope(db_path) as s:
        _set_last(s, "X", 110.0)
    with session_scope(db_path) as s:
        evaluate_alerts(s, TODAY, near=0.03)  # conditions clear and re-arm
        _set_last(s, "X", 99.5)
    with session_scope(db_path) as s:
        assert evaluate_alerts(s, TODAY, near=0.03) == 1
        assert _alerts(s) == [("X", "near_buy"), ("X", "cross_buy"), ("X", "cross_buy")]


def test_exit_rules_apply_only_to_open_positions(db_path):
    closes = [100.0] * 20 + [130.0] + [125.0] * 9 + [115.0]  # peak 130 after buying, now 115
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="Y", market="US", currency="USD"))
        _prices(s, "Y", closes)
        bought = pd.bdate_range(end=TODAY, periods=len(closes))[5].date()
        s.add(Transaction(symbol="Y", trade_date=bought, side="BUY", quantity=10, price=100.0))
        s.add_all([ExitRule(symbol="Y", rule_type="trailing", value=0.10),
                   ExitRule(symbol="Y", rule_type="time", value=20),
                   ExitRule(symbol="Y", rule_type="target", value=150.0)])
    with session_scope(db_path) as s:
        assert open_since(s) == {"Y": bought}
        met = {c.kind: c.met for c in collect_conditions(s, TODAY, 0.03)}
        assert met == {"exit_trailing": True, "exit_time": True, "exit_target": False}
        assert evaluate_alerts(s, TODAY) == 2
        msg = s.scalar(select(Alert.message).where(Alert.kind == "exit_trailing"))
        assert "130" in msg and "11.5%" in msg
    with session_scope(db_path) as s:
        s.add(Transaction(symbol="Y", trade_date=TODAY, side="SELL", quantity=10, price=115.0))
    with session_scope(db_path) as s:
        assert open_since(s) == {}
        assert collect_conditions(s, TODAY, 0.03) == []  # closed position: exit rules are dormant
