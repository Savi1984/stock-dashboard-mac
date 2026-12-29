"""Engine/session factory. SQLite in WAL mode so the UI reads while the job writes (NFR-4)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from config import BACKUP_DIR, DB_PATH, ROOT

_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker] = {}


def _on_connect(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=10000")
    cur.close()


def get_engine(db_path: Path | str = DB_PATH) -> Engine:
    key = str(db_path)
    if key not in _engines:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            f"sqlite:///{Path(db_path).as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        event.listen(engine, "connect", _on_connect)
        _engines[key] = engine
        _factories[key] = sessionmaker(engine, expire_on_commit=False)
    return _engines[key]


@contextmanager
def session_scope(db_path: Path | str = DB_PATH) -> Iterator[Session]:
    get_engine(db_path)
    s: Session = _factories[str(db_path)]()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def migrate(db_path: Path | str = DB_PATH) -> None:
    """Bring the schema to the latest Alembic revision."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{Path(db_path).as_posix()}")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(cfg, "head")


def export_copy(db_path: Path | str = DB_PATH, dest_dir: Path = BACKUP_DIR) -> Path:
    """Consistent dated copy of the database using SQLite's online backup (NFR-10)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"stocks-{datetime.now():%Y%m%d-%H%M%S}.db"
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest
