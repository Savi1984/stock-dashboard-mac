"""Settings: data sources (DS-7) and app settings. Changes are written back to config/*.yaml."""
from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from config import (
    CATEGORIES,
    env,
    load_settings,
    load_sources,
    load_sources_doc,
    mask,
    save_settings,
    save_sources_doc,
    set_env_var,
)
from db.models import FetchLog
from db.session import session_scope
from providers.registry import Registry, registered, supports

st.title("Settings")
tab_sources, tab_keys, tab_ai, tab_ideas, tab_app, tab_storage, tab_log = st.tabs(
    ["Data sources", "API keys", "AI summaries", "Ideas & smart money", "App settings", "Storage", "Fetch log"])

CATEGORY_LABELS = {"prices": "Price history", "fundamentals": "Fundamentals", "news": "News",
                   "filings": "Filings and announcements", "social": "Social"}


def last_status() -> dict[tuple[str, str], tuple]:
    with session_scope() as s:
        latest = (select(FetchLog.category, FetchLog.provider, func.max(FetchLog.id).label("mid"))
                  .group_by(FetchLog.category, FetchLog.provider).subquery())
        rows = s.execute(select(FetchLog).join(latest, FetchLog.id == latest.c.mid)).scalars().all()
    return {(r.category, r.provider): (r.status, r.fetched_at, r.error) for r in rows}


def commit(doc) -> None:
    """Write the change back to config/sources.yaml and redraw (DS-7)."""
    save_sources_doc(doc)
    st.toast("Saved to config/sources.yaml")
    st.rerun()


# ---------------------------------------------------------------- sources
with tab_sources:
    st.caption("Providers are tried top to bottom; the first enabled provider covering the ticker's "
               "market that succeeds wins. Changing providers never deletes data; use Full refresh "
               "to re-pull a ticker from the new source.")
    doc = load_sources_doc()
    classes = registered()
    status = last_status()

    for cat in CATEGORIES:
        provs = (doc.get(cat) or {}).get("providers") or []
        st.subheader(CATEGORY_LABELS[cat])
        if not provs:
            st.caption("No providers configured.")
            continue
        for i, p in enumerate(provs):
            name = str(p.get("name"))
            cls = classes.get(name)
            with st.container(border=True):
                c = st.columns([0.5, 0.5, 2.2, 1.2, 3.6, 1.4], vertical_alignment="center")
                if c[0].button("", key=f"up_{cat}_{name}", icon=":material/arrow_upward:", disabled=i == 0,
                               type="tertiary", help="Move up"):
                    provs.insert(i - 1, provs.pop(i))
                    commit(doc)
                if c[1].button("", key=f"dn_{cat}_{name}", icon=":material/arrow_downward:",
                               disabled=i == len(provs) - 1, type="tertiary", help="Move down"):
                    provs.insert(i + 1, provs.pop(i))
                    commit(doc)
                c[2].markdown(f"**{i + 1}. {name}**")
                enabled = c[3].toggle("Enabled", value=bool(p.get("enabled", True)), key=f"en_{cat}_{name}")
                if enabled != bool(p.get("enabled", True)):
                    p["enabled"] = enabled
                    commit(doc)

                notes = []
                if cls is None:
                    notes.append(":red[not registered]")
                elif not supports(cls, cat):
                    notes.append(f":red[does not implement {cat}]")
                missing = [str(v) for k, v in p.items() if str(k).endswith("_env") and not env(str(v))]
                if missing:
                    notes.append(f":orange[missing in .env: {', '.join(missing)}]")
                notes.append("markets: " + ", ".join(str(m) for m in (p.get("markets") or ["ALL"])))
                last = status.get((cat, name))
                if last:
                    colour = {"ok": "green", "empty": "gray", "error": "red", "skipped": "orange"}.get(last[0], "gray")
                    notes.append(f":{colour}[last call {last[0]} {last[1]:%Y-%m-%d %H:%M}]")
                c[4].caption(" · ".join(notes), help=last[2] if last and last[2] else None)

                if c[5].button("Test connection", key=f"test_{cat}_{name}", disabled=cls is None):
                    with st.spinner(f"Testing {name}…"):
                        try:
                            msg = Registry().instance(cat, name).health_check()
                            st.success(f"{name}: {msg}")
                        except Exception as exc:  # noqa: BLE001
                            st.error(f"{name}: {exc}")

                with st.expander("Options"):
                    o = st.columns(4)
                    rl = o[0].number_input("Rate limit / min", min_value=0, max_value=10000,
                                           value=int(p.get("rate_limit_per_min") or 0), key=f"rl_{cat}_{name}")
                    to = o[1].number_input("Timeout (s)", min_value=1, max_value=300,
                                           value=int(p.get("timeout") or 20), key=f"to_{cat}_{name}")
                    rt = o[2].number_input("Retries", min_value=0, max_value=10,
                                           value=int(p.get("retries") or 0), key=f"rt_{cat}_{name}")
                    mk = o[3].text_input("Markets", value=", ".join(str(m) for m in (p.get("markets") or [])),
                                         key=f"mk_{cat}_{name}", help="e.g. US, SGX, HKEX or ALL")
                    if "subreddits" in p:
                        subs = st.text_input("Subreddits", value=", ".join(p.get("subreddits") or []),
                                             key=f"sr_{cat}_{name}")
                    if st.button("Apply options", key=f"apply_{cat}_{name}"):
                        p["rate_limit_per_min"] = int(rl)
                        p["timeout"] = int(to)
                        p["retries"] = int(rt)
                        p["markets"] = [m.strip().upper() for m in mk.split(",") if m.strip()]
                        if "subreddits" in p:
                            p["subreddits"] = [x.strip() for x in subs.split(",") if x.strip()]
                        commit(doc)

    unused = sorted(set(classes) - {str(p.get("name")) for cat in CATEGORIES
                                     for p in ((doc.get(cat) or {}).get("providers") or [])})
    if unused:
        st.caption("Registered but not configured: " + ", ".join(unused))


