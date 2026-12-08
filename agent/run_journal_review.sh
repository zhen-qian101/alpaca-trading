#!/usr/bin/env bash
# Weekly journal review using the Antigravity / Gemini CLI harness (`agy -p`;
# optional `AGENT_HARNESS=claude` rollback). Reads trades.jsonl, writes
# agent/lessons.md. No API key needed when signed in via `agy` OAuth.
#
# Usage:   ./agent/run_journal_review.sh [days]
# Cron (Saturday 11:00 ET via cron/at_et.sh):
#   0 * * * * cd <repo> && ./cron/at_et.sh 11:00 6 ./agent/run_journal_review.sh 7 >> agent/journal.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=agent/lib_agent.sh
source agent/lib_agent.sh

DAYS="${1:-7}"
DATADIR="${ALPACA_DATA_DIR:-$(grep -m1 -oP '^ALPACA_DATA_DIR=\K.*' .env 2>/dev/null | tr -d "\"'" || true)}"
DATADIR="${DATADIR:-/mnt/sandisk/alpaca}"
JOURNAL_FILE="${JOURNAL_FILE:-${DATADIR}/journal/trades.jsonl}"
if [[ ! -f "$JOURNAL_FILE" && -f "trades.jsonl" ]]; then
  JOURNAL_FILE="trades.jsonl"
fi

PROMPT="$(sed -e "s|{{DAYS}}|${DAYS}|g" -e "s|{{JOURNAL_FILE}}|${JOURNAL_FILE}|g" agent/journal_review_prompt.md)"

echo "[$(date -u +%FT%TZ)] reviewing last ${DAYS} days (${JOURNAL_FILE})"
run_agent_headless \
  --mode journal \
  --prompt "${PROMPT}" \
  --allow-read "${JOURNAL_FILE}"
echo "[$(date -u +%FT%TZ)] done — see agent/lessons.md"
