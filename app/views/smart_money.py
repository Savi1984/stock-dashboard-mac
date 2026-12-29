"""Smart money: famous investors (13F), insider trades (Form 4), House trades, market news."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from app.state import busy, start_job
from config import env, load_smart_money
from db.models import CongressDoc, CongressTrade, Digest, FundFiling, InsiderTrade, News, Ticker, UniverseMember
from db.session import session_scope
from ingestion.smart_money import MARKET, fund_changes

st.title("Smart money")
st.caption("What well-known investors, company insiders and members of Congress have been buying and selling, "
           "from official filings, plus market-wide news. All of it is delayed by law (13F up to 45 days after "
           "quarter end, Form 4 within 2 business days, House reports up to 45 days). Use it as one input, "
           "not a reason to buy on its own.")

is_busy = busy()
c1, c2 = st.columns([1.3, 5], vertical_alignment="center")
if c1.button("Update smart money", disabled=is_busy, icon=":material/sync:"):
    if start_job("smart_money") is not None:
        st.rerun()
if not env("SEC_USER_AGENT"):
    c2.warning("Set **SEC_USER_AGENT** (your name and email) in Settings > API keys: SEC requires it for 13F "
               "and insider data. House trades and market news work without it.")

tab_funds, tab_ins, tab_cong, tab_pol, tab_news = st.tabs(["Famous investors", "Insiders", "Congress",
                                                            "Politics & administration", "Market news"])

with session_scope() as s:
    watch = set(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))))
    universe = set(s.scalars(select(UniverseMember.symbol)))

# ---------------------------------------------------------------- 13F
with tab_funds:
    with session_scope() as s:
        changes = pd.DataFrame(fund_changes(s))
        periods = dict(s.execute(select(FundFiling.fund, func.max(FundFiling.period)).group_by(FundFiling.fund)).all())
    if changes.empty:
        st.info("No 13F data yet. Click **Update smart money**.")
    else:
        view = st.radio("View", ["Most bought across funds", "By fund"], horizontal=True)
        if view == "Most bought across funds":
            buys = changes[changes["action"].isin(["new", "added"]) & changes["symbol"].notna()]
            sells = changes[changes["action"].isin(["reduced", "sold out"]) & changes["symbol"].notna()]
            agg = (buys.groupby(["symbol", "issuer"]).agg(funds=("fund", lambda x: ", ".join(sorted(set(x)))),
                                                         n=("fund", "nunique"), value=("value", "sum"))
                   .reset_index().sort_values(["n", "value"], ascending=False))
            agg["sold by"] = agg["symbol"].map(sells.groupby("symbol")["fund"].apply(lambda x: ", ".join(sorted(set(x)))))
            agg["on watchlist"] = agg["symbol"].isin(watch)
            st.caption("Stocks that tracked funds opened or added to in their latest quarter.")
            st.dataframe(agg.head(100), hide_index=True, width="stretch", column_config={
                "n": st.column_config.NumberColumn("# funds adding"),
                "value": st.column_config.NumberColumn("Value held now (USD)", format="%,.0f"),
                "funds": st.column_config.TextColumn("Funds adding", width="large"),
            })
        else:
            fund = st.selectbox("Fund", sorted(changes["fund"].unique()))
            sub = changes[changes["fund"] == fund].copy()
            st.caption(f"Holdings as of {periods.get(fund)} vs the previous quarter (13F, long stock positions).")
            order = {"new": 0, "added": 1, "reduced": 2, "sold out": 3, "unchanged": 4, "held": 5}
            sub["o"] = sub["action"].map(order)
            sub = sub.sort_values(["o", "value"], ascending=[True, False])
            st.dataframe(sub[["symbol", "issuer", "action", "shares", "prev_shares", "change_pct", "value", "weight"]],
                         hide_index=True, width="stretch", column_config={
                             "change_pct": st.column_config.NumberColumn("Change", format="percent"),
                             "shares": st.column_config.NumberColumn(format="%,.0f"),
                             "prev_shares": st.column_config.NumberColumn("Prev shares", format="%,.0f"),
                             "value": st.column_config.NumberColumn("Value (USD)", format="%,.0f"),
                             "weight": st.column_config.ProgressColumn("Weight", min_value=0.0, max_value=0.5,
                                                                       format="percent"),
                         })
        notes = [f"{f['name']}: {f['note']}" for f in load_smart_money()["funds"] if f.get("note")]
        if notes:
            st.caption("Notes: " + "; ".join(notes) + ". Edit the fund list in config/smart_money.yaml.")

# ---------------------------------------------------------------- Form 4
with tab_ins:
    people = load_smart_money()["people"]
    f = st.columns([2, 1.2, 1.5, 2])
    rng = f[0].date_input("Trade dates", value=(date.today() - timedelta(days=30), date.today()), key="ins_rng")
    only_buys = f[1].toggle("Open-market buys only", value=True,
                            help="Code P. Most insider 'sales' and awards are routine (pay, taxes, plans).")
    scope = f[2].radio("Companies", ["All", "Watchlist", "Universe"], horizontal=True, key="ins_scope")
    person = f[3].text_input("Person contains", placeholder=", ".join(people) or "e.g. Trump")
    start, end = (rng if isinstance(rng, tuple) and len(rng) == 2 else (date.today() - timedelta(days=30), date.today()))
    with session_scope() as s:
        q = select(InsiderTrade).where(InsiderTrade.trade_date >= start, InsiderTrade.trade_date <= end)
        if only_buys:
            q = q.where(InsiderTrade.code == "P")
        if person.strip():
            q = q.where(InsiderTrade.owner_name.ilike(f"%{person.strip()}%"))
        rows = list(s.scalars(q.order_by(InsiderTrade.trade_date.desc()).limit(3000)))
    df = pd.DataFrame([{
        "date": r.trade_date, "ticker": r.symbol, "company": r.issuer_name, "insider": r.owner_name,
        "role": r.relationship, "type": {"P": "Buy", "S": "Sell", "A": "Award", "M": "Option exercise",
                                         "F": "Tax withholding", "G": "Gift"}.get(r.code, r.code),
        "shares": r.shares, "price": r.price, "value": r.value, "filing": r.url,
    } for r in rows])
    if not df.empty and scope != "All":
        df = df[df["ticker"].isin(watch if scope == "Watchlist" else universe)]
    if df.empty:
        st.info("No insider transactions match. (Data covers the screening universe, your watchlist and the "
                f"people listed in config/smart_money.yaml: {', '.join(people) or 'none'}.)")
    else:
        if only_buys:
            top = (df.groupby("ticker").agg(insiders=("insider", "nunique"), value=("value", "sum"))
                   .sort_values(["insiders", "value"], ascending=False).head(15).reset_index())
            st.caption("Most insider buying in this period")
            st.dataframe(top, hide_index=True, width="stretch",
                         column_config={"value": st.column_config.NumberColumn("Value (USD)", format="%,.0f")})
        st.dataframe(df, hide_index=True, width="stretch", height=480, column_config={
            "shares": st.column_config.NumberColumn(format="%,.0f"),
            "price": st.column_config.NumberColumn(format="%.2f"),
            "value": st.column_config.NumberColumn("Value (USD)", format="%,.0f"),
            "filing": st.column_config.LinkColumn(display_text="SEC"),
        })
    st.caption("Trump family: covered where a family member files Form 4 as a company insider (e.g. Donald "
               "Trump Jr. at Trump Media & Technology Group). The President's own trade reports (OGE 278-T) "
               "are PDFs and are not included.")

# ---------------------------------------------------------------- Congress
with tab_cong:
    f = st.columns([2, 1.3, 2, 1.5])
    rng = f[0].date_input("Trade dates", value=(date.today() - timedelta(days=90), date.today()), key="cong_rng")
    kind = f[1].radio("Type", ["All", "Purchases", "Sales"], horizontal=True)
    member = f[2].text_input("Member contains")
    stocks_only = f[3].toggle("Stocks only", value=True)
    start, end = (rng if isinstance(rng, tuple) and len(rng) == 2 else (date.today() - timedelta(days=90), date.today()))
    with session_scope() as s:
        q = select(CongressTrade).where(CongressTrade.tx_date >= start, CongressTrade.tx_date <= end)
        if kind == "Purchases":
            q = q.where(CongressTrade.tx_type == "Purchase")
        elif kind == "Sales":
            q = q.where(CongressTrade.tx_type.like("Sale%"))
        if member.strip():
            q = q.where(CongressTrade.member.ilike(f"%{member.strip()}%"))
        if stocks_only:
            q = q.where(CongressTrade.symbol.is_not(None))
        rows = list(s.scalars(q.order_by(CongressTrade.tx_date.desc()).limit(3000)))
        docs = dict(s.execute(select(CongressDoc.status, func.count()).group_by(CongressDoc.status)).all())
    df = pd.DataFrame([{
        "date": r.tx_date, "member": r.member, "district": r.state_district, "ticker": r.symbol, "asset": r.asset,
        "type": r.tx_type, "owner": {"SP": "Spouse", "JT": "Joint", "DC": "Child"}.get(r.owner or "", "Self"),
        "amount": (f"${r.amount_min:,.0f} - ${r.amount_max:,.0f}" if r.amount_max else
                   f"over ${r.amount_min:,.0f}" if r.amount_min else ""),
        "reported": r.notified_at, "report": r.url,
    } for r in rows])
    if df.empty:
        st.info("No House trades match. Click **Update smart money** to load recent reports.")
    else:
        buys = df[df["type"] == "Purchase"].dropna(subset=["ticker"])
        if not buys.empty:
            st.caption("Most bought by House members in this period")
            st.dataframe(buys.groupby("ticker").agg(members=("member", "nunique"), trades=("member", "size"))
                         .sort_values(["members", "trades"], ascending=False).head(15).reset_index(),
                         hide_index=True, width="stretch")
        st.dataframe(df, hide_index=True, width="stretch", height=480,
                     column_config={"report": st.column_config.LinkColumn(display_text="PDF"),
                                    "asset": st.column_config.TextColumn(width="large")})
    st.caption("House of Representatives only (official Clerk reports); amounts are the ranges members must "
               f"disclose. Senate reports are not available for automated download. Reports processed: "
               + ", ".join(f"{k} {v}" for k, v in docs.items()) + " (no_text = scanned paper filings).")

# ---------------------------------------------------------------- politics & administration (v2 FR-69..FR-75)
with tab_pol:
    from analytics.valuation import key_numbers
    from db.models import GovDoc, GovTrade
    from ingestion.oge import REQUEST_FORM

    sm_cfg = load_smart_money()
    admin = {p["oge_name"]: p for p in sm_cfg["administration"]}
    st.caption("Trades reported by administration officials on OGE Form 278-T (filed up to 45 days after the trade; "
               "amounts are ranges; many are made by managed accounts or for ethics divestment). Scanned reports "
               "are read by OCR, so some dates or types may be blank. Also: Form 4 filings of administration-linked "
               "company insiders, and companies with documented ties. Edit the lists in Settings > Ideas & smart money.")
    sub_trades, sub_people, sub_stock, sub_linked = st.tabs(["Latest trades", "By person", "By stock",
                                                             "Linked companies"])
    with session_scope() as s:
        g = pd.DataFrame([{
            "date": r.tx_date, "filed": r.filed_at, "person": r.person, "group": r.group, "role": r.role,
            "ticker": r.symbol, "asset": r.asset, "class": r.asset_class, "type": r.tx_type,
            "amount": (f"${r.amount_min:,.0f} - ${r.amount_max:,.0f}" if r.amount_max else
                       f"over ${r.amount_min - 1:,.0f}" if r.amount_min else ""),
            "delay": (r.filed_at - r.tx_date).days if r.filed_at and r.tx_date else None, "report": r.url}
            for r in s.scalars(select(GovTrade).order_by(GovTrade.filed_at.desc(), GovTrade.id))])
        docs = pd.DataFrame([{"person": d.person, "title": d.title, "filed": d.filed_at, "status": d.status,
                              "trades": d.n_trades, "url": d.url}
                             for d in s.scalars(select(GovDoc).order_by(GovDoc.filed_at.desc()))])
    cols = {"report": st.column_config.LinkColumn(display_text="PDF"),
            "asset": st.column_config.TextColumn(width="large"),
            "delay": st.column_config.NumberColumn("Days to file", help="Filing date minus trade date (FR-75)")}
    with sub_trades:
        if g.empty:
            st.info("No administration trades yet. Click **Update smart money** (or run the daily update); the first "
                    "load reads every available 278-T for the people in your list.")
        else:
            f = st.columns([1.5, 1.5, 1.2, 2])
            groups = f[0].multiselect("Group", sorted(g["group"].dropna().unique()), key="pol_groups")
            kind = f[1].radio("Type", ["All", "Purchases", "Sales"], horizontal=True, key="pol_kind")
            stocks = f[2].toggle("Stocks only", value=True, key="pol_stocks", help="Hide bonds and unmatched assets")
            who = f[3].text_input("Person contains", key="pol_who")
            v = g
            if groups:
                v = v[v["group"].isin(groups)]
            if kind != "All":
                v = v[v["type"] == "Purchase"] if kind == "Purchases" else v[v["type"].str.startswith("Sale")]
            if stocks:
                v = v[v["class"] != "Bond"]
            if who.strip():
                v = v[v["person"].str.contains(who.strip(), case=False)]
            st.caption(f"{len(v)} of {len(g)} transactions")
            st.dataframe(v, hide_index=True, width="stretch", height=480, column_config=cols)
    with sub_people:
        if not docs.empty:
            summary = (docs.groupby("person").agg(reports=("status", "size"), trades=("trades", "sum"),
                                                  on_request=("status", lambda x: int((x == "request_only").sum())),
                                                  latest=("filed", "max")).reset_index())
            summary["role"] = summary["person"].map(lambda n: (admin.get(n) or {}).get("role"))
            summary["group"] = summary["person"].map(lambda n: (admin.get(n) or {}).get("group"))
            st.dataframe(summary[["person", "role", "group", "reports", "trades", "on_request", "latest"]],
                         hide_index=True, width="stretch",
                         column_config={"on_request": st.column_config.NumberColumn(
                             "Request only", help="Reports OGE releases only on request (OGE Form 201)")})
            who = st.selectbox("Person", sorted(docs["person"].unique()), key="pol_person")
            pv = g[g["person"] == who] if not g.empty else g
            if not pv.empty:
                st.dataframe(pv.drop(columns=["person", "group", "role"]), hide_index=True, width="stretch",
                             column_config=cols)
            req = docs[(docs["person"] == who) & (docs["status"] == "request_only")]
            if not req.empty:
                st.caption(f"{len(req)} of {who}'s reports are only available on request: [OGE disclosures search]"
                           f"({REQUEST_FORM}).")
        missing = [n for n in admin if docs.empty or n not in set(docs["person"])]
        if missing:
            st.caption("No 278-T reports found yet for: " + ", ".join(missing) + ".")
    with sub_stock:
        if not g.empty and g["ticker"].notna().any():
            t = g.dropna(subset=["ticker"])
            agg = (t.assign(buy=t["type"].eq("Purchase"), sell=t["type"].str.startswith("Sale"))
                   .groupby("ticker").agg(people=("person", "nunique"), buys=("buy", "sum"), sells=("sell", "sum"),
                                          latest=("filed", "max"),
                                          who=("person", lambda x: ", ".join(sorted(set(x))[:4])))
                   .sort_values(["people", "buys"], ascending=False).reset_index())
            st.dataframe(agg, hide_index=True, width="stretch")
            st.caption("Only assets matched to a ticker (a ticker shown in the report, or an exact unique company "
                       "name); bonds and private holdings are not matched.")
        else:
            st.caption("No transactions matched to tickers yet.")
        with session_scope() as s:
            people = [p.lower() for p in sm_cfg["people"] if p and p.lower() != "trump"]
            ins = list(s.scalars(select(InsiderTrade).where(InsiderTrade.trade_date >= date.today() - timedelta(days=365))
                                 .order_by(InsiderTrade.trade_date.desc()).limit(5000)))
        linked_ins = [r for r in ins if "trump" in (r.owner_name or "").lower()
                      or any(p in (r.owner_name or "").lower() for p in people)]
        st.markdown("**Form 4 filings by administration-linked insiders (12 months)**")
        if linked_ins:
            st.dataframe(pd.DataFrame([{
                "date": r.trade_date, "insider": r.owner_name, "company": r.issuer_name, "ticker": r.symbol,
                "type": {"P": "Buy", "S": "Sell", "A": "Award", "M": "Option exercise", "F": "Tax withholding",
                         "G": "Gift"}.get(r.code, r.code),
                "shares": r.shares, "value": r.value, "filing": r.url} for r in linked_ins]),
                hide_index=True, width="stretch",
                column_config={"value": st.column_config.NumberColumn("Value (USD)", format="%,.0f"),
                               "shares": st.column_config.NumberColumn(format="%,.0f"),
                               "filing": st.column_config.LinkColumn(display_text="SEC")})
        else:
            st.caption("None stored yet (people: " + ", ".join(sm_cfg["people"]) + "; loaded by the insider step).")
    with sub_linked:
        linked = sm_cfg["linked_companies"]
        rows = []
        with session_scope() as s:
            for c in linked:
                sym = str(c.get("symbol") or "").upper()
                t = s.get(Ticker, sym)
                k = key_numbers(s, sym) if t else None
                rows.append({"ticker": sym, "name": t.name if t else None, "why": c.get("why"),
                             "price": k.price if k else None, "1M": k.change_1m * 100 if k and k.change_1m is not None else None,
                             "1Y": k.change_1y * 100 if k and k.change_1y is not None else None,
                             "P/E": k.pe if k else None, "on watchlist": bool(t and t.on_watchlist)})
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
                "why": st.column_config.TextColumn("Tie", width="large"),
                "1M": st.column_config.NumberColumn(format="%+.1f%%"), "1Y": st.column_config.NumberColumn(format="%+.1f%%"),
                "P/E": st.column_config.NumberColumn(format="%.1f"), "price": st.column_config.NumberColumn(format="%.2f")})
            missing = [r["ticker"] for r in rows if not r["on watchlist"]]
            if missing and st.button(f"Add {', '.join(missing)} to watchlist", disabled=is_busy,
                                     icon=":material/add:"):
                from app.state import ingestor
                from providers.base import ProviderError

                added = []
                for sym in missing:
                    try:
                        ingestor().add_ticker(sym)
                        added.append(sym)
                    except (ValueError, ProviderError) as exc:
                        st.warning(f"{sym}: {exc}")
                if added and start_job("backfill", added) is not None:
                    st.rerun()
        st.caption("A hand-kept list with the documented tie for each company; nothing is added automatically. "
                   "Prices show once a stock is on the watchlist or in a screening universe.")

# ---------------------------------------------------------------- market news
with tab_news:
    c1, c2 = st.columns([1.4, 4], vertical_alignment="center")
    if c1.button("Summarise market news", disabled=is_busy, icon=":material/auto_awesome:"):
        if start_job("ai", [MARKET]) is not None:
            st.rerun()
    c2.caption("Topics are set in config/smart_money.yaml. ✨ = AI summary (Settings > AI summaries).")
    with session_scope() as s:
        brief = s.scalar(select(Digest).where(Digest.symbol == MARKET).order_by(Digest.digest_date.desc()).limit(1))
        items = list(s.scalars(select(News).where(News.symbol == MARKET)
                               .order_by(News.published_at.desc().nulls_last()).limit(80)))
    if brief:
        with st.expander(f"Market summary for {brief.digest_date:%A %d %b %Y}", expanded=True):
            st.markdown(brief.body)
    if not items:
        st.info("No market news yet. Click **Update smart money**.")
    for n in items:
        with st.container(border=True):
            st.markdown(f"**[{n.headline}]({n.url})**  \n:gray[{n.source or ''}"
                        + (f" · {n.published_at:%Y-%m-%d %H:%M} UTC" if n.published_at else "") + "]")
            if n.ai_summary:
                st.markdown(f"✨ {n.ai_summary}")
            elif n.summary:
                st.caption(n.summary[:400])
