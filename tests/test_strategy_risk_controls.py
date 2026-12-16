"""Deterministic tests for strategy risk controls. No live API calls.

Run: python3 -m pytest tests/ -q   (or plain python3 tests/test_strategy_risk_controls.py)
"""
import importlib.util
import os
import sys
import types

# Stub the Kalshi SDK before importing main.py (not installed in CI/dev).
kalshi_python = types.ModuleType("kalshi_python")
api_client = types.ModuleType("kalshi_python.api_client")


class _FakeAuth:
    def __init__(self, *a, **k):
        pass

    def create_auth_headers(self, *a, **k):
        return {}


api_client.KalshiAuth = _FakeAuth
kalshi_python.api_client = api_client
sys.modules.setdefault("kalshi_python", kalshi_python)
sys.modules.setdefault("kalshi_python.api_client", api_client)

os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("KALSHI_ENV", "demo")

BOT_DIR = os.path.join(os.path.dirname(__file__), "..", "my kalshi bot")
spec = importlib.util.spec_from_file_location("bot_main", os.path.join(BOT_DIR, "main.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)


def test_defaults():
    assert bot.MIN_EV_THRESHOLD == 0.05
    assert bot.LIVE_MIN_EV_FLOOR >= 0.05
    assert bot.MAX_SPREAD_CENTS == 4
    assert bot.MAX_EDGE == 0.12
    assert bot.KELLY_FRACTION == 0.25
    assert bot.MAX_RISK_PER_TRADE <= 0.02
    assert bot.RISK_CHECK_INTERVAL_SECONDS == 1800
    assert bot.LIVE_MIN_PAPER_TRADES == 100
    assert bot.MIN_PRICE_CENTS == 20
    assert bot.DRAW_BETS_ENABLED is False
    assert len(bot.LEAGUE_MAP) == 6


def test_ev_threshold_and_edge_cap():
    # Plausible strong edge passes.
    assert bot.edge_rejection_reason(raw_edge=0.08, ev=0.06) is None
    # Thin EV rejected.
    assert "EV" in bot.edge_rejection_reason(raw_edge=0.03, ev=0.02)
    # Implausibly large edge rejected even though EV is huge.
    reason = bot.edge_rejection_reason(raw_edge=0.20, ev=0.15)
    assert reason and "sanity cap" in reason


def test_spread_rejection():
    assert bot.spread_rejection_reason(40, 38) is None          # 2c on 40c
    assert bot.spread_rejection_reason(40, 35) is not None      # 5c > 4c cap
    assert bot.spread_rejection_reason(20, 16) is not None      # 4c = 20% of ask
    assert bot.spread_rejection_reason(20, 17) is None          # 3c = 15% of ask


def test_shrinkage_toward_midpoint():
    # Midpoint 39c, sharp 50%: keep 75% of the 11pp gap.
    adj = bot.shrunk_probability(0.50, best_ask=40, best_bid=38)
    assert abs(adj - (0.39 + 0.75 * 0.11)) < 1e-9
    assert 0.39 < adj < 0.50


def test_orderbook_depth():
    ob = {"orderbook_fp": {
        "yes_dollars": [["0.38", "10.00"], ["0.37", "5.00"]],
        "no_dollars": [["0.60", "7.00"], ["0.59", "3.00"]],
    }}
    ask, bid, ask_depth, bid_depth = bot.parse_orderbook_with_depth(ob)
    assert (ask, bid) == (40, 38)
    assert ask_depth == 7.0
    assert bid_depth == 10.0


def test_one_bet_per_match_keys():
    key = bot.match_key_for("soccer_epl", "Arsenal", "Chelsea",
                            event_ticker="KXEPLGAME-26DEC20ARSCHE")
    assert key == "event:KXEPLGAME-26DEC20ARSCHE"
    # Legacy live ticker recovers the same event key.
    legacy = bot._entry_match_key("KXEPLGAME-26DEC20ARSCHE-ARS", {})
    assert legacy == key
    # Fallback key is order-independent.
    a = bot.match_key_for("soccer_epl", "Arsenal", "Chelsea", match_ts=1798000000)
    b = bot.match_key_for("soccer_epl", "Chelsea", "Arsenal", match_ts=1798000000)
    assert a == b


def test_consensus_median():
    def book(key, home, draw, away):
        return {"key": key, "markets": [{"key": "h2h", "outcomes": [
            {"name": "Arsenal", "price": home},
            {"name": "Draw", "price": draw},
            {"name": "Chelsea", "price": away},
        ]}]}
    event = {"bookmakers": [
        book("pinnacle", 2.0, 3.4, 3.8),
        book("bet365", 2.05, 3.3, 3.7),
        book("williamhill", 1.95, 3.5, 3.9),
        book("stalebook", 1.50, 4.0, 5.0),  # outlier; median must resist it
    ]}
    consensus = bot.consensus_probabilities(event)
    prob, books = consensus["Arsenal"]
    assert books == 4
    assert 0.44 < prob < 0.50


def test_kelly_quarter_and_cap():
    # Huge edge still caps at 2% of bankroll.
    contracts = bot.calculate_kelly_size(0.90, 0.40, 500.0)
    assert contracts * 0.40 <= 500.0 * 0.02 + 0.40
    assert bot.calculate_kelly_size(0.40, 0.45, 500.0) == 0


def test_risk_check_scheduling(monkeypatch=None):
    """sleep_with_risk_checks wakes for risk checks and respects shutdown."""
    calls = []
    orig = bot.run_kalshi_only_risk_checks
    orig_interval = bot.RISK_CHECK_INTERVAL_SECONDS
    try:
        bot.run_kalshi_only_risk_checks = lambda: calls.append(1)
        bot.RISK_CHECK_INTERVAL_SECONDS = 1
        bot._shutdown = False
        bot.sleep_with_risk_checks(2)
        assert len(calls) >= 1
        # Shutdown stops promptly even with a long sleep.
        bot._shutdown = True
        bot.sleep_with_risk_checks(60)
    finally:
        bot.run_kalshi_only_risk_checks = orig
        bot.RISK_CHECK_INTERVAL_SECONDS = orig_interval
        bot._shutdown = False


def test_trailing_losses():
    orig = bot.paper_ledger
    try:
        bot.paper_ledger = {"open": {}, "closed": [
            {"won": True}, {"won": False}, {"won": False}, {"won": False},
        ], "wins": 1, "losses": 3, "total_pnl": 0.0}
        assert bot.trailing_paper_losses() == 3
    finally:
        bot.paper_ledger = orig


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("All strategy risk-control tests passed.")
