import os
import re
import sys
import json
import time
import uuid
import signal
import calendar
import hashlib
import logging
from datetime import datetime
import unicodedata
import requests
from typing import Dict, Any, List, Optional, Tuple
from kalshi_python.api_client import KalshiAuth

# All state lives next to this script, not in the current working directory,
# so running the bot from another folder cannot orphan its position file.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env_flag(name: str, default: bool) -> bool:
    """Parse an env var as a boolean. Accepts 1/true/yes/on (any case)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    """Parse a float env var, falling back to the safe default on garbage."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except (TypeError, ValueError):
        logging.warning(f"Ignoring unparseable {name}={raw!r}; using {default}")
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(float(raw.strip()))
    except (TypeError, ValueError):
        logging.warning(f"Ignoring unparseable {name}={raw!r}; using {default}")
        return default

# =====================================================================
# LOGGING SETUP (file + console, so a live run is actually observable)
# =====================================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(BASE_DIR, 'kalshi_execution.log')),
        logging.StreamHandler(sys.stdout),
    ],
)

# =====================================================================
# SYSTEM & RISK CONFIGURATION
# =====================================================================
# KALSHI_ENV=prod trades real money. Default is the demo exchange.
KALSHI_ENV = os.environ.get("KALSHI_ENV", "demo").strip().lower()
# DRY_RUN evaluates and logs every decision but never sends an order.
# Default is SAFE (on): live trading needs an explicit DRY_RUN=0. The old
# default ("0") plus an exact =="1" check meant DRY_RUN=true / True silently
# ran live, and a missing env var on a prod machine traded real money.
DRY_RUN = _env_flag("DRY_RUN", True)

# Kalshi credentials come ONLY from the environment (local shell / .env) or
# GitHub Actions secrets. No key ID is hardcoded here: a key ID used to live
# in this public file, identifying the prod account to any reader. If
# KALSHI_KEY_ID is unset the signer fails fast in preflight instead of
# trading on the wrong account.
_DEMO_KEY_PATH = os.path.join(BASE_DIR, "private_key.pem")
_PROD_KEY_PATH = os.path.join(BASE_DIR, "private_key_prod.pem")

# .strip() everywhere here: a trailing newline from copy-pasting a secret
# into GitHub's UI (or a shell) is invisible but breaks the KEY_ID the
# moment it's used as an HTTP header value ("Invalid ... return character(s)
# in header value"), and silently mismatches the pinned key path otherwise.
KALSHI_KEY_ID = os.environ.get("KALSHI_KEY_ID", "").strip()
KALSHI_KEY_PATH = os.environ.get(
    "KALSHI_KEY_PATH", _PROD_KEY_PATH if KALSHI_ENV == "prod" else _DEMO_KEY_PATH
).strip()
# The odds-api key comes ONLY from the environment / GitHub secret
# ODDS_API_KEY. A real key used to be hardcoded on this line in a public
# repo: ROTATE that key on the-odds-api dashboard before merging, because
# anyone who ever saw this repo can still use the old one until then.
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "").strip()

# Env can only tighten these caps, never loosen them past the hard ceilings:
# fractional Kelly with a hard per-trade cap is the standard defence against
# probability-estimation error turning full Kelly into a drawdown machine.
MAX_RISK_PER_TRADE = min(0.02, max(0.0, _env_float("MAX_RISK_PER_TRADE", 0.02)))
MAX_TOTAL_EXPOSURE = min(0.20, max(0.0, _env_float("MAX_TOTAL_EXPOSURE", 0.20)))
KELLY_FRACTION = min(0.25, max(0.0, _env_float("KELLY_FRACTION", 0.25)))  # quarter-Kelly
# Minimum +5% EV (env MIN_EV_THRESHOLD). Was briefly 0.5% to fill the paper ledger faster, but that
# turned out to be below the noise floor: proportional devigging alone was
# worth ~1pp of fake edge (see get_devigged_probs), and of the first 16
# settled paper trades every sub-1.4% edge lost (0W-12L) while both >3.9%
# edges won. (Ledger re-check Dec 2026: first 16 trades, sub-1.4% edges were
# 0W-3L and sub-2% edges were 1W-11L, not 0W-12L — the old comment overstated
# it; the conclusion, that sub-2% edges lose, still holds.) A threshold under
# the model's own error bar just samples that
# error. Equally important, it must not sit below LIVE_MIN_EV_FLOOR: paper
# trading is only evidence about live trading if both use the same entry
# rule, and a 0.5% paper threshold was validating a strategy that live mode
# would refuse to run. Cost of this: far fewer entries, so the ledger grows
# slowly — that is the price of each entry meaning something.
MIN_EV_THRESHOLD = _env_float("MIN_EV_THRESHOLD", 0.05)
# preflight() refuses to start live (non-DRY_RUN) trading below this floor,
# so a forgotten env var cannot put real money on sub-noise "edges".
LIVE_MIN_EV_FLOOR = max(0.05, _env_float("LIVE_MIN_EV_FLOOR", 0.05))
# Ledger evidence (paper_trades_prod.json, 28 closed trades, checked Dec 2026):
# sub-20c entries went 2W-19L for -$22.90 while 20-40c entries went 3W-4L
# for +$13.11. An absolute +2c EV threshold is a 20% return on a 10c
# contract but only 2.5% on an 80c one, so it systematically over-buys
# cheap longshots whose "edge" is mostly devigging noise.
MIN_PRICE_CENTS = 20               # Skip entries below 20c (env: none, deliberate)
# Draw (Tie) bets went 0W-4L for -$17.11; non-draw trades net +$7.32 over
# the same ledger. Draws are off unless DRAW_BETS_ENABLED=1 is set.
DRAW_BETS_ENABLED = _env_flag("DRAW_BETS_ENABLED", False)
HARD_STOP_LOSS_PROB = 0.32         # Absolute floor: liquidate if win prob < 32%
STOP_LOSS_EDGE_DROP = 0.15         # Relative floor: liquidate if prob falls 15pp below entry prob
MAX_SLIPPAGE_PCT = 0.30            # Slippage floor: reject bids below 70% of fair value
MAX_SPREAD_CENTS = _env_int("MAX_SPREAD_CENTS", 4)  # Reject if spread > 4c
# A 4c spread on a 20c contract is a 20% round-trip tax; cap spread relative
# to price as well as absolutely.
MAX_SPREAD_FRACTION = _env_float("MAX_SPREAD_FRACTION", 0.15)
# Base stale-odds limit near kickoff. A Pinnacle quote for a match days away
# may legitimately not move for hours (last_update only changes when the
# price changes), so applying a flat 15-minute limit at every horizon can
# silently filter nearly the whole slate. max_odds_age_seconds() therefore
# scales the limit with time to kickoff while keeping this strict 15-minute
# protection in the final hours, when team news moves prices fastest. The
# consensus veto and 12pp edge sanity cap remain as stale/mapping guards at
# every horizon; EV/price/spread gates are unchanged.
MAX_ODDS_AGE_SECONDS = _env_int("MAX_ODDS_AGE_SECONDS", 900)
# Entry timing window: too close to kickoff means team news/lineups may not be
# in the sharp price yet (or already moved Kalshi); too far out ties capital
# up in a price that will move for days. 30m-72h is the default window.
PRE_MATCH_LOCKOUT_SECONDS = _env_int("PRE_MATCH_LOCKOUT_SECONDS", 1800)
MAX_HOURS_TO_KICKOFF = _env_float("MAX_HOURS_TO_KICKOFF", 72.0)
# Edge sanity cap: a >12pp gap between devigged Pinnacle and fee-adjusted
# Kalshi cost is more likely stale odds / wrong team mapping / mismatched
# fixture than free money. Reject and log instead of sizing up on it.
MAX_EDGE = _env_float("MAX_EDGE", 0.12)
# Probability shrinkage toward the Kalshi midpoint: the sharp probability is
# an estimate, not truth. Shrinking the gap by 25% before EV/Kelly is a
# cheap calibration guard against model error (estimation error is exactly
# what makes naive Kelly overbet).
PROBABILITY_SHRINKAGE = min(1.0, max(0.0, _env_float("PROBABILITY_SHRINKAGE", 0.75)))
# Consensus sanity check: if Pinnacle disagrees with the median devigged
# probability across EU books by more than this, something is stale/mapped
# wrong. Same odds-api request (1 region, 1 market = 1 credit), no extra quota.
MAX_CONSENSUS_DIVERGENCE = _env_float("MAX_CONSENSUS_DIVERGENCE", 0.06)
MIN_CONSENSUS_BOOKS = _env_int("MIN_CONSENSUS_BOOKS", 3)
# Correlation caps: one bet per match is enforced separately; these stop a
# single cycle (often one weekend slate) from stacking correlated exposure.
MAX_NEW_BETS_PER_CYCLE = _env_int("MAX_NEW_BETS_PER_CYCLE", 6)
MAX_NEW_BETS_PER_LEAGUE_PER_CYCLE = _env_int("MAX_NEW_BETS_PER_LEAGUE_PER_CYCLE", 2)
# Kalshi-only risk checks between full odds cycles: no odds-api quota spent.
RISK_CHECK_INTERVAL_SECONDS = _env_int("RISK_CHECK_INTERVAL_SECONDS", 1800)
# Paper-first gate for live money: ROI over dozens of bets is noise; even CLV
# needs hundreds of logged bets to read. 100 settled paper trades is a floor,
# not proof of edge.
LIVE_MIN_PAPER_TRADES = _env_int("LIVE_MIN_PAPER_TRADES", 100)
MAX_CONSECUTIVE_PAPER_LOSSES = _env_int("MAX_CONSECUTIVE_PAPER_LOSSES", 8)
MAX_MARKET_PAGES = 20              # Pagination safety cap
# Demo and prod are separate accounts with separate positions. A shared
# state file lets one environment's reconciliation purge the other's
# legitimate positions as "settled" the moment it sees them missing.
POSITIONS_FILE = os.path.join(BASE_DIR, f"active_positions_{KALSHI_ENV}.json")
FALLBACK_BANKROLL = 500.0          # Notional bankroll for DRY_RUN sizing only.
                                 # NEVER a substitute for a failed live balance fetch.
MAX_ORDER_AGE_SECONDS = 900        # Cancel a resting entry order after 15 minutes
# DRY_RUN never places an order, so it never learns whether an entry it
# would have taken was actually right. This is a separate paper-trading
# ledger: every "[DRY RUN] Would buy" gets recorded here, then followed
# up once its market settles, so a real win-rate/P&L can accumulate
# without ever risking money.
PAPER_LEDGER_FILE = os.path.join(BASE_DIR, f"paper_trades_{KALSHI_ENV}.json")

