"""Multi-strategy dispatch: run more than one independent signal source (the
EMA trend-follower, the Bollinger+RSI mean-reversion strategy, and/or the
MACD+SMA-200 strategy — see STRATEGY_RUNNERS for the full, extensible list)
over the same symbol's bars, and merge their events.

This is the SHARED logic behind "dual-candidate rotation" — used by BOTH the
live signal engine (`sigengine/engine.py`) and the dashboard chart
(`backtest/chart_view.py`). Sharing it means the chart's markers show exactly
what live would have done — no drift, same principle as
`backtest/ema_scaled_rolling.py` being the canonical loop shared with live.

Each strategy simulates its own hypothetical position from a flat start and
emits its own {ts, action, price, reason} events; events from all of a
symbol's strategies are merged in time order. Whichever strategy's entry
signal fires FIRST wins the symbol's rotation slot (same "first candidate
whose buy signal fires while flat enters" precedent already used for
cross-symbol priority rotation in decisions.json), and an exit from EITHER
strategy's own rules closes the real/simulated position (an OR-exit — more
willing to get out, never less safe).

BACKWARD COMPAT: a symbol config with no "strategies" key normalizes to a
single implicit EMA strategy using its legacy flat fast/slow/window keys.
"""
from __future__ import annotations

import pandas as pd

from backtest.bollinger_rsi import run_with_events as _bollinger_rsi_run_with_events
from backtest.ema_scaled_rolling import run_with_events as _ema_run_with_events
from backtest.macd_sma import run_with_events as _macd_sma_run_with_events

STRATEGY_RUNNERS = {
    "ema": lambda df, p, deploy, stop: _ema_run_with_events(
        df, p["fast"], p["slow"], p["window"], deploy=deploy, stop_pct=stop)[2],
    "bollinger_rsi": lambda df, p, deploy, stop: _bollinger_rsi_run_with_events(
        df, p["rsi_length"], p["bb_length"], p["bb_mult"], deploy=deploy, stop_pct=stop)[2],
    "macd_sma": lambda df, p, deploy, stop: _macd_sma_run_with_events(
        df, p["fast_len"], p["slow_len"], p["signal_len"], p["veryslow_len"], deploy=deploy, stop_pct=stop)[2],
}


# Tie-break for events sharing a timestamp: flatten before you open. See
# run_symbol_strategies.
_ACTION_RANK = {"close": 0, "sell": 1, "buy": 2}


def symbol_strategies(cfg: dict) -> list[dict]:
    """Normalize a symbol config into a list of strategy specs."""
    if "strategies" in cfg:
        return cfg["strategies"]
    return [{"type": "ema", "fast": cfg["fast"], "slow": cfg["slow"], "window": cfg["window"]}]


def run_symbol_strategies(df: pd.DataFrame, cfg: dict, sym: str = "") -> list[dict]:
    """Run every strategy configured for this symbol over `df`, tag each event
    with which strategy produced it, and return them merged in time order."""
    # AN EXIT AT A TIMESTAMP IS PROCESSED BEFORE AN ENTRY AT THE SAME ONE —
    # ACROSS STRATEGIES, NEVER INVERTING EVENTS WITHIN THE SAME STRATEGY.
    #
    # Cross-strategy handoff (audit 2026-08-27, E8): sorting on ts alone left
    # same-bar ties to config ordering, so a bollinger_rsi `buy` at bar T could
    # fire before a macd_sma `close` at the same T. Ranking a strategy whose
    # first event at T is an exit ahead of one whose first event at T is an
    # entry makes handoffs config-order-independent.
    #
    # Intra-strategy same-bar buy+stop (2026-10-29 ORCL incident): a single
    # strategy can enter at bar T (using prev close as open proxy) and hit its
    # stop on bar T's close, emitting [buy@T, close@T]. Globally sorting by
    # action rank flipped that into [close@T, buy@T], so live skipped the stop
    # ("not holding"), filled the buy, and left _simulated_position reporting
    # long forever. Keying the tie-break by each strategy's FIRST action at ts
    # and preserving intra-strategy sequence fixes both cases simultaneously.
    tagged: list[tuple[object, int, int, int, dict]] = []
    for strat_idx, spec in enumerate(symbol_strategies(cfg)):
        runner = STRATEGY_RUNNERS.get(spec.get("type"))
        if runner is None:
            raise ValueError(f"{sym}: unknown strategy type {spec.get('type')!r}")
        ev = runner(df, spec, cfg["deploy"], cfg["stop"])
        first_rank_at_ts: dict = {}
        for intra_seq, e in enumerate(ev):
            e["strategy"] = spec["type"]
            ts = e["ts"]
            if ts not in first_rank_at_ts:
                first_rank_at_ts[ts] = _ACTION_RANK.get(e.get("action"), 9)
            tagged.append((ts, first_rank_at_ts[ts], strat_idx, intra_seq, e))
    tagged.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in tagged]
