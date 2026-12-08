"""Regression tests for the 2026-12-08 trading engine bug-fix batch:

1. IBKR qualifyContracts `[None]` truthiness bug + OVERNIGHT negative cache +
   outer queue serialization outside `_IBKR_CALL_TIMEOUT` (plus fast-fail when
   the global IBKR lock is wedged).
2. `decisions/decisions.json` fail-closed on corrupt/non-object JSON for new
   entries while keeping exits allowed, plus atomic writes in validate_decisions.
3. Same-bar buy+stop within a single strategy (2026-10-29 ORCL incident) —
   preserve intra-strategy chronological order while keeping cross-strategy
   exit-first handoffs, and skip already-stopped same-bar buys in live firing.
4. Crypto `BTCUSD` vs `BTC/USD` canonicalization across `_held_qty`,
   `_held_symbol_other_than`, `_position_qty_and_side`, and Alpaca's slash-less
   `/v2/positions/{symbol}` path (`AlpacaClient.close_position` / `get_position`).
5. Deterministic `client_order_id` idempotency keys from `fire_event` ->
   `OrderManager` -> `AlpacaClient`.
6. SQLite WAL mode in `relay/bars_db.py`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("ALPACA_KEY", "PKtest")
os.environ.setdefault("ALPACA_SECRET", "secrettest")
os.environ.setdefault("WEBHOOK_SECRET", "testsecret")
os.environ.setdefault("PAPER_TRADING", "true")

import pandas as pd  # noqa: E402
import pytest  # noqa: E402
from ib_async import BarData  # noqa: E402

import agent.validate_decisions as vd  # noqa: E402
import backtest.multi_strategy as ms  # noqa: E402
import relay.bars_db as bars_db  # noqa: E402
import relay.order_manager as om_mod  # noqa: E402
import relay.risk_filter as rf  # noqa: E402
import sigengine.engine as eng  # noqa: E402
import sigengine.ibkr as ibkr_mod  # noqa: E402
from relay.alpaca_client import AlpacaClient  # noqa: E402
from relay.models import OrderRequest  # noqa: E402
from relay.risk_filter import RiskError  # noqa: E402

T0 = pd.Timestamp("2026-10-28 19:00:00+00:00")
HOUR = pd.Timedelta("1h")


# ------------------------------------------------------------------ 1. IBKR --
def _sample_bars():
    base = dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.timezone.utc)
    return [
        BarData(date=base + dt.timedelta(hours=i), open=100.0 + i, high=101.0 + i,
                low=99.0 + i, close=100.5 + i, volume=1000.0)
        for i in range(3)
    ]


def test_ibkr_fetch_one_treats_list_of_none_as_unqualified_and_skips_history(monkeypatch):
    """ib_async returns `[None]` (truthy!) on Error 200. _fetch_one must NOT
    proceed to call reqHistoricalData on an unqualified contract."""
    monkeypatch.setattr(ibkr_mod, "_OVERNIGHT_UNSUPPORTED", {})

    class FakeIB:
        def __init__(self):
            self.hist_calls = 0

        def qualifyContracts(self, contract):
            return [None]

        def reqHistoricalData(self, *a, **kw):
            self.hist_calls += 1
            return _sample_bars()

    fake = FakeIB()
    contract = ibkr_mod._contract_for("AAPL", "OVERNIGHT")
    out = ibkr_mod._fetch_one(fake, contract, "1 hour", "10 D")

    assert out is None
    assert fake.hist_calls == 0
    assert "AAPL" in ibkr_mod._OVERNIGHT_UNSUPPORTED


def test_ibkr_fetch_bars_caches_unsupported_overnight_until_ttl(monkeypatch):
    """Once OVERNIGHT fails qualification, subsequent polls skip probing it
    until the TTL expires."""
    monkeypatch.setattr(ibkr_mod, "_OVERNIGHT_UNSUPPORTED", {})
    monkeypatch.setattr(ibkr_mod, "_OVERNIGHT_UNSUPPORTED_TTL", 3600.0)

    class FakeIB:
        def __init__(self):
            self.qualified_exchanges: list[str] = []
            self.hist_exchanges: list[str] = []

        def qualifyContracts(self, contract):
            ex = getattr(contract, "exchange", "")
            self.qualified_exchanges.append(ex)
            return [None] if ex == "OVERNIGHT" else [contract]

        def reqHistoricalData(self, contract, **kw):
            self.hist_exchanges.append(getattr(contract, "exchange", ""))
            return _sample_bars()

    fake = FakeIB()
    monkeypatch.setattr(ibkr_mod, "connect", lambda sym: fake)
    monkeypatch.setattr(bars_db, "bar_count", lambda sym, iv: 10)

    df1 = ibkr_mod.fetch_bars("MSFT", "1h")
    df2 = ibkr_mod.fetch_bars("MSFT", "1h")

    assert df1 is not None and df2 is not None
    # First poll probed SMART + OVERNIGHT (history only on SMART).
    # Second poll skipped OVERNIGHT altogether.
    assert fake.qualified_exchanges == ["SMART", "OVERNIGHT", "SMART"]
    assert fake.hist_exchanges == ["SMART", "SMART"]

    # Expire TTL -> third poll re-probes OVERNIGHT once.
    ibkr_mod._OVERNIGHT_UNSUPPORTED["MSFT"] -= 7200.0
    df3 = ibkr_mod.fetch_bars("MSFT", "1h")
    assert df3 is not None
    assert fake.qualified_exchanges == ["SMART", "OVERNIGHT", "SMART", "SMART", "OVERNIGHT"]


def test_ibkr_queue_wait_does_not_steal_per_call_timeout(monkeypatch):
    """4 concurrent symbols taking 0.10s each = 0.40s serialized wave > 0.22s
    per-call timeout. Every symbol must succeed because queuing happens OUTSIDE
    the per-call timeout."""
    monkeypatch.setattr(eng, "_IBKR_CALL_TIMEOUT", 0.22)
    monkeypatch.setattr(eng, "_IBKR_CALL_SLOT", threading.Lock())
    monkeypatch.setattr(ibkr_mod, "_global_acquire_timeout", lambda: 5.0)
    monkeypatch.setattr(ibkr_mod, "is_global_lock_stuck", lambda _t: False)

    idx = pd.date_range("2026-12-08", periods=2, freq="1h", tz="UTC")
    sentinel = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)

    def _slow_healthy(sym, iv):
        time.sleep(0.10)
        return sentinel

    monkeypatch.setattr(ibkr_mod, "fetch_bars", _slow_healthy)

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda s: eng._ibkr_fetch_with_timeout(s, "1h"),
                              ["AAPL", "MSFT", "GOOG", "NVDA"]))

    assert all(r is sentinel for r in results)


def test_ibkr_fast_fails_when_global_lock_already_wedged(monkeypatch):
    """If a previous call already wedged _GLOBAL_CALL_LOCK beyond
    _IBKR_CALL_TIMEOUT, queued callers must immediately return None instead of
    waiting another full timeout each."""
    monkeypatch.setattr(eng, "_IBKR_CALL_TIMEOUT", 1.0)
    monkeypatch.setattr(eng, "_IBKR_CALL_SLOT", threading.Lock())
    monkeypatch.setattr(ibkr_mod, "_global_acquire_timeout", lambda: 5.0)
    monkeypatch.setattr(ibkr_mod, "is_global_lock_stuck", lambda _t: True)

    called = False

    def _should_not_run(sym, iv):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(ibkr_mod, "fetch_bars", _should_not_run)

    t0 = time.monotonic()
    out = eng._ibkr_fetch_with_timeout("ORCL", "1h")
    elapsed = time.monotonic() - t0

    assert out is None
    assert not called
    assert elapsed < 0.2


# ---------------------------------------------- 2. decisions.json fail-closed --
@pytest.fixture
def isolated_risk(monkeypatch, tmp_path):
    monkeypatch.setattr(rf, "_market_open", lambda allow_ext: True)
    monkeypatch.setattr(rf, "regular_market_hours_open", lambda: True)
    monkeypatch.setattr(rf, "DECISIONS_FILE", tmp_path / "decisions.json")
    rf._DEDUP.clear()
    return tmp_path / "decisions.json"


@pytest.mark.parametrize("bad_content", [
    '{"watchlist": ["AAPL"], "notes": {"ORCL": "unescaped "Project Jupiter" quote"}}',
    "[]",
    "null",
    '"just a string"',
])
def test_corrupt_decisions_json_fails_closed_for_buys(isolated_risk, bad_content):
    isolated_risk.write_text(bad_content)
    with pytest.raises(RiskError, match="blocking new buy entries") as exc:
        rf.check(OrderRequest(ticker="AAPL", action="buy", qty=5.0))
    assert exc.value.transient is True
    # Rotation also fails closed (empty maps -> all priorities 0).
    assert rf.decisions_for_rotation() == ({}, {})


def test_corrupt_decisions_json_still_allows_exits(isolated_risk):
    """A broken research file must never trap an open position."""
    isolated_risk.write_text('{"broken": ')
    assert rf.check(OrderRequest(ticker="AAPL", action="close")) is None
    rf._DEDUP.clear()
    assert rf.check(OrderRequest(ticker="AAPL", action="sell", qty=5.0)) is None


def test_missing_decisions_json_remains_permissive(isolated_risk):
    """Phase 1 / fresh-install compatibility: missing file is not corruption."""
    assert not isolated_risk.exists()
    assert rf.check(OrderRequest(ticker="AAPL", action="buy", qty=5.0)) is None


def test_validate_decisions_atomic_write_leaves_no_temp_files(tmp_path):
    target = tmp_path / "decisions.json"
    vd._write_atomic(target, json.dumps({"watchlist": ["AAPL"]}) + "\n")
    assert json.loads(target.read_text()) == {"watchlist": ["AAPL"]}
    assert [p.name for p in tmp_path.iterdir()] == ["decisions.json"]


# ------------------------------------------- 3. same-bar buy+stop ordering --
def _stub_strategies(monkeypatch, per_type):
    runners = {
        name: (lambda evs: (lambda df, p, deploy, stop: [dict(e) for e in evs]))(evs)
        for name, evs in per_type.items()
    }
    monkeypatch.setattr(ms, "STRATEGY_RUNNERS", runners)


def test_same_strategy_same_bar_buy_and_stop_keeps_buy_before_close(monkeypatch):
    """2026-10-29 ORCL regression: a single strategy entering and stopping on
    the same bar must NOT have its [buy, close] flipped to [close, buy]."""
    _stub_strategies(monkeypatch, {
        "macd_sma": [
            {"ts": T0, "action": "buy", "price": 147.73, "reason": "macd_sma_bullish"},
            {"ts": T0, "action": "close", "price": 144.29, "reason": "stop"},
        ],
        "bollinger_rsi": [],
    })
    cfg = {"strategies": [{"type": "macd_sma"}, {"type": "bollinger_rsi"}],
           "deploy": 0.97, "stop": 0.02}

    evs = ms.run_symbol_strategies(pd.DataFrame(), cfg, "ORCL")

    assert [e["action"] for e in evs] == ["buy", "close"]
    # _simulated_position now sees FLAT rather than falsely reading long forever.
    assert eng._simulated_position(evs) == (False, True)


@pytest.mark.parametrize("order", [("macd_sma", "bollinger_rsi"),
                                   ("bollinger_rsi", "macd_sma")])
def test_cross_strategy_handoff_still_runs_exit_before_same_bar_buy_stop(monkeypatch, order):
    """Cross-strategy exit at T0 still precedes another strategy's buy+stop at T0,
    regardless of config ordering, while keeping the second strategy's buy->close intact."""
    _stub_strategies(monkeypatch, {
        "bollinger_rsi": [
            {"ts": T0, "action": "close", "price": 145.0, "reason": "bb_exit"},
        ],
        "macd_sma": [
            {"ts": T0, "action": "buy", "price": 147.73, "reason": "macd_sma_bullish"},
            {"ts": T0, "action": "close", "price": 144.29, "reason": "stop"},
        ],
    })
    cfg = {"strategies": [{"type": t} for t in order], "deploy": 0.97, "stop": 0.02}

    evs = ms.run_symbol_strategies(pd.DataFrame(), cfg, "ORCL")

    assert [(e["strategy"], e["action"]) for e in evs] == [
        ("bollinger_rsi", "close"),
        ("macd_sma", "buy"),
        ("macd_sma", "close"),
    ]


