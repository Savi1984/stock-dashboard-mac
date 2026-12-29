"""Trends: investment themes ranked by momentum, rising terms in the news (v2 FR-76..FR-80, FR-87)."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from analytics.signals import PROFILES
from analytics.trends import momentum, rising_terms, theme_frame, theme_headlines
from analytics.valuation import key_numbers
from app.state import ICON, busy, cached_signals, data_version, last_price_dates, start_job
from config import load_settings, load_themes, save_themes
from db.models import Ticker
from db.session import session_scope

settings = load_settings()
is_busy = busy()
themes = load_themes()
st.title("Trends")
st.caption("Investment themes ranked by how their stocks have done against the S&P 500 (SPY) and how often they appear "
           "in the news you store, plus words that suddenly show up in headlines. Momentum describes the recent past; "
           "it can reverse at any time. Research aid, not financial advice.")

c1, c2 = st.columns([1.3, 5], vertical_alignment="center")
if c1.button("Update trends", type="primary", disabled=is_busy, icon=":material/refresh:",
             help="Recompute the last 13 weeks from stored news and prices (also part of the daily run)"):
    if start_job("trends") is not None:
        st.rerun()
c2.caption("Theme stocks are stored automatically and priced with the daily run. Mentions use the news already "
           "collected (watchlist and market topics), so they get more reliable as news builds up.")

with session_scope() as s:
    stats = theme_frame(s)
mom = momentum(stats)
OUTLOOK = {"Accelerating": "🚀 Accelerating", "Steady": "➡️ Steady", "Fading": "🍂 Fading"}

tab_rank, tab_theme, tab_terms, tab_edit = st.tabs(["Momentum", "Theme detail", "Rising terms", "Edit themes"])

# ---------------------------------------------------------------- ranking
with tab_rank:
    if mom.empty:
        st.info("No theme statistics yet. Click **Update trends** (after the daily run has priced the theme stocks).")
    else:
        show = mom.copy()
        for col in ("excess_12w", "excess_4w", "basket_12w", "share_4w"):
            show[col] = show[col] * 100
        show["outlook"] = show["outlook"].map(lambda o: OUTLOOK.get(o, "–"))
        st.dataframe(show[["theme", "outlook", "excess_12w", "excess_4w", "basket_12w", "mentions_4w", "share_4w", "buzz",
                           "members"]], hide_index=True, width="stretch", column_config={
            "theme": "Theme",
            "outlook": st.column_config.TextColumn("Momentum", help="Accelerating: the last 4 weeks beat the 12-week "
                                                   "pace and news mentions are not falling. Fading: the reverse."),
            "excess_12w": st.column_config.NumberColumn("12 weeks vs SPY", format="%+.1f%%"),
            "excess_4w": st.column_config.NumberColumn("4 weeks vs SPY", format="%+.1f%%"),
            "basket_12w": st.column_config.NumberColumn("Basket 12 weeks", format="%+.1f%%"),
            "mentions_4w": st.column_config.NumberColumn("Mentions (4 wk)"),
            "share_4w": st.column_config.NumberColumn("Share of headlines", format="%.1f%%"),
            "buzz": st.column_config.NumberColumn("Buzz", format="%.2fx",
                                                  help="Share of headlines in the last 4 weeks vs the 8 before"),
            "members": st.column_config.NumberColumn("Stocks priced")})
        picked = st.multiselect("Compare", list(mom["theme"]), default=list(mom["theme"])[:3], key="tr_pick")
        if picked:
            fig = go.Figure()
            g = stats[stats["theme"].isin(picked)].sort_values("week")
            for th, x in g.groupby("theme"):
                ex = ((1 + x["basket_return"].fillna(0)).cumprod() / (1 + x["bench_return"].fillna(0)).cumprod() - 1) * 100
                fig.add_trace(go.Scatter(x=x["week"], y=ex, name=th, line=dict(width=1.8)))
            fig.add_hline(y=0, line_dash="dot", line_width=1)
            fig.update_layout(height=360, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                              yaxis_title="vs SPY, cumulative %", legend=dict(orientation="h", y=1.08, x=0))
            st.plotly_chart(fig, width="stretch")
            fig2 = go.Figure()
            for th, x in g.groupby("theme"):
                share = (x["mentions"] / x["headlines"].where(x["headlines"] > 0)) * 100
                fig2.add_trace(go.Bar(x=x["week"], y=share, name=th))
            fig2.update_layout(height=260, margin=dict(l=10, r=10, t=10, b=10), barmode="group",
                               yaxis_title="% of headlines", legend=dict(orientation="h", y=1.1, x=0))
            st.plotly_chart(fig2, width="stretch")

# ---------------------------------------------------------------- theme detail
with tab_theme:
    if not themes:
        st.info("No themes defined. Add one under **Edit themes**.")
    else:
        names = [t["name"] for t in themes]
        name = st.selectbox("Theme", names, key="tr_theme")
        theme = next(t for t in themes if t["name"] == name)
        profile = settings.get("signal_profile") if settings.get("signal_profile") in PROFILES else "long_term"
        row = mom[mom["theme"] == name].iloc[0] if not mom.empty and name in set(mom["theme"]) else None
        if row is not None:
            m = st.columns(4)
            m[0].metric("Momentum", OUTLOOK.get(row["outlook"], "–"))
            m[1].metric("12 weeks vs SPY", f"{row['excess_12w'] * 100:+.1f}%" if pd.notna(row["excess_12w"]) else "–")
            m[2].metric("4 weeks vs SPY", f"{row['excess_4w'] * 100:+.1f}%" if pd.notna(row["excess_4w"]) else "–")
            m[3].metric("Mentions (4 weeks)", int(row["mentions_4w"]))
        st.markdown(f"**Stocks** ({PROFILES[profile].label} signals)")
        last = last_price_dates()
        rows = []
        with session_scope() as s:
            for sym in theme["tickers"]:
                t = s.get(Ticker, sym)
                k = key_numbers(s, sym) if t else None
                sig = cached_signals(sym, data_version(t, last.get(sym))) if t and last.get(sym) else None
                a = sig[profile] if sig else None
                rows.append({"Ticker": sym, "Name": t.name if t else None, "Price": k.price if k else None,
                             "1M": k.change_1m * 100 if k and k.change_1m is not None else None,
                             "1Y": k.change_1y * 100 if k and k.change_1y is not None else None,
                             "P/E": k.pe if k else None,
                             "Signal": f"{ICON[a['stance']]} {a['verdict']}" if a else "",
                             "Watchlist": "👁" if t and t.on_watchlist else ""})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
            "Price": st.column_config.NumberColumn(format="%.2f"), "1M": st.column_config.NumberColumn(format="%+.1f%%"),
            "1Y": st.column_config.NumberColumn(format="%+.1f%%"), "P/E": st.column_config.NumberColumn(format="%.1f")})
        with session_scope() as s:
            heads = theme_headlines(s, theme)
        st.markdown(f"**Recent headlines** ({len(heads)} in 30 days, matched on: {', '.join(theme['keywords'])})")
        for h in heads.head(15).itertuples():
            st.markdown(f"- [{h.headline}]({h.url}) :gray[{pd.Timestamp(h.published_at):%d %b}]")
        if not heads.empty and st.button("Why is it moving? (AI summary)", icon=":material/auto_awesome:",
                                         key=f"ai_{name}"):
            from ingestion import ai

            prompt = (f"Theme: {name}. Basket of {', '.join(theme['tickers'])}. "
                      + (f"Last 12 weeks vs S&P 500: {row['excess_12w'] * 100:+.1f}%; last 4 weeks: "
                         f"{row['excess_4w'] * 100:+.1f}%. " if row is not None and pd.notna(row["excess_12w"]) else "")
                      + "Recent headlines:\n" + "\n".join(f"- {h}" for h in heads["headline"].head(25)))
            system = ("You explain market themes to a private investor in 4-6 plain sentences: what the headlines say "
                      "is driving the theme, and what could reverse it. Use only the information given; do not invent "
                      "numbers; no buy or sell advice.")
            with st.spinner("Asking Claude…"):
                try:
                    text, model = ai.get_backend(settings.get("ai") or {}).complete(system, prompt)
                    st.session_state[f"ai_theme_{name}"] = (text, model)
                except Exception as exc:  # noqa: BLE001 - shown to the user
                    st.warning(f"AI summary unavailable: {exc}")
        if st.session_state.get(f"ai_theme_{name}"):
            text, model = st.session_state[f"ai_theme_{name}"]
            st.info(f"✨ {text}")
            st.caption(f"{model} · from the headlines above")

# ---------------------------------------------------------------- rising terms
with tab_terms:
    st.caption("Words and phrases in the last 7 days' headlines that appeared much more often than in the 8 weeks "
               "before (lift = times more than expected). A candidate for a new theme.")
    with session_scope() as s:
        terms = rising_terms(s, themes)
    if terms.empty:
        st.info("Nothing stands out yet; this needs a few weeks of stored news.")
    else:
        for r in terms.itertuples():
            c1, c2 = st.columns([6, 1], vertical_alignment="center")
            c1.markdown(f"**{r.term}** · {r.recent} headlines this week (vs {r.baseline} in 8 weeks, lift {r.lift}x)  \n"
                        + "  \n".join(f":gray[{e}]" for e in r.examples))
            if c2.button("Make theme", key=f"mk_{r.term}"):
                save_themes(themes + [{"name": r.term.title(), "keywords": [r.term], "tickers": []}])
                st.toast(f"Added theme '{r.term.title()}'; add its stocks under Edit themes.")
                st.rerun()
    st.caption("Google Trends search interest is not included: its only access is unofficial and breaks without notice.")

# ---------------------------------------------------------------- edit
with tab_edit:
    st.caption("Keywords are matched as whole words in headlines and summaries; tickers form the equal-weight basket "
               "(Yahoo symbols). New tickers are stored and priced on the next daily run. Saved to config/themes.yaml.")
    df = pd.DataFrame([{"name": t["name"], "keywords": ", ".join(t["keywords"]), "tickers": ", ".join(t["tickers"])}
                       for t in themes] or [{"name": "", "keywords": "", "tickers": ""}])
    edited = st.data_editor(df, num_rows="dynamic", hide_index=True, width="stretch", key="themes_editor",
                            column_config={"name": st.column_config.TextColumn("Theme", required=True),
                                           "keywords": st.column_config.TextColumn("Keywords", width="large"),
                                           "tickers": st.column_config.TextColumn("Tickers", width="large")})
    if st.button("Save themes", type="primary"):
        out = []
        for r in edited.itertuples():
            if str(r.name or "").strip():
                out.append({"name": str(r.name).strip(),
                            "keywords": [k.strip() for k in str(r.keywords or "").split(",") if k.strip()],
                            "tickers": [x.strip().upper() for x in str(r.tickers or "").split(",") if x.strip()]})
        save_themes(out)
        st.success(f"Saved {len(out)} themes.")
        st.rerun()
