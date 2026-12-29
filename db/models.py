"""SQLAlchemy models. Every fetched record carries a `provider` column (DS-6)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Naive UTC timestamp; all datetimes in the DB are UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Ticker(Base):
    __tablename__ = "tickers"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    exchange: Mapped[str | None] = mapped_column(String(64))
    market: Mapped[str] = mapped_column(String(16), default="US")
    currency: Mapped[str | None] = mapped_column(String(8))
    sector: Mapped[str | None] = mapped_column(String(128))  # GICS sector name (FR-30)
    industry: Mapped[str | None] = mapped_column(String(128))  # provider industry, same taxonomy for all markets
    gics_sub_industry: Mapped[str | None] = mapped_column(String(128))  # from index lists, where published
    # Currency of the financial statements when it differs from the listing (e.g. CNY for 0700.HK)
    financial_currency: Mapped[str | None] = mapped_column(String(8))
    keywords: Mapped[str | None] = mapped_column(Text)  # comma-separated (DS-8)
    # False for stocks that are only in a screening universe (Ideas page), not on my watchlist
    on_watchlist: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class PriceDaily(Base):
    __tablename__ = "prices_daily"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    close: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))


class Dividend(Base):
    __tablename__ = "dividends"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    ex_date: Mapped[date] = mapped_column(Date, primary_key=True)
    amount: Mapped[float] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))


class Split(Base):
    __tablename__ = "splits"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    ratio: Mapped[float] = mapped_column(Float)  # new shares per old share
    provider: Mapped[str] = mapped_column(String(32))


class Fundamental(Base):
    __tablename__ = "fundamentals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    period_end: Mapped[date] = mapped_column(Date)
    period_type: Mapped[str] = mapped_column(String(16))  # annual | quarterly | snapshot
    metric: Mapped[str] = mapped_column(String(128))
    value: Mapped[float | None] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))
    __table_args__ = (
        UniqueConstraint("symbol", "period_end", "period_type", "metric", name="uq_fundamentals"),
    )


class News(Base):
    __tablename__ = "news"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    headline: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(128))
    url: Mapped[str] = mapped_column(Text, unique=True)
    provider_item_id: Mapped[str | None] = mapped_column(String(128))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    summary: Mapped[str | None] = mapped_column(Text)
    important: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(32))
    # AI summary of the full article, written once (articles don't change)
    ai_summary: Mapped[str | None] = mapped_column(Text)
    ai_model: Mapped[str | None] = mapped_column(String(64))
    ai_summarized_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (Index("ix_news_provider_item", "provider", "provider_item_id"),)


class Filing(Base):
    __tablename__ = "filings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    type: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text, unique=True)
    provider_item_id: Mapped[str | None] = mapped_column(String(128))
    filed_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    important: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(32))


class SocialPost(Base):
    __tablename__ = "social_posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    platform: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(Text, unique=True)
    provider_item_id: Mapped[str | None] = mapped_column(String(128))
    text_excerpt: Mapped[str | None] = mapped_column(Text)
    score: Mapped[float | None] = mapped_column(Float)
    sentiment: Mapped[float | None] = mapped_column(Float)  # -1 bearish .. +1 bullish
    posted_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    important: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(32))


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    body: Mapped[str] = mapped_column(Text)
    snapshot: Mapped[str | None] = mapped_column(Text)  # JSON


class NoteLink(Base):
    __tablename__ = "note_links"
    note_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("notes.id", ondelete="CASCADE"), primary_key=True
    )
    item_type: Mapped[str] = mapped_column(String(16), primary_key=True)  # news | filing | social
    item_id: Mapped[int] = mapped_column(Integer, primary_key=True)


class Digest(Base):
    __tablename__ = "digests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    digest_date: Mapped[date] = mapped_column(Date)
    body: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("symbol", "digest_date", name="uq_digest_day"),)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True)  # running|done|failed|cancelled|interrupted
    current_symbol: Mapped[str | None] = mapped_column(String(32))
    done: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    params: Mapped[str | None] = mapped_column(Text)  # JSON
    failed_symbols: Mapped[str | None] = mapped_column(Text)  # JSON list
    message: Mapped[str | None] = mapped_column(Text)


class FetchLog(Base):
    __tablename__ = "fetch_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    symbol: Mapped[str | None] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))  # ok | empty | error | skipped
    error: Mapped[str | None] = mapped_column(Text)
    records: Mapped[int | None] = mapped_column(Integer)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Target(Base):
    """My own price levels for a ticker (signals page)."""
    __tablename__ = "targets"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    buy_below: Mapped[float | None] = mapped_column(Float)
    sell_above: Mapped[float | None] = mapped_column(Float)
    stop_loss: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SignalHistory(Base):
    """One row each time a ticker's verdict for a profile changes."""
    __tablename__ = "signal_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    profile: Mapped[str] = mapped_column(String(16))
    verdict: Mapped[str] = mapped_column(String(32))
    score: Mapped[float] = mapped_column(Float)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Transaction(Base):
    """A buy or sell I made (portfolio page). Quantity and price as traded, in the listing's currency."""
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    side: Mapped[str] = mapped_column(String(4))  # BUY | SELL
    quantity: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    currency: Mapped[str | None] = mapped_column(String(8))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Details not known yet when recorded, comma-separated: "date", "price", "fees". Until filled in,
    # date is a placeholder (day recorded) and price the market close on that day.
    missing_details: Mapped[str | None] = mapped_column(String(64))


class FxRate(Base):
    """Daily FX close: units of `quote` per 1 `base` (e.g. USD->SGD)."""
    __tablename__ = "fx_rates"
    base: Mapped[str] = mapped_column(String(8), primary_key=True)
    quote: Mapped[str] = mapped_column(String(8), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    rate: Mapped[float] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))


class FxWatch(Base):
    """A currency pair on the Currencies page: `quote` per 1 `base` (e.g. SGD->LKR). Its daily
    rates are fetched into fx_rates with the portfolio's pairs."""
    __tablename__ = "fx_watch"
    base: Mapped[str] = mapped_column(String(8), primary_key=True)
    quote: Mapped[str] = mapped_column(String(8), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- screening universe
class UniverseMember(Base):
    """Index constituents screened on the Ideas page (S&P 500, Nasdaq-100, STI 30, benchmarks)."""
    __tablename__ = "universe_members"
    universe: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    sector: Mapped[str | None] = mapped_column(String(128))
    cik: Mapped[int | None] = mapped_column(Integer, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- smart money
class FundFiling(Base):
    """A 13F-HR filing by a tracked investor."""
    __tablename__ = "fund_filings"
    accession: Mapped[str] = mapped_column(String(32), primary_key=True)
    cik: Mapped[int] = mapped_column(Integer, index=True)
    fund: Mapped[str] = mapped_column(String(128))
    period: Mapped[date] = mapped_column(Date, index=True)  # quarter end the holdings are as of
    filed_at: Mapped[date] = mapped_column(Date)


class FundHolding(Base):
    __tablename__ = "fund_holdings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession: Mapped[str] = mapped_column(String(32), index=True)
    cik: Mapped[int] = mapped_column(Integer, index=True)
    period: Mapped[date] = mapped_column(Date)
    cusip: Mapped[str] = mapped_column(String(12), index=True)
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    issuer: Mapped[str | None] = mapped_column(String(255))
    title_class: Mapped[str | None] = mapped_column(String(64))
    shares: Mapped[float | None] = mapped_column(Float)
    value: Mapped[float | None] = mapped_column(Float)  # USD as reported
    put_call: Mapped[str | None] = mapped_column(String(8))


class CusipMap(Base):
    """CUSIP -> ticker cache (OpenFIGI)."""
    __tablename__ = "cusip_map"
    cusip: Mapped[str] = mapped_column(String(12), primary_key=True)
    symbol: Mapped[str | None] = mapped_column(String(32))
    name: Mapped[str | None] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InsiderTrade(Base):
    """A transaction from an SEC Form 4 (company insiders)."""
    __tablename__ = "insider_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession: Mapped[str] = mapped_column(String(32))
    seq: Mapped[int] = mapped_column(Integer)
    issuer_cik: Mapped[int | None] = mapped_column(Integer)
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    issuer_name: Mapped[str | None] = mapped_column(String(255))
    owner_name: Mapped[str] = mapped_column(String(255), index=True)
    owner_cik: Mapped[int | None] = mapped_column(Integer)
    relationship: Mapped[str | None] = mapped_column(String(128))
    trade_date: Mapped[date | None] = mapped_column(Date, index=True)
    code: Mapped[str | None] = mapped_column(String(4))  # P purchase, S sale, A award, M exercise, F tax, G gift
    shares: Mapped[float | None] = mapped_column(Float)
    price: Mapped[float | None] = mapped_column(Float)
    value: Mapped[float | None] = mapped_column(Float)
    acquired: Mapped[bool | None] = mapped_column(Boolean)
    shares_after: Mapped[float | None] = mapped_column(Float)
    filed_at: Mapped[date | None] = mapped_column(Date)
    url: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("accession", "seq", name="uq_insider_trade"),)


class CongressDoc(Base):
    """A House periodic transaction report we have processed."""
    __tablename__ = "congress_docs"
    doc_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    member: Mapped[str] = mapped_column(String(128))
    state_district: Mapped[str | None] = mapped_column(String(8))
    filed_at: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16))  # ok | no_text | no_trades | error
    n_trades: Mapped[int] = mapped_column(Integer, default=0)


class CongressTrade(Base):
    __tablename__ = "congress_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(32), index=True)
    chamber: Mapped[str] = mapped_column(String(8))
    member: Mapped[str] = mapped_column(String(128), index=True)
    state_district: Mapped[str | None] = mapped_column(String(8))
    owner: Mapped[str | None] = mapped_column(String(8))  # SP spouse, JT joint, DC child
    asset: Mapped[str] = mapped_column(Text)
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    asset_type: Mapped[str | None] = mapped_column(String(8))
    tx_type: Mapped[str] = mapped_column(String(16))  # Purchase | Sale | Sale (partial) | Exchange
    tx_date: Mapped[date | None] = mapped_column(Date, index=True)
    notified_at: Mapped[date | None] = mapped_column(Date)
    amount_min: Mapped[float | None] = mapped_column(Float)
    amount_max: Mapped[float | None] = mapped_column(Float)
    url: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- dated snapshots (calendar)
class SignalSnapshot(Base):
    """Every evaluated stock's verdict per profile, once per day."""
    __tablename__ = "signal_snapshots"
    snap_date: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    profile: Mapped[str] = mapped_column(String(16), primary_key=True)
    score: Mapped[float] = mapped_column(Float)
    verdict: Mapped[str] = mapped_column(String(32))
    price: Mapped[float | None] = mapped_column(Float)


class IdeaSnapshot(Base):
    """The daily top picks per profile, with reasons, as they were on that day."""
    __tablename__ = "idea_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snap_date: Mapped[date] = mapped_column(Date, index=True)
    profile: Mapped[str] = mapped_column(String(16))
    rank: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(32))
    name: Mapped[str | None] = mapped_column(String(255))
    universes: Mapped[str | None] = mapped_column(String(64))
    score: Mapped[float] = mapped_column(Float)
    verdict: Mapped[str] = mapped_column(String(32))
    price: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str | None] = mapped_column(String(8))
    reasons: Mapped[list | None] = mapped_column(JSON)
    levels: Mapped[dict | None] = mapped_column(JSON)
    ai_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("snap_date", "profile", "rank", name="uq_idea_rank"),)


