#!/usr/bin/env bash
# Shared headless agent runner for cron jobs (research, intraday, postmarket,
# weekend, journal review).
#
# Defaults to the Antigravity / Gemini CLI (`agy -p`, no API key required when
# authenticated via `agy` OAuth; optionally set AGY_MODEL_PROVIDER=gemini +
# GEMINI_API_KEY to bill directly to the Gemini Developer API).
#
# Security model (least privilege):
#   - Every unattended cron denies shell execution (`command(*)`, `unsandboxed(*)`)
#     and browser execution (`execute_url(*)`).
#   - `toolPermission` is pinned to `request-review` with `agentMode: accept-edits`,
#     so workspace edits succeed while any non-allowlisted web/MCP tool is
#     soft-denied in headless mode.
#   - Only the explicitly requested read-only Alpaca MCP tools are allowlisted.
#   - Cosmetic recap runs additionally deny writes to `decisions/decisions.json`.
#   - Journal review denies both web and MCP tools, allowing only reading the
#     configured journal file and writing `agent/lessons.md`.
#
# Environment overrides:
#   AGENT_HARNESS       "agy" (default) or "claude" (legacy rollback)
#   AGY_BIN             path to `agy` binary (auto-detected via PATH / ~/.gemini/bin/agy)
#   AGY_MODEL           optional model name passed to `--model`
#   AGY_EFFORT          optional reasoning effort passed to `--effort`
#   AGY_PRINT_TIMEOUT   print-mode timeout (default: 15m)
#   AGY_MODEL_PROVIDER  optional "gemini" (uses GEMINI_API_KEY)
#   AGY_OUTPUT_FORMAT   default: text

_resolve_agy_bin() {
  if [[ -n "${AGY_BIN:-}" ]]; then
    printf '%s\n' "$AGY_BIN"
    return 0
  fi
  if command -v agy >/dev/null 2>&1; then
    command -v agy
    return 0
  fi
  if [[ -x "${HOME}/.gemini/bin/agy" ]]; then
    printf '%s\n' "${HOME}/.gemini/bin/agy"
    return 0
  fi
  return 1
}

_agent_python_bin() {
  if [[ -x ".venv/bin/python" ]]; then
    printf '%s\n' ".venv/bin/python"
  else
    command -v python3
  fi
}

# run_agent_headless --mode <research|intraday|postmarket|weekend|journal> \
#   --prompt <text> [--allow-mcp tool1,tool2,...] [--no-mcp] \
#   [--deny-write path]... [--allow-read path]...
run_agent_headless() {
  local mode="research"
  local prompt=""
  local allow_mcp=""
  local no_mcp=0
  local -a deny_writes=()
  local -a allow_reads=()

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --mode)        mode="$2"; shift 2 ;;
      --prompt)      prompt="$2"; shift 2 ;;
      --allow-mcp)   allow_mcp="$2"; shift 2 ;;
      --no-mcp)      no_mcp=1; shift ;;
      --deny-write)  deny_writes+=("$2"); shift 2 ;;
      --allow-read)  allow_reads+=("$2"); shift 2 ;;
      *) echo "run_agent_headless: unknown option: $1" >&2; return 2 ;;
    esac
  done

  local harness="${AGENT_HARNESS:-agy}"

  if [[ "$harness" == "claude" ]]; then
    local claude_bin="${CLAUDE_BIN:-claude}"
    local -a tools=("Read" "Write")
    if [[ "$mode" != "journal" ]]; then
      tools=("WebSearch" "WebFetch" "Read" "Write")
      if [[ "$no_mcp" -eq 0 && -n "$allow_mcp" ]]; then
        local IFS=',' t
        for t in $allow_mcp; do
          [[ -n "$t" ]] && tools+=("mcp__alpaca__${t}")
        done
      fi
    fi
    "$claude_bin" -p "$prompt" \
      --allowed-tools "${tools[@]}" \
      --permission-mode acceptEdits \
      --output-format text < /dev/null
    return $?
  fi

  local agy_bin
  if ! agy_bin="$(_resolve_agy_bin)"; then
    echo "ERROR: Antigravity CLI (agy) not found on PATH or at ${HOME}/.gemini/bin/agy" >&2
    return 127
  fi

  local py_bin
  py_bin="$(_agent_python_bin)"

  local settings_file
  settings_file="$(mktemp "${TMPDIR:-/tmp}/alpaca-agy-settings.XXXXXX.json")"

  local deny_writes_joined=""
  if [[ ${#deny_writes[@]} -gt 0 ]]; then
    deny_writes_joined="$(printf '%s\n' "${deny_writes[@]}")"
  fi
  local allow_reads_joined=""
  if [[ ${#allow_reads[@]} -gt 0 ]]; then
    allow_reads_joined="$(printf '%s\n' "${allow_reads[@]}")"
  fi

  "$py_bin" - "$settings_file" "$mode" "$allow_mcp" "$no_mcp" \
    "$deny_writes_joined" "$allow_reads_joined" "${AGY_MODEL_PROVIDER:-}" <<'PYEOF'
import json
import os
import sys

out_path, mode, allow_mcp, no_mcp_s, deny_writes_s, allow_reads_s, provider = sys.argv[1:8]
no_mcp = no_mcp_s == "1"

allow: list[str] = []
deny: list[str] = [
    "command(*)",
    "unsandboxed(*)",
    "execute_url(*)",
]

if mode == "journal":
    deny.extend(["read_url(*)", "mcp(*)"])
else:
    allow.append("read_url(*)")
    if no_mcp or not allow_mcp.strip():
        deny.append("mcp(*)")
    else:
        for tool in allow_mcp.split(","):
            tool = tool.strip()
            if tool:
                allow.append(f"mcp(alpaca/{tool})")

for raw in allow_reads_s.splitlines():
    p = raw.strip()
    if p:
        allow.append(f"read_file({p})")
        abs_p = os.path.abspath(p)
        if abs_p != p:
            allow.append(f"read_file({abs_p})")

for raw in deny_writes_s.splitlines():
    p = raw.strip()
    if p:
        deny.append(f"write_file({p})")
        abs_p = os.path.abspath(p)
        if abs_p != p:
            deny.append(f"write_file({abs_p})")

settings: dict = {
    "agentMode": "accept-edits",
    "toolPermission": "request-review",
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "permissions": {
        "allow": allow,
        "deny": deny,
    },
}
if provider.strip():
    settings["modelProvider"] = provider.strip()

with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(settings, fh, indent=2)
PYEOF

  local -a extra_args=()
  if [[ -n "${AGY_MODEL:-}" ]]; then
    extra_args+=(--model "$AGY_MODEL")
  fi
  if [[ -n "${AGY_EFFORT:-}" ]]; then
    extra_args+=(--effort "$AGY_EFFORT")
  fi

  local rc=0
  "$agy_bin" -p "$prompt" \
    --mode accept-edits \
    --settings "$settings_file" \
    --disable-slash-commands \
    --print-timeout "${AGY_PRINT_TIMEOUT:-15m}" \
    --output-format "${AGY_OUTPUT_FORMAT:-text}" \
    "${extra_args[@]}" \
    < /dev/null || rc=$?

  rm -f "$settings_file"
  return "$rc"
}