API_PATH_PREFIX = "/trade-api/v2"
# Prod host: Kalshi docs recommend external-api.kalshi.com. The legacy
# api.elections.kalshi.com host returned 401 NOT_FOUND for a valid prod
# API key (run #208), so prod must use the recommended host. The signed
# path (/trade-api/v2/...) is identical on both hosts.
API_BASE = (
    "https://external-api.kalshi.com" + API_PATH_PREFIX
    if KALSHI_ENV == "prod"
    else "https://demo-api.kalshi.co" + API_PATH_PREFIX
)
# QUOTA (verified Dec 2026): the-odds-api Starter plan = 500 requests/month,
# resetting on the 1st of each month; 1 credit per league odds request
# (regions=eu; all EU books in the same response for the consensus check).
# This bot spends 6 credits/cycle (one per league below). GitHub Actions
# cron runs 9x/week and the default 4h cycle sleep below lets each ~355m
# job complete 2 evaluation cycles, i.e. 9 x 2 x 6 = 108 credits/week,
# roughly 432 credits in a 4-week month (~468 in an average month) --
# inside the 500 budget, with MIN_ODDS_QUOTA as the hard guard. A 2h sleep
# (3 cycles/job, ~648/month) would bust the free quota, so do not shorten
# it or raise cron frequency without re-doing this maths. /v4/sports
# (quota check) is free and costs 0 credits; each manual workflow_dispatch
# run costs 6 credits per cycle it completes.
# The odds API free tier allows ~500 requests/month, and each league costs one
# request per cycle. Scanning every soccer league the-odds-api offers (45+)
# would burn the monthly quota in hours, so this is a deliberately curated
# set: Europe's Big 5 leagues + the Saudi Pro League — the ones most likely
# to have both a liquid Kalshi match-winner market AND a Pinnacle line to
# compare it to. (Dec 2026: UCL/Europa/MLS/Eredivisie/Primeira/SPL/Brazil
# dropped; UCL was the only one with an open paper trade at the time, and
# that trade still settles via resolve_paper_trades(), which checks the
# market by ticker and does not depend on this map — only new UCL entries
# and UCL stop-losses stop.)
# odds-api sport key -> Kalshi match-winner series ticker.
# Saudi keys verified Dec 2026: odds-api "soccer_saudi_arabia_pro_league"
# (the-odds-api docs) and Kalshi series "KXSAUDIPLGAME" (kalshi.com markets).
LEAGUE_MAP: Dict[str, str] = {
    "soccer_epl": "KXEPLGAME",
    "soccer_spain_la_liga": "KXLALIGAGAME",
    "soccer_italy_serie_a": "KXSERIEAGAME",
    "soccer_germany_bundesliga": "KXBUNDESLIGAGAME",
    "soccer_france_ligue_one": "KXLIGUE1GAME",
    "soccer_saudi_arabia_pro_league": "KXSAUDIPLGAME",
}
SERIES_TO_SPORT: Dict[str, str] = {v: k for k, v in LEAGUE_MAP.items()}
# Default 4h between full evaluation cycles. The old 18h default exceeded
# GitHub Actions' ~355-minute job limit, so every scheduled job was killed
# during its first sleep and only ever evaluated once, at startup. 4h lets
# a second cycle run before the timeout while staying inside the Odds free
# quota (see QUOTA maths above). Kalshi-only risk checks (zero Odds quota)
# still run every RISK_CHECK_INTERVAL_SECONDS during the sleep.
DEFAULT_CYCLE_SLEEP_SECONDS = 4 * 3600
# In GitHub Actions an explicitly configured sleep is capped at the default
# so a stale/long env value cannot re-create the one-cycle-per-job problem.
GITHUB_ACTIONS_MAX_CYCLE_SLEEP_SECONDS = DEFAULT_CYCLE_SLEEP_SECONDS


def resolve_cycle_sleep_seconds(raw_value: Optional[str] = None,
                                in_github_actions: Optional[bool] = None) -> int:
    """Resolve the cycle sleep, capping it inside GitHub Actions.

    Outside GitHub Actions an explicit CYCLE_SLEEP_SECONDS is respected
    as-is (long-lived local process). Inside GitHub Actions it is capped
    at 4h so a second evaluation cycle fits before the ~355m job limit.
    Unparseable/non-positive values fall back to the 4h default.
    """
    if raw_value is None:
        raw_value = os.environ.get("CYCLE_SLEEP_SECONDS")
    if in_github_actions is None:
        in_github_actions = os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
    if raw_value is None or str(raw_value).strip() == "":
        return DEFAULT_CYCLE_SLEEP_SECONDS
    try:
        seconds = int(float(str(raw_value).strip()))
    except (TypeError, ValueError):
        logging.warning(
            f"Ignoring unparseable CYCLE_SLEEP_SECONDS={raw_value!r}; "
            f"using {DEFAULT_CYCLE_SLEEP_SECONDS}"
        )
        return DEFAULT_CYCLE_SLEEP_SECONDS
    if seconds <= 0:
        return DEFAULT_CYCLE_SLEEP_SECONDS
    if in_github_actions:
        return min(seconds, GITHUB_ACTIONS_MAX_CYCLE_SLEEP_SECONDS)
    return seconds


CYCLE_SLEEP_SECONDS = resolve_cycle_sleep_seconds()
MIN_ODDS_QUOTA = 10                # Stop pulling more leagues once remaining quota drops below this

# =====================================================================
# GENERIC CROSS-LEAGUE TEAM MATCHING
# =====================================================================
# Odds-api and Kalshi routinely name the same club differently across the
# 6 leagues above (6 x hand-built alias tables is not maintainable), so
# matching is done structurally instead: normalize to a token set and
# require one side's tokens to be a SUBSET of the other's. Subset, not
# "any shared word" — a plain-intersection check false-matches "Real Madrid"
# with "Real Sociedad" and "Inter Milan" with "AC Milan" on their shared
# city/prefix word. Short entity prefixes (AC, RC, AS...) are deliberately
# NOT stripped as noise, because for these city-sharing pairs they're
# exactly the token that keeps the two clubs from looking identical.
# A short list of genuinely unrelated abbreviations (PSG has zero letters
# in common with "Paris Saint Germain") still needs an explicit alias.
_CLUB_NOISE_WORDS = {"fc", "cf", "afc", "club", "clube", "futebol", "futbol", "calcio"}
# Applied per-token, not per-phrase: a generic abbreviation pattern ("St."
# vs "Saint") that recurs across many club names, unlike the phrase-level
# aliases below which are each specific to one club.
_TOKEN_SYNONYMS = {"st": "saint"}
_KNOWN_CLUB_ALIASES = {
    "psg": "paris saint germain",
    "man city": "manchester city",
    "man utd": "manchester united",
    "man united": "manchester united",
    "spurs": "tottenham hotspur",
    "inter": "inter milan",
    "atleti": "atletico madrid",
    "barca": "barcelona",
    "ga eagles": "go ahead eagles",
    "new york rb": "new york red bulls",
    "los angeles g": "la galaxy",
}

def _normalize_tokens(raw_name: str) -> set:
    name = unicodedata.normalize("NFKD", raw_name or "").encode("ascii", "ignore").decode("ascii")
    name = name.lower().strip()
    name = _KNOWN_CLUB_ALIASES.get(name, name)
    name = re.sub(r"[^a-z0-9\s]", " ", name)
    tokens = set()
    for t in name.split():
        if t in _CLUB_NOISE_WORDS or len(t) < 2:
            continue
        tokens.add(_TOKEN_SYNONYMS.get(t, t))
    return tokens

def _teams_match(name_a: str, name_b: str) -> bool:
    """True if two team-name strings plausibly refer to the same club."""
    tokens_a, tokens_b = _normalize_tokens(name_a), _normalize_tokens(name_b)
    if not tokens_a or not tokens_b:
        return False
    if tokens_a == tokens_b or tokens_a <= tokens_b or tokens_b <= tokens_a:
        return True
    # One bare-city-name side (e.g. "Rennes") vs a regional/inflected variant
    # ("Stade Rennais") that shares no exact token: compare word stems.
    # Gated to single-token sides only, so a shared connector word between
    # two *different* multi-word clubs (the Real Madrid / Inter Milan cases
    # above) can never trigger it.
    if len(tokens_a) == 1 or len(tokens_b) == 1:
        smaller, larger = (tokens_a, tokens_b) if len(tokens_a) == 1 else (tokens_b, tokens_a)
        (tok,) = tuple(smaller)
        if len(tok) >= 4:
            for t in larger:
                if len(t) >= 4 and t[:4] == tok[:4]:
                    return True
    return False

# The generated SDK models silently drop fields this bot depends on
# (yes_sub_title, orderbook_fp, balance_dollars), so all calls go over raw REST.
# The signer is built lazily (not at import time): if the key file is missing,
# preflight() must report it and exit cleanly instead of the module crashing
# on import before preflight ever runs.
_signer = None


def _get_signer():
    global _signer
    if _signer is None:
        _signer = KalshiAuth(KALSHI_KEY_ID, KALSHI_KEY_PATH)
    return _signer