def test_fire_new_events_skips_already_stopped_same_bar_buy(monkeypatch, tmp_path):
    """Live engine runs on CLOSED bars: if one strategy emitted [buy@T0, close@T0],
    do not place the doomed buy, while still letting the close execute."""
    monkeypatch.setattr(eng, "JOURNAL_FILE", tmp_path / "trades.jsonl")
    calls: list[tuple[str, str]] = []

    def fake_fire(sym, ev, cfg, client, om, settings, dry_run, aux=None):
        calls.append((ev["strategy"], ev["action"]))
        return {"ticker": sym, "action": ev["action"], "bar_ts": str(ev["ts"]),
                "status": "skip", "reason": "not holding"}

    monkeypatch.setattr(eng, "fire_event", fake_fire)
    new = [
        {"ts": T0, "action": "buy", "price": 147.73, "reason": "macd_sma_bullish", "strategy": "macd_sma"},
        {"ts": T0, "action": "close", "price": 144.29, "reason": "stop", "strategy": "macd_sma"},
    ]
    fired = eng._fire_new_events("ORCL", new, {"interval": "1h", "deploy": 0.97, "stop": 0.02},
                                 None, None, None, dry_run=False)

    assert calls == [("macd_sma", "close")]
    assert fired[0]["status"] == "skip"
    assert "same-bar exit" in fired[0]["reason"]


