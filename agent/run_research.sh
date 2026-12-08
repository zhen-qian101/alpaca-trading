#!/usr/bin/env bash
# Run the daily research/decision step using the Antigravity / Gemini CLI
# harness (`agy -p`, no API key needed when signed in via `agy` OAuth; optional
# `AGENT_HARNESS=claude` rollback). The agent web-searches the watchlist and
# writes decisions/decisions.json; then we clamp it to hard ceilings.
#
# Usage:
#   ./agent/run_research.sh GOOG,NVDA,MSFT,AMZN,TSLA,AAPL,META,SOXL,TQQQ
#   ./agent/run_research.sh            # default watchlist
#
# Cron (daily, ~15 min before US market open = 09:30 ET):
#   15 * * * * cd <repo> && ./cron/at_et.sh 09:15 1-5 ./agent/run_research.sh >> agent/research.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=agent/lib_agent.sh
source agent/lib_agent.sh

WATCHLIST="${1:-GOOG,NVDA,MSFT,AMZN,TSLA,AAPL,META,SOXL,TQQQ,ORCL}"
DATE="$(date -u +%F)"
# The price file is keyed by US session date in ET, which is not the UTC date above.
PRICE_DATE="$(TZ=America/New_York date +%F)"
PRICE_FILE="decisions/_prices_${PRICE_DATE}.json"

PROMPT="$(sed -e "s|{{WATCHLIST}}|${WATCHLIST}|g" -e "s|{{DATE}}|${DATE}|g" \
              -e "s|{{PRICE_FILE}}|${PRICE_FILE}|g" agent/research_prompt.md)"

# Precompute the live trigger state + current positions BEFORE handing off. The
# agent has no Bash (see --allowed-tools below) so it cannot compute indicators
# itself, and the Alpaca MCP has no positions tool at all — without this it ranks
# "which fires next" by eyeballing charts against textbook indicator defaults this
# book does not trade. See agent/live_state.py. Non-fatal: a stale/missing file is
# better than no research run, and the prompt tells the agent to say so.
.venv/bin/python -m agent.live_state || echo "WARN: live_state precompute failed — agent will be flying blind"

# Authoritative session + extended-hours prices, for the same reason live_state
# exists: the agent should not be left to pick a feed. See agent/prices.py — the
# default IEX feed reports a few shares inside a huge spread as a price once the
# regular session is over. Non-fatal.
.venv/bin/python -m agent.prices --symbols "${WATCHLIST}" --date "${PRICE_DATE}" \
  || echo "WARN: price precompute failed — agent must source prices itself; keep extended-hours numbers qualitative"

echo "[$(date -u +%FT%TZ)] running research for ${WATCHLIST}"
# Headless Antigravity / Gemini CLI (`agy -p`): allow web research, workspace
# read/write (`decisions/decisions.json`), and only the explicit read-only
# Alpaca MCP market-data/news tools (registered globally in
# ~/.gemini/config/mcp_config.json).
#
# Shell execution (`command(*)`) is deliberately DENIED: this agent runs
# unattended on cron and sets the priorities that govern rotation, i.e. what the
# account holds — arbitrary shell is too large a blast radius for that.
# agent/live_state.py exists so it does not need shell to get the numbers.
DECISION_FILE="decisions/decisions.json"
DECISION_BACKUP=""
if [ -f "$DECISION_FILE" ]; then
  DECISION_BACKUP="$(mktemp "${DECISION_FILE}.bak.XXXXXX")"
  cp -p "$DECISION_FILE" "$DECISION_BACKUP"
  trap '[ -n "${DECISION_BACKUP:-}" ] && rm -f "$DECISION_BACKUP"' EXIT
fi
BEFORE_MTIME="$(stat -c %Y "$DECISION_FILE" 2>/dev/null || echo 0)"
MCP_TOOLS="get_stock_snapshot,get_stock_bars,get_crypto_snapshot,get_crypto_bars,get_news,get_market_movers,get_most_active_stocks"

# `|| true` via AGENT_STATUS is load-bearing: `set -e` would otherwise abort the
# script the instant the agent errors, skipping the post-condition check below —
# which is exactly the silent failure it exists to catch.
AGENT_STATUS=0
run_agent_headless \
  --mode research \
  --prompt "${PROMPT}" \
  --allow-mcp "${MCP_TOOLS}" || AGENT_STATUS=$?

# --- post-condition: did the agent actually refresh the live decision file? ---
# This run sets the day's bias/priority/contingencies, and relay/risk_filter.py
# reads them on every signal to decide whether a live buy is allowed. Before
# 2026-08-19 a failed headless run just aborted the script, leaving decisions.json
# holding YESTERDAY's permissions with nothing to say so.
AFTER_MTIME="$(stat -c %Y "$DECISION_FILE" 2>/dev/null || echo 0)"
if [ "$AFTER_MTIME" = "$BEFORE_MTIME" ]; then
  echo "WARN: ${DECISION_FILE} was not rewritten (agent exited ${AGENT_STATUS}) — retrying once without MCP"
  run_agent_headless \
    --mode research \
    --prompt "${PROMPT}" \
    --no-mcp || true
  AFTER_MTIME="$(stat -c %Y "$DECISION_FILE" 2>/dev/null || echo 0)"
fi
if [ "$AFTER_MTIME" = "$BEFORE_MTIME" ]; then
  echo "ERROR: ${DECISION_FILE} still not refreshed after a retry — the book is"
  echo "       running on STALE daily research. Journaling and exiting non-zero."
  .venv/bin/python - <<'PYEOF' || true
from relay.config import JOURNAL_FILE
from relay.logger import append_event
append_event(JOURNAL_FILE, {
    "event": "research_stale",
    "reason": "daily research did not rewrite decisions.json; bias/priority/"
              "contingencies are from a previous run and the risk gate is "
              "enforcing them",
})
PYEOF
  exit 1
fi

# Clamp any over-limit values the model may have emitted. If the model wrote
# malformed JSON (e.g. an unescaped quote inside notes), restore the pre-run
# backup atomically so the live decision file never stays corrupt on disk.
if ! .venv/bin/python -m agent.validate_decisions --watchlist "${WATCHLIST}"; then
  CORRUPT_COPY="${DECISION_FILE}.corrupt-$(date -u +%Y%m%dT%H%M%SZ)"
  cp -p "$DECISION_FILE" "$CORRUPT_COPY" 2>/dev/null || true
  if [ -n "${DECISION_BACKUP:-}" ] && [ -f "$DECISION_BACKUP" ]; then
    mv -f "$DECISION_BACKUP" "$DECISION_FILE"
    echo "ERROR: ${DECISION_FILE} was invalid JSON (saved forensic copy ${CORRUPT_COPY}) — restored previous known-good file."
  else
    echo "ERROR: ${DECISION_FILE} was invalid JSON and no pre-run backup existed (saved ${CORRUPT_COPY})."
  fi
  .venv/bin/python - <<'PYEOF' || true
from relay.config import JOURNAL_FILE
from relay.logger import append_event
append_event(JOURNAL_FILE, {
    "event": "research_invalid_json",
    "reason": "daily research wrote invalid JSON to decisions.json; restored prior validated file",
})
PYEOF
  exit 1
fi

# Rotate: close any held symbol that's no longer today's single pick. The new
# pick only enters on its own EMA cross-up (a TradingView alert), not here.
.venv/bin/python -m agent.rotate || true
echo "[$(date -u +%FT%TZ)] done"