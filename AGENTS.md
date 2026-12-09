# AGENTS.md

Repository guide for AI coding agents working on the Alpaca Trading System.

## System Architecture

```text
agent/ (research crons, ET-anchored via cron/at_et.sh)
  └─ Antigravity/Gemini CLI (`agy -p`) + read-only Alpaca MCP + web search
  └─ writes decisions/decisions.json → clamped by agent/validate_decisions.py
        │
        ▼
sigengine/engine.py (1h bars: IBKR primary via ib_async, yfinance fallback, SQLite cache)
  └─ per-symbol strategies (MACD+SMA, Bollinger+RSI), shared with backtest/
        │  (in-process library call — no HTTP webhook)
        ▼
relay/ (risk_filter, order_manager, rotation, synthetic stops, trades.jsonl journal)
  └─ alpaca-py → Alpaca paper account
  └─ relay/csp_manager.py → weekly cash-secured put sleeve (separate reserve)

Read-only views:
  web/server.py         local loopback dashboard (127.0.0.1:8787; screenshotted for recap DESK slide)
  web/publisher.py      home cron (every minute) → private Cloudflare R2 → apps/dashboard (Worker + Access)
  web/public_export.py  home cron (every 15 min) → public Cloudflare R2 → apps/portfolio (static Worker)

Offline video pipeline:
  briefing/             post-market recap (Qwen3-TTS + LTX-2.3 + RealESRGAN + HyperFrames + direct YouTube upload on Google Colab)
```

## Non-Negotiable Safety Invariants

1. **Paper trading by default.** Never set `PAPER_TRADING=false` unless explicitly instructed.
2. **Research agents and dashboards NEVER place orders.**
   - `web/server.py`, `web/publisher.py`, and `web/public_export.py` must never import `relay.order_manager` or invoke order-placement APIs (pinned by `tests/test_web_server.py` and publisher tests).
   - Unattended research crons run with shell execution (`command(*)`) denied and only read-only Alpaca MCP market-data/news tools permitted.
   - `agent/run_research_postmarket.sh` is cosmetic only: it must never modify `decisions/decisions.json` (enforced both by tool permissions and a shell backup/restore guard).
3. **Protect live state during testing and verification.**
   - Never run live relay or engine code without pointing `JOURNAL_FILE` to a temporary path—otherwise test events pollute live `$ALPACA_DATA_DIR/journal/trades.jsonl`.
   - Never delete entries from `trades.jsonl`; append a `correction` event with `voids_ts` instead.
   - `python -m agent.validate_decisions` clamps **and overwrites** `decisions/decisions.json` in place. For read-only validation, call `validate_decision(...)` in memory.
   - `decisions/decisions.json` fails **open** if corrupt/unparseable (removing allowlist and bias gates); never leave a partial write on disk.
   - `agent/run_csp.sh` sends real paper option orders when `decisions/csp.json` has `shadow: false`. Always pass `--dry-run` (`PYTHONPATH=. .venv/bin/python -m relay.csp_run --dry-run`) when inspecting.
4. **All-in / all-out single-position book.**
   - One equity/crypto position at a time (excluding assigned CSP shares). Rotation is signal-driven by `priority` in `decisions.json`, not by research re-ranking.
   - Crypto (`BTC/USD`) trades 24/7 and is exempt from the bias and equity market-hours gates, though it still obeys the watchlist allowlist and `enabled` flag in `sigengine/config.json`.
5. **Secrets and privacy hygiene.**
   - Never commit `.env*`, `briefing/.youtube/`, `decisions/decisions.json`, `decisions/recap_*.json`, `decisions/*.md`, `agent/lessons.md`, or local presenter assets (`briefing/host2.json`, `briefing/assets/host2/`).
   - Broker keys stay on the home box; cloud dashboards are push-only via R2.
   - Run `tests/test_secrets_canary.py` and ensure zero secrets or personal identifiers enter tracked files.
6. **Git workflow (clean public repo).**
   - `main` is branch-protected (linear history, PR required, green `Python tests + lint` and `Secret scan (gitleaks)` checks, squash/rebase merge).
   - Always create a feature branch off `origin/main`, never force-push `main`, and commit using the repository's configured no-reply email.
   - Attribute Gemini/Antigravity-assisted commits (and squash-merge commit bodies) with `Co-authored-by: Gemini <200291788+gemini-code-assist@users.noreply.github.com>`.

## Key Commands

```bash
# Python lint & tests (mirrors CI)
ruff check relay sigengine agent web
PYTHONPATH=. .venv/bin/pytest -q

# Safe read-only checks
./deploy/ensure_up.sh --check
PYTHONPATH=. .venv/bin/python -m relay.check_account
IBKR_CLIENT_ID=99 PYTHONPATH=. .venv/bin/python -m sigengine.check_ibkr
PYTHONPATH=. .venv/bin/python -m sigengine.engine --once --dry-run
PYTHONPATH=. .venv/bin/python -m relay.csp_run --dry-run

# Frontend apps (in apps/dashboard and apps/portfolio)
pnpm lint && pnpm typecheck && pnpm test && pnpm build
```

## Directory Map

| Path | Responsibility |
| --- | --- |
| `agent/` | Research harness (`lib_agent.sh`), cron entrypoints (`run_research*.sh`, `run_journal_review.sh`, `run_stylist.sh`, `run_csp.sh`), prompts, schema validation, `live_state.py`, `prices.py`, `rotate.py` |
| `sigengine/` | Signal daemon (`engine.py`), IBKR bar client (`ibkr.py`), strategy config (`config.json`), parity verifier (`parity.py`) |
| `relay/` | In-process execution library: `order_manager.py`, `risk_filter.py`, `alpaca_client.py`, `bars_db.py`, `csp_manager.py`, `logger.py` |
| `backtest/` | Canonical strategy loops shared with live trading (`multi_strategy.py`, `ema_scaled_rolling.py`) and research sweeps |
| `web/` | Local `:8787` viewer (`server.py`), Cloudflare R2 publisher (`publisher.py`), public portfolio exporter (`public_export.py`), `r2.py`, `schema_gate.py` |
| `apps/dashboard/` | Private operator SPA + Cloudflare Worker (behind Cloudflare Access) |
| `apps/portfolio/` | Public static portfolio site + Cloudflare Worker (deployed via scheduled GitHub Actions) |
| `briefing/` | Offline video briefing pipeline (director, Qwen3-TTS, ComfyUI/LTX-2.3, VSR, HyperFrames, YouTube uploader) |
| `deploy/` | Launchers (`run_local.sh`, `run_dashboard.sh`, `run_ibgateway.sh`, `restart_gateway.sh`), watchdog (`ensure_up.sh`) |
| `cron/` | ET-timezone cron wrapper (`at_et.sh`) preventing local-vs-ET DST drift |
| `tests/` | Pytest suite covering relay risk gates, engine parity/timeouts, web read-only invariants, publisher/schema gates, and secrets canary |