def kalshi_get(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Signed GET against the Kalshi REST API, returning the raw JSON body."""
    headers = _get_signer().create_auth_headers("GET", API_PATH_PREFIX + endpoint)
    resp = requests.get(API_BASE + endpoint, headers=headers, params=params or {}, timeout=15)
    try:
        resp.raise_for_status()
    except requests.HTTPError as e:
        raise RuntimeError(
            f"Kalshi GET {endpoint} failed: {kalshi_http_error_summary(e)}"
        ) from None
    return resp.json()

def kalshi_post(endpoint: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Signed POST against the Kalshi REST API, returning the raw JSON body."""
    headers = _get_signer().create_auth_headers("POST", API_PATH_PREFIX + endpoint)
    headers["Content-Type"] = "application/json"
    resp = requests.post(API_BASE + endpoint, headers=headers, json=body, timeout=15)
    if resp.status_code >= 400:
        # Status + whitelisted error code/details only: resp.text can carry
        # sensitive payloads, so the raw body is never logged.
        summary = kalshi_http_error_summary(
            requests.HTTPError(response=resp)
        )
        raise RuntimeError(f"{summary} on POST {endpoint}")
    return resp.json()

# =====================================================================
# SANITIZED PREFLIGHT DIAGNOSTICS
# =====================================================================
# Runs #205/#206 failed with bare HTTP 401s from both Kalshi and Odds, and
# the old logs carried neither service's error code, so a wrong key, a
# mismatched key pair, and a location restriction all looked identical.
# These helpers log ONLY whitelisted, non-secret fields: HTTP status plus
# the service's own error code/details. Headers, request URLs (the Odds
# key rides in the query string), balances, and secret values never log.

def _scrub_secret(text: str, secret: str) -> str:
    """Remove a secret value and any apiKey=... query value from text."""
    if secret:
        text = text.replace(secret, "<redacted>")
    return re.sub(r"(apiKey=)[^&\s'\"]+", r"\1<redacted>", text)


def _error_payload(exc: Exception) -> Tuple[Optional[int], Dict[str, Any]]:
    """(HTTP status, JSON body dict) from a requests HTTPError, else (None, {})."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return None, {}
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    return getattr(resp, "status_code", None), payload if isinstance(payload, dict) else {}


def _nested_error(payload: Dict[str, Any]) -> Dict[str, Any]:
    err = payload.get("error")
    return err if isinstance(err, dict) else {}


def kalshi_http_error_summary(exc: Exception) -> str:
    """Sanitized Kalshi error: status + error code/details only.

    Kalshi error bodies look like {"error": {"code": ..., "details": ...}}
    (older shapes put code/details at top level). Anything else in the body
    -- balance, account fields -- is deliberately not logged.
    """
    status, payload = _error_payload(exc)
    if status is None:
        return f"{type(exc).__name__}: {_scrub_secret(str(exc), KALSHI_KEY_ID)[:200]}"
    err = _nested_error(payload)
    code = err.get("code", payload.get("code"))
    details = err.get("details", payload.get("details"))
    parts = [f"HTTP {status}"]
    if code is not None:
        parts.append(f"code={code}")
    if details is not None:
        parts.append(f"details={_scrub_secret(str(details), KALSHI_KEY_ID)[:200]}")
    return " ".join(parts)


def odds_http_error_summary(exc: Exception) -> str:
    """Sanitized Odds error: status + error code/message, key scrubbed.

    The Odds key travels as ?apiKey=..., and requests' default HTTPError
    string embeds the full URL, so the raw exception must never be logged.
    """
    status, payload = _error_payload(exc)
    if status is None:
        return f"{type(exc).__name__}: {_scrub_secret(str(exc), ODDS_API_KEY)[:200]}"
    err = _nested_error(payload)
    code = payload.get("error_code", err.get("code", payload.get("code")))
    message = payload.get("message", err.get("message"))
    parts = [f"HTTP {status}"]
    if code is not None:
        parts.append(f"error_code={code}")
    if message is not None:
        parts.append(f"message={_scrub_secret(str(message), ODDS_API_KEY)[:200]}")
    return " ".join(parts)


def _private_key_public_fingerprint(path: str) -> str:
    """sha256[:16] of the public PEM derived from the private key file.

    Lets a run log prove WHICH key pair the bot loaded (compare against the
    public key registered on Kalshi) without logging any private material.
    Returns a sanitized marker instead of raising on missing/bad files.
    """
    try:
        with open(path, "rb") as fh:
            pem = fh.read()
    except OSError:
        return "unavailable (key file unreadable)"
    try:
        from cryptography.hazmat.primitives import serialization
        key = serialization.load_pem_private_key(pem, password=None)
        public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except Exception:
        return "unavailable (key parse failed)"
    return hashlib.sha256(public_pem).hexdigest()[:16]


def log_startup_diagnostics() -> None:
    """Non-secret credential fingerprints, logged once at preflight.

    Length/UUID/hash checks catch the classic secret-paste failures --
    truncated value, wrong secret in the slot, stale key file -- from the
    run log alone, without printing any secret value.
    """
    try:
        uuid.UUID(KALSHI_KEY_ID)
        key_id_uuid_valid = True
    except (ValueError, AttributeError, TypeError):
        key_id_uuid_valid = False
    logging.info(
        f"DIAG Kalshi key ID: length={len(KALSHI_KEY_ID)} "
        f"uuid_valid={key_id_uuid_valid}"
    )
    logging.info(
        "DIAG Kalshi private key: public_key_sha256[:16]="
        f"{_private_key_public_fingerprint(KALSHI_KEY_PATH)}"
    )
    logging.info(
        f"DIAG Odds API key: length={len(ODDS_API_KEY)} "
        f"sha256[:8]={hashlib.sha256(ODDS_API_KEY.encode()).hexdigest()[:8]}"
    )

# =====================================================================
# STATE & PERSISTENCE LAYER
# =====================================================================

# Set when a state file fails to load: save_*() then refuse to write, so a
# corrupt file can never be overwritten by an empty state in the same run.
_POSITIONS_CORRUPT = False
_LEDGER_CORRUPT = False


def _quarantine_corrupt(path: str, exc: Exception) -> str:
    """Move a corrupt state file aside (never delete it) and return its new path."""
    backup = f"{path}.corrupt-{int(time.time())}"
    try:
        os.replace(path, backup)
    except Exception:
        backup = path
    logging.critical(f"State corruption detected in {path}: {exc} (moved to {backup})")
    return backup


def load_positions() -> Dict[str, Any]:
    global _POSITIONS_CORRUPT
    if os.path.exists(POSITIONS_FILE):
        try:
            with open(POSITIONS_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            _quarantine_corrupt(POSITIONS_FILE, e)
            _POSITIONS_CORRUPT = True
    return {}

def save_positions(positions: Dict[str, Any]) -> None:
    if _POSITIONS_CORRUPT:
        logging.error("Refusing to save positions: local state failed to load, not overwriting it.")
        return
    try:
        with open(POSITIONS_FILE + ".tmp", "w") as f:
            json.dump(positions, f, indent=4)
        os.replace(POSITIONS_FILE + ".tmp", POSITIONS_FILE)
    except Exception as e:
        logging.error(f"Failed atomic disk save: {e}")

active_positions = load_positions()

# =====================================================================
# PAPER TRADING LEDGER (DRY_RUN outcome tracking)
# =====================================================================

def load_paper_ledger() -> Dict[str, Any]:
    global _LEDGER_CORRUPT
    if os.path.exists(PAPER_LEDGER_FILE):
        try:
            with open(PAPER_LEDGER_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            _quarantine_corrupt(PAPER_LEDGER_FILE, e)
            _LEDGER_CORRUPT = True
    return {"open": {}, "closed": [], "wins": 0, "losses": 0, "total_pnl": 0.0}

def save_paper_ledger(ledger: Dict[str, Any]) -> None:
    if _LEDGER_CORRUPT:
        logging.error("Refusing to save paper ledger: local state failed to load, not overwriting it.")
        return
    try:
        with open(PAPER_LEDGER_FILE + ".tmp", "w") as f:
            json.dump(ledger, f, indent=4)
        os.replace(PAPER_LEDGER_FILE + ".tmp", PAPER_LEDGER_FILE)
    except Exception as e:
        logging.error(f"Failed atomic disk save: {e}")

paper_ledger = load_paper_ledger()

def record_paper_entry(
    ticker: str, team: str, opponent: str, sport_key: str,
    price_cents: int, net_cost: float, true_prob: float, contracts: int,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Log a DRY_RUN entry that would have been taken, for later settlement.

    `extra` carries calibration/CLV fields (entry edge, spread, match key,
    consensus probability, kickoff time, ...). Closing-line value is filled
    in later from pre-kickoff Kalshi snapshots; if no snapshot was captured
    it stays null rather than being invented at settlement.
    """
    entry = {
        "team": team,
        "opponent": opponent,
        "league": sport_key,
        "price_cents": price_cents,
        "net_cost": net_cost,
        "true_prob": true_prob,
        "contracts": contracts,
        "opened_ts": time.time(),
        "closing_mid_cents": None,
        "clv_cents": None,
        "clv_pct": None,
    }
    if extra:
        entry.update(extra)
    paper_ledger["open"][ticker] = entry
    save_paper_ledger(paper_ledger)

def resolve_paper_trades() -> None:
    """
    Check every open paper trade's market for settlement. A market that has
    settled always buys YES in this bot's model, so result=="yes" is a win
    and result=="no" is a total loss of the paper stake — never a partial.
    """
    if not paper_ledger["open"]:
        return

    for ticker in list(paper_ledger["open"].keys()):
        entry = paper_ledger["open"][ticker]
        try:
            market = kalshi_get(f"/markets/{ticker}").get("market", {})
        except Exception as e:
            logging.warning(f"Paper trade settlement check failed for {ticker}: {e}")
            continue

        status = market.get("status")
        result = market.get("result")
        if status not in ("finalized", "settled") or result not in ("yes", "no"):
            continue

        contracts = entry["contracts"]
        net_cost = entry["net_cost"]
        won = result == "yes"
        pnl = contracts * (1.0 - net_cost) if won else -contracts * net_cost

        entry["result"] = result
        entry["won"] = won
        entry["pnl"] = pnl
        entry["closed_ts"] = time.time()
        # CLV from the last pre-kickoff snapshot (see snapshot_paper_clv).
        # A settled market's last_price is 0/100 settlement, not a closing
        # line, so it is deliberately NOT used here.
        closing_mid = entry.get("closing_mid_cents")
        if closing_mid is not None and entry.get("price_cents"):
            entry["clv_cents"] = closing_mid - entry["price_cents"]
            entry["clv_pct"] = closing_mid / entry["price_cents"] - 1.0
        else:
            entry.setdefault("closing_mid_cents", None)
            entry.setdefault("clv_cents", None)
            entry.setdefault("clv_pct", None)
        paper_ledger["closed"].append(entry)
        paper_ledger["wins"] += int(won)
        paper_ledger["losses"] += int(not won)
        paper_ledger["total_pnl"] += pnl
        del paper_ledger["open"][ticker]

        logging.info(
            f"PAPER SETTLED: {entry['team']} vs {entry['opponent']} ({ticker}) — "
            f"{'WIN' if won else 'LOSS'} | P&L: ${pnl:+.2f}"
        )

    save_paper_ledger(paper_ledger)

    total_closed = paper_ledger["wins"] + paper_ledger["losses"]
    if total_closed:
        win_rate = 100.0 * paper_ledger["wins"] / total_closed
        logging.info(
            f"PAPER LEDGER: {len(paper_ledger['open'])} open, {total_closed} settled | "
            f"{paper_ledger['wins']}W-{paper_ledger['losses']}L ({win_rate:.1f}%) | "
            f"Total hypothetical P&L: ${paper_ledger['total_pnl']:+.2f}"
        )
    elif paper_ledger["open"]:
        logging.info(f"PAPER LEDGER: {len(paper_ledger['open'])} open, none settled yet")

# =====================================================================
# ACCOUNT & DYNAMIC EXPOSURE CALCULATIONS
# =====================================================================

def get_live_bankroll() -> Optional[float]:
    """Live balance, or None if it cannot be fetched. Callers must not size
    trades off a guessed balance: a $500 fallback is indistinguishable from
    a real $500.00 balance and would silently mis-size every order."""
    try:
        data = kalshi_get("/portfolio/balance")
        if "balance_dollars" in data:
            return float(data["balance_dollars"])
        if "balance" in data:
            return float(data["balance"]) / 100.0
        raise ValueError("No balance field in response")
    except Exception as e:
        logging.error(f"Failed to fetch live balance: {e}")
        return None

def current_total_exposure() -> float:
    """
    Calculates total exposure by summing filled positions from disk state
    AND querying the exchange dynamically for resting/unfilled orders.
    Filters out already-tracked orders to prevent double-counting.

    In DRY_RUN, there are no real positions or resting orders, so exposure
    is computed against the paper ledger's open trades instead — otherwise
    every paper entry gets sized as if it were the only position ever
    taken, and MAX_TOTAL_EXPOSURE never actually gates anything.
    """
    if DRY_RUN:
        return sum(
            entry["contracts"] * entry["net_cost"]
            for entry in paper_ledger["open"].values()
        )

    # Positions adopted from the exchange have no local buy_price; they carry a
    # cost_basis taken from the exchange instead. Never assume either exists.
    total = 0.0
    for pos in active_positions.values():
        count = pos.get("count", 0) or 0
        if not count:
            continue
        buy_price = pos.get("buy_price")
        if buy_price is not None:
            total += (buy_price / 100.0) * count
        else:
            total += float(pos.get("cost_basis") or 0.0)

    # Collect all pending order IDs already tracked in active_positions
    tracked_order_ids = {
        pos.get("pending_order_id") for pos in active_positions.values()
        if pos.get("pending_order_id")
    }

    try:
        data = kalshi_get("/portfolio/orders", {"status": "resting", "limit": 200})
        for order in data.get("orders", []) or []:
            if order.get("client_order_id") in tracked_order_ids:
                continue
            if order.get("order_id") in tracked_order_ids:
                continue
            remaining = order.get("remaining_count") or 0
            price_cents = order.get("yes_price", 0)
            if remaining > 0 and price_cents > 0:
                total += (price_cents / 100.0) * remaining
    except Exception as e:
        logging.warning(f"Failed to fetch resting orders for exposure check: {e}")

    return total

# =====================================================================
# MATHEMATICAL & VALIDATION ENGINE
# =====================================================================

def _shin_devig(q: List[float]) -> Optional[List[float]]:
    """
    Shin's method: recover true probabilities from gross implied ones.

    Solves for the insider-trading proportion z in
        p_i = [sqrt(z^2 + 4(1-z) q_i^2 / B) - z] / (2(1-z)),  B = sum(q)
    by bisecting on z until sum(p_i) == 1. sum(p) decreases monotonically
    in z, so bisection is safe. Returns None if the book is degenerate.
    """
    B = sum(q)
    if B <= 1.0:
        return None  # no overround to remove; caller falls back

    def probs(z: float) -> List[float]:
        return [
            ((z * z + 4.0 * (1.0 - z) * x * x / B) ** 0.5 - z) / (2.0 * (1.0 - z))
            for x in q
        ]

    lo, hi = 0.0, 0.99
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if sum(probs(mid)) > 1.0:
            lo = mid
        else:
            hi = mid

    p = probs((lo + hi) / 2.0)
    total = sum(p)
    if total <= 0 or any(x <= 0 for x in p):
        return None
    return [x / total for x in p]  # normalise away residual solver error

def get_devigged_probs(outcomes: List[Dict[str, Any]]) -> Dict[str, float]:
    """
    Convert bookmaker decimal odds into true probabilities, removing the vig.

    Uses Shin's method rather than proportional (q_i / sum(q)) devigging.
    Proportional devigging assumes the margin is spread evenly in relative
    terms, which is empirically false: books load more margin onto longshots
    (the favourite-longshot bias). On a typical 3-way soccer book that makes
    proportional devigging overstate the longshot by ~1pp and understate the
    favourite by ~1.8pp, which skewed entries hard toward cheap underdogs
    (17 of the first 21 paper entries were priced under 20c).

    The first 16 settled paper trades are consistent with that ~1pp error
    being the dominant term in small edges: every entry whose computed edge
    was under 1.4% lost (0W-12L), while both entries above 3.9% won. In
    other words the sub-1pp "edges" were mostly devigging artefact, not
    signal. Shin models the bias explicitly and collapses to near-
    proportional on evenly-priced books, where there is no skew to correct.
    Caveat: 16 trades is a small sample and the winners were only two
    fixtures, so treat that split as directional, not established.
    """
    raw = {}
    for o in outcomes:
        price = o.get('price', 0)
        name = o.get('name')
        if not name or not isinstance(price, (int, float)) or price <= 0:
            continue
        raw[name] = 1.0 / price
    total_margin = sum(raw.values())
    if total_margin <= 0:
        return {}

    names = list(raw.keys())
    shin = _shin_devig([raw[n] for n in names])
    if shin is not None:
        return dict(zip(names, shin))
    return {name: val / total_margin for name, val in raw.items()}

def calculate_kelly_size(true_prob: float, fee_adjusted_cost: float, bankroll: float) -> int:
    c = fee_adjusted_cost
    if c >= 1.0 or c <= 0.0 or true_prob <= c:
        return 0

    b = (1.0 - c) / c
    q = 1.0 - true_prob
    f_kelly = ((b * true_prob) - q) / b

    if f_kelly <= 0.0:
        return 0

    adj_fraction = min(f_kelly * KELLY_FRACTION, MAX_RISK_PER_TRADE)
    max_capital = bankroll * adj_fraction
    contracts = int(max_capital / c)
    return max(0, contracts)

def calculate_kalshi_fee(price_cents: int) -> float:
    """
    Kalshi quadratic trading fee per contract, in dollars: 0.07 * P * (1 - P).
    """
    p = price_cents / 100.0
    return 0.07 * p * (1.0 - p)

def _fp(n: float) -> str:
    """Format a contract count as a Kalshi fixed-point string."""
    return f"{n:.2f}"

def _cents_to_dollars(cents: int) -> str:
    return f"{cents / 100.0:.2f}"

def _fp_to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0

def place_order(ticker: str, book_side: str, count: int, price_cents: int, client_id: str) -> Dict[str, Any]:
    """
    Create-order V2. book_side: 'bid' (buy YES) or 'ask' (sell YES) — see
    https://docs.kalshi.com/getting_started/order_direction. The legacy
    /portfolio/orders POST (action/side/yes_price, integer count) returns
    HTTP 410 as of this API version; only /portfolio/events/orders accepts
    new orders now.
    """
    return kalshi_post("/portfolio/events/orders", {
        "ticker": ticker,
        "client_order_id": client_id,
        "side": book_side,
        "count": _fp(count),
        "price": _cents_to_dollars(price_cents),
        "time_in_force": "good_till_canceled",
        "self_trade_prevention_type": "taker_at_cross",
    })

def get_order_status(order_id: str) -> Tuple[Optional[str], int]:
    """
    Return (status, cumulative_fill_count). status is one of the current
    OrderStatus values: resting, canceled, executed.
    """
    try:
        order = kalshi_get(f"/portfolio/orders/{order_id}").get("order")
        if not order:
            return None, 0
        return order.get("status"), _fp_to_int(order.get("fill_count_fp", 0))
    except Exception as e:
        logging.error(f"API communication failure checking {order_id}: {e}")
        return None, 0

def new_client_order_id() -> str:
    return f"ord_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"

# =====================================================================
# EXCHANGE INTERFACE & STRICT MARKET MATCHING
# =====================================================================

def fetch_league_markets(series_ticker: str) -> List[Dict[str, Any]]:
    """
    Fetch open markets for one league's match-winner series.
    Scanning every open market is useless here: the exchange lists thousands
    and any one series' contracts never appear inside a sane page budget.
    """
    all_markets: List[Dict[str, Any]] = []
    cursor = None
    seen_cursors: set = set()

    for _ in range(MAX_MARKET_PAGES):
        try:
            params: Dict[str, Any] = {
                "limit": 100,
                "status": "open",
                "series_ticker": series_ticker,
            }
            if cursor:
                params["cursor"] = cursor
            data = kalshi_get("/markets", params)
            all_markets.extend(data.get("markets", []) or [])

            cursor = data.get("cursor")
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        except Exception as e:
            logging.error(f"Pagination break while fetching {series_ticker} markets: {e}")
            break

    return all_markets

def fetch_all_league_markets() -> Dict[str, List[Dict[str, Any]]]:
    """Fetch open match-winner markets for every configured league."""
    markets_by_league: Dict[str, List[Dict[str, Any]]] = {}
    for sport_key, series_ticker in LEAGUE_MAP.items():
        markets = fetch_league_markets(series_ticker)
        markets_by_league[sport_key] = markets
        logging.info(f"Fetched {len(markets)} open {series_ticker} markets ({sport_key})")
    return markets_by_league

def find_matching_ticker(
    team_name: str,
    opponent_name: str,
    kalshi_markets: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Locate the YES-side match-winner contract for team_name in its fixture
    against opponent_name. Both teams must independently match so a club
    playing several fixtures in the same window cannot be matched to the
    wrong one.

    The opponent is confirmed against a SIBLING market's yes_sub_title
    (same event_ticker), not the title string: Kalshi's title text uses its
    own short display name for both clubs ("Arsenal vs Coventry Winner?"),
    which can be a strict subset mismatch against a fuller odds-api name
    like "Coventry City" (extra "City" token breaks a title-string subset
    check even though the club is right) — comparing against the sibling
    market's own yes_sub_title uses the same clean single-token comparison
    that already works for the primary team, instead of noisy title prose.
    """
    by_event: Dict[str, List[Dict[str, Any]]] = {}
    for m in kalshi_markets:
        by_event.setdefault(m.get("event_ticker"), []).append(m)

    matches = []

    for m in kalshi_markets:
        yes_sub = m.get("yes_sub_title") or ""

        if not yes_sub or yes_sub.strip().lower() == "tie":
            continue
        if not _teams_match(team_name, yes_sub):
            continue

        siblings = by_event.get(m.get("event_ticker"), [])
        opponent_confirmed = any(
            _teams_match(opponent_name, s.get("yes_sub_title") or "")
            for s in siblings
            if s is not m and (s.get("yes_sub_title") or "").strip().lower() != "tie"
        )
        if not opponent_confirmed:
            continue

        matches.append(m)

    return matches

def find_tie_ticker(
    home_team: str,
    away_team: str,
    kalshi_markets: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Locate the Tie/Draw contract for a fixture, confirmed the same way as
    find_matching_ticker: both the home and away side must independently
    match a sibling market in the same event so the right Tie leg is picked
    when several fixtures' markets are in the candidate list together.
    """
    by_event: Dict[str, List[Dict[str, Any]]] = {}
    for m in kalshi_markets:
        by_event.setdefault(m.get("event_ticker"), []).append(m)

    matches = []

    for m in kalshi_markets:
        if (m.get("yes_sub_title") or "").strip().lower() != "tie":
            continue

        siblings = [s for s in by_event.get(m.get("event_ticker"), []) if s is not m]
        home_confirmed = any(_teams_match(home_team, s.get("yes_sub_title") or "") for s in siblings)
        away_confirmed = any(_teams_match(away_team, s.get("yes_sub_title") or "") for s in siblings)
        if not (home_confirmed and away_confirmed):
            continue

        matches.append(m)

    return matches

def _price_to_cents(value: Any) -> Optional[int]:
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None

def parse_orderbook(ob_response: Any) -> Tuple[Optional[int], Optional[int]]:
    """
    Parse a Kalshi orderbook into (best_yes_ask, best_yes_bid) in cents.
    The API returns orderbook_fp with 'yes_dollars'/'no_dollars' as
    [price, size] string pairs, each side listing resting *bids*.
    Best YES bid  = highest yes-side price.
    Best YES ask  = 100 - highest no-side price.
    """
    if not isinstance(ob_response, dict):
        return None, None

    book = ob_response.get("orderbook_fp") or ob_response.get("orderbook") or {}
    yes_side = book.get("yes_dollars") or book.get("yes") or []
    no_side = book.get("no_dollars") or book.get("no") or []

    best_bid = None
    if yes_side:
        prices = [_price_to_cents(lvl[0]) for lvl in yes_side if _price_to_cents(lvl[0])]
        if prices:
            best_bid = max(prices)

    best_ask = None
    if no_side:
        prices = [_price_to_cents(lvl[0]) for lvl in no_side if _price_to_cents(lvl[0])]
        if prices:
            best_ask = 100 - max(prices)

    return best_ask, best_bid


def parse_orderbook_with_depth(ob_response: Any) -> Tuple[Optional[int], Optional[int], Optional[float], Optional[float]]:
    """(best_ask, best_bid, ask_depth, bid_depth) in cents/contracts.

    Ask depth is the resting NO-bid size at the best NO price (a NO bid at
    100-ask is the YES ask). Depth matters: a paper fill at the best ask is
    fiction if only 2 contracts rest there and Kelly wants 30.
    """
    best_ask, best_bid = parse_orderbook(ob_response)
    if not isinstance(ob_response, dict):
        return best_ask, best_bid, None, None
    book = ob_response.get("orderbook_fp") or ob_response.get("orderbook") or {}

    def depth_at(levels, target_cents):
        total = None
        for lvl in levels or []:
            try:
                if _price_to_cents(lvl[0]) == target_cents:
                    total = (total or 0.0) + float(lvl[1])
            except (TypeError, ValueError, IndexError):
                continue
        return total

    ask_depth = depth_at(book.get("no_dollars") or book.get("no"), 100 - best_ask) if best_ask else None
    bid_depth = depth_at(book.get("yes_dollars") or book.get("yes"), best_bid) if best_bid else None
    return best_ask, best_bid, ask_depth, bid_depth


def spread_rejection_reason(best_ask: int, best_bid: int) -> Optional[str]:
    """None if the spread is tradeable, else a human-readable reason."""
    spread = best_ask - best_bid
    if spread > MAX_SPREAD_CENTS:
        return f"spread {spread}c > {MAX_SPREAD_CENTS}c"
    max_relative = max(1.0, best_ask * MAX_SPREAD_FRACTION)
    if spread > max_relative:
        return (f"spread {spread}c > {MAX_SPREAD_FRACTION:.0%} of {best_ask}c ask "
                f"({max_relative:.1f}c)")
    return None


def shrunk_probability(true_prob: float, best_ask: int, best_bid: int) -> float:
    """Shrink the sharp probability toward the Kalshi midpoint.

    The midpoint is the exchange's own best estimate; the gap between it and
    Pinnacle is part signal, part estimation/mapping error. Keeping only
    PROBABILITY_SHRINKAGE of the gap for EV/Kelly is a calibration guard.
    """
    midpoint = (best_ask + best_bid) / 200.0
    return midpoint + PROBABILITY_SHRINKAGE * (true_prob - midpoint)


def edge_rejection_reason(raw_edge: float, ev: float) -> Optional[str]:
    """None if the edge is plausible and clears the EV gate, else a reason."""
    if raw_edge > MAX_EDGE:
        return (f"raw edge {raw_edge*100:.1f}pp > sanity cap {MAX_EDGE*100:.0f}pp "
                f"(likely stale odds or wrong market mapping)")
    if ev < MIN_EV_THRESHOLD:
        return f"EV {ev*100:.2f}% < {MIN_EV_THRESHOLD*100:.2f}%"
    return None


def _normalize_name_key(name: str) -> str:
    return " ".join(sorted(_normalize_tokens(name or "")))


def match_key_for(sport_key: str, home_team: str, away_team: str,
                  event_ticker: Optional[str] = None,
                  match_ts: Optional[float] = None) -> str:
    """Stable one-bet-per-match key. Kalshi event_ticker is preferred; the
    fallback normalizes league + both teams + kickoff day so the same
    fixture cannot be entered twice under different legs."""
    if event_ticker:
        return f"event:{event_ticker}"
    day = ""
    if match_ts:
        day = datetime.utcfromtimestamp(match_ts).strftime("%Y-%m-%d")
    teams = "|".join(sorted([_normalize_name_key(home_team), _normalize_name_key(away_team)]))
    return f"{sport_key}:{day}:{teams}"


def _entry_match_key(ticker: str, entry: Dict[str, Any]) -> Optional[str]:
    if entry.get("match_key"):
        return entry["match_key"]
    if entry.get("event_ticker"):
        return f"event:{entry['event_ticker']}"
    # Legacy live positions: Kalshi tickers are SERIES-EVENT-LEG, so dropping
    # the final leg segment recovers the event ticker.
    if ticker and "-" in ticker:
        return f"event:{ticker.rsplit('-', 1)[0]}"
    return None


def occupied_match_keys() -> set:
    """Match keys already bet on: live positions + open paper trades."""
    keys = set()
    for ticker, pos in active_positions.items():
        if pos.get("count", 0) or pos.get("pending_order_id"):
            key = _entry_match_key(ticker, pos)
            if key:
                keys.add(key)
    for ticker, entry in paper_ledger.get("open", {}).items():
        key = _entry_match_key(ticker, entry)
        if key:
            keys.add(key)
        else:
            # Legacy paper entries have team/opponent/league only.
            keys.add(match_key_for(entry.get("league", ""), entry.get("team", ""),
                                   entry.get("opponent", "")))
    return keys


def trailing_paper_losses() -> int:
    count = 0
    for entry in reversed(paper_ledger.get("closed", [])):
        if entry.get("won"):
            break
        count += 1
    return count


def snapshot_paper_clv() -> None:
    """Record the latest pre-kickoff Kalshi midpoint for open paper trades.

    This is the closing-line proxy: the last midpoint seen before kickoff.
    Snapshots after kickoff are ignored (in-play prices are not a closing
    line). Failures leave the previous snapshot untouched.
    """
    changed = False
    now_ts = time.time()
    for ticker, entry in paper_ledger.get("open", {}).items():
        match_ts = entry.get("match_ts")
        if match_ts and now_ts >= match_ts:
            continue
        try:
            best_ask, best_bid = parse_orderbook(kalshi_get(f"/markets/{ticker}/orderbook"))
        except Exception as e:
            logging.warning(f"CLV snapshot failed for {ticker}: {e}")
            continue
        if best_ask and best_bid:
            entry["closing_mid_cents"] = (best_ask + best_bid) / 2.0
            entry["closing_snapshot_ts"] = now_ts
            changed = True
    if changed:
        save_paper_ledger(paper_ledger)

def fetch_exchange_positions() -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Return {ticker: {"count": int, "cost_basis": float}} for every open
    position the exchange reports, or None if the exchange could not be
    reached. None is NOT the same as "no positions": callers must skip any
    purge when it is returned, or one Kalshi outage wipes local tracking.
    """
    result: Dict[str, Dict[str, Any]] = {}
    try:
        data = kalshi_get("/portfolio/positions", {"limit": 200})
        for mp in data.get("market_positions", []) or []:
            ticker = mp.get("ticker")
            try:
                qty = int(float(mp.get("position_fp", mp.get("position", 0))))
            except (TypeError, ValueError):
                qty = 0
            try:
                basis = float(mp.get("market_exposure_dollars") or 0.0)
            except (TypeError, ValueError):
                basis = 0.0
            if ticker and qty != 0:
                result[ticker] = {"count": qty, "cost_basis": basis}
    except Exception as e:
        logging.error(f"Failed to fetch exchange positions: {e}")
        return None
    return result


def reconcile_with_exchange() -> None:
    """
    Make local state agree with the exchange. The exchange is the source of
    truth: a crash between placing an order and saving state would otherwise
    leave a real position that no stop-loss ever looks at.
    """
    exchange = fetch_exchange_positions()
    if exchange is None:
        # Exchange unreachable: do NOT purge anything. Purging here used to
        # treat an outage exactly like "every position settled".
        logging.warning("Reconcile skipped: exchange positions unavailable, keeping local state.")
        return
    if not exchange and not active_positions:
        return

    for ticker, info in exchange.items():
        qty = info["count"]
        pos = active_positions.get(ticker)
        if pos is None:
            logging.warning(
                f"ORPHAN ADOPTED: {ticker} holds {qty} contracts (${info['cost_basis']:.2f}) "
                f"on the exchange but was missing from local state. Now tracked."
            )
            active_positions[ticker] = {
                "buy_price": None,
                "cost_basis": info["cost_basis"],
                "count": qty,
                "team": team_from_ticker(ticker),
                "league": league_from_ticker(ticker),
                "entry_true_prob": None,
                "pending_order_id": None,
                "pending_side": None,
            }
        else:
            pos.setdefault("cost_basis", info["cost_basis"])
            if pos.get("count", 0) != qty:
                logging.warning(
                    f"COUNT DRIFT: {ticker} local={pos.get('count')} exchange={qty}. "
                    f"Trusting the exchange."
                )
                pos["count"] = qty

    # Anything we think we hold but the exchange does not: it settled or closed.
    for ticker in list(active_positions.keys()):
        if ticker in exchange:
            continue
        pos = active_positions[ticker]
        if pos.get("pending_order_id"):
            continue  # a resting order legitimately has no position yet
        logging.info(f"POSITION CLOSED/SETTLED on exchange, purging local state: {ticker}")
        del active_positions[ticker]

    save_positions(active_positions)


def league_from_ticker(ticker: str) -> Optional[str]:
    """Recover the odds-api sport key for an orphaned position from its ticker prefix."""
    for series_ticker, sport_key in SERIES_TO_SPORT.items():
        if ticker.startswith(series_ticker + "-"):
            return sport_key
    return None

def team_from_ticker(ticker: str) -> Optional[str]:
    """
    Best-effort team name for a position adopted from the exchange. There's
    no odds-api fixture context for an orphan, so this is Kalshi's own display
    name verbatim — it won't necessarily key-match sharp_probabilities, in
    which case the stop-loss engine correctly falls back to holding to
    settlement rather than trading blind.
    """
    try:
        market = kalshi_get(f"/markets/{ticker}").get("market", {})
        yes_sub = (market.get("yes_sub_title") or "").strip()
        return yes_sub or None
    except Exception:
        return None


def cancel_order(order_id: str) -> bool:
    """Cancel-order V2. The legacy DELETE /portfolio/orders/{id} also 410s now."""
    try:
        path = f"{API_PATH_PREFIX}/portfolio/events/orders/{order_id}"
        headers = _signer.create_auth_headers("DELETE", path)
        resp = requests.delete(f"{API_BASE}/portfolio/events/orders/{order_id}", headers=headers, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text}")
        return True
    except Exception as e:
        logging.error(f"Failed to cancel order {order_id}: {e}")
        return False


def resolve_pending_order(ticker: str) -> None:
    pos = active_positions.get(ticker)
    if not pos or not pos.get("pending_order_id"):
        return

    status, cumulative_filled = get_order_status(pos["pending_order_id"])
    pending_side = pos.get("pending_side", "buy")

    # fill_count_fp is the ORDER's cumulative fill since it was placed, not a
    # per-check delta. The initial partial fill (from the create response) is
    # already folded into pos["count"], so only the fill count *since then*
    # should move it again — otherwise a second partial fill double-applies.
    already_applied = pos.get("_pending_filled_applied", 0)
    delta = max(0, cumulative_filled - already_applied)

    if delta:
        if pending_side == "buy":
            pos["count"] = pos.get("count", 0) + delta
            logging.info(f"Buy fill update on {ticker}: +{delta} -> {pos['count']}")
        elif pending_side == "sell":
            pos["count"] = max(0, pos.get("count", 0) - delta)
            logging.info(f"Sell fill update on {ticker}: -{delta} -> {pos['count']}")
        pos["_pending_filled_applied"] = cumulative_filled

    if status in ("executed", "canceled"):
        pos["pending_order_id"] = None
        pos.pop("pending_side", None)
        pos.pop("_order_placed_ts", None)
        pos.pop("_pending_filled_applied", None)
        if pos.get("count", 0) == 0:
            logging.info(f"Purging fully exited position for {ticker}")
            del active_positions[ticker]
    elif status == "resting":
        # A limit order left resting at a stale price keeps reserving capital
        # while the market moves away from it. Pull it and re-evaluate later.
        placed_ts = pos.get("_order_placed_ts")
        if placed_ts and (time.time() - placed_ts) > MAX_ORDER_AGE_SECONDS:
            age = int(time.time() - placed_ts)
            logging.info(f"Cancelling stale resting order on {ticker} (age {age}s)")
            if cancel_order(pos["pending_order_id"]):
                pos["pending_order_id"] = None
                pos.pop("pending_side", None)
                pos.pop("_order_placed_ts", None)
                if pos.get("count", 0) == 0:
                    del active_positions[ticker]
    elif status is None:
        # API returned error — order may not exist on exchange (ghost)
        ghost_checks = pos.get("_ghost_checks", 0) + 1
        pos["_ghost_checks"] = ghost_checks
        if ghost_checks >= 3:
            logging.warning(f"Purging ghost pending order for {ticker} after {ghost_checks} failed lookups")
            pos["pending_order_id"] = None
            pos.pop("pending_side", None)
            pos.pop("_ghost_checks", None)
            pos.pop("_pending_filled_applied", None)
            if pos.get("count", 0) == 0:
                del active_positions[ticker]

    save_positions(active_positions)

# =====================================================================
# MAIN EXECUTION ENGINE
# =====================================================================

def _parse_odds_ts(value: str) -> Optional[float]:
    """Parse an odds-api timestamp (ISO-8601, with or without fractional
    seconds / Z suffix) to epoch seconds; None if unparseable."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        pass
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, TypeError):
        return None


def _pinnacle_bookmaker(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Pinnacle bookmaker entry for an event, or None. Never assume
    bookmakers[0] is Pinnacle: the API order is not part of the contract."""
    for book in event.get("bookmakers") or []:
        if str(book.get("key", "")).lower() == "pinnacle":
            return book
    return None


def _pinnacle_h2h_outcomes(event: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Pinnacle h2h (match-winner) outcomes for an event, or None if the
    bookmaker or the h2h market is missing. Devigging any other market
    would silently price the wrong thing."""
    book = _pinnacle_bookmaker(event)
    if book is None:
        return None
    for market in book.get("markets") or []:
        if str(market.get("key", "")).lower() == "h2h":
            return market.get("outcomes")
    return None


def _bookmaker_h2h_outcomes(book: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    for market in book.get("markets") or []:
        if str(market.get("key", "")).lower() == "h2h":
            return market.get("outcomes")
    return None


def consensus_probabilities(event: Dict[str, Any]) -> Dict[str, Tuple[float, int]]:
    """Median devigged probability per outcome across all books in the event.

    Returns {outcome_name: (median_prob, book_count)}. The median (not mean)
    is robust to one stale soft book. This is a sanity check on Pinnacle,
    not a replacement for it: sharp-book consensus beats market average in
    the literature, so Pinnacle stays the pricing source and consensus only
    vetoes implausible divergence.
    """
    per_outcome: Dict[str, List[float]] = {}
    for book in event.get("bookmakers") or []:
        outcomes = _bookmaker_h2h_outcomes(book)
        if not outcomes:
            continue
        probs = get_devigged_probs(outcomes)
        for name, prob in probs.items():
            per_outcome.setdefault(name, []).append(prob)
    result = {}
    for name, values in per_outcome.items():
        if len(values) < MIN_CONSENSUS_BOOKS:
            continue
        ordered = sorted(values)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
        result[name] = (median, len(values))
    return result


def fetch_league_odds(sport_key: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[int]]:
    """Fetch EU-book odds for one league. Returns (events, requests_remaining)."""
    res = requests.get(
        f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/",
        params={"apiKey": ODDS_API_KEY, "regions": "eu", "markets": "h2h"},  # 1 region x 1 market = 1 credit; all EU books included for consensus check
        timeout=10,
    )
    try:
        res.raise_for_status()
    except requests.HTTPError as e:
        raise RuntimeError(
            f"Odds odds request for {sport_key} failed: {odds_http_error_summary(e)}"
        ) from None
    remaining = res.headers.get("x-requests-remaining")
    return res.json(), (int(float(remaining)) if remaining is not None else None)



# =====================================================================
# CYCLE SUMMARY (why a cycle did/did not trade, without log spam)
# =====================================================================
# Run #217 (Dec 2026) scanned 201 open markets, logged zero candidate or
# skip lines, then slept 18h: every event had been dropped by a silent
# pre-candidate filter (kickoff window / Pinnacle presence / odds age), so
# the log could not distinguish "no value" from "never evaluated". The
# counters below record every filter reason once per cycle (aggregate and
# per league) and are logged as one summary block at the end of the cycle.

def new_cycle_summary() -> Dict[str, Any]:
    return {
        "events_seen": 0,
        "events_evaluated": 0,
        "candidates_seen": 0,
        "candidates_evaluated": 0,
        "trades_placed": 0,
        "nearest_future_kickoff_hours": None,
        "max_stale_odds_age_seconds": None,
        "reasons": {},
        "by_league": {},
    }


def cycle_bump(summary: Dict[str, Any], reason: str,
               sport_key: Optional[str] = None, amount: int = 1) -> None:
    summary["reasons"][reason] = summary["reasons"].get(reason, 0) + amount
    if sport_key:
        league = summary["by_league"].setdefault(sport_key, {})
        league[reason] = league.get(reason, 0) + amount


def max_odds_age_seconds(seconds_to_kickoff: float) -> int:
    """Stale-odds limit scaled by time to kickoff.

    Near kickoff (<=6h) the strict base limit applies: team news/lineups
    move sharp prices quickly and an old quote is dangerous. Further out,
    an unchanged Pinnacle price legitimately keeps an old last_update for
    hours, so the limit relaxes (<=24h: 2h, >24h: 12h) instead of
    filtering the whole slate. MAX_ODDS_AGE_SECONDS overrides the base
    tier; the farther tiers never go below it.
    """
    base = MAX_ODDS_AGE_SECONDS
    if seconds_to_kickoff <= 6 * 3600:
        return base
    if seconds_to_kickoff <= 24 * 3600:
        return max(base, 2 * 3600)
    return max(base, 12 * 3600)


def format_cycle_summary(summary: Dict[str, Any]) -> str:
    reasons = summary.get("reasons", {})
    reason_text = ", ".join(
        f"{reason}={reasons[reason]}" for reason in sorted(reasons)
    ) or "none"
    nearest = summary.get("nearest_future_kickoff_hours")
    nearest_text = f"{nearest:.1f}h" if nearest is not None else "none"
    max_stale = summary.get("max_stale_odds_age_seconds")
    stale_text = f"{max_stale / 3600:.1f}h" if max_stale is not None else "none"
    lines = [
        "CYCLE SUMMARY: "
        f"events_seen={summary.get('events_seen', 0)} "
        f"events_evaluated={summary.get('events_evaluated', 0)} "
        f"candidates_seen={summary.get('candidates_seen', 0)} "
        f"candidates_evaluated={summary.get('candidates_evaluated', 0)} "
        f"trades_placed={summary.get('trades_placed', 0)} "
        f"nearest_future_kickoff={nearest_text} "
        f"max_stale_odds_age={stale_text}",
        f"CYCLE SUMMARY reasons: {reason_text}",
    ]
    for sport_key in sorted(summary.get("by_league", {})):
        league_reasons = summary["by_league"][sport_key]
        if league_reasons:
            lines.append(
                f"CYCLE SUMMARY {sport_key}: " + ", ".join(
                    f"{reason}={league_reasons[reason]}"
                    for reason in sorted(league_reasons)
                )
            )
    return "\n".join(lines)


def log_cycle_summary(summary: Dict[str, Any]) -> None:
    for line in format_cycle_summary(summary).splitlines():
        logging.info(line)


def run_trading_engine() -> None:
    global active_positions

    if DRY_RUN:
        # Paper trades are hypothetical, so they shouldn't be sized off
        # whatever the real account happens to hold right now (e.g. $0.99
        # after an unrelated manual trade) — that would just make every
        # Kelly size round down to 0 and the paper ledger would never
        # collect a single entry. Size against a fixed notional bankroll
        # instead, as if the account were actually funded.
        bankroll = FALLBACK_BANKROLL
    else:
        bankroll = get_live_bankroll()
        if bankroll is None:
            logging.error("Live balance unavailable — aborting cycle, no orders placed.")
            return
    committed_this_cycle = 0.0
    summary = new_cycle_summary()

    # 1. Fetch Sharp Odds for every configured league, stopping early if quota runs low.
    events_by_league: Dict[str, List[Dict[str, Any]]] = {}
    for sport_key in LEAGUE_MAP:
        try:
            events, remaining = fetch_league_odds(sport_key)
            events_by_league[sport_key] = events or []
            if remaining is not None:
                if remaining < MIN_ODDS_QUOTA:
                    logging.critical(
                        f"ODDS QUOTA EXHAUSTED: {remaining} requests left after {sport_key}. "
                        f"Skipping remaining leagues this cycle."
                    )
                    cycle_bump(summary, "odds_quota_exhausted", sport_key)
                    break
                if remaining < MIN_ODDS_QUOTA * 5:
                    logging.warning(f"Odds quota low: {remaining} requests remaining.")
        except Exception as e:
            logging.error(f"Sharp odds API unreachable for {sport_key}: {e}")
            cycle_bump(summary, "odds_fetch_error", sport_key)
            continue

    if not events_by_league:
        logging.error("No odds data fetched for any league this cycle.")
        log_cycle_summary(summary)
        return

    # 2. Synchronize Kalshi Market State, one series per league
    markets_by_league = fetch_all_league_markets()
    if not any(markets_by_league.values()):
        logging.error("No open markets found in any configured league.")
        cycle_bump(summary, "no_kalshi_markets_any_league")
        log_cycle_summary(summary)
        return

    # 3. Reconcile resting/pending orders, then sync against the exchange
    for ticker in list(active_positions.keys()):
        resolve_pending_order(ticker)
    reconcile_with_exchange()
    snapshot_paper_clv()
    resolve_paper_trades()
    # One bet per match, across live positions, open paper trades, and new
    # selections this cycle. Correlation caps limit slate stacking.
    taken_match_keys = occupied_match_keys()
    new_bets_this_cycle = 0
    new_bets_by_league: Dict[str, int] = {}

    # Keyed by (sport_key, team_name), not team_name alone: a flat team-name
    # key would silently collide if two tracked leagues ever share a club
    # name, and the stop-loss engine would then read the wrong league's
    # probability for a position without any error or warning.
    sharp_probabilities: Dict[Tuple[str, str], float] = {}

    # --- STEP 1: GLOBAL DATA INGESTION (DECOUPLED FROM ENTRY LOCKOUTS) ---
    for sport_key, events in events_by_league.items():
        for event in events:
            pinnacle_outcomes = _pinnacle_h2h_outcomes(event)
            if pinnacle_outcomes is None:
                continue
            devigged_probs = get_devigged_probs(pinnacle_outcomes)
            if not devigged_probs:
                continue
            for team_name, prob in devigged_probs.items():
                sharp_probabilities[(sport_key, team_name)] = prob

    # --- STEP 2: ALPHA ENTRY ENGINE ---
    for sport_key, events in events_by_league.items():
        kalshi_markets = markets_by_league.get(sport_key, [])
        summary["events_seen"] += len(events)
        if not kalshi_markets:
            if events:
                cycle_bump(summary, "no_kalshi_markets_for_league", sport_key)
                cycle_bump(summary, "events_skipped_no_kalshi_markets",
                           sport_key, amount=len(events))
            continue

        for event in events:
            commence_time = event.get("commence_time")
            now_ts = time.time()

            match_ts = None
            if commence_time:
                try:
                    match_ts = calendar.timegm(time.strptime(commence_time, "%Y-%m-%dT%H:%M:%SZ"))
                except Exception:
                    cycle_bump(summary, "bad_kickoff_time", sport_key)
                    continue

            # Entry timing window: no live/near-kickoff entries, and nothing
            # so far out that the price is mostly noise about team news that
            # has not happened yet. Unknown kickoff = cannot verify = skip.
            if not match_ts:
                cycle_bump(summary, "unknown_kickoff", sport_key)
                continue
            seconds_to_kickoff = match_ts - now_ts
            if seconds_to_kickoff > 0:
                hours = seconds_to_kickoff / 3600.0
                nearest = summary["nearest_future_kickoff_hours"]
                if nearest is None or hours < nearest:
                    summary["nearest_future_kickoff_hours"] = hours
            if seconds_to_kickoff <= PRE_MATCH_LOCKOUT_SECONDS:
                cycle_bump(summary, "kickoff_too_soon_or_past", sport_key)
                continue
            if seconds_to_kickoff > MAX_HOURS_TO_KICKOFF * 3600:
                cycle_bump(summary, "kickoff_too_far", sport_key)
                continue

            pinnacle_book = _pinnacle_bookmaker(event)
            if pinnacle_book is None:
                cycle_bump(summary, "missing_pinnacle_book", sport_key)
                continue
            last_update = pinnacle_book.get('last_update')
            if not last_update:
                cycle_bump(summary, "missing_odds_timestamp", sport_key)
            if last_update:
                # A bad timestamp used to kill the whole cycle (ValueError
                # was not caught here): unparseable now means "skip this
                # event", never "abort the engine and its stop-losses".
                update_ts = _parse_odds_ts(last_update)
                if update_ts is None:
                    cycle_bump(summary, "bad_odds_timestamp", sport_key)
                    continue
                odds_age = now_ts - update_ts
                if odds_age > max_odds_age_seconds(seconds_to_kickoff):
                    cycle_bump(summary, "stale_odds", sport_key)
                    max_stale = summary["max_stale_odds_age_seconds"]
                    if max_stale is None or odds_age > max_stale:
                        summary["max_stale_odds_age_seconds"] = odds_age
                    continue
            pinnacle_outcomes = _pinnacle_h2h_outcomes(event)
            if pinnacle_outcomes is None:
                cycle_bump(summary, "missing_pinnacle_outcomes", sport_key)
                continue
            devigged_probs = get_devigged_probs(pinnacle_outcomes)
            if not devigged_probs:
                cycle_bump(summary, "devig_failed", sport_key)
                continue
            summary["events_evaluated"] += 1

            home_team = event.get("home_team", "")
            away_team = event.get("away_team", "")
            consensus = consensus_probabilities(event)

            # One candidate per tradeable leg of this fixture: both teams to
            # win, plus the Draw if Pinnacle quoted one (it always does for
            # soccer 3-way markets). Everything below this point is generic
            # over (search_name, opponent, true_prob, matches) — a Draw
            # candidate runs through the exact same EV/Kelly/exposure/order
            # pipeline as a team-win candidate, just matched against Kalshi's
            # Tie contract instead of a team contract.
            candidates: List[Tuple[str, str, float, List[Dict[str, Any]]]] = []
            for team_name, true_prob in devigged_probs.items():
                if team_name in (home_team, away_team):
                    opponent = away_team if team_name == home_team else home_team
                    matches = find_matching_ticker(team_name, opponent, kalshi_markets)
                    candidates.append((team_name, opponent, true_prob, matches))
                elif team_name.strip().lower() == "draw" and DRAW_BETS_ENABLED:
                    matches = find_tie_ticker(home_team, away_team, kalshi_markets)
                    candidates.append(("Draw", f"{home_team} vs {away_team}", true_prob, matches))

            summary["candidates_seen"] += len(candidates)
            for search_name, opponent, true_prob, matches in candidates:
                if not matches:
                    cycle_bump(summary, "no_kalshi_match", sport_key)
                    logging.info(f"No Kalshi market matched {search_name} vs {opponent} ({sport_key})")
                for m in matches:
                    ticker = m.get('ticker', '')
                    if ticker in active_positions:
                        cycle_bump(summary, "already_have_position", sport_key)
                        continue
                    if DRY_RUN and ticker in paper_ledger["open"]:
                        cycle_bump(summary, "already_open_paper_trade", sport_key)
                        continue
                    summary["candidates_evaluated"] += 1
                    if new_bets_this_cycle >= MAX_NEW_BETS_PER_CYCLE:
                        cycle_bump(summary, "cycle_bet_cap", sport_key)
                        logging.info("SKIP cycle: max new bets per cycle reached")
                        continue
                    if new_bets_by_league.get(sport_key, 0) >= MAX_NEW_BETS_PER_LEAGUE_PER_CYCLE:
                        cycle_bump(summary, "league_bet_cap", sport_key)
                        logging.info(f"SKIP {ticker}: league correlation cap for {sport_key}")
                        continue
                    match_key = match_key_for(
                        sport_key, home_team, away_team,
                        event_ticker=m.get("event_ticker"), match_ts=match_ts,
                    )
                    if match_key in taken_match_keys:
                        cycle_bump(summary, "match_already_taken", sport_key)
                        logging.info(f"SKIP {ticker}: already have a bet on this match ({match_key})")
                        continue

                    try:
                        ob = kalshi_get(f"/markets/{ticker}/orderbook")
                        best_ask, best_bid, ask_depth, _bid_depth = parse_orderbook_with_depth(ob)
                    except Exception as e:
                        cycle_bump(summary, "orderbook_error", sport_key)
                        logging.warning(f"Orderbook read failed for {ticker}: {e}")
                        continue

                    if not best_ask or not best_bid:
                        cycle_bump(summary, "empty_book", sport_key)
                        logging.info(f"SKIP {ticker}: empty book (ask={best_ask}, bid={best_bid})")
                        continue

                    spread_reason = spread_rejection_reason(best_ask, best_bid)
                    if spread_reason:
                        cycle_bump(summary, "spread_too_wide", sport_key)
                        logging.info(f"SKIP {ticker}: {spread_reason}")
                        continue

                    if best_ask < MIN_PRICE_CENTS:
                        cycle_bump(summary, "price_below_floor", sport_key)
                        logging.info(
                            f"SKIP {ticker}: ask {best_ask}c < {MIN_PRICE_CENTS}c floor "
                            f"(sub-20c entries: 2W-19L in the paper ledger)"
                        )
                        continue

                    # Consensus veto: Pinnacle far from the median EU book is
                    # a stale/mapping red flag, not an opportunity.
                    consensus_prob, consensus_books = consensus.get(search_name, (None, 0))
                    if consensus_prob is not None and abs(true_prob - consensus_prob) > MAX_CONSENSUS_DIVERGENCE:
                        cycle_bump(summary, "consensus_divergence", sport_key)
                        logging.info(
                            f"SKIP {ticker}: Pinnacle {true_prob*100:.1f}% diverges from "
                            f"consensus median {consensus_prob*100:.1f}% "
                            f"({consensus_books} books) by >{MAX_CONSENSUS_DIVERGENCE*100:.0f}pp"
                        )
                        continue

                    kalshi_prob = best_ask / 100.0
                    fee = calculate_kalshi_fee(best_ask)
                    net_cost = kalshi_prob + fee
                    raw_edge = true_prob - net_cost
                    adjusted_prob = shrunk_probability(true_prob, best_ask, best_bid)
                    ev = adjusted_prob - net_cost

                    edge_reason = edge_rejection_reason(raw_edge, ev)
                    if edge_reason:
                        cycle_bump(summary, "edge_or_ev_rejected", sport_key)
                        logging.info(
                            f"SKIP {ticker}: {edge_reason} "
                            f"(ask {best_ask}c, sharp {true_prob*100:.1f}%, "
                            f"adjusted {adjusted_prob*100:.1f}%)"
                        )
                        continue

                    effective_bankroll = bankroll - committed_this_cycle
                    contracts = calculate_kelly_size(adjusted_prob, net_cost, effective_bankroll)
                    # Depth cap: never assume more fill than rests at the ask.
                    if ask_depth is not None and contracts > int(ask_depth):
                        logging.info(
                            f"DEPTH CAP {ticker}: Kelly {contracts} > ask depth "
                            f"{ask_depth:.0f}; sizing to depth"
                        )
                        contracts = int(ask_depth)
                    if contracts <= 0:
                        cycle_bump(summary, "kelly_size_zero", sport_key)
                        logging.info(f"SKIP {ticker}: Kelly/depth size resolved to 0 contracts")
                        continue

                    # Exposure gate: use actual trade cost, not fixed percentage
                    actual_trade_cost = contracts * net_cost
                    exposure = current_total_exposure()
                    if exposure + actual_trade_cost > bankroll * MAX_TOTAL_EXPOSURE:
                        cycle_bump(summary, "exposure_cap", sport_key)
                        logging.info(
                            f"EXPOSURE GATE: {ticker} blocked. "
                            f"Would add ${actual_trade_cost:.2f} to ${exposure:.2f} "
                            f"(cap: ${bankroll * MAX_TOTAL_EXPOSURE:.2f})"
                        )
                        continue

                    logging.info(
                        f"ALPHA ENTRY: {ticker} | Price: {best_ask}c | "
                        f"EV: {ev*100:.2f}% | RawEdge: {raw_edge*100:.2f}pp | Size: {contracts} | "
                        f"TrueProb: {true_prob*100:.1f}% | AdjustedProb: {adjusted_prob*100:.1f}% | "
                        f"Spread: {best_ask - best_bid}c | AskDepth: {ask_depth} | "
                        f"NetCost: {net_cost*100:.1f}c"
                    )
                    entry_extra = {
                        "match_key": match_key,
                        "event_ticker": m.get("event_ticker"),
                        "match_ts": match_ts,
                        "entry_edge": ev,
                        "raw_edge": raw_edge,
                        "adjusted_prob": adjusted_prob,
                        "spread_cents": best_ask - best_bid,
                        "best_bid_cents": best_bid,
                        "ask_depth": ask_depth,
                        "consensus_prob": consensus_prob,
                        "consensus_books": consensus_books,
                        "hours_to_kickoff": seconds_to_kickoff / 3600.0,
                    }
                    if DRY_RUN:
                        logging.info(f"[DRY RUN] Would buy {contracts} {ticker} @ {best_ask}c")
                        # The pre-loop skip above guarantees this ticker has no
                        # open paper trade yet, so this is always a genuinely
                        # new entry — commit its cost so the NEXT candidate's
                        # Kelly sizing sees a smaller effective bankroll,
                        # instead of every trade this cycle being sized as if
                        # it were the only one taken.
                        record_paper_entry(
                            ticker, search_name, opponent, sport_key,
                            best_ask, net_cost, true_prob, contracts,
                            extra=entry_extra,
                        )
                        committed_this_cycle += contracts * net_cost
                        taken_match_keys.add(match_key)
                        new_bets_this_cycle += 1
                        new_bets_by_league[sport_key] = new_bets_by_league.get(sport_key, 0) + 1
                        continue

                    client_id = new_client_order_id()

                    try:
                        resp = place_order(ticker, "bid", contracts, best_ask, client_id)
                        order_id = resp.get("order_id")
                        if not order_id:
                            raise ValueError(f"No order_id in response: {resp}")
                    except Exception as e:
                        # Order was NEVER accepted by exchange — do NOT create a position entry
                        cycle_bump(summary, "order_failed", sport_key)
                        logging.critical(f"create_order call failed for {ticker} (client_id={client_id}): {e}")
                        continue

                    # The create-order response already reports the immediate fill,
                    # so there's no need to sleep and poll separately for this part.
                    filled = _fp_to_int(resp.get("fill_count", 0))
                    order_remaining = _fp_to_int(resp.get("remaining_count", 0))
                    placed_ts = time.time()
                    logging.info(
                        f"ORDER ACCEPTED: {ticker} order_id={order_id} "
                        f"filled={filled} remaining={order_remaining}"
                    )

                    if filled > 0:
                        partial = order_remaining > 0
                        active_positions[ticker] = {
                            "buy_price": best_ask,
                            "count": filled,
                            "team": search_name,
                            "league": sport_key,
                            "entry_true_prob": true_prob,
                            "adjusted_prob": adjusted_prob,
                            "entry_edge": ev,
                            "match_key": match_key,
                            "event_ticker": m.get("event_ticker"),
                            "match_ts": match_ts,
                            "pending_order_id": order_id if partial else None,
                            "pending_side": "buy" if partial else None,
                            "_order_placed_ts": placed_ts if partial else None,
                            "_pending_filled_applied": filled if partial else None,
                        }
                        committed_this_cycle += filled * net_cost
                        taken_match_keys.add(match_key)
                        new_bets_this_cycle += 1
                        new_bets_by_league[sport_key] = new_bets_by_league.get(sport_key, 0) + 1
                        logging.info(f"FILLED: {ticker} {filled}/{contracts} @ {best_ask}c")
                        save_positions(active_positions)
                    elif order_remaining > 0:
                        active_positions[ticker] = {
                            "buy_price": best_ask,
                            "count": 0,
                            "team": search_name,
                            "league": sport_key,
                            "entry_true_prob": true_prob,
                            "adjusted_prob": adjusted_prob,
                            "entry_edge": ev,
                            "match_key": match_key,
                            "event_ticker": m.get("event_ticker"),
                            "match_ts": match_ts,
                            "pending_order_id": order_id,
                            "pending_side": "buy",
                            "_order_placed_ts": placed_ts,
                            "_pending_filled_applied": 0,
                        }
                        taken_match_keys.add(match_key)
                        new_bets_this_cycle += 1
                        new_bets_by_league[sport_key] = new_bets_by_league.get(sport_key, 0) + 1
                        logging.info(f"RESTING: {ticker} order {order_id} awaiting fill")
                        save_positions(active_positions)
                    else:
                        cycle_bump(summary, "order_dead", sport_key)
                        logging.warning(f"ORDER DEAD: {ticker} order {order_id} — 0 filled, 0 resting.")

    summary["trades_placed"] = new_bets_this_cycle
    log_cycle_summary(summary)

    # --- STEP 3: DEFENSIVE LIQUIDATION & STOP-LOSS ENGINE ---
    check_stop_losses(sharp_probabilities)

def check_stop_losses(sharp_probabilities: Optional[Dict[Tuple[str, str], float]] = None) -> None:
    """Stop-loss / defensive liquidation pass.

    With sharp_probabilities (full cycle) the trigger probability is the
    devigged Pinnacle price. Without it (Kalshi-only risk checks between
    cycles, zero odds-api quota) the trigger is the Kalshi midpoint, and
    only before kickoff: in-play binary prices swing with the score and
    panic-selling them locks in losses the settlement might not.
    """
    for ticker in list(active_positions.keys()):
        pos_data = active_positions[ticker]
        if pos_data.get("count", 0) == 0:
            continue

        # Guard: don't re-trigger stop-loss if a sell order is already pending
        if pos_data.get("pending_order_id") and pos_data.get("pending_side") == "sell":
            logging.info(f"Stop-loss sell already pending for {ticker}, skipping re-trigger")
            continue

        team_name = pos_data.get("team")
        current_prob = None
        prob_source = "pinnacle"
        fetched_book = None
        if sharp_probabilities:
            current_prob = sharp_probabilities.get((pos_data.get("league"), team_name))
        if current_prob is None:
            # Kalshi-only mode (or sharp feed dropped the fixture): use the
            # exchange midpoint, but only pre-kickoff. A pre-match odds feed
            # drops fixtures once they kick off, so missing sharp data is the
            # NORMAL end-state of every position, not an emergency.
            match_ts = pos_data.get("match_ts")
            if match_ts and time.time() >= match_ts:
                logging.info(
                    f"HOLD TO SETTLEMENT: {ticker} — match in play, "
                    f"holding {pos_data.get('count', 0)} contracts."
                )
                continue
            try:
                fetched_book = parse_orderbook(kalshi_get(f"/markets/{ticker}/orderbook"))
            except Exception as e:
                logging.warning(f"Orderbook read failed in risk check for {ticker}: {e}")
                continue
            ask_c, bid_c = fetched_book
            if not ask_c or not bid_c:
                logging.info(f"HOLD: {ticker} — empty book in risk check.")
                continue
            if ask_c - bid_c > 10:
                logging.info(f"HOLD: {ticker} — book too wide ({ask_c - bid_c}c) to trust midpoint.")
                continue
            current_prob = (ask_c + bid_c) / 200.0
            prob_source = "kalshi_mid"

        entry_prob = pos_data.get("entry_true_prob")

        # The absolute floor is only meaningful relative to why we entered.
        # A flat 32% floor would instantly stop out any deliberate underdog
        # position that was bought precisely because it was cheap.
        edge_collapsed = (
            entry_prob is not None and (entry_prob - current_prob) >= STOP_LOSS_EDGE_DROP
        )
        absolute_floor_breached = (
            current_prob < HARD_STOP_LOSS_PROB
            and (entry_prob is None or entry_prob >= HARD_STOP_LOSS_PROB)
        )

        if not (absolute_floor_breached or edge_collapsed):
            continue

        reason = "ABSOLUTE FLOOR" if absolute_floor_breached else "EDGE COLLAPSE"
        logging.warning(
            f"STOP-LOSS TRIGGERED ({reason}): {ticker} | Entry Prob: "
            f"{(entry_prob or 0)*100:.1f}% | Current Sharp Prob: {current_prob*100:.1f}%"
        )

        if fetched_book is not None:
            _, best_bid = fetched_book
        else:
            try:
                ob = kalshi_get(f"/markets/{ticker}/orderbook")
                _, best_bid = parse_orderbook(ob)
            except Exception as e:
                logging.warning(f"Orderbook read failed during liquidation of {ticker}: {e}")
                continue

        if not best_bid:
            logging.warning(f"LIQUIDATION ABORTED: {ticker} has no bid to sell into.")
            continue

        # Percentage-based slippage floor: reject bids below 70% of fair value.
        # There is no longer a "sell at any price" path — holding a binary
        # contract to settlement is always available as the fallback.
        min_acceptable_bid = max(1, int(current_prob * 100 * (1.0 - MAX_SLIPPAGE_PCT)))

        if best_bid < min_acceptable_bid:
            logging.warning(
                f"LIQUIDATION ABORTED: {ticker} Bid ({best_bid}c) below floor ({min_acceptable_bid}c)."
            )
            continue

        cnt = pos_data["count"]

        if DRY_RUN:
            logging.info(f"[DRY RUN] Would sell {cnt} {ticker} @ {best_bid}c")
            continue

        client_id = new_client_order_id()

        try:
            resp = place_order(ticker, "ask", cnt, best_bid, client_id)
            order_id = resp.get("order_id")
            if not order_id:
                raise ValueError(f"No order_id in response: {resp}")
        except Exception as e:
            logging.critical(f"create_order (sell) failed for {ticker} (client_id={client_id}): {e}")
            # Don't record a pending order for a failed API call
            continue

        filled = _fp_to_int(resp.get("fill_count", 0))
        remaining = _fp_to_int(resp.get("remaining_count", 0))

        if filled >= cnt:
            del active_positions[ticker]
            save_positions(active_positions)
            logging.info(f"COMPLETE LIQUIDATION: {ticker} closed at {best_bid}c ({cnt} contracts).")
        elif filled > 0:
            pos_data["count"] -= filled
            pos_data["pending_order_id"] = order_id
            pos_data["pending_side"] = "sell"
            pos_data["_order_placed_ts"] = time.time()
            pos_data["_pending_filled_applied"] = filled
            save_positions(active_positions)
            logging.info(
                f"PARTIAL LIQUIDATION: {ticker} sold {filled}/{cnt}. "
                f"Remaining: {pos_data['count']} contracts."
            )
        elif remaining > 0:
            pos_data["pending_order_id"] = order_id
            pos_data["pending_side"] = "sell"
            pos_data["_order_placed_ts"] = time.time()
            pos_data["_pending_filled_applied"] = 0
            save_positions(active_positions)
            logging.info(f"SELL RESTING: {ticker} order {order_id} awaiting fill")
        else:
            logging.warning(f"LIQUIDATION UNFILLED: {ticker} sell order got 0 fills at {best_bid}c.")


def run_kalshi_only_risk_checks() -> None:
    """Between-cycle risk pass that spends zero odds-api quota.

    Resolves pending orders, reconciles (with the outage guard), snapshots
    paper CLV, settles paper trades, and runs stop-losses off Kalshi
    midpoints. Never places new entries. Each step is isolated so one API
    failure cannot purge positions or kill the loop.
    """
    try:
        for ticker in list(active_positions.keys()):
            resolve_pending_order(ticker)
    except Exception as e:
        logging.warning(f"Risk check: pending-order pass failed: {e}")
    try:
        reconcile_with_exchange()
    except Exception as e:
        logging.warning(f"Risk check: reconcile failed, keeping local state: {e}")
    try:
        snapshot_paper_clv()
        resolve_paper_trades()
    except Exception as e:
        logging.warning(f"Risk check: paper settlement pass failed: {e}")
    try:
        check_stop_losses(None)
    except Exception as e:
        logging.warning(f"Risk check: stop-loss pass failed: {e}")


def sleep_with_risk_checks(total_seconds: int) -> None:
    """Sleep between full cycles, waking for Kalshi-only risk checks.

    The full odds cycle cadence (and its quota maths) is unchanged; risk
    checks only read Kalshi. Respects the shutdown signal within ~1s.
    """
    deadline = time.time() + total_seconds
    next_risk = time.time() + RISK_CHECK_INTERVAL_SECONDS
    while not _shutdown:
        now_ts = time.time()
        if now_ts >= deadline:
            break
        if RISK_CHECK_INTERVAL_SECONDS > 0 and now_ts >= next_risk:
            logging.info("Kalshi-only risk check (no odds-api quota spent).")
            run_kalshi_only_risk_checks()
            next_risk = time.time() + RISK_CHECK_INTERVAL_SECONDS
            continue
        time.sleep(min(1.0, max(0.0, deadline - now_ts)))

_shutdown = False


def _handle_signal(signum, _frame):
    global _shutdown
    _shutdown = True
    logging.warning(f"Signal {signum} received — finishing cycle, then exiting.")


def preflight() -> bool:
    """Fail fast and loudly on a misconfigured start, rather than mid-trade."""
    log_startup_diagnostics()
    ok = True

    if not DRY_RUN and MIN_EV_THRESHOLD < LIVE_MIN_EV_FLOOR:
        logging.critical(
            f"MIN_EV_THRESHOLD ({MIN_EV_THRESHOLD*100:.2f}%) is below the "
            f"{LIVE_MIN_EV_FLOOR*100:.0f}% floor for live trading with DRY_RUN off. "
            f"This threshold was lowered for paper-trading data collection only — "
            f"raise it (or the floor, deliberately) before trading real money on it."
        )
        return False

    if not DRY_RUN:
        settled = len(paper_ledger.get("closed", []))
        if settled < LIVE_MIN_PAPER_TRADES:
            logging.critical(
                f"Paper-first gate: only {settled} settled paper trades "
                f"(< {LIVE_MIN_PAPER_TRADES}). Live trading refused; run DRY_RUN "
                f"and judge CLV/calibration before risking real money."
            )
            return False
        losses = trailing_paper_losses()
        if losses >= MAX_CONSECUTIVE_PAPER_LOSSES:
            logging.critical(
                f"Drawdown circuit breaker: {losses} consecutive paper losses "
                f"(>= {MAX_CONSECUTIVE_PAPER_LOSSES}). Live trading refused until "
                f"the strategy is reviewed."
            )
            return False

    if not os.path.exists(KALSHI_KEY_PATH):
        logging.critical(f"Private key not found at {KALSHI_KEY_PATH}")
        return False

    try:
        bankroll = get_live_bankroll()
        if bankroll is None:
            logging.critical("Balance fetch failed — check API key and system clock.")
            ok = False
        else:
            logging.info(f"Authenticated. Balance: ${bankroll:.2f}")
    except Exception as e:
        logging.critical(f"Balance check failed: {kalshi_http_error_summary(e)}")
        ok = False

    try:
        # /v4/sports doesn't consume quota (unlike /v4/sports/{sport}/odds),
        # so startup checks the key without spending real cycle budget.
        r = requests.get(
            "https://api.the-odds-api.com/v4/sports/",
            params={"apiKey": ODDS_API_KEY},
            timeout=10,
        )
        r.raise_for_status()
        remaining = r.headers.get("x-requests-remaining")
        logging.info(f"Odds API key OK. {remaining} requests remaining this period.")
        if remaining is not None and int(float(remaining)) < MIN_ODDS_QUOTA:
            logging.critical(f"Odds quota already below the {MIN_ODDS_QUOTA} floor — cycles will be skipped.")
            ok = False
        est_per_cycle = len(LEAGUE_MAP)
        cycles_per_day = 86400 / CYCLE_SLEEP_SECONDS
        logging.info(
            f"{len(LEAGUE_MAP)} leagues configured -> ~{est_per_cycle} odds requests/cycle, "
            f"~{est_per_cycle * cycles_per_day:.0f}/day at a {CYCLE_SLEEP_SECONDS}s cadence."
        )
    except Exception as e:
        logging.critical(f"Odds API check failed: {odds_http_error_summary(e)}")
        ok = False

    total_markets = 0
    total_tradable = 0
    for sport_key, series_ticker in LEAGUE_MAP.items():
        markets = fetch_league_markets(series_ticker)
        tradable = 0
        for m in markets:
            try:
                ask, bid = parse_orderbook(kalshi_get(f"/markets/{m['ticker']}/orderbook"))
                if ask and bid:
                    tradable += 1
            except Exception:
                pass
        total_markets += len(markets)
        total_tradable += tradable
        logging.info(f"{series_ticker} ({sport_key}): {len(markets)} open, {tradable} with a two-sided book.")

    if total_markets == 0:
        logging.critical("No open markets found in any configured league.")
        ok = False
    elif total_tradable == 0:
        logging.warning(
            "No configured league currently has liquidity — the bot will find nothing "
            "to trade until that changes. This is an exchange condition, not a bug."
        )

    return ok


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logging.info("=" * 70)
    logging.info(
        f"Kalshi soccer bot starting | {len(LEAGUE_MAP)} leagues | env={KALSHI_ENV.upper()} "
        f"| dry_run={DRY_RUN} | base={API_BASE}"
    )
    if KALSHI_ENV == "prod" and not DRY_RUN:
        logging.warning("PRODUCTION MODE: orders placed here use REAL money.")
    logging.info("=" * 70)

    if not preflight():
        # Settling already-open paper trades only needs the Kalshi market
        # endpoint — no odds-api credits, no order placement. Exiting straight
        # out on a failed preflight therefore threw away results the bot could
        # still record: when the odds quota ran dry, three days of settled
        # fixtures went unrecorded even though Kalshi had already finalised
        # them. Do the settlement pass first, then stop.
        logging.warning("Preflight failed — running settlement-only pass before exiting.")
        try:
            resolve_paper_trades()
        except Exception as e:
            logging.error(f"Settlement-only pass failed: {e}")
        logging.critical("Preflight failed. Not entering trading loop.")
        sys.exit(1)

    logging.info("Preflight passed. Entering main loop (Ctrl-C to stop).")
    while not _shutdown:
        try:
            run_trading_engine()
        except Exception as crash:
            logging.critical(f"FATAL EXCEPTION IN LOOP: {crash}", exc_info=True)
        if _shutdown:
            break
        logging.info(
            f"Cycle complete. Sleeping {CYCLE_SLEEP_SECONDS}s with Kalshi-only "
            f"risk checks every {RISK_CHECK_INTERVAL_SECONDS}s."
        )
        sleep_with_risk_checks(CYCLE_SLEEP_SECONDS)

    logging.info("Shutdown complete. Open positions remain on the exchange.")