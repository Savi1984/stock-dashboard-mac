# Stock Research Dashboard

Personal, locally hosted dashboard for researching a watchlist: price history,
fundamentals, news, filings, social posts and your own notes. Implements
`Doc/Stock Research Dashboard — Requirements.docx`.

## Start

```bash
./run.sh     # or double-click run.command in Finder
```

A fresh clone starts empty: the first run creates `.env` from `.env.example` and a new
database in `data/` (both git-ignored, so your keys and portfolio never get committed).

`run.sh` uses **uv** if installed (Python 3.12 per `.python-version`), otherwise
creates `.venv` with the newest local Python ≥ 3.12 and installs `requirements.txt`.
It opens http://localhost:8502 (bound to localhost only).

First run creates `.env` from `.env.example`. Fill in what you use:

| Variable | Needed for |
|---|---|
| `FINNHUB_KEY` | Finnhub news (US). Without it, yfinance news is used. |
| `SEC_USER_AGENT` | SEC EDGAR filings (US), e.g. `Jane Doe jane@example.com` |
| `ALPHA_VANTAGE_KEY` | Alpha Vantage fallback (disabled by default) |
| `REDDIT_CLIENT_ID/SECRET` | Reddit OAuth (optional; disabled by default) |
| `SGX_AUTH_TOKEN` | Experimental SGX announcements adapter |
| `ANTHROPIC_API_KEY` | Only if the AI summaries engine is set to *Claude API* |
| `EXTRA_CA_CERTS` | Root CA of an HTTPS-inspecting antivirus/proxy (falls back to `NODE_EXTRA_CA_CERTS`) |

A provider whose key is missing is shown as *skipped*, not failed.

## Layout

```
config/      sources.yaml (providers), settings.yaml (app), loaders, logging
providers/   base interfaces, registry (fallback, market routing, rate limits), adapters
ingestion/   add/update/full refresh/delete (service.py), job runner (jobs.py), AI digest
db/          SQLAlchemy models, Alembic migrations, WAL engine, export
analytics/   adjusted prices, indicators, valuation
app/         Streamlit entry (main.py) and pages (views/)
tests/       pytest with mock providers, no network
```

Data lives in `data/` (`stocks.db`, `logs/app.log`, `backups/`). Set `STOCK_DATA_DIR`
to move it.

## How it works

- **Raw prices** are stored as traded, plus dividends and splits. Split and total-return
  adjustments are computed on read (`analytics/adjust.py`). Yahoo's OHLC is
  split-adjusted, so the yfinance adapter un-adjusts it before storing.
- **Providers** are tried in the order listed in `config/sources.yaml`; the first enabled
  one that covers the ticker's market (from the symbol suffix, e.g. `.SI` → SGX) and
  succeeds wins. Every stored row records its provider; `fetch_log` records every call.
- **Jobs** run on one background thread at a time; progress lives in the `jobs` table and
  is shown in the status bar on every page (refreshes every 2 s). Each ticker commits as
  it finishes; failures are logged and can be retried; jobs can be cancelled.
- **Retention**: news, filings and social items older than 90 days (configurable) are pruned
  unless starred or linked to a note.

## Signals page

Rule-based buy / hold / sell suggestions (`analytics/signals.py`). Pick a profile:
**Dividend income**, **Long-term (value/growth)**, **Medium-term swing** or
**Short-term / margin**. All profiles share one set of indicators (P/E and yield vs the
stock's own history, dividend growth and cuts, ROE/debt, 50/200-day trend and crosses,
momentum, RSI, volatility, drawdown, 52-week position); each weights them differently.
Each ticker gets a verdict, the reasons with numbers, and suggested levels (P/E- or
yield-based buy/sell prices for long-term profiles, ATR-based stop and target for
trading profiles). You can save your own buy/sell/stop prices, which are flagged when
crossed. Verdict changes are logged after every update. P/E uses trailing EPS from
reported results, not the provider's `trailingPE`. This is a research aid, not advice.

## Portfolio page