# ----------------------------------------- 4. BTCUSD / BTC/USD canonicalize --
def _pos(sym, qty="0.5"):
    return type("Pos", (), {"symbol": sym, "qty": str(qty), "side": "long"})()


def test_crypto_position_matching_canonicalizes_btcusd_everywhere():
    positions = [_pos("BTCUSD", "0.5")]
    assert eng._held_qty(positions, "BTC/USD") == pytest.approx(0.5)
    assert eng._held_qty(positions, "BTCUSD") == pytest.approx(0.5)
    assert om_mod.OrderManager._held_symbol_other_than(positions, "BTC/USD") is None
    assert om_mod.OrderManager._held_symbol_other_than(positions, "MSFT") == "BTC/USD"
    assert om_mod.OrderManager._position_qty_and_side(positions, "BTC/USD") == (0.5, "sell")


def test_alpaca_client_position_endpoints_strip_slash_for_crypto():
    """Alpaca's /v2/positions/{symbol} returns 404 on 'BTC/USD' and requires 'BTCUSD'."""
    assert AlpacaClient._position_symbol("BTC/USD") == "BTCUSD"
    assert AlpacaClient._position_symbol("ETH/USD") == "ETHUSD"
    assert AlpacaClient._position_symbol("AAPL") == "AAPL"

    closed: list[str] = []
    fetched: list[str] = []

    class FakeSDK:
        def close_position(self, sym):
            closed.append(sym)
            return {"id": "c1"}

        def get_open_position(self, sym):
            fetched.append(sym)
            return _pos(sym)

    ac = object.__new__(AlpacaClient)
    ac.client = FakeSDK()
    ac.close_position("BTC/USD")
    ac.close_position("AAPL")

    assert closed == ["BTCUSD", "AAPL"]
    if hasattr(ac, "get_position"):
        ac.get_position("BTC/USD")
        assert fetched == ["BTCUSD"]