class SyncState(Base):
    """Small key/value store for incremental syncs (e.g. last Form 4 day processed)."""
    __tablename__ = "sync_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- industries and valuation (v2 FR-30..FR-40)
class ValuationSnapshot(Base):
    """Per-stock valuation and return figures, once per day, for peer comparison and the P/E screen."""
    __tablename__ = "valuation_snapshots"
    snap_date: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    market: Mapped[str] = mapped_column(String(16))
    sector: Mapped[str | None] = mapped_column(String(128))
    industry: Mapped[str | None] = mapped_column(String(128))
    currency: Mapped[str | None] = mapped_column(String(8))
    price: Mapped[float | None] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float)
    pe: Mapped[float | None] = mapped_column(Float)  # None when earnings are negative (eps_ttm <= 0)
    eps_ttm: Mapped[float | None] = mapped_column(Float)
    pe_pct_own: Mapped[float | None] = mapped_column(Float)  # percentile of P/E within its own history
    forward_pe: Mapped[float | None] = mapped_column(Float)
    peg: Mapped[float | None] = mapped_column(Float)
    earnings_yield: Mapped[float | None] = mapped_column(Float)
    price_to_book: Mapped[float | None] = mapped_column(Float)
    dividend_yield: Mapped[float | None] = mapped_column(Float)
    ret_1m: Mapped[float | None] = mapped_column(Float)
    ret_3m: Mapped[float | None] = mapped_column(Float)
    ret_6m: Mapped[float | None] = mapped_column(Float)
    ret_12m: Mapped[float | None] = mapped_column(Float)
    eps_growth: Mapped[float | None] = mapped_column(Float)  # trailing EPS vs a year earlier
    eps_growth_prev: Mapped[float | None] = mapped_column(Float)  # the same, as of a quarter ago
    # attention and quality inputs for the hidden-gems screen (v2 FR-65..FR-68)
    dollar_volume: Mapped[float | None] = mapped_column(Float)  # median 20-day traded value, listing currency
    analysts: Mapped[float | None] = mapped_column(Float)
    inst_pct: Mapped[float | None] = mapped_column(Float)  # share held by institutions
    roe: Mapped[float | None] = mapped_column(Float)
    profit_margin: Mapped[float | None] = mapped_column(Float)
    debt_to_equity: Mapped[float | None] = mapped_column(Float)  # percent
    fcf: Mapped[float | None] = mapped_column(Float)
    attention: Mapped[float | None] = mapped_column(Float)  # 0 = least followed .. 1 = most, within its market
    coverage: Mapped[float | None] = mapped_column(Float)  # share of screen inputs available


class IndustrySnapshot(Base):
    """Daily statistics per sector or industry within one market, with the sector's cycle phase."""
    __tablename__ = "industry_snapshots"
    snap_date: Mapped[date] = mapped_column(Date, primary_key=True)
    market: Mapped[str] = mapped_column(String(16), primary_key=True)
    level: Mapped[str] = mapped_column(String(16), primary_key=True)  # sector | industry
    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    sector: Mapped[str | None] = mapped_column(String(128))  # parent sector of an industry
    members: Mapped[int] = mapped_column(Integer)
    median_pe: Mapped[float | None] = mapped_column(Float)
    median_yield: Mapped[float | None] = mapped_column(Float)
    ret_1m: Mapped[float | None] = mapped_column(Float)  # equal-weight average of members
    ret_3m: Mapped[float | None] = mapped_column(Float)
    ret_6m: Mapped[float | None] = mapped_column(Float)
    ret_12m: Mapped[float | None] = mapped_column(Float)
    excess_3m: Mapped[float | None] = mapped_column(Float)  # vs the market benchmark
    excess_6m: Mapped[float | None] = mapped_column(Float)
    excess_12m: Mapped[float | None] = mapped_column(Float)
    eps_growth: Mapped[float | None] = mapped_column(Float)  # median of members
    eps_growth_prev: Mapped[float | None] = mapped_column(Float)
    phase: Mapped[str | None] = mapped_column(String(16))  # Early | Mid | Late | Downturn (sectors only)
    reasons: Mapped[list | None] = mapped_column(JSON)


