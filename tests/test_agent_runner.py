"""Tests for the shared headless Antigravity/Gemini runner (`agent/lib_agent.sh`).

Exercises the real shell library with a mock `agy` (and mock `claude`) binary so
we lock:
  - shell execution (`command(*)`, `unsandboxed(*)`, `execute_url(*)`) is always denied;
  - unattended crons stay in `accept-edits` + `request-review` with non-workspace
    access disabled and slash commands disabled;
  - only the requested read-only Alpaca MCP tools are allowlisted (`mcp(alpaca/<tool>)`);
  - `--no-mcp` and `--mode journal` deny `mcp(*)`;
  - `--deny-write` adds both relative and absolute `write_file(...)` deny rules;
  - `--allow-read` adds `read_file(...)` allow rules (for out-of-repo `trades.jsonl`);
  - optional `AGY_MODEL`, `AGY_EFFORT`, `AGY_MODEL_PROVIDER`, and legacy
    `AGENT_HARNESS=claude` rollback work as documented;
  - every `agent/run_*.sh` script passes `bash -n`.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _make_mock_bin(tmp_path: Path, name: str, capture_dir: Path) -> Path:
    """Write a mock CLI executable that dumps argv and any --settings JSON."""
    script = tmp_path / name
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, shutil, sys\n"
        "from pathlib import Path\n"
        f"out = Path({str(capture_dir)!r})\n"
        "argv = sys.argv[1:]\n"
        "(out / 'argv.json').write_text(json.dumps(argv))\n"
        "if '--settings' in argv:\n"
        "    idx = argv.index('--settings') + 1\n"
        "    shutil.copy(argv[idx], out / 'settings.json')\n"
        "print('mock-ok')\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _run_lib(tmp_path: Path, call: str, extra_env: dict[str, str] | None = None) -> tuple[list[str], dict | None]:
    cap = tmp_path / "capture"
    cap.mkdir(exist_ok=True)
    mock_agy = _make_mock_bin(tmp_path, "mock_agy", cap)
    mock_claude = _make_mock_bin(tmp_path, "mock_claude", cap)

    env = os.environ.copy()
    env.pop("AGENT_HARNESS", None)
    env.pop("AGY_MODEL", None)
    env.pop("AGY_EFFORT", None)
    env.pop("AGY_MODEL_PROVIDER", None)
    env["AGY_BIN"] = str(mock_agy)
    env["CLAUDE_BIN"] = str(mock_claude)
    if extra_env:
        env.update(extra_env)

    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f"source agent/lib_agent.sh && {call}"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "mock-ok" in res.stdout
    argv = json.loads((cap / "argv.json").read_text(encoding="utf-8"))
    settings_path = cap / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else None
    return argv, settings


def test_research_mode_least_privilege(tmp_path: Path) -> None:
    argv, settings = _run_lib(
        tmp_path,
        'run_agent_headless --mode research --prompt "hello research" '
        '--allow-mcp "get_stock_snapshot,get_news,get_crypto_bars"',
    )
    assert "-p" in argv
    assert argv[argv.index("-p") + 1] == "hello research"
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "accept-edits"
    assert "--disable-slash-commands" in argv
    assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "text"
    # Temporary settings file must be cleaned up after the call returns.
    assert not Path(argv[argv.index("--settings") + 1]).exists()

    assert settings is not None
    assert settings["agentMode"] == "accept-edits"
    assert settings["toolPermission"] == "request-review"
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["disableSlashCommands"] is True

    deny = set(settings["permissions"]["deny"])
    assert {"command(*)", "unsandboxed(*)", "execute_url(*)"}.issubset(deny)
    assert "mcp(*)" not in deny

    allow = set(settings["permissions"]["allow"])
    assert allow == {
        "read_url(*)",
        "mcp(alpaca/get_stock_snapshot)",
        "mcp(alpaca/get_news)",
        "mcp(alpaca/get_crypto_bars)",
    }


def test_postmarket_denies_decisions_json_write(tmp_path: Path) -> None:
    _, settings = _run_lib(
        tmp_path,
        'run_agent_headless --mode postmarket --prompt "recap" '
        '--allow-mcp "get_news" --deny-write "decisions/decisions.json"',
    )
    assert settings is not None
    deny = set(settings["permissions"]["deny"])
    assert "write_file(decisions/decisions.json)" in deny
    assert f"write_file({(ROOT / 'decisions/decisions.json').resolve()})" in deny


def test_journal_mode_denies_web_and_mcp_and_allows_journal_read(tmp_path: Path) -> None:
    journal = tmp_path / "trades.jsonl"
    journal.write_text("", encoding="utf-8")
    _, settings = _run_lib(
        tmp_path,
        f'run_agent_headless --mode journal --prompt "review" --allow-read "{journal}"',
    )
    assert settings is not None
    deny = set(settings["permissions"]["deny"])
    assert {"command(*)", "unsandboxed(*)", "execute_url(*)", "read_url(*)", "mcp(*)"}.issubset(deny)
    assert f"read_file({journal})" in settings["permissions"]["allow"]


def test_no_mcp_retry_denies_all_mcp(tmp_path: Path) -> None:
    _, settings = _run_lib(
        tmp_path,
        'run_agent_headless --mode research --prompt "retry" --no-mcp',
    )
    assert settings is not None
    assert "mcp(*)" in settings["permissions"]["deny"]
    assert settings["permissions"]["allow"] == ["read_url(*)"]


def test_optional_model_effort_and_gemini_provider(tmp_path: Path) -> None:
    argv, settings = _run_lib(
        tmp_path,
        'run_agent_headless --mode intraday --prompt "refresh" --allow-mcp "get_news"',
        extra_env={
            "AGY_MODEL": "gemini-3-pro",
            "AGY_EFFORT": "high",
            "AGY_MODEL_PROVIDER": "gemini",
            "AGY_PRINT_TIMEOUT": "10m",
        },
    )
    assert argv[argv.index("--model") + 1] == "gemini-3-pro"
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--print-timeout") + 1] == "10m"
    assert settings is not None
    assert settings["modelProvider"] == "gemini"


def test_claude_legacy_rollback_harness(tmp_path: Path) -> None:
    argv, settings = _run_lib(
        tmp_path,
        'run_agent_headless --mode research --prompt "fallback" --allow-mcp "get_news,get_stock_bars"',
        extra_env={"AGENT_HARNESS": "claude"},
    )
    assert settings is None
    assert argv[argv.index("-p") + 1] == "fallback"
    assert "mcp__alpaca__get_news" in argv
    assert "mcp__alpaca__get_stock_bars" in argv
    assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_all_agent_shell_scripts_have_valid_syntax() -> None:
    scripts = sorted((ROOT / "agent").glob("*.sh"))
    assert scripts, "expected agent/*.sh scripts"
    for script in scripts:
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"syntax error in {script}: {res.stderr}"
