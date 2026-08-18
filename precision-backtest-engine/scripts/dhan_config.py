"""
Shared Dhan API credentials and session helpers.

Credentials are read from the environment, falling back to a .env file at the
repo root (precision-backtest-engine/.env).  Never hardcode a token here — the
Dhan self-generated access token is valid for 24 hours and is a live trading
credential.

.env format:
    DHAN_CLIENT_ID=1109467957
    DHAN_ACCESS_TOKEN=eyJ0eXAi...
"""
import base64
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

REPO_ROOT = Path(__file__).parent.parent
ENV_PATH = REPO_ROOT / ".env"

# The Windows console defaults to cp1252, which cannot encode the arrows/dashes
# used in these scripts' output. Force UTF-8 so a print never kills a long run.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

URL = "https://api.dhan.co/v2/charts/historical"
SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"


def _load_env_file(path: Path = ENV_PATH) -> None:
    """Minimal .env loader — no external dependency. Existing env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_env_file()

CLIENT_ID = os.environ.get("DHAN_CLIENT_ID", "")
ACCESS_TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "")

HEADERS = {
    "client-id": CLIENT_ID,
    "access-token": ACCESS_TOKEN,
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def token_expiry() -> datetime | None:
    """Decode the JWT payload and return its expiry as an aware UTC datetime."""
    try:
        payload = ACCESS_TOKEN.split(".")[1]
        payload += "=" * (-len(payload) % 4)          # restore base64 padding
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return datetime.fromtimestamp(claims["exp"], tz=timezone.utc)
    except Exception:
        return None


def require_credentials() -> None:
    """Abort early with a clear message if the token is missing or expired."""
    if not CLIENT_ID or not ACCESS_TOKEN:
        sys.exit(
            f"Missing Dhan credentials.\n"
            f"Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in {ENV_PATH} "
            f"or in the environment."
        )
    exp = token_expiry()
    if exp is None:
        print("WARNING: could not decode token expiry — proceeding anyway.")
        return
    now = datetime.now(timezone.utc)
    if exp <= now:
        sys.exit(
            f"Dhan access token expired at {exp:%Y-%m-%d %H:%M} UTC.\n"
            f"Generate a fresh one at web.dhan.co -> DhanHQ Trading API "
            f"and update {ENV_PATH}."
        )
    hours_left = (exp - now).total_seconds() / 3600
    print(f"Dhan token valid for another {hours_left:.1f}h (expires {exp:%Y-%m-%d %H:%M} UTC).")


class RateLimiter:
    """
    Thread-safe token bucket. Dhan throttles /charts/historical hard enough that
    concurrency alone cannot stay under the limit — 8 workers still produced a
    10.6% RetryError rate. Gate every request through this instead.
    """

    def __init__(self, rps: float):
        self.min_interval = 1.0 / rps if rps > 0 else 0.0
        self._lock = threading.Lock()
        self._next_free = 0.0

    def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            wait = self._next_free - now
            if wait <= 0:
                self._next_free = now + self.min_interval
                wait = 0.0
            else:
                self._next_free += self.min_interval
        if wait > 0:
            time.sleep(wait)


# Global limiter; scripts install their own rate via set_rate_limit().
_limiter = RateLimiter(rps=0)


def set_rate_limit(rps: float) -> None:
    global _limiter
    _limiter = RateLimiter(rps)


def post_json(session: requests.Session, payload: dict, timeout: int = 30):
    """Rate-limited POST to the historical endpoint."""
    _limiter.acquire()
    return session.post(URL, headers=HEADERS, json=payload, timeout=timeout)


def preflight(session: requests.Session | None = None) -> None:
    """
    Hit the historical endpoint once before launching thousands of jobs.

    The fetch helpers swallow non-200 responses and return [], so without this
    an entitlement failure looks like "0 rows fetched" for every stock instead
    of an obvious error.  RELIANCE / NSE_EQ (securityId 2885) is the canary.
    """
    s = session or make_session(pool=2)
    try:
        resp = s.post(URL, headers=HEADERS, json={
            "securityId": "2885", "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY", "expiryCode": 0,
            "fromDate": "2026-01-05", "toDate": "2026-01-09",
        }, timeout=30)
    except Exception as e:
        sys.exit(f"Preflight request failed: {e}")

    if resp.status_code == 200 and resp.json().get("close"):
        print("Preflight OK — Data API reachable and entitled.")
        return

    detail = resp.text[:300]
    if "DH-902" in detail or resp.status_code in (401, 451):
        sys.exit(
            f"Dhan Data API not entitled (HTTP {resp.status_code}).\n"
            f"  {detail}\n"
            f"The access token is valid, but the account needs an active Data API\n"
            f"subscription for /v2/charts/historical. Subscribe at web.dhan.co,\n"
            f"then generate a fresh token and update the .env."
        )
    sys.exit(f"Preflight failed: HTTP {resp.status_code} — {detail}")


def make_session(pool: int = 40, retries: int = 8,
                 backoff_factor: float = 1.0) -> requests.Session:
    """Session with retry/backoff tuned for Dhan's rate limits."""
    s = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST"],
        respect_retry_after_header=True,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry,
                                    pool_connections=pool, pool_maxsize=pool))
    return s
