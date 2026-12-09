# GEMINI.md

Antigravity / Gemini configuration, tooling, and operational notes for this codebase.
See [AGENTS.md](./AGENTS.md) for system architecture, safety invariants, and standard commands.

## Antigravity & Gemini CLI Harness (`agy`)

All scheduled research and review jobs run headlessly through the **Antigravity CLI (`agy -p`)** via the shared helper `agent/lib_agent.sh`:

- `agent/run_research.sh` — Pre-market full research (09:15 ET Mon–Fri): mines/prunes watchlist, writes `decisions/decisions.json`.
- `agent/run_research_intraday.sh` — Intraday & pre-overnight refresh (10:00, 12:30, 15:00, 18:00 ET Mon–Fri).
- `agent/run_research_postmarket.sh` — Post-market cosmetic recap (20:00 ET Mon–Fri): writes `decisions/recap_<date>.json` and triggers `briefing/run_briefing.sh`.
- `agent/run_journal_review.sh` — Weekly trade journal review (Sat 11:00 ET): reads `$ALPACA_DATA_DIR/journal/trades.jsonl`, writes `agent/lessons.md`.

### Authentication & Cron Environment

- **OAuth (default, no API key needed):** Run `agy` interactively once on the host to sign in and cache credentials for headless `-p` mode. Verify with `agy usage` (or `./deploy/ensure_up.sh --check`).
- **Optional Gemini API key mode:** Set `AGY_MODEL_PROVIDER=gemini` and `GEMINI_API_KEY` in `.env` (or environment) to bill headless CLI calls directly to the Gemini Developer API.
- **Model / effort overrides:** Optional env vars `AGY_MODEL`, `AGY_EFFORT`, and `AGY_PRINT_TIMEOUT` (default `15m`).
- **Cron PATH:** Ensure `~/.gemini/bin` is on `PATH` in crontab (`agent/lib_agent.sh` also checks `$HOME/.gemini/bin/agy` automatically).
- **Emergency rollback:** `AGENT_HARNESS=claude` temporarily reverts a run to the legacy Claude CLI if needed.

### Tool Scoping & Least Privilege

`agent/lib_agent.sh` passes an ephemeral `--settings` JSON file to every headless `agy -p` invocation:

- `agentMode: "accept-edits"` + `toolPermission: "request-review"` + `allowNonWorkspaceAccess: false` + `disableSlashCommands: true`.
- `permissions.deny` always blocks `command(*)`, `unsandboxed(*)`, and `execute_url(*)` — unattended research crons have **no shell access**.
- `permissions.allow` grants only `read_url(*)` and the explicit read-only Alpaca MCP tools (`mcp(alpaca/get_stock_snapshot)`, `mcp(alpaca/get_stock_bars)`, `mcp(alpaca/get_crypto_snapshot)`, `mcp(alpaca/get_crypto_bars)`, `mcp(alpaca/get_news)`, `mcp(alpaca/get_market_movers)`, `mcp(alpaca/get_most_active_stocks)`).
- Post-market runs additionally deny `write_file(decisions/decisions.json)` on top of the shell backup/restore guard.
- Journal review runs deny `read_url(*)` and `mcp(*)`, allowing only reading `$ALPACA_DATA_DIR/journal/trades.jsonl` and writing `agent/lessons.md`.

## Broker Data Access (Alpaca MCP + IBKR API)

### Alpaca MCP Server (Data Tools Only)

The official `alpacahq/alpaca-mcp-server` is registered globally in `~/.gemini/config/mcp_config.json` (mode `600`, never committed) with the **`trading` toolset excluded**:

```bash
agy mcp add \
  -e ALPACA_API_KEY="$(grep '^ALPACA_KEY=' .env | cut -d= -f2-)" \
  -e ALPACA_SECRET_KEY="$(grep '^ALPACA_SECRET=' .env | cut -d= -f2-)" \
  -e ALPACA_PAPER_TRADE=true \
  -e ALPACA_TOOLSETS=stock-data,crypto-data,options-data,news,account,watchlists,assets,corporate-actions,index-data \
  alpaca /path/to/.venv/bin/alpaca-mcp-server
```