# ------------------------------------------------- 5. client_order_id --
def test_deterministic_client_order_id_flows_end_to_end(monkeypatch, tmp_path):
    monkeypatch.setattr(eng, "JOURNAL_FILE", tmp_path / "trades.jsonl")
    monkeypatch.setattr(om_mod, "JOURNAL_FILE", tmp_path / "trades.jsonl")
    monkeypatch.setattr(rf, "DECISIONS_FILE", tmp_path / "decisions.json")
    (tmp_path / "decisions.json").write_text("{}")
    monkeypatch.setattr(rf, "_market_open", lambda allow_ext: True)
    monkeypatch.setattr(rf, "regular_market_hours_open", lambda: True)
    monkeypatch.setattr(om_mod, "regular_market_hours_open", lambda: True)
    rf._DEDUP.clear()

    ev = {"ts": T0, "action": "buy", "price": 200.0, "reason": "macd_sma_bullish", "strategy": "macd_sma"}
    cid1 = eng._signal_client_order_id("AAPL", "buy", ev)
    cid2 = eng._signal_client_order_id("AAPL", "buy", ev)
    cid_other = eng._signal_client_order_id("AAPL", "buy", {**ev, "ts": T0 + HOUR})
    assert cid1 == cid2
    assert cid1 != cid_other
    assert len(cid1) <= 48

    seen_cids: list[str | None] = []

    class FakeBrokerWithCID:
        def get_account(self):
            return type("Acct", (), {"equity": "10000", "last_equity": "10000"})()

        def get_all_positions(self):
            return []

        def get_open_orders(self, symbol=None):
            return []

        def market_order(self, symbol, qty, side, tif="day", extended_hours=False, client_order_id=None):
            seen_cids.append(client_order_id)
            return {"id": "m1"}

    broker = FakeBrokerWithCID()
    om = om_mod.OrderManager(broker)
    out = eng.fire_event("AAPL", ev, {"interval": "1h", "deploy": 0.97, "stop": 0.02},
                         broker, om, None, dry_run=False)
    assert out["status"] == "submitted_market"
    assert seen_cids == [cid1]