class MacroSeries(Base):
    """Economic time series (FRED)."""
    __tablename__ = "macro_series"
    series_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    value: Mapped[float] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))


# ---------------------------------------------------------------- backtests (v2 FR-46..FR-52)
class BacktestRun(Base):
    """A saved backtest: its parameters and, once run, results."""
    __tablename__ = "backtest_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    name: Mapped[str] = mapped_column(String(128))
    mode: Mapped[str] = mapped_column(String(16))  # portfolio | single
    profile: Mapped[str] = mapped_column(String(16))
    params: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|done|failed|cancelled
    message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    metrics: Mapped[dict | None] = mapped_column(JSON)
    benchmark_metrics: Mapped[dict | None] = mapped_column(JSON)
    equity: Mapped[dict | None] = mapped_column(JSON)  # {"dates": [...], "equity": [...], "benchmark": [...]}
    limitations: Mapped[list | None] = mapped_column(JSON)


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, ForeignKey("backtest_runs.id", ondelete="CASCADE"), index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    entry_date: Mapped[date] = mapped_column(Date)
    entry_price: Mapped[float | None] = mapped_column(Float)  # split-adjusted close
    exit_date: Mapped[date | None] = mapped_column(Date)
    exit_price: Mapped[float | None] = mapped_column(Float)
    ret: Mapped[float | None] = mapped_column(Float)  # after costs, dividends included
    exit_reason: Mapped[str | None] = mapped_column(String(16))  # signal | stop | target | time | open
    score: Mapped[float | None] = mapped_column(Float)


# ---------------------------------------------------------------- alerts and exit rules (v2 FR-58..FR-63)
class ExitRule(Base):
    """An exit rule on a portfolio position."""
    __tablename__ = "exit_rules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    rule_type: Mapped[str] = mapped_column(String(16))  # target | stop | trailing | time | signal
    value: Mapped[float | None] = mapped_column(Float)  # price, trailing fraction, or days
    profile: Mapped[str | None] = mapped_column(String(16))  # for rule_type "signal"
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Alert(Base):
    """A triggered alert (history is kept)."""
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # near_buy, cross_buy, ..., exit_trailing, exit_signal
    message: Mapped[str] = mapped_column(Text)
    price: Mapped[float | None] = mapped_column(Float)
    level: Mapped[float | None] = mapped_column(Float)
    price_date: Mapped[date | None] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(12), default="new", index=True)  # new | seen | dismissed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AlertCondition(Base):
    """Whether each alert condition is currently met, so an alert fires once per crossing."""
    __tablename__ = "alert_conditions"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- administration trades (v2 FR-69..FR-75)
class GovDoc(Base):
    """An OGE disclosure we have processed (or recorded as available on request only)."""
    __tablename__ = "gov_docs"
    doc_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    person: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str | None] = mapped_column(String(255))
    agency: Mapped[str | None] = mapped_column(String(255))
    filed_at: Mapped[date | None] = mapped_column(Date)
    url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))  # ok | no_text | no_trades | error | request_only
    n_trades: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GovTrade(Base):
    """A transaction from an administration official's OGE Form 278-T."""
    __tablename__ = "gov_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(128), index=True)
    person: Mapped[str] = mapped_column(String(128), index=True)
    role: Mapped[str | None] = mapped_column(String(255))
    group: Mapped[str | None] = mapped_column(String(64))
    asset: Mapped[str] = mapped_column(Text)
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    asset_class: Mapped[str | None] = mapped_column(String(16))  # Bond | Stock / other
    tx_type: Mapped[str] = mapped_column(String(16))  # Purchase | Sale | Sale (partial) | Exchange | Unknown
    tx_date: Mapped[date | None] = mapped_column(Date, index=True)
    amount_min: Mapped[float | None] = mapped_column(Float)
    amount_max: Mapped[float | None] = mapped_column(Float)
    filed_at: Mapped[date | None] = mapped_column(Date)
    url: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(32))


# ---------------------------------------------------------------- trends and forecasts (v2 FR-76..FR-90)
class ThemeStat(Base):
    """Weekly momentum of an investment theme: news mentions and the basket's return."""
    __tablename__ = "theme_stats"
    theme: Mapped[str] = mapped_column(String(64), primary_key=True)
    week: Mapped[date] = mapped_column(Date, primary_key=True)  # Monday of the week
    mentions: Mapped[int] = mapped_column(Integer, default=0)
    headlines: Mapped[int] = mapped_column(Integer, default=0)  # all stored headlines that week
    basket_return: Mapped[float | None] = mapped_column(Float)  # equal-weight, total return
    bench_return: Mapped[float | None] = mapped_column(Float)
    members: Mapped[int] = mapped_column(Integer, default=0)  # basket stocks with prices


class ForecastBase(Base):
    """Historical base rates: forward returns of stocks in a similar situation (FR-85)."""
    __tablename__ = "forecast_base"
    profile: Mapped[str] = mapped_column(String(16), primary_key=True)
    band: Mapped[str] = mapped_column(String(16), primary_key=True)  # signal score band
    econ: Mapped[str] = mapped_column(String(16), primary_key=True)  # economy phase then, or "any"
    horizon: Mapped[str] = mapped_column(String(4), primary_key=True)  # 1m | 3m | 6m | 12m
    n: Mapped[int] = mapped_column(Integer)
    stocks: Mapped[int] = mapped_column(Integer)
    p_up: Mapped[float] = mapped_column(Float)
    p10: Mapped[float] = mapped_column(Float)
    p50: Mapped[float] = mapped_column(Float)
    p90: Mapped[float] = mapped_column(Float)
    mean: Mapped[float] = mapped_column(Float)
    computed_on: Mapped[date] = mapped_column(Date)


class SectorPhaseHistory(Base):
    """Monthly sector cycle phases rebuilt from history, for phase-change odds (FR-86)."""
    __tablename__ = "sector_phase_history"
    market: Mapped[str] = mapped_column(String(16), primary_key=True)
    sector: Mapped[str] = mapped_column(String(128), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    phase: Mapped[str | None] = mapped_column(String(16))


class ForecastLog(Base):
    """Every forecast shown, with its inputs, checked against what happened once due (FR-88)."""
    __tablename__ = "forecast_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    made_on: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # stock | sector
    subject: Mapped[str] = mapped_column(String(128), index=True)  # symbol or "US|Energy"
    profile: Mapped[str | None] = mapped_column(String(16))
    horizon: Mapped[str] = mapped_column(String(4))
    due_on: Mapped[date] = mapped_column(Date, index=True)
    inputs: Mapped[dict | None] = mapped_column(JSON)
    p_up: Mapped[float | None] = mapped_column(Float)
    p10: Mapped[float | None] = mapped_column(Float)
    p50: Mapped[float | None] = mapped_column(Float)
    p90: Mapped[float | None] = mapped_column(Float)
    predicted: Mapped[str | None] = mapped_column(String(16))  # sector: most likely phase
    probability: Mapped[float | None] = mapped_column(Float)  # sector: its probability
    resolved_on: Mapped[date | None] = mapped_column(Date)
    outcome: Mapped[float | None] = mapped_column(Float)  # stock: realised total return
    actual: Mapped[str | None] = mapped_column(String(16))  # sector: actual phase
    hit_range: Mapped[bool | None] = mapped_column(Boolean)
    hit_direction: Mapped[bool | None] = mapped_column(Boolean)
