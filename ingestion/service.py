"""Per-ticker data actions: add, update, full refresh, delete (FR-1..FR-9, FR-22).

Everything here goes through the provider registry; each category is committed
as soon as it finishes so new data appears progressively (FR-13).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import pandas as pd
from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from config import DB_PATH, load_settings
from db.models import (
    Digest,
    Dividend,
    FetchLog,
    Filing,
    Fundamental,
    FxRate,
    FxWatch,
    News,
    Note,
    NoteLink,
    PriceDaily,
    SignalHistory,
    SocialPost,
    Split,
    Target,
    Ticker,
    utcnow,
)
from db.session import session_scope
from providers.base import PriceHistory, ProviderError, TickerInfo
from providers.markets import market_for_symbol, normalize_symbol
from providers.registry import NoProviderAvailable, Registry

log = logging.getLogger(__name__)

ITEM_MODELS = {"news": News, "filing": Filing, "social": SocialPost}
MANUAL_EXCHANGE = "Manual"  # Ticker.exchange of stocks entered by hand (no provider has them)
CHUNK = 400


class Cancelled(Exception):
    pass


class InvalidSymbol(ProviderError):
    pass


@dataclass
class TickerResult:
    symbol: str
    ok: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return bool(self.errors)


def normalize(symbol: str) -> str:
    return normalize_symbol(symbol)


def keywords_of(t: Ticker) -> list[str]:
    return [k.strip() for k in (t.keywords or "").split(",") if k.strip()]


class Ingestor:
    def __init__(self, registry: Registry | None = None, settings: dict | None = None,
                 db_path: Path | str = DB_PATH, today: Callable[[], date] = date.today):
        self.registry = registry or Registry()
        self.settings = settings or load_settings()
        self.db_path = db_path
        self.today = today

    # ------------------------------------------------------------------ helpers
    def session(self):
        return session_scope(self.db_path)

    def _logger(self, job_id: int | None, symbol: str | None):
        def on_attempt(category, provider, status, error, records):
            with self.session() as s:
                s.add(FetchLog(job_id=job_id, symbol=symbol, category=category, provider=provider,
                               status=status, error=error, records=records))
        return on_attempt

    # ------------------------------------------------------------------ watchlist
    def validate(self, symbol: str) -> TickerInfo:
        symbol = normalize(symbol)
        market = market_for_symbol(symbol)
        info, provider = self.registry.fetch("prices", market, "validate", symbol,
                                             on_attempt=self._logger(None, symbol))
        if info is None:
            raise InvalidSymbol(f"{symbol} not found by price provider {provider}")
        return info

    def add_ticker(self, symbol: str, keywords: str | None = None) -> Ticker:
        """Validate against the price provider and save (FR-1). Backfill is a separate job.

        A stock already stored for screening (on_watchlist=False) is promoted instead."""
        symbol = normalize(symbol)
        with self.session() as s:
            existing = s.get(Ticker, symbol)
            if existing and existing.on_watchlist:
                raise ValueError(f"{symbol} is already on the watchlist")
            if existing and existing.exchange == MANUAL_EXCHANGE:
                raise ValueError(f"{symbol} was entered by hand (no price provider has it), so it can't be "
                                 "followed on the watchlist. Its trades are on the Portfolio page.")
            if existing:
                existing.on_watchlist = True
                existing.keywords = keywords or existing.keywords
                return existing
        info = self.validate(symbol)
        from analytics.industries import normalize_sector

        with self.session() as s:
            t = Ticker(symbol=symbol, name=info.name, exchange=info.exchange,
                       currency=info.currency, sector=normalize_sector(info.sector), industry=info.industry,
                       financial_currency=info.financial_currency,
                       market=market_for_symbol(symbol), keywords=keywords or None,
                       added_at=utcnow())
            s.add(t)
        return t

    def add_manual_ticker(self, symbol: str, name: str | None, currency: str,
                          price: float | None = None, price_date: date | None = None) -> Ticker:
        """Store a stock no price provider knows any more (delisted, acquired, renamed), so trades
        can be recorded against it. It stays off the watchlist, so updates never try to fetch it;
        its price is whatever is entered with set_manual_price()."""
        symbol = normalize(symbol)
        currency = (currency or "").strip().upper()
        if not symbol:
            raise ValueError("Enter a symbol.")
        if len(currency) != 3:
            raise ValueError("Enter the 3-letter currency the stock traded in (e.g. USD).")
        with self.session() as s:
            t = s.get(Ticker, symbol)
            if t is None:
                t = Ticker(symbol=symbol, name=(name or "").strip() or symbol, exchange=MANUAL_EXCHANGE,
                           currency=currency, market=market_for_symbol(symbol), on_watchlist=False,
                           added_at=utcnow())
                s.add(t)
            elif name and name.strip():
                t.name = name.strip()
        if price:
            self.set_manual_price(symbol, price, price_date)
        return t

    def set_manual_price(self, symbol: str, price: float, price_date: date | None = None) -> None:
        """Record a price typed by hand (e.g. last traded or takeover price) for a manual stock."""
        if price <= 0:
            raise ValueError("Price must be greater than zero.")
        d = price_date or self.today()
        with self.session() as s:
            s.merge(PriceDaily(symbol=symbol, date=d, open=price, high=price, low=price, close=price,
                               volume=0.0, provider="manual"))

    def remove_ticker(self, symbol: str, delete_data: bool, include_notes: bool = True) -> None:
        """FR-4: remove from the watchlist, optionally deleting stored data and notes.

        Stocks that are also in a screening universe stay stored (hidden) for the Ideas page."""
        from db.models import UniverseMember

        if delete_data:
            self.delete_data(symbol, include_notes=include_notes)
        with self.session() as s:
            in_universe = s.scalar(select(UniverseMember.symbol).where(UniverseMember.symbol == symbol).limit(1))
            if in_universe:
                t = s.get(Ticker, symbol)
                if t:
                    t.on_watchlist = False
            else:
                s.execute(delete(Ticker).where(Ticker.symbol == symbol))

    # ------------------------------------------------------------------ actions
    def update(self, symbol: str, job_id: int | None = None, full: bool = False,
               should_cancel: Callable[[], bool] = lambda: False,
               categories: tuple[str, ...] | None = None, record_signals: bool = True) -> TickerResult:
        """FR-5 (incremental) or FR-7 (full=True: re-fetch everything and overwrite).

        `categories` limits what is fetched (screening-universe stocks only need prices and
        fundamentals)."""
        with self.session() as s:
            t = s.get(Ticker, symbol)
            if t is None:
                raise ValueError(f"{symbol} is not on the watchlist")
            market, kws = t.market, keywords_of(t)
            news_terms = kws + ([t.name] if t.name else [])
            missing_meta = not t.name or not t.industry or not t.financial_currency
        res = TickerResult(symbol)
        on_attempt = self._logger(job_id, symbol)

        if full:
            self._clear_for_refresh(symbol)

        steps = [
            ("prices", lambda: self._update_prices(symbol, market, on_attempt)),
            ("fundamentals", lambda: self._update_fundamentals(symbol, market, on_attempt, missing_meta)),
            ("news", lambda: self._update_items("news", symbol, market, news_terms, on_attempt)),
            ("filings", lambda: self._update_items("filings", symbol, market, kws, on_attempt)),
            ("social", lambda: self._update_items("social", symbol, market, kws, on_attempt)),
        ]
        for category, step in steps:
            if categories is not None and category not in categories:
                continue
            if should_cancel():
                raise Cancelled()
            try:
                step()
                res.ok.append(category)
            except NoProviderAvailable:
                res.skipped.append(category)
            except Exception as exc:  # noqa: BLE001 - logged and reported per category
                log.warning("category failed", extra={"symbol": symbol, "category": category,
                                                      "error": str(exc)})
                res.errors[category] = str(exc)

        self.prune(symbol)
        if record_signals and ("prices" in res.ok or "fundamentals" in res.ok):
            self._record_signals(symbol)
        if "prices" in res.ok:
            with self.session() as s:
                t = s.get(Ticker, symbol)
                if t:
                    t.last_updated_at = utcnow()
        return res

    def _record_signals(self, symbol: str) -> None:
        """Log verdict changes for every profile so the history builds without opening the page."""
        from analytics.signals import evaluate, record_history

        try:
            with self.session() as s:
                results = evaluate(s, symbol)
                if results:
                    record_history(s, results)
        except Exception:  # noqa: BLE001 - signals are derived data; never fail an update over them
            log.exception("signal evaluation failed", extra={"symbol": symbol})

    def update_fx(self, home: str, job_id: int | None = None) -> dict[str, str]:
        """Fetch daily FX closes for every listing currency into the home currency, and from each
        statement currency into its listing currency (to convert EPS, e.g. CNY -> HKD).

        Uses the prices category with market "FX" (e.g. symbol USDSGD=X on yfinance).
        Returns {currency or pair: error} for pairs that failed.
        """
        from analytics.portfolio import currencies_needed, statement_pairs_needed

        errors: dict[str, str] = {}
        today = self.today()
        with self.session() as s:
            pairs = [(ccy, home) for ccy in sorted(currencies_needed(s, home))]
            pairs += [p for p in sorted(statement_pairs_needed(s)) if p not in pairs]
            pairs += [(b, q) for b, q in s.execute(select(FxWatch.base, FxWatch.quote)
                                                   .order_by(FxWatch.base, FxWatch.quote))
                      if (b, q) not in pairs]
        for ccy, quote in pairs:
            pair = f"{ccy}{quote}=X"
            label = ccy if quote == home else f"{ccy}{quote}"
            with self.session() as s:
                last = s.scalar(select(func.max(FxRate.date)).where(FxRate.base == ccy, FxRate.quote == quote))
            start = (last + timedelta(days=1)) if last else \
                today - timedelta(days=int(365.25 * float(self.settings.get("history_years", 10))))
            if start > today:
                continue
            try:
                rates, provider = self._fx_rates(ccy, quote, start, today, job_id)
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                errors[label] = str(exc)
                continue
            rows = [{"base": ccy, "quote": quote, "date": pd.Timestamp(d).date(), "rate": float(r)}
                    | {"provider": provider}
                    for d, r in rates.items() if _f(r) is not None]
            with self.session() as s:
                _upsert(s, FxRate, rows, ["base", "quote", "date"], ["rate", "provider"])
        return errors

    def add_fx_pair(self, base: str, quote: str) -> tuple[str, str]:
        """Add a pair to the Currencies page after checking the provider has recent rates for it.
        History is loaded by a separate "fx" job."""
        base, quote = base.strip().upper(), quote.strip().upper()
        for code in (base, quote):
            if len(code) != 3 or not code.isalpha():
                raise ValueError(f"'{code}' is not a 3-letter currency code (e.g. SGD, LKR, EUR)")
        if base == quote:
            raise ValueError("Pick two different currencies")
        with self.session() as s:
            if s.get(FxWatch, (base, quote)) is not None:
                raise ValueError(f"{base}/{quote} is already on the list")
        today = self.today()
        try:
            rates, _ = self._fx_rates(base, quote, today - timedelta(days=14), today, None)
        except Exception as exc:  # noqa: BLE001 - reported to the user
            raise ValueError(f"No exchange rates found for {base}/{quote}: {exc}") from exc
        if rates.dropna().empty:
            raise ValueError(f"No exchange rates found for {base}/{quote}")
        with self.session() as s:
            s.add(FxWatch(base=base, quote=quote, added_at=utcnow()))
        return base, quote

    def remove_fx_pair(self, base: str, quote: str) -> None:
        """Remove a pair from the Currencies page. Stored rates are kept: the portfolio may use them."""
        with self.session() as s:
            s.execute(delete(FxWatch).where(FxWatch.base == base, FxWatch.quote == quote))

    def _fx_rates(self, ccy: str, quote: str, start: date, end: date, job_id: int | None) -> tuple[pd.Series, str]:
        """Daily closes of `quote` per 1 `ccy`. Yahoo has little or no history for some crosses
        (e.g. LKRSGD=X has a single day), so when the direct pair fails or covers under half the
        trading days, the rate is built from the two USD pairs instead: USDquote / USDccy."""
        def closes(pair: str) -> tuple[pd.Series, str]:
            hist, provider = self.registry.fetch("prices", "FX", "get_history", pair, start, end,
                                                 on_attempt=self._logger(job_id, pair))
            c = hist.prices["close"].dropna()
            c.index = pd.to_datetime(c.index)
            return c, provider

        direct_error = None
        try:
            direct, provider = closes(f"{ccy}{quote}=X")
        except Exception as exc:  # noqa: BLE001 - the USD cross may still work
            direct, provider, direct_error = pd.Series(dtype=float), "", exc
        expected = int(np.busday_count(start, end + timedelta(days=1)))
        if "USD" in (ccy, quote) or (direct_error is None and len(direct) >= 0.5 * expected):
            if direct_error is not None:
                raise direct_error
            return direct, provider
        try:
            usd_quote, p1 = closes(f"USD{quote}=X")
            usd_ccy, _ = closes(f"USD{ccy}=X")
        except Exception:  # noqa: BLE001
            if direct_error is not None:
                raise direct_error
            return direct, provider  # thin, but better than nothing
        days = usd_quote.index.union(usd_ccy.index)
        cross = (usd_quote.reindex(days).ffill() / usd_ccy.reindex(days).ffill()).dropna()
        return cross, f"{p1} via USD"

    def delete_data(self, symbol: str, include_notes: bool = False) -> None:
        """FR-8: remove stored prices, fundamentals, news, filings, social; optionally notes."""
        with self.session() as s:
            for model in (PriceDaily, Dividend, Split, Fundamental, News, Filing, SocialPost, Digest,
                          SignalHistory):
                s.execute(delete(model).where(model.symbol == symbol))
            if include_notes:  # notes and my own target levels are user data
                s.execute(delete(Target).where(Target.symbol == symbol))
                ids = select(Note.id).where(Note.symbol == symbol)
                s.execute(delete(NoteLink).where(NoteLink.note_id.in_(ids)))
                s.execute(delete(Note).where(Note.symbol == symbol))
            t = s.get(Ticker, symbol)
            if t:
                t.last_updated_at = None

    def _clear_for_refresh(self, symbol: str) -> None:
        with self.session() as s:
            for model in (PriceDaily, Dividend, Split, Fundamental):
                s.execute(delete(model).where(model.symbol == symbol))
            for item_type, model in ITEM_MODELS.items():
                linked = select(NoteLink.item_id).where(NoteLink.item_type == item_type)
                s.execute(delete(model).where(model.symbol == symbol, model.important.is_(False),
                                              model.id.not_in(linked)))

    # ------------------------------------------------------------------ prices
    def _update_prices(self, symbol: str, market: str, on_attempt, years: float | None = None) -> int:
        today = self.today()
        years = float(years or self.settings.get("history_years", 10))
        target_start = today - timedelta(days=int(365.25 * years))
        with self.session() as s:
            first, last = s.execute(select(func.min(PriceDaily.date), func.max(PriceDaily.date))
                                    .where(PriceDaily.symbol == symbol)).one()
            t = s.get(Ticker, symbol)
            added = t.added_at.date() if t and t.added_at else today
        # Stored history starts too late (e.g. a screened stock loaded with 5 years, now on
        # the watchlist with 10): re-fetch the whole range once; rows are upserted. Only when
        # the history starts at the screening depth measured from when the stock was first
        # stored - a stock that simply listed later would otherwise be re-fetched every time.
        screen_years = float((self.settings.get("ideas") or {}).get("history_years", 5))
        screen_start = added - timedelta(days=int(365.25 * screen_years))
        needs_older = (first is not None and first > target_start + timedelta(days=30)
                       and abs((first - screen_start).days) <= 45)
        start = target_start if (last is None or needs_older) else last + timedelta(days=1)
        if start > today:
            return 0
        hist, provider = self.registry.fetch("prices", market, "get_history", symbol, start, today,
                                             on_attempt=on_attempt)
        return self.store_history(symbol, hist, provider)

    # ------------------------------------------------------------------ screening universe
    def update_universe_prices(self, symbols: list[str], job_id: int | None = None,
                               batch: int = 50, should_cancel: Callable[[], bool] = lambda: False,
                               progress: Callable[[int, str], None] = lambda i, s: None) -> dict[str, str]:
        """Batched incremental price download for many symbols. Returns {symbol: error}.

        Symbols whose market has another first-choice price provider (e.g. the CSE adapter for
        Colombo listings, which Yahoo no longer updates) are fetched one by one through it."""
        today = self.today()
        years = float((self.settings.get("ideas") or {}).get("history_years", 5))
        default_start = today - timedelta(days=int(365.25 * years))
        with self.session() as s:
            last = dict(s.execute(select(PriceDaily.symbol, func.max(PriceDaily.date))
                                  .where(PriceDaily.symbol.in_(symbols)).group_by(PriceDaily.symbol)).all())
        todo = [sym for sym in symbols if (last.get(sym) or default_start - timedelta(days=1)) < today]
        errors: dict[str, str] = {}
        provider = next((p for p in self.registry.providers_for("prices", "ALL")
                         if hasattr(p, "get_history_many")), None)
        first_choice: dict[str, object] = {}

        def batchable(sym: str) -> bool:
            market = market_for_symbol(sym)
            if market not in first_choice:
                ps = self.registry.providers_for("prices", market)
                first_choice[market] = ps[0] if ps else None
            return provider is not None and getattr(first_choice[market], "name", None) == provider.name

        batched = [sym for sym in todo if batchable(sym)]
        single = [sym for sym in todo if not batchable(sym)]
        for j, sym in enumerate(single):
            if should_cancel():
                raise Cancelled()
            progress(j, sym)
            try:
                with self.session() as s:
                    t = s.get(Ticker, sym)
                    market = t.market if t and t.market else market_for_symbol(sym)
                self._update_prices(sym, market, self._logger(job_id, sym), years=years)
            except Exception as exc:  # noqa: BLE001
                errors[sym] = str(exc)
                continue
            with self.session() as s:
                t = s.get(Ticker, sym)
                if t and not t.on_watchlist:
                    t.last_updated_at = utcnow()
        todo = batched
        for i in range(0, len(todo), batch):
            if should_cancel():
                raise Cancelled()
            chunk = todo[i:i + batch]
            progress(len(single) + i, chunk[0])
            starts = {sym: (last[sym] + timedelta(days=1)) if last.get(sym) else default_start for sym in chunk}
            try:
                got = provider.get_history_many(chunk, min(starts.values()), today)
                self._logger(job_id, None)("prices", provider.name, "ok" if got else "empty", None, len(got))
            except Exception as exc:  # noqa: BLE001
                for sym in chunk:
                    errors[sym] = str(exc)
                self._logger(job_id, None)("prices", provider.name, "error", str(exc), None)
                continue
            for sym in chunk:
                hist = got.get(sym)
                if hist is None or hist.prices.empty:
                    if last.get(sym) is None:
                        errors[sym] = "no data"
                    continue
                keep = hist.prices.index >= pd.Timestamp(starts[sym])
                self.store_history(sym, type(hist)(prices=hist.prices[keep], dividends=hist.dividends,
                                                   splits=hist.splits), provider.name)
                with self.session() as s:
                    t = s.get(Ticker, sym)
                    if t and not t.on_watchlist:
                        t.last_updated_at = utcnow()
        return errors

    def fundamentals_due(self, symbols: list[str], every_days: int) -> list[str]:
        cutoff = self.today() - timedelta(days=every_days)
        with self.session() as s:
            last = dict(s.execute(select(Fundamental.symbol, func.max(Fundamental.period_end))
                                  .where(Fundamental.symbol.in_(symbols), Fundamental.period_type == "snapshot")
                                  .group_by(Fundamental.symbol)).all())
        return [sym for sym in symbols if not last.get(sym) or last[sym] <= cutoff]

    def store_history(self, symbol: str, hist: PriceHistory, provider: str) -> int:
        prices = hist.prices
        rows = [
            {"symbol": symbol, "date": pd.Timestamp(d).date(), "open": _f(r.get("open")),
             "high": _f(r.get("high")), "low": _f(r.get("low")), "close": _f(r.get("close")),
             "volume": _f(r.get("volume")), "provider": provider}
            for d, r in prices.iterrows() if _f(r.get("close")) is not None
        ]
        div_rows = [{"symbol": symbol, "ex_date": pd.Timestamp(d).date(), "amount": float(v),
                     "provider": provider} for d, v in hist.dividends.items() if v]
        split_rows = [{"symbol": symbol, "date": pd.Timestamp(d).date(), "ratio": float(v),
                       "provider": provider} for d, v in hist.splits.items() if v]
        with self.session() as s:
            _upsert(s, PriceDaily, rows, ["symbol", "date"],
                    ["open", "high", "low", "close", "volume", "provider"])
            _upsert(s, Dividend, div_rows, ["symbol", "ex_date"], ["amount", "provider"])
            _upsert(s, Split, split_rows, ["symbol", "date"], ["ratio", "provider"])
        return len(rows)

    # ------------------------------------------------------------------ fundamentals
    def _update_fundamentals(self, symbol: str, market: str, on_attempt, refresh_meta: bool) -> int:
        rows, provider = self.registry.fetch("fundamentals", market, "get_fundamentals", symbol,
                                             on_attempt=on_attempt)
        data = [{"symbol": symbol, "period_end": r.period_end, "period_type": r.period_type,
                 "metric": r.metric, "value": r.value, "provider": provider} for r in rows]
        with self.session() as s:
            _upsert(s, Fundamental, data, ["symbol", "period_end", "period_type", "metric"],
                    ["value", "provider"])
        if refresh_meta:
            try:
                info, _ = self.registry.fetch("fundamentals", market, "get_profile", symbol)
            except ProviderError:
                info = None
            if info:
                self.apply_profile(symbol, info)
        return len(data)

    def apply_profile(self, symbol: str, info) -> None:
        """Fill listing details the provider knows and we don't (sector kept if already set from an
        index list, which uses GICS names)."""
        from analytics.industries import normalize_sector

        with self.session() as s:
            t = s.get(Ticker, symbol)
            if t is None:
                return
            t.name = t.name or info.name
            t.exchange = t.exchange or info.exchange
            t.currency = t.currency or info.currency
            t.sector = t.sector or normalize_sector(info.sector)
            t.industry = info.industry or t.industry
            t.financial_currency = info.financial_currency or t.financial_currency

    # ------------------------------------------------------------------ news / filings / social
    def _since(self, category: str, symbol: str) -> datetime:
        model, col, lookback = {
            "news": (News, News.published_at, self.settings.get("news_lookback_days", 30)),
            "filings": (Filing, Filing.filed_at, self.settings.get("filings_lookback_days", 365)),
            "social": (SocialPost, SocialPost.posted_at, self.settings.get("news_lookback_days", 30)),
        }[category]
        floor = datetime.combine(self.today(), datetime.min.time()) - timedelta(days=int(lookback))
        with self.session() as s:
            last = s.scalar(select(func.max(col)).where(model.symbol == symbol))
        # small overlap; duplicates are dropped on insert
        return max(floor, last - timedelta(days=1)) if last else floor

    def _update_items(self, category: str, symbol: str, market: str, keywords: list[str],
                      on_attempt) -> int:
        since = self._since(category, symbol)
        if category == "news":
            items, provider = self.registry.fetch("news", market, "get_news", symbol, since,
                                                  keywords=keywords, on_attempt=on_attempt)
            rows = [{"symbol": symbol, "headline": i.headline, "url": i.url, "source": i.source,
                     "published_at": i.published_at, "summary": i.summary,
                     "provider_item_id": i.provider_item_id, "provider": provider} for i in items]
            return self.store_items(News, rows)
        if category == "filings":
            items, provider = self.registry.fetch("filings", market, "get_filings", symbol, since,
                                                  on_attempt=on_attempt)
            rows = [{"symbol": symbol, "type": i.type, "title": i.title, "url": i.url,
                     "filed_at": i.filed_at, "provider_item_id": i.provider_item_id,
                     "provider": provider} for i in items]
            return self.store_items(Filing, rows)
        items, provider = self.registry.fetch("social", market, "get_posts", symbol, keywords, since,
                                              on_attempt=on_attempt)
        rows = [{"symbol": symbol, "platform": i.platform, "url": i.url,
                 "text_excerpt": i.text_excerpt, "score": i.score, "sentiment": i.sentiment,
                 "posted_at": i.posted_at, "provider_item_id": i.provider_item_id,
                 "provider": provider} for i in items]
        return self.store_items(SocialPost, rows)

    def store_items(self, model, rows: list[dict]) -> int:
        """Insert items, de-duplicating by URL or (provider, provider_item_id) (FR-22)."""
        if not rows:
            return 0
        added = 0
        with self.session() as s:
            seen_urls: set[str] = set()
            for r in rows:
                if r["url"] in seen_urls:
                    continue
                seen_urls.add(r["url"])
                if r.get("provider_item_id"):
                    dup = s.scalar(select(model.id).where(
                        model.provider == r["provider"],
                        model.provider_item_id == r["provider_item_id"]))
                    if dup:
                        continue
                result = s.execute(insert(model).values(**r).on_conflict_do_nothing(index_elements=["url"]))
                added += result.rowcount or 0
        return added

    def prune(self, symbol: str | None = None) -> int:
        """Drop items older than the retention window unless important or linked to a note."""
        days = int(self.settings.get("retention_days", 90))
        cutoff = utcnow() - timedelta(days=days)
        removed = 0
        with self.session() as s:
            for item_type, model, col in (("news", News, News.published_at),
                                          ("filing", Filing, Filing.filed_at),
                                          ("social", SocialPost, SocialPost.posted_at)):
                linked = select(NoteLink.item_id).where(NoteLink.item_type == item_type)
                cond = [col < cutoff, model.important.is_(False), model.id.not_in(linked)]
                if symbol:
                    cond.append(model.symbol == symbol)
                removed += s.execute(delete(model).where(and_(*cond))).rowcount or 0
        return removed


def _f(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(f) else f


def _upsert(s: Session, model, rows: list[dict], keys: list[str], update_cols: Iterable[str]) -> None:
    for i in range(0, len(rows), CHUNK):
        chunk = rows[i:i + CHUNK]
        stmt = insert(model).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=keys, set_={c: getattr(stmt.excluded, c) for c in update_cols})
        s.execute(stmt)


__all__ = ["Ingestor", "TickerResult", "Cancelled", "InvalidSymbol", "normalize"]
