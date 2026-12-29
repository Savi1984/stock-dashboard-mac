"""Combined feed: latest news, filings and social items across the watchlist (FR-21)."""
from __future__ import annotations

from datetime import timedelta

import pandas as pd
import streamlit as st
from sqlalchemy import select

from app.state import busy, start_job, tickers
from config import load_settings
from db.models import Filing, News, SocialPost, utcnow
from db.session import session_scope

st.title("Feed")
ai_cfg = load_settings().get("ai") or {}
b1, b2 = st.columns([1, 3], vertical_alignment="center")
if b1.button("Summarise recent news", disabled=busy(), icon=":material/auto_awesome:",
             help="AI summary of each recent article (once) plus a daily summary per ticker"):
    if start_job("ai", [t.symbol for t in tickers()]) is not None:
        st.rerun()
b2.caption(f"Summarises articles from the last {ai_cfg.get('recent_days', 7)} days that don't have one yet, "
           "for every ticker. ✨ marks AI summaries.")
symbols = [t.symbol for t in tickers()]
if not symbols:
    st.info("Add tickers on the Watchlist page first.")
    st.stop()

c1, c2, c3, c4 = st.columns([3, 2, 1, 1])
chosen = c1.multiselect("Tickers", symbols, placeholder="All tickers")
types = c2.multiselect("Types", ["news", "filing", "social"], default=["news", "filing", "social"])
days = c3.number_input("Days", min_value=1, max_value=3650, value=14)
only_important = c4.toggle("★ only")

since = utcnow() - timedelta(days=int(days))
syms = chosen or symbols
rows: list[dict] = []
with session_scope() as s:
    if "news" in types:
        q = select(News).where(News.symbol.in_(syms), News.published_at >= since)
        if only_important:
            q = q.where(News.important.is_(True))
        rows += [{"date": n.published_at, "ticker": n.symbol, "type": "news", "title": n.headline,
                  "summary": ("✨ " + n.ai_summary) if n.ai_summary else n.summary,
                  "source": n.source, "url": n.url, "★": n.important} for n in s.scalars(q.limit(1000))]
    if "filing" in types:
        q = select(Filing).where(Filing.symbol.in_(syms), Filing.filed_at >= since)
        if only_important:
            q = q.where(Filing.important.is_(True))
        rows += [{"date": f.filed_at, "ticker": f.symbol, "type": "filing", "title": f.title,
                  "source": f.type, "url": f.url, "★": f.important} for f in s.scalars(q.limit(1000))]
    if "social" in types:
        q = select(SocialPost).where(SocialPost.symbol.in_(syms), SocialPost.posted_at >= since)
        if only_important:
            q = q.where(SocialPost.important.is_(True))
        rows += [{"date": p.posted_at, "ticker": p.symbol, "type": "social",
                  "title": (p.text_excerpt or "")[:200], "source": p.platform, "url": p.url,
                  "★": p.important} for p in s.scalars(q.limit(1000))]

if not rows:
    st.info("No items in this window. Run Update to fetch news, or widen the filters.")
    st.stop()

df = pd.DataFrame(rows).sort_values("date", ascending=False, na_position="last")
st.caption(f"{len(df)} items")
st.dataframe(
    df, hide_index=True, width="stretch", height=700,
    column_config={
        "date": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm", help="UTC"),
        "title": st.column_config.TextColumn(width="medium"),
        "summary": st.column_config.TextColumn(width="large"),
        "url": st.column_config.LinkColumn("link", display_text="open"),
        "★": st.column_config.CheckboxColumn(width="small"),
    },
)
