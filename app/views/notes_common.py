"""Rendering of notes with their snapshot and linked items (shared by ticker page and journal)."""
from __future__ import annotations

import json

import streamlit as st
from sqlalchemy import delete, select

from app.state import fmt_num, fmt_pct
from db.models import Filing, News, Note, NoteLink, SocialPost
from db.session import session_scope

ITEM_MODELS = {"news": (News, "headline"), "filing": (Filing, "title"), "social": (SocialPost, "text_excerpt")}


def render_notes(symbols: list[str] | None, limit: int = 200) -> None:
    with session_scope() as s:
        q = select(Note).order_by(Note.created_at.desc()).limit(limit)
        if symbols:
            q = q.where(Note.symbol.in_(symbols))
        notes = list(s.scalars(q))
        links: dict[int, list[tuple[str, str | None]]] = {}
        for n in notes:
            for link in s.scalars(select(NoteLink).where(NoteLink.note_id == n.id)):
                model, title_attr = ITEM_MODELS.get(link.item_type, (None, None))
                item = s.get(model, link.item_id) if model else None
                links.setdefault(n.id, []).append(
                    (getattr(item, title_attr) if item else f"({link.item_type} item deleted)",
                     item.url if item else None))
    if not notes:
        st.caption("No notes yet.")
        return
    for n in notes:
        with st.container(border=True):
            c1, c2 = st.columns([6, 1])
            c1.markdown(f"**{n.symbol}** · {n.created_at:%Y-%m-%d %H:%M} UTC")
            if c2.button("Delete", key=f"del_note_{n.id}", type="tertiary", icon=":material/delete:"):
                with session_scope() as s:
                    s.execute(delete(NoteLink).where(NoteLink.note_id == n.id))
                    s.execute(delete(Note).where(Note.id == n.id))
                st.rerun()
            st.markdown(n.body)
            snap = json.loads(n.snapshot) if n.snapshot else {}
            if snap:
                st.caption(
                    f"Snapshot {snap.get('price_date') or ''}: price {fmt_num(snap.get('price'), 3)} · "
                    f"P/E {fmt_num(snap.get('pe'), 1)} · "
                    f"yield {fmt_pct(snap.get('dividend_yield')).lstrip('+')} · "
                    f"1Y {fmt_pct(snap.get('change_1y'))}")
            for title, url in links.get(n.id, []):
                st.markdown(f"- [{title}]({url})" if url else f"- {title}")
