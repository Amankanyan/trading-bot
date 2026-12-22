"""Deterministic tests for cycle summary logging and cycle sleep.

No live API calls. Run: python3 -m pytest tests/ -q
(or plain python3 tests/test_cycle_summary.py)
"""
import importlib.util
import os
import sys
import types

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
spec = importlib.util.spec_from_file_location(
    "bot_main_cycle_summary", os.path.join(BOT_DIR, "main.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)


def test_cycle_summary_counts_and_format():
    summary = bot.new_cycle_summary()
    summary["events_seen"] = 40
    summary["events_evaluated"] = 3
    summary["candidates_seen"] = 6
    summary["candidates_evaluated"] = 5
    summary["trades_placed"] = 0
    summary["nearest_future_kickoff_hours"] = 80.25
    summary["max_stale_odds_age_seconds"] = 5 * 3600
    bot.cycle_bump(summary, "kickoff_too_far", "soccer_epl", amount=20)
    bot.cycle_bump(summary, "stale_odds", "soccer_epl", amount=2)
    bot.cycle_bump(summary, "kickoff_too_far", "soccer_italy_serie_a", amount=10)
    bot.cycle_bump(summary, "no_kalshi_markets_for_league", "soccer_saudi_arabia_pro_league")

    text = bot.format_cycle_summary(summary)
    assert "events_seen=40" in text
    assert "events_evaluated=3" in text
    assert "candidates_evaluated=5" in text
    assert "trades_placed=0" in text
    assert "nearest_future_kickoff=80.2h" in text or "nearest_future_kickoff=80.3h" in text
    assert "max_stale_odds_age=5.0h" in text
    # Aggregate reasons sum across leagues; per-league lines keep the split.
    assert "kickoff_too_far=30" in text
    assert "stale_odds=2" in text
    assert "CYCLE SUMMARY soccer_epl: kickoff_too_far=20, stale_odds=2" in text
    assert "no_kalshi_markets_for_league=1" in text


def test_cycle_summary_empty_reasons():
    text = bot.format_cycle_summary(bot.new_cycle_summary())
    assert "reasons: none" in text
    assert "nearest_future_kickoff=none" in text


def test_stale_odds_limit_scales_with_kickoff():
    # Strict 15-minute protection near kickoff is preserved.
    assert bot.max_odds_age_seconds(3600) == bot.MAX_ODDS_AGE_SECONDS == 900
    assert bot.max_odds_age_seconds(6 * 3600) == 900
    # A quote unchanged for an hour is fine a day out; 12h limit beyond that.
    assert bot.max_odds_age_seconds(12 * 3600) == 2 * 3600
    assert bot.max_odds_age_seconds(24 * 3600) == 2 * 3600
    assert bot.max_odds_age_seconds(48 * 3600) == 12 * 3600
    assert bot.max_odds_age_seconds(72 * 3600) == 12 * 3600


def test_cycle_sleep_default_and_github_cap():
    # Default fits two cycles in a ~355m GitHub job and the Odds quota:
    # 9 runs/week x 2 cycles x 6 credits = 108/week (~432/4-week month).
    assert bot.DEFAULT_CYCLE_SLEEP_SECONDS == 4 * 3600
    assert bot.resolve_cycle_sleep_seconds(None, in_github_actions=True) == 4 * 3600
    assert bot.resolve_cycle_sleep_seconds("", in_github_actions=False) == 4 * 3600
    # The old 18h value is capped inside GitHub Actions, respected outside.
    assert bot.resolve_cycle_sleep_seconds(str(18 * 3600), in_github_actions=True) == 4 * 3600
    assert bot.resolve_cycle_sleep_seconds(str(18 * 3600), in_github_actions=False) == 18 * 3600
    # Shorter explicit values are respected in both environments.
    assert bot.resolve_cycle_sleep_seconds("3600", in_github_actions=True) == 3600
    # Garbage / non-positive fall back to the default.
    assert bot.resolve_cycle_sleep_seconds("soon", in_github_actions=True) == 4 * 3600
    assert bot.resolve_cycle_sleep_seconds("0", in_github_actions=False) == 4 * 3600
    assert bot.resolve_cycle_sleep_seconds("-5", in_github_actions=False) == 4 * 3600


def test_risk_gates_not_loosened():
    # This fix must not force trades by weakening entry gates.
    assert bot.MIN_EV_THRESHOLD == 0.05
    assert bot.MIN_PRICE_CENTS == 20
    assert bot.MAX_SPREAD_CENTS == 4
    assert bot.DRAW_BETS_ENABLED is False


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("All cycle-summary tests passed.")