# ---------------------------------------------------------------- API keys
KEY_INFO = {
    "ANTHROPIC_API_KEY": ("Claude API (optional)", "Claude API key from console.anthropic.com. Only needed if "
                                                  "the AI summaries engine is set to 'Claude API'; the default "
                                                  "engine uses your Claude Pro subscription instead."),
    "FINNHUB_KEY": ("Finnhub news", "Free key from finnhub.io. Better US company news."),
    "SEC_USER_AGENT": ("SEC EDGAR filings", "Not a secret: your name and email, e.g. 'Jane Doe jane@example.com'. "
                                            "SEC requires it to identify who is downloading."),
    "ALPHA_VANTAGE_KEY": ("Alpha Vantage", "Free key from alphavantage.co (fallback prices, news)."),
    "REDDIT_CLIENT_ID": ("Reddit", "Script app id from reddit.com/prefs/apps (optional)."),
    "REDDIT_CLIENT_SECRET": ("Reddit", "Secret for the Reddit app above."),
    "SGX_AUTH_TOKEN": ("SGX announcements", "Experimental; see providers/sgx.py."),
}


def providers_using(var: str) -> list[tuple[str, str]]:
    return [(cat, str(p["name"])) for cat, provs in load_sources().items() for p in provs
            if var in [str(v) for k, v in p.items() if str(k).endswith("_env")]]


def test_key(var: str) -> str:
    if var == "ANTHROPIC_API_KEY":
        import anthropic

        model = load_settings()["ai"]["api_model"]
        info = anthropic.Anthropic().models.retrieve(model)
        return f"OK - key works, model {info.id} available"
    users = providers_using(var)
    if not users:
        raise ValueError("no configured provider uses this key")
    cat, name = users[0]
    return Registry().instance(cat, name).health_check()


