"""Deterministic tests for sanitized preflight diagnostics. No live API calls.

Run: python3 tests/test_preflight_diagnostics.py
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
spec = importlib.util.spec_from_file_location("bot_main_diag", os.path.join(BOT_DIR, "main.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

# --- Sanitized preflight diagnostics (runs #205/#206 bare-401 follow-up) ---

class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _http_error(status, payload):
    import requests
    return requests.HTTPError(
        f"{status} Client Error for url: https://example.test/?apiKey=FAKEODDSKEY123",
        response=_FakeResponse(status, payload),
    )


def test_kalshi_error_summary_whitelists_code_details():
    summary = bot.kalshi_http_error_summary(_http_error(401, {
        "error": {"code": "INCORRECT_API_KEY_SIGNATURE",
                  "details": "signature mismatch"},
        "balance": 12345,
        "balance_dollars": "123.45",
    }))
    assert summary == (
        "HTTP 401 code=INCORRECT_API_KEY_SIGNATURE details=signature mismatch"
    )
    assert "12345" not in summary and "balance" not in summary
    # Top-level shape also works; unknown fields stay out.
    summary = bot.kalshi_http_error_summary(_http_error(403, {
        "code": "LOCATION_RESTRICTED", "details": "verify location",
        "account_id": "should-not-log",
    }))
    assert "code=LOCATION_RESTRICTED" in summary
    assert "should-not-log" not in summary


def test_odds_error_summary_scrubs_key():
    orig = bot.ODDS_API_KEY
    try:
        bot.ODDS_API_KEY = "FAKEODDSKEY123"
        summary = bot.odds_http_error_summary(_http_error(401, {
            "error_code": "INVALID_KEY",
            "message": "Invalid API key FAKEODDSKEY123 (apiKey=FAKEODDSKEY123)",
        }))
        assert summary.startswith("HTTP 401 error_code=INVALID_KEY")
        assert "FAKEODDSKEY123" not in summary
        assert "<redacted>" in summary
        # Non-HTTP exceptions are scrubbed too (URL-bearing messages).
        summary = bot.odds_http_error_summary(
            RuntimeError("GET https://api.the-odds-api.com/v4/sports/?apiKey=FAKEODDSKEY123 failed")
        )
        assert "FAKEODDSKEY123" not in summary
    finally:
        bot.ODDS_API_KEY = orig


def test_startup_diagnostics_fingerprints():
    import hashlib
    import logging
    import tempfile
    import uuid as uuid_mod

    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Capture()
    root = logging.getLogger()
    root.addHandler(handler)
    orig = (bot.KALSHI_KEY_ID, bot.KALSHI_KEY_PATH, bot.ODDS_API_KEY)
    try:
        fake_id = str(uuid_mod.uuid4())
        bot.KALSHI_KEY_ID = fake_id
        bot.ODDS_API_KEY = "FAKEODDSKEY123"
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(b"not a real key")
            bot.KALSHI_KEY_PATH = fh.name
        bot.log_startup_diagnostics()
        text = "\n".join(records)
        assert f"length={len(fake_id)} uuid_valid=True" in text
        assert "public_key_sha256[:16]=unavailable (key parse failed)" in text
        expected = hashlib.sha256(b"FAKEODDSKEY123").hexdigest()[:8]
        assert f"length=14 sha256[:8]={expected}" in text
        # No secret values in diagnostic lines.
        assert fake_id not in text and "FAKEODDSKEY123" not in text

        # A real RSA key yields a stable 16-hex fingerprint matching the
        # public PEM hash (skipped only where cryptography is unavailable).
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            return
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
            bot.KALSHI_KEY_PATH = fh.name
        public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        assert bot._private_key_public_fingerprint(bot.KALSHI_KEY_PATH) == \
            hashlib.sha256(public_pem).hexdigest()[:16]
        assert bot._private_key_public_fingerprint("/nonexistent/key.pem") == \
            "unavailable (key file unreadable)"
    finally:
        root.removeHandler(handler)
        bot.KALSHI_KEY_ID, bot.KALSHI_KEY_PATH, bot.ODDS_API_KEY = orig


def test_prod_api_host_is_external_api():
    # Run #208: valid prod key got 401 NOT_FOUND on the legacy
    # api.elections.kalshi.com host; Kalshi docs recommend
    # external-api.kalshi.com for prod. Demo host stays unchanged.
    with open(os.path.join(BOT_DIR, "main.py")) as fh:
        source = fh.read()
    assert '"https://external-api.kalshi.com" + API_PATH_PREFIX' in source
    assert "api.elections.kalshi.com\" + API_PATH_PREFIX" not in source
    assert '"https://demo-api.kalshi.co" + API_PATH_PREFIX' in source
    assert bot.API_PATH_PREFIX == "/trade-api/v2"


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("All preflight diagnostic tests passed.")
