"""
Small, dependency-free helpers shared by the routers: UUID validation, bounded in-memory
rate limiting, and per-user generation guards.

Everything in-memory here assumes ONE uvicorn worker (the production setup). With several
workers each would keep its own counters; move them to Redis/Postgres before scaling out.
"""
import os
import threading
import time
import uuid
from collections import OrderedDict
from typing import Optional

from fastapi import HTTPException


# ---------------------------------------------------------------- uuid validation

def is_uuid(value) -> bool:
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except (ValueError, AttributeError, TypeError):
        return False


def require_uuid(value: str, what: str = "session_id") -> str:
    """Return the canonical lowercase uuid string, or raise 400. Use before putting a client
    supplied id into a filesystem path."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail=f"Invalid {what}.")


# ---------------------------------------------------------------- bounded stores

class TTLStore:
    """dict with per-key expiry and a hard size cap. Cannot grow without bound: expired keys
    are dropped on access/insert and, if still over `max_items`, the oldest are evicted."""

    def __init__(self, ttl_seconds: float, max_items: int = 10000):
        self.ttl = ttl_seconds
        self.max_items = max_items
        self._data: "OrderedDict[object, tuple[float, object]]" = OrderedDict()
        self._lock = threading.Lock()

    def _purge(self, now: float):
        while self._data:
            key, (exp, _) = next(iter(self._data.items()))
            if exp <= now or len(self._data) > self.max_items:
                self._data.popitem(last=False)
            else:
                break

    def get(self, key, default=None):
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None or item[0] <= now:
                self._data.pop(key, None)
                return default
            return item[1]

    def set(self, key, value, ttl: Optional[float] = None):
        now = time.monotonic()
        with self._lock:
            self._data.pop(key, None)
            self._data[key] = (now + (self.ttl if ttl is None else ttl), value)
            self._purge(now)

    def delete(self, key):
        with self._lock:
            self._data.pop(key, None)

    def clear(self):
        with self._lock:
            self._data.clear()

    def __len__(self):
        return len(self._data)


class SlidingWindowLimiter:
    """Allow at most `limit` events per `window` seconds per key. Memory is bounded: keys whose
    events have all aged out are removed and the number of tracked keys is capped."""

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 20000):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._events: "OrderedDict[object, list]" = OrderedDict()
        self._lock = threading.Lock()

    def _fresh(self, key, now):
        events = [t for t in self._events.get(key, ()) if now - t < self.window]
        if events:
            self._events[key] = events
            self._events.move_to_end(key)
        else:
            self._events.pop(key, None)
        return events

    def is_blocked(self, key) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._fresh(key, now)) >= self.limit

    def hit(self, key):
        now = time.monotonic()
        with self._lock:
            events = self._fresh(key, now)
            events.append(now)
            self._events[key] = events
            self._events.move_to_end(key)
            while len(self._events) > self.max_keys:
                self._events.popitem(last=False)

    def reset(self, key):
        with self._lock:
            self._events.pop(key, None)

    def clear(self):
        with self._lock:
            self._events.clear()


# ---------------------------------------------------------------- login rate limit

LOGIN_WINDOW_SECONDS = 15 * 60
_login_by_ip = SlidingWindowLimiter(limit=30, window_seconds=LOGIN_WINDOW_SECONDS)
_login_by_email = SlidingWindowLimiter(limit=8, window_seconds=LOGIN_WINDOW_SECONDS)


def check_login_allowed(ip: str, email: str):
    if _login_by_ip.is_blocked(ip) or _login_by_email.is_blocked(email):
        raise HTTPException(status_code=429, detail="Too many login attempts. Please wait a few minutes and try again.")


def record_login_failure(ip: str, email: str):
    _login_by_ip.hit(ip)
    _login_by_email.hit(email)


def record_login_success(email: str):
    _login_by_email.reset(email)


# ---------------------------------------------------------------- generation guards

_in_flight: set = set()
_in_flight_lock = threading.Lock()
_cooldown = TTLStore(ttl_seconds=60, max_items=20000)
_daily = TTLStore(ttl_seconds=26 * 3600, max_items=50000)
_regrades = TTLStore(ttl_seconds=24 * 3600, max_items=50000)


def generation_cooldown_seconds() -> float:
    try:
        return float(os.getenv("GENERATION_COOLDOWN_SECONDS", "5"))
    except ValueError:
        return 5.0


def generation_daily_limit() -> int:
    try:
        return max(0, int(os.getenv("GENERATION_DAILY_LIMIT", "20")))
    except ValueError:
        return 20


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def begin_generation(user_id: int):
    """Reserve the user's single generation slot. Raises 429 if another one is still running,
    the cooldown hasn't passed, or the daily quota is used up. Call release_generation() in a
    finally block when the request ends."""
    cooldown = generation_cooldown_seconds()
    with _in_flight_lock:
        if user_id in _in_flight:
            raise HTTPException(status_code=429, detail="A generation is already running. Please wait for it to finish.")
        if cooldown > 0 and _cooldown.get(user_id):
            raise HTTPException(status_code=429, detail="Please wait a few seconds before requesting another generation.")
        used = _daily.get((user_id, _today()), 0)
        if used >= generation_daily_limit():
            raise HTTPException(status_code=429, detail="Daily generation limit reached. Please try again tomorrow.")
        _in_flight.add(user_id)


def release_generation(user_id: int):
    with _in_flight_lock:
        _in_flight.discard(user_id)
    cooldown = generation_cooldown_seconds()
    if cooldown > 0:
        _cooldown.set(user_id, True, ttl=cooldown)


def count_generation(user_id: int):
    """Count one real (paid) generation against today's quota."""
    key = (user_id, _today())
    _daily.set(key, _daily.get(key, 0) + 1)


def generations_used_today(user_id: int) -> int:
    return _daily.get((user_id, _today()), 0)


def reset_all():
    """Test helper: forget every in-memory counter."""
    _login_by_ip.clear()
    _login_by_email.clear()
    with _in_flight_lock:
        _in_flight.clear()
    _cooldown.clear()
    _daily.clear()
    _regrades.clear()
