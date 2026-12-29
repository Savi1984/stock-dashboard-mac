"""Paths, settings and provider-config loading.

sources.yaml and settings.yaml are read and written with ruamel.yaml so that
comments and ordering survive edits from the Settings page (DS-7).
"""
from __future__ import annotations

import os
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
SOURCES_PATH = CONFIG_DIR / "sources.yaml"
SETTINGS_PATH = CONFIG_DIR / "settings.yaml"
SMART_MONEY_PATH = CONFIG_DIR / "smart_money.yaml"
THEMES_PATH = CONFIG_DIR / "themes.yaml"

load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.environ.get("STOCK_DATA_DIR") or ROOT / "data")
LOG_DIR = DATA_DIR / "logs"
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "stocks.db"

CATEGORIES = ("prices", "fundamentals", "news", "filings", "social")

DEFAULT_SETTINGS: dict[str, Any] = {
    "history_years": 10,
    "news_lookback_days": 30,
    "filings_lookback_days": 365,
    "retention_days": 90,
    "stale_after_days": 1,
    "auto_update_on_open": False,
    "ai": {
        "enabled": False,               # summarise automatically after each update
        "backend": "claude_code",       # claude_code (Claude Pro/Max via Claude Code) | api
        "claude_code_model": "haiku",
        "api_model": "claude-opus-5-5",
        "summarize_articles": True,
        "daily_summary": True,
        "recent_days": 7,               # only summarise items from the last N days
        "max_articles_per_run": 40,     # per ticker per run, to stay within usage limits
    },
    "signal_profile": "long_term",
    "ideas": {
        "universes": ["SP500", "NDX100", "TSX60", "STI30", "WATCHLIST"],
        "top_n": 10,
        "min_coverage": 0.5,          # share of a profile's rules that must have data
        "min_dollar_volume": 2_000_000,  # median 20-day traded value, listing currency
        "history_years": 5,           # price history for universe stocks not on the watchlist
        "fundamentals_every_days": 7,  # refresh universe fundamentals weekly
        "ai_notes": True,             # Claude-written note per pick (uses the AI summaries engine)
    },
    "smart_money": {
        "insider_backfill_days": 30,
        "congress_backfill_days": 120,
        "funds_quarters": 2,          # how many recent 13F quarters to load per fund
    },
    "industries": {
        "profiles_per_run": 100,      # stocks classified (sector/industry lookup) per daily run
    },
    "macro": {
        "series": ["T10Y2Y", "UNRATE", "INDPRO", "RSAFS", "PCE", "REVOLSL", "DRCCLACBS", "UMCSENT"],  # FRED ids
    },
    "alerts": {
        "near_pct": 0.03,             # alert when the price is within 3% of a saved level
    },
    "contrarian": {                   # value-trap guardrails (v2 FR-55)
        "require_profit_or_fcf": True,
        "max_debt_to_equity": 200.0,  # percent; financials exempt
        "no_dividend_cut": True,
    },
    "backtest": {
        "cost_bps": {"US": 5, "TSX": 5, "TSXV": 10, "SGX": 20, "HKEX": 20, "CSE": 112},  # per side (HK/SG incl. stamp duty, fees; CSE ~1.12% all-in)
        "slippage_bps": 5,
    },
    "forecast": {
        "refresh_days": 7,            # rebuild historical base rates weekly in the daily run
    },
    "base_currency": "SGD",
    "auto_daily_on_open": False,
}

_yaml = YAML()
_yaml.preserve_quotes = True
_yaml.indent(mapping=2, sequence=4, offset=2)
_lock = threading.Lock()


def _read(path: Path):
    if not path.exists():
        return None
    with _lock, path.open("r", encoding="utf-8") as f:
        return _yaml.load(f)


