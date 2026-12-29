"""Economic time series from FRED (St. Louis Fed), used for the economy and sector cycle phases.

The keyless CSV download is used (DS-11); every series is re-fetched whole because FRED
revises past values. Series ids are listed in settings (macro.series).
"""
from __future__ import annotations

import io
import logging

import pandas as pd
import requests
from sqlalchemy.orm import Session

from config import ca_bundle
from db.models import MacroSeries

log = logging.getLogger(__name__)

FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
PROVIDER = "fred"


def fetch_series(series_id: str, timeout: float = 30) -> pd.Series:
    r = requests.get(FRED_CSV, params={"id": series_id}, timeout=timeout, verify=ca_bundle() or True)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    if df.shape[1] < 2:
        raise ValueError(f"FRED returned no data for {series_id}")
    dates = pd.to_datetime(df.iloc[:, 0], errors="coerce")
    values = pd.to_numeric(df.iloc[:, 1], errors="coerce")  # missing days are "."
    return pd.Series(values.to_numpy(), index=dates).dropna()


def store_series(s: Session, series_id: str, values: pd.Series) -> int:
    from ingestion.service import _upsert

    rows = [{"series_id": series_id, "date": d.date(), "value": float(v), "provider": PROVIDER}
            for d, v in values.items()]
    _upsert(s, MacroSeries, rows, ["series_id", "date"], ["value", "provider"])
    return len(rows)


def update_macro(s: Session, series: list[str], progress=lambda m: None) -> dict[str, int | str]:
    """Fetch each series and replace stored values. Returns {series: rows or error}."""
    out: dict[str, int | str] = {}
    for sid in series:
        progress(f"FRED: {sid}")
        try:
            out[sid] = store_series(s, sid, fetch_series(sid))
            s.commit()
        except Exception as exc:  # noqa: BLE001 - one series failing must not stop the rest
            s.rollback()
            log.warning("fred fetch failed", extra={"series": sid, "error": str(exc)})
            out[sid] = f"failed: {exc}"
    return out