with tab_keys:
    st.caption("Keys are saved to the `.env` file in the app folder. It stays on this computer and is "
               "excluded from version control. They are never written to the config files or the database.")
    referenced = {str(v) for provs in load_sources().values() for p in provs
                  for k, v in p.items() if str(k).endswith("_env")}
    for var in list(KEY_INFO) + sorted(referenced - set(KEY_INFO)):
        label, help_text = KEY_INFO.get(var, (var, ""))
        current = env(var)
        with st.container(border=True):
            c = st.columns([2.2, 3.2, 1, 1, 1], vertical_alignment="bottom")
            c[0].markdown(f"**{label}**  \n`{var}` · "
                          + (f":green[{mask(current)}]" if current else ":gray[not set]"))
            is_secret = var != "SEC_USER_AGENT"
            new = c[1].text_input("New value", key=f"key_{var}", type="password" if is_secret else "default",
                                  placeholder="paste to set or replace", help=help_text,
                                  label_visibility="collapsed")
            if c[2].button("Save", key=f"save_{var}", disabled=not new.strip()):
                try:
                    set_env_var(var, new.strip())
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    st.session_state.pop(f"key_{var}", None)
                    st.toast(f"{var} saved")
                    st.rerun()
            if c[3].button("Test", key=f"test_{var}", disabled=not current):
                with st.spinner("Testing…"):
                    try:
                        st.success(f"{label}: {test_key(var)}")
                    except Exception as exc:  # noqa: BLE001
                        st.error(f"{label}: {exc}")
            if c[4].button("Remove", key=f"rm_{var}", disabled=not current, type="tertiary"):
                set_env_var(var, None)
                st.toast(f"{var} removed")
                st.rerun()
            users = providers_using(var)
            if users:
                st.caption("Used by: " + ", ".join(f"{n} ({c_})" for c_, n in users))
            elif var == "ANTHROPIC_API_KEY":
                d = load_settings()["ai"]
                st.caption("AI summaries engine: **" + ("Claude API (uses this key)" if d["backend"] == "api"
                                                       else "Claude Code / Pro subscription (key not used)")
                           + "**. Change it in the AI summaries tab.")

# ---------------------------------------------------------------- AI summaries
with tab_ai:
    from ingestion.ai import find_claude, test_backend

    ai = load_settings()["ai"]
    st.caption("Summarises each recent news article once (articles don't change, so summaries are stored and "
               "never redone) and writes one summary per ticker per day. Older items are not summarised. "
               "Run it from the Feed or Ticker page, or automatically after each update.")
    with st.form("ai_settings"):
        engines = {"claude_code": "Claude Code - your Claude Pro/Max subscription (no API key)",
                   "api": "Claude API - pay per use with an API key"}
        backend = st.radio("Engine", list(engines), format_func=engines.get,
                           index=list(engines).index(ai["backend"]) if ai["backend"] in engines else 0)
        c1, c2 = st.columns(2)
        cc_model = c1.selectbox("Claude Code model", ["haiku", "sonnet", "opus"],
                                index=["haiku", "sonnet", "opus"].index(ai["claude_code_model"])
                                if ai["claude_code_model"] in ("haiku", "sonnet", "opus") else 0,
                                help="Haiku is fast and uses the least of your plan's usage limit.")
        api_model = c2.text_input("Claude API model", value=str(ai["api_model"]))
        c1, c2 = st.columns(2)
        arts = c1.toggle("Summarise each article", value=bool(ai["summarize_articles"]))
        daily = c2.toggle("Daily summary per ticker", value=bool(ai["daily_summary"]))
        recent = c1.number_input("Only items from the last (days)", 1, 60, int(ai["recent_days"]))
        per_run = c2.number_input("Max articles per ticker per run", 1, 500, int(ai["max_articles_per_run"]),
                                  help="Caps usage of your plan / API spend")
        auto = st.toggle("Run automatically after each data update", value=bool(ai["enabled"]))
        if st.form_submit_button("Save", type="primary"):
            save_settings({"ai": {"backend": backend, "claude_code_model": cc_model,
                                  "api_model": api_model.strip() or "claude-opus-5-5",
                                  "summarize_articles": bool(arts), "daily_summary": bool(daily),
                                  "recent_days": int(recent), "max_articles_per_run": int(per_run),
                                  "enabled": bool(auto)}})
            st.success("Saved to config/settings.yaml")
    exe = find_claude()
    st.caption(f"Claude Code: {'found at `' + exe + '`' if exe else ':red[not found]'}. It runs with all tools "
               "disabled, no plugins or MCP servers, in an empty folder: article text can't make it act on "
               "your computer. Usage counts towards your plan's limits.")
    if st.button("Test AI engine"):
        with st.spinner("Asking Claude…"):
            try:
                st.success(test_backend(load_settings()["ai"]))
            except Exception as exc:  # noqa: BLE001
                st.error(str(exc))