def _write(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with _lock:
        with tmp.open("w", encoding="utf-8") as f:
            _yaml.dump(data, f)
        tmp.replace(path)


def load_sources_doc(path: Path = SOURCES_PATH):
    """Round-trip document (keeps comments). Use for editing."""
    return _read(path) or {}


def save_sources_doc(doc, path: Path = SOURCES_PATH) -> None:
    _write(path, doc)


def load_sources(path: Path = SOURCES_PATH) -> dict[str, list[dict]]:
    """Plain dict: {category: [provider_cfg, ...]} in priority order."""
    doc = load_sources_doc(path)
    out: dict[str, list[dict]] = {}
    for cat in CATEGORIES:
        section = (doc or {}).get(cat) or {}
        out[cat] = [_plain(p) for p in (section.get("providers") or [])]
    return out


def _plain(obj):
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


def load_settings(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    data = _plain(_read(path) or {})
    merged = deepcopy(DEFAULT_SETTINGS)
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    return merged


def save_settings(values: dict[str, Any], path: Path = SETTINGS_PATH) -> None:
    doc = _read(path) or {}
    for k, v in values.items():
        if isinstance(v, dict) and k in doc and isinstance(doc[k], dict):
            for kk, vv in v.items():
                doc[k][kk] = vv
        else:
            doc[k] = v
    _write(path, doc)


def load_smart_money(path: Path = SMART_MONEY_PATH) -> dict[str, Any]:
    data = _plain(_read(path) or {})
    return {"funds": data.get("funds") or [], "people": data.get("people") or [],
            "market_news_topics": data.get("market_news_topics") or [],
            "administration": data.get("administration") or [], "linked_companies": data.get("linked_companies") or []}


def load_themes(path: Path = THEMES_PATH) -> list[dict]:
    """[{name, keywords: [...], tickers: [...]}] from themes.yaml (v2 FR-76)."""
    data = _plain(_read(path) or {})
    out = []
    for t in data.get("themes") or []:
        if t.get("name"):
            out.append({"name": str(t["name"]), "keywords": [str(k) for k in t.get("keywords") or []],
                        "tickers": [str(x).upper() for x in t.get("tickers") or []]})
    return out


def save_themes(themes: list[dict], path: Path = THEMES_PATH) -> None:
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    doc = _read(path) or CommentedMap()
    seq = CommentedSeq()
    for t in themes:
        m = CommentedMap(name=t["name"])
        for key in ("keywords", "tickers"):
            v = CommentedSeq(t.get(key) or [])
            v.fa.set_flow_style()
            m[key] = v
        seq.append(m)
    doc["themes"] = seq
    _write(path, doc)


def save_smart_money_section(key: str, value, path: Path = SMART_MONEY_PATH) -> None:
    """Replace one top-level list in smart_money.yaml, keeping the file's comments (FR-71)."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    doc = _read(path) or CommentedMap()
    seq = CommentedSeq()
    for item in value:
        if isinstance(item, dict):
            m = CommentedMap(item)
            m.fa.set_flow_style()
            seq.append(m)
        else:
            seq.append(item)
    doc[key] = seq
    _write(path, doc)


def env(name: str | None) -> str | None:
    if not name:
        return None
    val = os.environ.get(name)
    return val.strip() if val and val.strip() else None


ENV_PATH = ROOT / ".env"


def set_env_var(name: str, value: str | None, path: Path = ENV_PATH) -> None:
    """Add, replace or (value=None) remove NAME=value in .env and in this process (DS-2)."""
    if not name.replace("_", "").isalnum():
        raise ValueError(f"invalid variable name {name!r}")
    if value is not None and ("\n" in value or "\r" in value):
        raise ValueError("value must be a single line")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key == name and not line.lstrip().startswith("#"):
            if value is not None and not done:
                out.append(f"{name}={value}")
                done = True
            continue
        out.append(line)
    if value is not None and not done:
        out.append(f"{name}={value}")
    with _lock:
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def mask(value: str | None) -> str:
    if not value:
        return "not set"
    return "set (…" + value[-4:] + ")" if len(value) > 8 else "set"


_ca_bundle: str | None = None
_ca_done = False


def ca_bundle() -> str | None:
    """Combined CA bundle when an extra root CA is configured, else None.

    Antivirus/corporate proxies that inspect TLS (e.g. Norton Web Shield) present
    their own root certificate, which certifi does not include. Set
    EXTRA_CA_CERTS in .env to that root's PEM file (NODE_EXTRA_CA_CERTS is used as
    a fallback); certifi + that file are merged and used for every HTTPS call.
    """
    global _ca_bundle, _ca_done
    if _ca_done:
        return _ca_bundle
    _ca_done = True
    extra = env("EXTRA_CA_CERTS") or env("NODE_EXTRA_CA_CERTS")
    if not extra or not Path(extra).is_file():
        return None
    import certifi

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / "ca-bundle.pem"
    out.write_text(Path(certifi.where()).read_text(encoding="utf-8") + "\n"
                   + Path(extra).read_text(encoding="utf-8"), encoding="utf-8")
    _ca_bundle = str(out)
    os.environ["REQUESTS_CA_BUNDLE"] = _ca_bundle
    os.environ["SSL_CERT_FILE"] = _ca_bundle
    return _ca_bundle


ca_bundle()


# ---------------------------------------------------------------- appearance (light / dark / system)
STREAMLIT_CONFIG = ROOT / ".streamlit" / "config.toml"
APPEARANCES = ("system", "light", "dark")


def get_appearance(path: Path = STREAMLIT_CONFIG) -> str:
    """Current colour mode from .streamlit/config.toml: [theme] base = light|dark, or system."""
    import tomllib

    try:
        base = (tomllib.loads(path.read_text(encoding="utf-8")).get("theme") or {}).get("base")
    except (OSError, ValueError):
        return "system"
    return base if base in ("light", "dark") else "system"


def set_appearance(mode: str, path: Path = STREAMLIT_CONFIG) -> None:
    """Write the colour mode into .streamlit/config.toml (Streamlit picks it up on the next rerun).
    "system" removes the base so the app follows the computer's light/dark setting."""
    if mode not in APPEARANCES:
        raise ValueError(f"appearance must be one of {APPEARANCES}")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    # split into (header, body lines) blocks; block 0 is anything before the first header
    blocks: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            blocks.append((s.strip("[]").strip(), []))
        else:
            blocks[-1][1].append(line)
    theme = next((b for b in blocks if b[0] == "theme"), None)
    if theme is None:
        theme = ("theme", [])
        blocks.append(theme)
    theme[1][:] = [x for x in theme[1] if x.split("=", 1)[0].strip() != "base"]
    if mode != "system":
        theme[1].insert(0, f'base = "{mode}"')
    out: list[str] = []
    for header, body in blocks:
        body = [x for x in body]
        while body and not body[-1].strip():
            body.pop()
        if header is None:
            out += body
            continue
        if header == "theme" and not any(x.strip() for x in body):
            continue  # nothing left in [theme]: leave the section out
        if out:
            out.append("")
        out += [f"[{header}]"] + body
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).strip() + "\n", encoding="utf-8")
