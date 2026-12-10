"""Short-lived, process-wide raw market cache; contains no account data.

Copies prevent one account's KDJ calculation from mutating another's input.
Backtest queries bypass this cache and keep their existing freshness contract.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, time as clock_time
from threading import Lock

from . import data_provider
from .logger import app_logger
from .trading_calendar import is_session_date

_cache: OrderedDict = OrderedDict()
# Fixed stripes keep synchronization bounded as the watchlist grows.
_locks = tuple(Lock() for _ in range(64))
_guard = Lock()
_quotes_lock = Lock()
TTL_SECONDS = 10
MAX_ITEMS = 512


def _fetch(key: tuple, fetch):
    lock = _locks[hash(key) % len(_locks)]
    with lock:
        with _guard:
            cached = _cache.get(key)
        if cached and time.monotonic() - cached[0] < TTL_SECONDS:
            return deepcopy(cached[1])
        result = fetch()
        # Do not turn a transient failure into a long-lived "successful" result.
        if result is not None:
            with _guard:
                _cache[key] = (time.monotonic(), deepcopy(result))
                _cache.move_to_end(key)
                while len(_cache) > MAX_ITEMS:
                    _cache.popitem(last=False)
        return deepcopy(result)


def safe_fetch_kline(symbol: str, timeframe: str):
    return _fetch(("kline", str(symbol), timeframe), lambda: data_provider.safe_fetch_kline(symbol, timeframe))


def _quote_route(codes: list[str], current: datetime) -> dict:
    from .live_quotes import quote_view

    active = is_session_date(current) and clock_time(9, 30) <= current.time() <= clock_time(15, 15)
    try:
        primary = data_provider.fetch_realtime_quotes(codes)
        error = None
    except Exception as exc:
        primary = {}
        error = type(exc).__name__
    if not active:
        return primary

    def usable(quote):
        return quote_view(quote, current, {}).get("status") in {"fresh", "session_close"}

    ready = {code: q for code, q in primary.items() if code in codes and usable(q)}
    missing = [code for code in codes if code not in ready]
    if not missing:
        return ready
    try:
        for code, q in data_provider.fetch_sina_realtime_quotes(missing).items():
            if code in missing and usable(q):
                ready[code] = {**q, "fallback_from": "tencent_realtime",
                               "fallback_reason": error or ("stale_or_invalid" if code in primary else "missing")}
    except Exception as exc:
        app_logger.warning("realtime backup unavailable: %s (primary=%s)", type(exc).__name__, error or "incomplete")
    return ready


def fetch_realtime_quotes(codes):
    codes = tuple(sorted(set(str(code) for code in codes)))
    with _quotes_lock:
        now = time.monotonic()
        with _guard:
            ready = {code: deepcopy(_cache[("quote", code)][1]) for code in codes
                     if ("quote", code) in _cache and now - _cache[("quote", code)][0] < TTL_SECONDS}
        missing = [code for code in codes if code not in ready]
        if missing:
            fresh = _quote_route(missing, datetime.now())
            with _guard:
                for code, quote in fresh.items():
                    _cache[("quote", str(code))] = (time.monotonic(), deepcopy(quote))
                    _cache.move_to_end(("quote", str(code)))
                while len(_cache) > MAX_ITEMS:
                    _cache.popitem(last=False)
            ready.update({code: quote for code, quote in fresh.items() if code in codes})
        return deepcopy(ready)