# ---------------------------------------------------------------- ideas & smart money
with tab_ideas:
    from ingestion.universe import UNIVERSES

    cfg_all = load_settings()
    ic, sc = cfg_all["ideas"], cfg_all["smart_money"]
    with st.form("ideas_settings"):
        st.markdown("**Ideas screen**")
        unis = st.multiselect("Stocks to screen", list(UNIVERSES), default=[u for u in ic["universes"] if u in UNIVERSES],
                              format_func=UNIVERSES.get)
        c1, c2, c3 = st.columns(3)
        top_n = c1.number_input("Picks per style", 3, 50, int(ic["top_n"]))
        cov = c2.slider("Minimum data coverage", 0.0, 1.0, float(ic["min_coverage"]), 0.05,
                        help="Share of a style's rules that must have data for a stock to be ranked")
        dv = c3.number_input("Minimum daily traded value", 0, 10_000_000_000, int(ic["min_dollar_volume"]),
                             step=500_000, help="Median of the last 20 days, in the listing currency")
        c1, c2, c3 = st.columns(3)
        hy = c1.number_input("History for screened stocks (years)", 2, 20, int(ic["history_years"]))
        fe = c2.number_input("Refresh their fundamentals every (days)", 1, 90, int(ic["fundamentals_every_days"]))
        notes = c3.toggle("AI note per pick", value=bool(ic["ai_notes"]),
                          help="One Claude call per style per day, using the AI summaries engine")
        st.divider()
        st.markdown("**Smart money**")
        c1, c2, c3 = st.columns(3)
        ib = c1.number_input("Insider trades: first load (days)", 1, 365, int(sc["insider_backfill_days"]))
        cb = c2.number_input("House trades: first load (days)", 7, 730, int(sc["congress_backfill_days"]))
        fq = c3.number_input("13F quarters per fund", 2, 8, int(sc["funds_quarters"]))
        auto_daily = st.toggle("Start the daily run when the app opens (if the last one is over 20 hours old)",
                               value=bool(cfg_all.get("auto_daily_on_open")))
        if st.form_submit_button("Save", type="primary"):
            save_settings({"ideas": {"universes": unis, "top_n": int(top_n), "min_coverage": float(cov),
                                     "min_dollar_volume": int(dv), "history_years": int(hy),
                                     "fundamentals_every_days": int(fe), "ai_notes": bool(notes)},
                           "smart_money": {"insider_backfill_days": int(ib), "congress_backfill_days": int(cb),
                                           "funds_quarters": int(fq)},
                           "auto_daily_on_open": bool(auto_daily)})
            st.success("Saved to config/settings.yaml")
    st.caption("Tracked funds, people (e.g. Trump) and market-news topics are listed in "
               "`config/smart_money.yaml`; edit that file to change them.")
    from config import load_smart_money

    sm = load_smart_money()
    st.dataframe(pd.DataFrame(sm["funds"]), hide_index=True, width="stretch")
    st.caption("People: " + ", ".join(sm["people"]) + " · Market topics: " + ", ".join(sm["market_news_topics"]))

    st.markdown("**Administration officials** (OGE Form 278-T reports; the name must match OGE's search exactly, "
                "e.g. \"Bessent, Scott\")")
    from config import save_smart_money_section

    admin_df = pd.DataFrame(sm["administration"] or [{"oge_name": "", "role": "", "group": "", "enabled": True}],
                            columns=["oge_name", "role", "group", "enabled"])
    admin_edit = st.data_editor(admin_df, num_rows="dynamic", hide_index=True, width="stretch", key="admin_editor",
                                column_config={"oge_name": st.column_config.TextColumn("OGE name", required=True),
                                               "group": st.column_config.SelectboxColumn(
                                                   "Group", options=["Trump family", "Cabinet", "White House",
                                                                     "Federal Reserve", "Regulators", "Allies & advisers"]),
                                               "enabled": st.column_config.CheckboxColumn("On", default=True)})
    st.markdown("**Administration-linked companies** (watch group on Smart money > Politics & administration)")
    linked_df = pd.DataFrame(sm["linked_companies"] or [{"symbol": "", "why": ""}], columns=["symbol", "why"])
    linked_edit = st.data_editor(linked_df, num_rows="dynamic", hide_index=True, width="stretch", key="linked_editor",
                                 column_config={"why": st.column_config.TextColumn("Documented tie", width="large")})
    people_text = st.text_input("Form 4 names (insider filings for any company; comma-separated, \"Last First\")",
                                value=", ".join(sm["people"]), key="people_text")
    if st.button("Save lists", type="primary", key="save_admin_lists"):
        admin_rows = [{"oge_name": str(r.oge_name).strip(), "role": str(r.role or "").strip(),
                       "group": str(r.group or "").strip(), "enabled": bool(r.enabled)}
                      for r in admin_edit.itertuples() if str(r.oge_name or "").strip()]
        linked_rows = [{"symbol": str(r.symbol).strip().upper(), "why": str(r.why or "").strip()}
                       for r in linked_edit.itertuples() if str(r.symbol or "").strip()]
        save_smart_money_section("administration", admin_rows)
        save_smart_money_section("linked_companies", linked_rows)
        save_smart_money_section("people", [p.strip() for p in people_text.split(",") if p.strip()])
        st.success("Saved to config/smart_money.yaml; new names are loaded on the next smart-money update.")

    st.divider()
    with st.form("alert_contrarian_settings"):
        al, ct = cfg_all.get("alerts") or {}, cfg_all.get("contrarian") or {}
        st.markdown("**Alerts**")
        near = st.slider("Alert when the price is within this % of a saved buy/sell/stop level", 0.5, 10.0,
                         float(al.get("near_pct", 0.03)) * 100, 0.5)
        st.markdown("**Contrarian value-trap guardrails** (a stock failing one is held at *Wait*)")
        c1, c2, c3 = st.columns(3)
        g1 = c1.toggle("Require profits or positive free cash flow", value=bool(ct.get("require_profit_or_fcf", True)))
        g2 = c2.number_input("Max debt/equity % (0 = off; financials exempt)", 0.0, 2000.0,
                             float(ct.get("max_debt_to_equity") or 0), step=25.0)
        g3 = c3.toggle("No dividend cut in the last full year", value=bool(ct.get("no_dividend_cut", True)))
        if st.form_submit_button("Save", type="primary"):
            save_settings({"alerts": {"near_pct": round(near / 100, 4)},
                           "contrarian": {"require_profit_or_fcf": bool(g1), "max_debt_to_equity": float(g2),
                                          "no_dividend_cut": bool(g3)}})
            st.cache_data.clear()  # cached signals use the guardrails
            st.success("Saved to config/settings.yaml")