- Verify registration: `agy mcp list`.
- Note: the `account` and `watchlists` toolsets contain mutating tools (such as `update_account_config`), so unattended crons strictly allowlist only read-only market-data/news tools via `agent/lib_agent.sh`.
- Direct Python verification: `PYTHONPATH=. .venv/bin/python -m relay.check_account`.

### IBKR Market Data (Python `ib_async` via IB Gateway)

- IBKR has no MCP server; market data flows through `sigengine/ibkr.py` (`ib_async`) to local IB Gateway (`127.0.0.1:4002`, `ReadOnlyApi=yes` in `deploy/ibc.ini`).
- Always pass a non-conflicting client ID (e.g., `IBKR_CLIENT_ID=99`) when running `python -m sigengine.check_ibkr` while the signal engine is running, because the engine assigns client IDs sequentially from `IBKR_CLIENT_ID` (default `1`).
- Never log in with the same IBKR username from another client during market/overnight hours—Error 162 drops the engine onto yfinance fallback (which lacks overnight bars).

## Operational Gotchas

- **Data directory:** Runtime data (`bars/bars.sqlite`, `journal/trades.jsonl`, `logs/`, `sigengine/state.json`, `briefings/`) lives under `$ALPACA_DATA_DIR` (default `/mnt/sandisk/alpaca`), outside the repo.
- **Watchdog holds:** `deploy/ensure_up.sh` runs every 5 minutes via cron and restarts IB Gateway, engine (`tmux alpaca`), or dashboard (`tmux dashboard`) if stopped. Create `~/.config/alpaca/hold/<engine|dashboard|gateway|all>` before intentionally stopping a service.
- **Local dashboard (`:8787`) stays running:** Even with the Cloudflare dashboard live, `briefing/desk_probe.py` screenshots `127.0.0.1:8787` for the daily recap's DESK slide.
- **Cloudflare push-only architecture:** `web/publisher.py` (1 min cron → private R2 → `alpaca-dashboard` Worker behind Access) and `web/public_export.py` (15 min cron → public R2 → `alpaca-portfolio` static Worker via GitHub Actions). Chinese (`zh`) video cuts stay local-only and are never uploaded to R2 or YouTube.
- **Video recap recovery & Google Colab offload (local GPU retired):**
  - `briefing/colab_worker.py` offloads host-mode Qwen3-TTS, LTX-2.3 22B clip generation, `RealESRGAN` `2560×1408` GPU upscaling, `HyperFrames` slide assembly, and direct YouTube Data API v3 upload (English-only) to an ephemeral Colab GPU runtime (`A100` → `L4`) via `~/.local/bin/colab` using isolated Application Default Credentials at `~/.config/alpaca/colab/adc.json` (`0600`). With `colab.local_gpu: false`, `colab.assemble: true`, and `colab.youtube_upload: true` in `briefing/config.json`, zero local CUDA processes run on the home box; permanent YouTube credentials (`briefing/.youtube/token.json`, `client_secret.json`), broker keys, `:8787` `desk_probe`, and R2 push keys remain strictly local (only a just-in-time 1-hour YouTube OAuth `access_token` is sent right after assembly completes).
  - One-time authorization (primary Colab subscriber): `PYTHONPATH=. .venv/bin/python -m briefing.colab_worker auth` (or two-step `--print-url` then `--code <CODE>`).
  - Verify & manage: `python -m briefing.colab_worker status`, `python -m briefing.colab_worker smoke --gpu A100`, `python -m briefing.colab_worker stop-all`.
  - Temporarily re-enable local RTX 5090 rendering for a single run: `BRIEFING_LOCAL_GPU=1 BRIEFING_COLAB=0`. Use `BRIEFING_DESK_REUSE=1 BRIEFING_DECK_FREEZE=1` when resuming a failed render; verify audio/video sync issues directly on the rendered MP4 streams before blaming upstream sources.
- **Skills:** Project skills live in `.agents/skills/` (see `.agents/skills/trading-research/SKILL.md`).
- **Git co-author attribution:** Include `Co-authored-by: Gemini <200291788+gemini-code-assist@users.noreply.github.com>` on Gemini/Antigravity-authored commits and preserve it in squash-merge bodies (`gh pr merge --squash --body ...`) so GitHub attributes `gemini-code-assist` in the repository Contributors list.
