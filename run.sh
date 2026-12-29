#!/usr/bin/env bash
# One command to install and start (macOS):  ./run.sh   (or double-click run.command in Finder)
# Uses uv when installed (pins Python 3.12 via .python-version); otherwise a local .venv.
# Everything (code, .env, .venv, data/) lives in this folder, independent of the Windows copy.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f ".env" ]; then
    cp ".env.example" ".env"
    echo "Created .env from .env.example - add your API keys there."
fi

# Open the browser once the server is up (Streamlit runs headless per .streamlit/config.toml).
( for _ in $(seq 1 60); do
      if curl -s -o /dev/null http://localhost:8502; then open "http://localhost:8502"; break; fi
      sleep 1
  done ) &

if command -v uv >/dev/null 2>&1; then
    uv sync --extra ai
    exec uv run streamlit run app/main.py --server.port 8502
fi

if [ ! -x ".venv/bin/python" ]; then
    PY=""
    for v in 3.12 3.13 3.14; do
        if command -v "python$v" >/dev/null 2>&1; then PY="python$v"; break; fi
    done
    if [ -z "$PY" ]; then
        echo "Python 3.12+ not found. Install it (brew install python@3.12) or install uv." >&2
        exit 1
    fi
    echo "Creating .venv with $PY"
    "$PY" -m venv .venv
    .venv/bin/python -m pip install --upgrade pip
fi
.venv/bin/python -m pip install -q -r requirements.txt
exec .venv/bin/python -m streamlit run app/main.py --server.port 8502