# ---------------------------------------------------------------- app settings
with tab_app:
    from config import APPEARANCES, get_appearance, set_appearance

    st.markdown("**Appearance**")
    labels = {"system": "🖥️ System", "light": "☀️ Light", "dark": "🌙 Dark"}
    current = get_appearance()
    mode = st.segmented_control("Colour theme", APPEARANCES, default=current, format_func=labels.get,
                                key="appearance", help="System follows your computer's light/dark setting")
    if mode and mode != current:
        set_appearance(mode)
        st.rerun()
    st.caption("Applies straight away (refresh the browser tab if a part of the page keeps the old colours). "
               "Saved in .streamlit/config.toml.")
    st.divider()
    cfg = load_settings()
    with st.form("app_settings"):
        c1, c2 = st.columns(2)
        years = c1.number_input("History depth on add (years)", 1, 50, int(cfg["history_years"]))
        retention = c2.number_input("Keep news/filings/social for (days)", 7, 3650, int(cfg["retention_days"]),
                                    help="Items marked important or linked to a note are kept regardless")
        news_lb = c1.number_input("News/social lookback on first load (days)", 1, 365,
                                  int(cfg["news_lookback_days"]))
        fil_lb = c2.number_input("Filings lookback on first load (days)", 1, 3650,
                                 int(cfg["filings_lookback_days"]))
        stale = c1.number_input("Flag as stale after (trading days)", 1, 30, int(cfg["stale_after_days"]))
        auto = c2.toggle("Run Update all on open when data is over a day old",
                         value=bool(cfg["auto_update_on_open"]))
        home = c1.text_input("Home currency for portfolio totals", value=str(cfg.get("base_currency", "SGD")),
                             max_chars=3, help="ISO code, e.g. SGD, USD, EUR. FX rates load on the next update.")
        if st.form_submit_button("Save settings", type="primary"):
            save_settings({
                "history_years": int(years), "retention_days": int(retention),
                "news_lookback_days": int(news_lb), "filings_lookback_days": int(fil_lb),
                "stale_after_days": int(stale), "auto_update_on_open": bool(auto),
                "base_currency": (home.strip().upper() or "SGD")[:3],
            })
            st.success("Saved to config/settings.yaml")

# ---------------------------------------------------------------- storage
with tab_storage:
    from config import DB_PATH
    from db.models import Base

    st.caption(f"Everything lives in one SQLite file: `{DB_PATH}`. Configuration stays in `config/*.yaml`, "
               "API keys only in `.env`.")
    descriptions = {
        "tickers": "Watchlist: symbol, name, exchange, market, currency, sector, keywords",
        "prices_daily": "Daily raw OHLC + volume as traded",
        "dividends": "Dividends per share by ex-date (raw)",
        "splits": "Stock splits (new shares per old share)",
        "fundamentals": "Statements and ratios, one row per metric per period",
        "news": "Headlines, source, link, summary, ★ flag",
        "filings": "Filings and exchange announcements",
        "social_posts": "Social posts with score / sentiment",
        "notes": "Your notes with a snapshot of the numbers",
        "note_links": "Which news/filings a note was based on",
        "digests": "AI daily digests",
        "targets": "Your own buy / sell / stop prices",
        "signal_history": "Each time a signal verdict changed",
        "transactions": "Your buy / sell trades (portfolio)",
        "fx_rates": "Daily FX rates into your home currency",
        "jobs": "Background job progress and results",
        "fetch_log": "Every provider call and its outcome",
        "alembic_version": "Database schema version",
    }
    with session_scope() as s:
        counts = []
        for name in list(Base.metadata.tables) + ["alembic_version"]:
            try:
                n = s.execute(select(func.count()).select_from(Base.metadata.tables[name])).scalar()                     if name in Base.metadata.tables else 1
            except Exception:  # noqa: BLE001
                n = None
            counts.append({"table": name, "rows": n, "what": descriptions.get(name, "")})
    size = DB_PATH.stat().st_size / 1e6 if DB_PATH.exists() else 0
    st.metric("Database size", f"{size:,.1f} MB")
    st.dataframe(pd.DataFrame(counts), hide_index=True, width="stretch",
                 column_config={"what": st.column_config.TextColumn("What it holds", width="large")})

# ---------------------------------------------------------------- fetch log
with tab_log:
    with session_scope() as s:
        logs = s.execute(select(FetchLog.fetched_at, FetchLog.job_id, FetchLog.symbol, FetchLog.category,
                                FetchLog.provider, FetchLog.status, FetchLog.records, FetchLog.error)
                         .order_by(FetchLog.id.desc()).limit(500)).all()
    if not logs:
        st.caption("No provider calls yet.")
    else:
        st.dataframe(pd.DataFrame(logs, columns=["time (UTC)", "job", "symbol", "category", "provider",
                                                 "status", "records", "error"]),
                     hide_index=True, width="stretch", height=600)