def test_alpaca_client_passes_client_order_id_into_sdk_requests():
    submitted: list = []

    class FakeSDK:
        def submit_order(self, req):
            submitted.append(req)
            return {"id": "ok"}

    ac = object.__new__(AlpacaClient)
    ac.client = FakeSDK()
    ac.market_order("AAPL", 5, "buy", tif="day", client_order_id="sig-AAPL-buy-1234")
    ac.limit_order("AAPL", 5, "sell", 210.0, tif="day", extended_hours=True,
                   client_order_id="sig-AAPL-clo-5678")

    assert submitted[0].client_order_id == "sig-AAPL-buy-1234"
    assert submitted[1].client_order_id == "sig-AAPL-clo-5678"


# ------------------------------------------------- 6. SQLite WAL mode --
def test_bars_db_enables_wal_mode(tmp_path, monkeypatch):
    db_file = tmp_path / "bars_wal.sqlite"
    monkeypatch.setattr(bars_db, "BARS_DB_FILE", db_file)
    bars_db.close()
    try:
        idx = pd.date_range("2026-12-08", periods=2, freq="1h", tz="UTC")
        bars_db.upsert_bars("AAPL", "1h", pd.DataFrame({"close": [100.0, 101.0]}, index=idx), "ibkr")
        conn = sqlite3.connect(str(db_file))
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        assert mode.lower() == "wal"
    finally:
        bars_db.close()
