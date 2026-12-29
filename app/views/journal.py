"""Journal: all notes over time, filterable by ticker (FR-26)."""
from __future__ import annotations

import streamlit as st

from app.state import tickers
from app.views.notes_common import render_notes

st.title("Journal")
symbols = [t.symbol for t in tickers()]
chosen = st.multiselect("Tickers", symbols, placeholder="All tickers")
render_notes(chosen or None, limit=500)
