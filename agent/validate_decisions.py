"""CLI: load decisions/decisions.json, clamp to hard ceilings, write it back.

Run after the Antigravity / Gemini research harness writes the file:
    .venv/bin/python -m agent.validate_decisions [--watchlist AAPL,MSFT]
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .decisions_schema import validate_decision

DECISIONS_PATH = Path("decisions/decisions.json")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def main() -> None:
    ap = argparse.ArgumentParser(description="Validate + clamp decisions.json")
    ap.add_argument("--watchlist", default="", help="comma-separated fallback watchlist")
    ap.add_argument("--path", default=str(DECISIONS_PATH))
    args = ap.parse_args()
    path = Path(args.path)
    raw = json.loads(path.read_text())
    wl = [s.strip().upper() for s in args.watchlist.split(",") if s.strip()]
    cleaned = validate_decision(raw, wl or None)
    _write_atomic(path, json.dumps(cleaned, indent=2) + "\n")
    print(f"✅ validated + clamped {path}")
    print(json.dumps(cleaned, indent=2))


if __name__ == "__main__":
    main()