Record buy/sell trades (quantity and price as traded, in the listing's currency). The
Watchlist remains the list of stocks you follow; a trade in a new symbol adds it there
so its data keeps updating. Positions use average cost; share counts are adjusted for
splits after the trade; dividends are estimated from shares held before each ex-date
(gross). Totals are converted to `base_currency` (Settings, default SGD) using daily FX
rates fetched with each update (`fx_rates` table; minor units like GBp are handled).
Current values use the latest FX rate, so FX gains are not separated out.

## AI summaries

Settings > AI summaries. Each recent news article (last 7 days by default) is fetched,
summarised in 2-3 sentences and stored on the article; articles don't change, so this
happens once. Each ticker also gets one summary per local day, with source links added
by code. Older items are never summarised. Run it from the Feed or Ticker page, or
automatically after each update.

Engines: **Claude Code** (default) uses your Claude Pro/Max subscription through the local
`claude` CLI (`claude -p`), so no API key is needed and usage counts toward your plan's
limits. It runs with `--tools ""`, `--strict-mcp-config`, `--safe-mode`, from an empty
folder, so article text can't make it act on your machine. **Claude API** uses
`ANTHROPIC_API_KEY` (pay per use). Articles are summarised six per call.

## Ideas and smart money

**Ideas** (daily top picks): each day the app scores every stock in the chosen lists
(S&P 500, Nasdaq-100, STI 30 and your watchlist by default, ~550 stocks; Hang Seng, S&P 400/600
and CSE 30 optional) with the four signal
profiles plus a *smart money* category, keeps the top 10 per profile with the reasons,
optionally adds a Claude note per pick, and saves it all with the date. Pick any past
day with the calendar to see that day's list and how the picks have done since
(split-adjusted, vs each market's benchmark: SPY, the STI ETF, the Tracker Fund or the ASPI). Screened stocks are stored hidden
(`tickers.on_watchlist = 0`) with 5 years of prices and weekly fundamentals; adding one
to the watchlist loads its full 10 years and news.

**Smart money** sources (all official and free; set `SEC_USER_AGENT` for the SEC ones):
- 13F holdings of the funds in `config/smart_money.yaml` (Berkshire, Pershing Square,
  Bridgewater, Duquesne...), latest quarter vs previous; CUSIPs mapped to tickers via
  OpenFIGI, with an exact company-name fallback.
- Insider trades (SEC Form 4) for the screened companies and watched people (e.g.
  "Trump": family members who file as company insiders).
- House members' trades from the Clerk's PDF reports (scanned paper reports are skipped;
  the Senate site blocks automated access, so Senate trades are not included).
- Market-wide news by topic, summarised like ticker news.

**Daily run** (Ideas page, or automatically on open in Settings > Ideas & smart money):
watchlist update, FX, screening universe (prices ~2 min, fundamentals ~10 min the
first time), smart money, then ideas and AI notes. The first run takes roughly 20-40
minutes; later runs a few minutes. Every day's signals for every screened stock are
also saved (`signal_snapshots`), so the Signals page can show any past day.

This is a rule-based screen and research aid, not financial advice.

## Industries (v2 Phase 1)

Implements FR-30..FR-45 of `Doc/Stock Research Dashboard — Requirements v2.docx`.

- **Classification**: sectors use GICS names (from the S&P 500 list where available, Yahoo and
  Nasdaq names are mapped to GICS); industries use Yahoo's industry names, the same for every
  market. Stocks without an industry are looked up during the build, 100 per run
  (`industries.profiles_per_run`), and as part of the weekly fundamentals refresh.
- **Daily build** (Industries page > Rebuild industries, and part of the daily run):
  FRED series (`macro.series`, keyless CSV), classification, then `valuation_snapshots`
  (per stock: P/E, P/E percentile vs own history, forward P/E, PEG, earnings yield, P/B,
  yield, returns, EPS growth) and `industry_snapshots` (per market, sector and industry:
  medians, equal-weight returns, returns vs the market's benchmark SPY / ES3.SI / 2800.HK).
- **Cycle phase** per sector (Early, Mid, Late, Downturn) from rules: relative strength over
  3 and 12 months, members' median EPS growth and its direction, and the US economy phase
  (unemployment / Sahm rule, industrial production, yield curve). Every label lists its reasons.
- **Signals** gain an *industry* category (strength within the industry, sector phase) and
  valuation reasons for P/E vs industry peers (and P/B for financials and real estate).
  Peers are the same industry in the same market, or the sector when the industry has fewer
  than 5 stocks with a P/E.
- **P/E**: forward P/E, PEG (P/E / expected EPS growth from the next-year estimate), earnings
  yield, "n/m" for negative earnings, a P/E chart with own-history bands and the industry
  median, and a P/E screen on the Industries page.
- **Statement currency**: companies that report in another currency than they trade in
  (e.g. Tencent: CNY statements, HKD shares) get their EPS converted at the FX rate of each
  publication date (`tickers.financial_currency`; FX pairs are fetched with the FX update).

## Backtests, contrarian profile, alerts (v2 Phase 2)

Implements FR-46..FR-63 of the v2 requirements.

- **Backtest page**: replay any signal profile on a universe (portfolio mode: equal-weight,
  up to N positions, weekly/monthly/daily signal checks) or on one stock (entries and exits
  on the chart). Same `rules()`/`assess()` as the Signals page, rebuilt as of each date in
  `analytics/backtest.py`; orders fill at the next trading day's close with commission and
  slippage per side (defaults in `backtest.cost_bps`, per market). Runs are background jobs,
  saved with parameters, metrics (CAGR, drawdown, Sharpe, win rate, turnover...), equity
  curve and trades, and can be compared side by side. Live timing: 503 S&P 500 stocks over
  4 years take ~2.5 min weekly, ~1 min monthly.
- **No look-ahead**: indicators come from the full adjusted history read at each date (later
  splits/dividends scale whole windows, so ratios are unchanged); EPS enters on its publication
  date; quality ratios use annual statements published by then. Smart money, peers, analyst
  forecasts and short interest have no history and are left out of backtests. Tests prove
  truncating the data at a date gives the same indicators and decisions.
- **Contrarian profile** (5th profile everywhere, including Ideas): fall from the 52-week high,
  oversold RSI, distance below the 200-day average, valuation and yield vs own history,
  insiders buying the fall, industry laggard, heavy short interest. Value-trap guardrails
  (`contrarian` settings: profits or positive FCF, debt/equity limit, no dividend cut) hold a
  stock at *Wait*. Levels: buy at or below the price, recovery target (200-day average or
  median P/E, the nearer), hard stop (3 x ATR, at most 25%), 12-month time stop.
- **Alerts**: when the price comes within `alerts.near_pct` (3%) of a saved buy/sell/stop
  level and when it crosses it; exit rules per position on the Portfolio page (target, stop,
  trailing stop from the high since buying, time stop, signal turns Sell). Checked on the
  latest close after every update and in the daily run; each fires once per crossing. New
  alerts show on every page; history on the Portfolio page.

## Hidden gems and administration trades (v2 Phase 3)

Implements FR-64..FR-75 of the v2 requirements.

- **Universes**: S&P MidCap 400 and S&P SmallCap 600 (Wikipedia, with GICS classification) can be
  switched on in Settings > Ideas & smart money. Russell 2000 is not available: iShares blocks
  automated downloads of its holdings file.
- **Attention score** (daily industry build): average percentile, within the stock's market, of
  analyst count, median 20-day traded value, institutional ownership and market cap (0 = least
  followed). News and social mentions are left out because news is only collected for watchlist
  stocks. Quality inputs (ROE, margin, debt/equity, free cash flow) and data coverage are stored
  with each stock's valuation snapshot.
- **Hidden gems page**: low attention + liquidity floor + data coverage, then quality checks
  (ROE, margin, FCF, debt) and value checks (positive earnings, P/E vs peers and own history,
  PEG); thresholds are adjustable and every check is shown.
- **Administration trades**: OGE Form 278-T reports for the officials in `config/smart_money.yaml`
  (`administration`, editable in Settings), read from OGE's disclosure search API. Direct PDFs are
  parsed (electronic reports cleanly; scanned ones by OCR, best effort: unreadable dates are
  left blank); reports OGE releases only on request are listed as such. Assets map to tickers
  only by a ticker shown in the report or an exact unique company name. Form 4 filings of
  administration-linked insiders (`people`) and a hand-kept list of linked companies
  (`linked_companies`) complete the Smart money > Politics & administration tab. Purchases by
  officials appear as a weak Smart money reason in Signals. The first load reads every
  available report (the President's scanned reports take several minutes).

## Trends, economy and forecasts (v2 Phase 4)

Implements FR-76..FR-90 of the v2 requirements.

- **Trends page**: themes in `config/themes.yaml` (editable on the page) with keywords and a basket
  of tickers (stored as the hidden `THEMES` list so they are priced daily). Weekly mentions as a
  share of all stored headlines, and equal-weight basket returns vs SPY, are kept in
  `theme_stats`; momentum compares 12- and 4-week excess returns (Accelerating / Steady / Fading).
  Rising terms: words and phrases in the last week's headlines far above their 8-week rate, with
  one click to make a theme. Optional AI summary of a theme's headlines. Google Trends is not
  used (unofficial access).
- **Economy page**: FRED series for the cycle (T10Y2Y, UNRATE, INDPRO) and the consumer (RSAFS,
  PCE, REVOLSL credit card debt, DRCCLACBS card delinquencies, UMCSENT) with latest, change and
  trend. Consumer health (Strong / Okay / Weak, improving or weakening) also feeds the cycle phase
  of the consumer sectors. Each series has a publication lag so past readings use only released
  data.
- **Forecasts page**: stock outlooks are base rates: every stored stock scored at each past
  month-end with the live rules (no look-ahead), grouped by profile score band and the economy
  phase then, with 1/3/6/12-month chance of a gain and 10th/50th/90th percentile returns
  (`forecast_base`; fewer than 30 cases shows "not enough history"). Sector outlooks count past
  phase changes (`sector_phase_history`). Theme outlook from Trends. Every forecast shown, plus a
  weekly one per watchlist stock and sector, is logged in `forecast_log` and checked when due
  (direction, inside the range, calibration). Optional AI wording; numbers always come from the
  model. Rebuilt weekly in the daily run (~1 minute).
- First finding on the stored data: across score bands, 60-73% of stocks rose over the next 12
  months and the ranges overlap heavily, so the signals carry little forecasting power on their
  own; the page shows that rather than a confident call.

## Hong Kong stocks

Type `700`, `0700`, `0700 HK` or `0700.HK` on the Watchlist or Portfolio page; codes are
normalised to Yahoo's `0700.HK`. HK stocks get prices, fundamentals, news, HKD -> base
currency FX and HKEX-holiday-aware stale flags. The Hang Seng Index can be added as a
screening universe in Settings > Ideas & smart money. HK filings have no source yet.

## Sri Lankan stocks (Colombo Stock Exchange)

Type the CSE code on the Watchlist or Portfolio page: `JKH.N0000`, `JKH CSE`, `CSE:JKH` or
`JKH.CM` (a bare `JKH` is read as a US ticker). Codes are stored in Yahoo form, `JKH-N0000.CM`
(`N0000` = voting shares, `X0000` = non-voting). CSE stocks are priced in LKR, converted to the
base currency in portfolio totals, use Sri Lankan holidays (including Poya days) for stale
flags, and cost 1.12% per side in backtests.

- **Prices**: Yahoo stopped updating CSE prices after 18 Feb 2026 (it repeats the last close with
  zero volume; the yfinance adapter cuts CSE histories at the last traded day). The `cse` adapter
  (`providers/cse.py`) reads the JSON endpoints behind cse.lk (undocumented, no key): about one
  year of daily high/low/close/volume, joined to Yahoo's history before that. The CSE publishes no
  daily open, so candles start at the previous close.
- **Fundamentals**: market cap, 52-week range, shares in issue and beta (vs ASPI) from the CSE;
  financial statements (EPS etc.) from Yahoo, which are still current. Sector from the CSE's GICS
  industry group.
- **FX**: Yahoo has almost no history for LKR crosses such as LKRSGD=X, so a thin pair is built
  from the USD pairs (USDSGD / USDLKR); the provider shows as "yfinance via USD".
- **Dividends**: Yahoo's up to late 2025, then the CSE's structured cash-dividend announcements
  (amount per voting or non-voting share, XD date). Announcement details are cached in memory.
- **Announcements** (`cse_announcements`, filings category): every company announcement (results,
  dividends, director dealings, disclosures, circulars) with a link to its PDF on cdn.cse.lk.
- **Benchmark**: the All Share Price Index, stored as `^ASPI.CM` from the CSE's index chart. Only
  about one year is available, so 12-month comparisons start once the app has kept a full year;
  it is a price index (no dividends), unlike the ETFs used for the other markets.
- **Screening**: the `CSE30` universe (Settings > Ideas & smart money) is the 30 largest voting
  shares by market cap from the CSE's trade summary; it is not the official S&P SL20, whose member
  list isn't published in a usable form. CSE stocks are fetched one by one through the `cse`
  adapter (the batched Yahoo download only serves markets whose first price provider is Yahoo):
  about 4 minutes the first time, then a couple of minutes a day.
- **Industries / Hidden gems**: Sri Lanka appears as a market once CSE stocks are stored.
- **Not yet**: splits after Feb 2026 (the CSE's split announcements carry the ratio but no
  effective date). A stock added after Feb 2027 will have a gap between Yahoo's last day and the
  CSE's one-year window. Smart money sources are US-only; the economy phase uses US data.

## Add a provider

1. Create `providers/my_source.py`:

   ```python
   from providers.base import NewsProvider, Provider
   from providers.registry import register

   @register("my_source")
   class MySource(Provider, NewsProvider):
       def get_news(self, symbol, since, keywords=None): ...
       def health_check(self): ...
   ```
2. Import it in `_load_builtin()` in `providers/registry.py`.
3. Add it to a category in `config/sources.yaml` (or reorder it in Settings).

## Tests and migrations

```bash
uv run pytest                    # or .venv/bin/python -m pytest
uv run alembic revision --autogenerate -m "describe change"   # after editing db/models.py
```

Migrations run automatically on app start.

## Known limitations

- yfinance is unofficial and rate-limited. Its ticker-news endpoint currently returns 404,
  so the adapter falls back to Yahoo search (by symbol, then company name and keywords).
- SGX announcements need an auth token that sgx.com issues to its own site. The adapter is
  experimental and disabled until the access method is confirmed.
- Reddit and StockTwits are disabled until their current terms are checked.
- Stale flags use NYSE holidays for US stocks and public holidays for HK and SG (close to,
  but not exactly, the exchanges' calendars).
- The economy phase uses US data (FRED) for every market.
- Singapore and Hong Kong economic series are not included yet.
- Backtests use today's index members (survivorship bias) and returns in each stock's own
  currency. Alerts are in-app only (no email or desktop notification yet).
