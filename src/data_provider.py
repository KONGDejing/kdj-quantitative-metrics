from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from threading import Lock
from typing import Callable, Iterable, Optional

import pandas as pd
import requests

from .logger import app_logger
from .trading_calendar import is_session_date

# 回测日线本地缓存目录（实时源不可用时兜底，保证刷新结果一致）
CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"

# Some AkShare endpoints have no caller-controlled timeout. Bound the wait
# for live bars and let a slow provider recover between watchlist requests.
_live_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="live-kline")
_retry_after: dict[str, float] = {}
_retry_lock = Lock()
_LIVE_WAIT_SECONDS = 6


def _try_live_source(source: str, fetch: Callable[[], pd.DataFrame]) -> Optional[pd.DataFrame]:
    with _retry_lock:
        if time.monotonic() < _retry_after.get(source, 0):
            return None
    job = _live_workers.submit(fetch)
    try:
        data = job.result(timeout=_LIVE_WAIT_SECONDS)
        if data is not None and not data.empty:
            return data
    except (FutureTimeout, requests.Timeout, requests.ConnectionError) as exc:
        job.cancel()
        # AkShare reports an explicit provider rate limit as a connection error.
        delay = 600 if type(exc).__name__ == "Push2RateLimitError" else 120
        with _retry_lock:
            _retry_after[source] = max(_retry_after.get(source, 0), time.monotonic() + delay)
        app_logger.warning("live K-line %s: %s, retry in %ds", source, type(exc).__name__, delay)
    except Exception as exc:
        app_logger.warning("live K-line provider failed: %s (%s)", source, type(exc).__name__)
    return None


def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    column_map = {
        "日期": "date",
        "时间": "datetime",
        "开盘": "open",
        "收盘": "close",
        "最高": "high",
        "最低": "low",
        "成交量": "volume",
    }
    data = df.rename(columns=column_map).copy()
    for column in ["open", "close", "high", "low"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data = data.dropna(subset=["open", "close", "high", "low"])
    return data


def daily_close_confirmed(now: Optional[datetime] = None) -> bool:
    """Whether today's A-share daily bar may be treated as a completed bar."""
    current = now or datetime.now()
    return is_session_date(current) and (current.hour, current.minute) >= (15, 1)


def filter_confirmed_daily(data: pd.DataFrame, now: Optional[datetime] = None) -> pd.DataFrame:
    """Remove today's provider-supplied partial daily bar before the close is final."""
    if data is None or data.empty or "date" not in data.columns:
        return data
    current = now or datetime.now()
    if daily_close_confirmed(current):
        return data.reset_index(drop=True)
    today = current.strftime("%Y-%m-%d")
    return data[data["date"].astype(str).str[:10] != today].reset_index(drop=True)


def _period_for_timeframe(timeframe: str) -> str:
    mapping = {
        "5m": "5",
        "10m": "10",
        "15m": "15",
        "30m": "30",
        "60m": "60",
    }
    return mapping[timeframe]


def _sina_symbol(symbol: str) -> str:
    if symbol.startswith(("sh", "sz", "bj")):
        return symbol
    if symbol in {"000001", "000016", "000300", "000905", "000852"}:
        return f"sh{symbol}"
    if symbol.startswith(("0", "3")):
        return f"sz{symbol}"
    if symbol.startswith(("4", "8")):
        return f"bj{symbol}"
    return f"sh{symbol}"


def fetch_realtime_quotes(symbols: Iterable[str]) -> dict[str, dict[str, object]]:
    """Fetch lightweight real-time quotes from Tencent in one request.

    Price-target alerts deliberately use this endpoint instead of a cached K-line.
    If the endpoint or its quote timestamp is unavailable, callers must fail closed
    and send no alert.
    """
    normalized = [str(symbol).strip() for symbol in symbols if str(symbol).strip()]
    if not normalized:
        return {}

    market_symbols = [_sina_symbol(symbol) for symbol in normalized]
    response = requests.get(
        "https://qt.gtimg.cn/q=" + ",".join(market_symbols),
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        timeout=10,
    )
    response.raise_for_status()
    text = response.content.decode("gb18030", errors="replace")
    quotes: dict[str, dict[str, object]] = {}

    def optional_float(value: object) -> Optional[float]:
        try:
            return float(value) if str(value).strip() else None
        except (TypeError, ValueError):
            return None

    for raw_line in text.splitlines():
        if '="' not in raw_line:
            continue
        payload = raw_line.split('="', 1)[1].rsplit('"', 1)[0]
        fields = payload.split("~")
        if len(fields) <= 34:
            continue
        code = str(fields[2]).strip()
        try:
            price = float(fields[3])
            previous_close = float(fields[4])
        except (TypeError, ValueError):
            continue
        if not code or price <= 0:
            continue
        change_percent = optional_float(fields[32])
        quotes[code] = {
            "symbol": code,
            "name": str(fields[1]).strip() or code,
            "price": price,
            "previous_close": previous_close,
            "timestamp": str(fields[30]).strip(),
            "change_ratio": change_percent / 100 if change_percent is not None else None,
            "high": optional_float(fields[33]),
            "low": optional_float(fields[34]),
            "source": "tencent_realtime",
        }
    return quotes


def fetch_sina_realtime_quotes(symbols: Iterable[str]) -> dict[str, dict[str, object]]:
    """Independent quote snapshot; use the exchange stamp, not request time."""
    wanted = {_sina_symbol(str(code)): str(code) for code in symbols if re.fullmatch(r"\d{6}", str(code))}
    wanted = {key: code for key, code in wanted.items() if key.startswith(("sh", "sz"))}
    if not wanted:
        return {}
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(
            "https://hq.sinajs.cn/list=" + ",".join(wanted),
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
            timeout=(2, 4), allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError("新浪实时报价不可用")
    result: dict[str, dict[str, object]] = {}
    for line in response.content.decode("gb18030", errors="replace").splitlines():
        match = re.fullmatch(r'\s*var hq_str_((?:sh|sz)\d{6})="([^\"]*)";?\s*', line)
        if not match or match[1] not in wanted:
            continue
        row = match[2].split(",")
        try:
            previous, price, high, low = [float(row[i]) for i in (2, 3, 4, 5)]
            if not all(isfinite(v) and v > 0 for v in (price, previous, high, low)) or not low <= price <= high:
                continue
            stamp = datetime.strptime(f"{row[30]} {row[31]}", "%Y-%m-%d %H:%M:%S")
        except (IndexError, ValueError):
            continue
        code = wanted[match[1]]
        result[code] = {"symbol": code, "name": row[0] or code, "price": price, "previous_close": previous,
                        "timestamp": stamp.strftime("%Y%m%d%H%M%S"), "change_ratio": price / previous - 1,
                        "high": high, "low": low, "source": "sina_realtime"}
    return result


def _fetch_sina_minute(symbol: str, period: str) -> pd.DataFrame:
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketData.getKLineData"
    response = requests.get(
        url,
        params={"symbol": _sina_symbol(symbol), "scale": period, "ma": "no", "datalen": "240"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    data = pd.DataFrame(rows)
    if data.empty:
        return data
    data = data.rename(columns={"day": "datetime"})
    for column in ["open", "close", "high", "low", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data = data.dropna(subset=["open", "close", "high", "low"])
    data["datetime"] = pd.to_datetime(data["datetime"]).dt.strftime("%Y-%m-%d %H:%M:%S")
    return data


def _fetch_tencent_minute(symbol: str, period: str, *, now: Optional[datetime] = None) -> pd.DataFrame:
    """Tencent labels each five-minute bar with its Shanghai session end time."""
    if period not in {"5", "10"}:
        raise ValueError("腾讯分钟备用源只支持5和10分钟")
    market_symbol = _tencent_symbol(symbol)
    response = requests.get(
        "https://ifzq.gtimg.cn/appstock/app/kline/mkline",
        params={"param": f"{market_symbol},m5,,480"},
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        timeout=(7, 10),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("code", 0) != 0:
        raise ValueError("腾讯分钟行情接口返回错误")
    rows = ((payload.get("data") or {}).get(market_symbol) or {}).get("m5") or []
    current = now or datetime.now()
    bars = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6 or not re.fullmatch(r"\d{12}", str(row[0])):
            continue
        try:
            stamp = datetime.strptime(str(row[0]), "%Y%m%d%H%M")
            opening, close, high, low, volume = map(float, row[1:6])
        except (ValueError, TypeError):
            continue
        clock = stamp.hour * 100 + stamp.minute
        if stamp.minute % 5 or not (935 <= clock <= 1130 or 1305 <= clock <= 1500):
            continue
        if stamp > current + timedelta(minutes=5):
            continue
        if not all(isfinite(v) for v in (opening, close, high, low, volume)):
            continue
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high) or volume < 0:
            continue
        bars[stamp] = (opening, close, high, low, volume)

    last_stamp = max(bars, default=None)
    output = []
    for stamp in sorted(bars):
        opening, close, high, low, volume = bars[stamp]
        end = stamp
        if period == "10":
            # Only :05 and :15 etc. can start a pair. This avoids bridging a
            # missing half, the lunch break or a trading-day boundary.
            if stamp.minute % 10 != 5:
                continue
            end = stamp + timedelta(minutes=5)
            if end in bars:
                _, close, second_high, second_low, second_volume = bars[end]
                high = max(high, second_high)
                low = min(low, second_low)
                volume += second_volume
            elif end <= current or stamp != last_stamp:
                continue
        output.append((end.strftime("%Y-%m-%d %H:%M:%S"), opening, close, high, low, volume))

    if not output:
        raise ValueError("腾讯未返回有效的分钟线")
    # Allow for publication delay, then require the last completed candle.
    # A previous session's data must not stand in for today's live prices.
    if is_session_date(current):
        as_of = current - timedelta(seconds=15)
        floor = as_of.replace(minute=as_of.minute // int(period) * int(period), second=0, microsecond=0)
        if floor.date() == current.date() and (floor.hour, floor.minute) > (9, 30):
            if (11, 30) < (floor.hour, floor.minute) <= (13, 0):
                floor = floor.replace(hour=11, minute=30)
            elif floor.hour >= 15:
                floor = floor.replace(hour=15, minute=0)
            if floor.strftime("%Y-%m-%d %H:%M:%S") not in {row[0] for row in output}:
                raise ValueError("腾讯分钟线缺少最近一根已结束的K线")
    data = pd.DataFrame(output, columns=["datetime", "open", "close", "high", "low", "volume"])
    data.attrs["data_source"] = "tencent_5m" if period == "5" else "tencent_5m_to_10m"
    return data


def _fetch_sina_daily(symbol: str, datalen: int = 1023) -> pd.DataFrame:
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketData.getKLineData"
    response = requests.get(
        url,
        params={"symbol": _sina_symbol(symbol), "scale": "240", "ma": "no", "datalen": str(datalen)},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    data = pd.DataFrame(rows)
    if data.empty:
        return data
    data = data.rename(columns={"day": "date"})
    for column in ["open", "close", "high", "low", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data = data.dropna(subset=["open", "close", "high", "low"])
    data.attrs["data_source"] = "sina_daily"
    return data


def _fetch_tencent_daily(symbol: str, datalen: int = 120) -> pd.DataFrame:
    """Fetch unadjusted completed daily bars from Tencent as a second fallback."""
    market_symbol = _sina_symbol(symbol)
    url = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
    response = requests.get(
        url,
        params={"param": f"{market_symbol},day,,,{datalen}"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    rows = (((payload.get("data") or {}).get(market_symbol) or {}).get("day") or [])
    # Tencent may append turnover or another provider-specific field.  The
    # first six values keep the documented OHLCV order; ignore later fields
    # instead of rejecting an otherwise fresh completed bar.
    normalized_rows = [list(row)[:6] for row in rows if isinstance(row, (list, tuple)) and len(row) >= 6]
    data = pd.DataFrame(normalized_rows, columns=["date", "open", "close", "high", "low", "volume"])
    if data.empty:
        return data
    for column in ["open", "close", "high", "low", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data = data.dropna(subset=["open", "close", "high", "low"])
    data.attrs["data_source"] = "tencent_daily"
    return data


def _today_only(data: pd.DataFrame) -> pd.DataFrame:
    if "datetime" not in data.columns:
        return data
    today = datetime.now().strftime("%Y-%m-%d")
    current = data[data["datetime"].astype(str).str.startswith(today)].copy()
    return current if not current.empty else data.tail(120).copy()


def _fetch_daily(ak, symbol: str) -> pd.DataFrame:
    try:
        data = ak.index_zh_a_hist(symbol=symbol, period="daily")
    except (requests.ConnectionError, requests.Timeout):
        raise  # The stock API would immediately retry the same unavailable host.
    except Exception:
        data = ak.stock_zh_a_hist(symbol=symbol, period="daily", adjust="")
    data.attrs["data_source"] = "akshare_daily"
    return data


def _fetch_eastmoney_minute(ak, symbol: str, period: str, start_date: datetime, end_date: datetime) -> pd.DataFrame:
    start = start_date.strftime("%Y-%m-%d %H:%M:%S")
    end = end_date.strftime("%Y-%m-%d %H:%M:%S")
    try:
        return ak.index_zh_a_hist_min_em(symbol=symbol, period=period, start_date=start, end_date=end)
    except (requests.ConnectionError, requests.Timeout):
        raise
    except Exception as exc:
        app_logger.warning("akshare index minute failed, fallback stock api: symbol=%s period=%s error=%s",
                           symbol, period, type(exc).__name__)
    return ak.stock_zh_a_hist_min_em(symbol=symbol, period=period, start_date=start, end_date=end, adjust="")


def _fetch_minute(ak, symbol: str, period: str, start_date: datetime, end_date: datetime) -> pd.DataFrame:
    def eastmoney():
        return _fetch_eastmoney_minute(ak, symbol, period, start_date, end_date)

    if period not in {"5", "10"}:
        try:
            return eastmoney()
        except Exception:
            return _fetch_sina_minute(symbol, period)
    raw = _try_live_source("eastmoney", eastmoney)
    if raw is None:
        raw = _try_live_source("sina", lambda: _fetch_sina_minute(symbol, period))
    if raw is None:
        raw = _fetch_tencent_minute(symbol, period)
        app_logger.info("live minute fallback: %s %s", symbol, raw.attrs["data_source"])
    return raw


def fetch_kline(symbol: str, timeframe: str) -> pd.DataFrame:
    import akshare as ak

    if timeframe == "1d":
        raw = _try_live_source("eastmoney", lambda: _fetch_daily(ak, symbol))
        if raw is None:
            raw = _try_live_source("sina", lambda: _fetch_sina_daily(symbol, datalen=120))
        if raw is None:
            raw = _fetch_tencent_daily(symbol, datalen=120)
        source = str(raw.attrs.get("data_source") or "unknown_daily")
        result = filter_confirmed_daily(_normalize_columns(raw)).tail(120).reset_index(drop=True)
        result.attrs["data_source"] = source

        # After the close, a reachable provider may still lag one session.
        # Compare independent providers and keep only a candidate containing
        # today's completed bar; never let a stale successful response win.
        expected_day = datetime.now().strftime("%Y-%m-%d")
        latest_day = str(result.iloc[-1].get("date") or "")[:10] if not result.empty else ""
        if daily_close_confirmed() and is_session_date(expected_day) and latest_day != expected_day:
            fallbacks = []
            if source != "sina_daily":
                fallbacks.append(("sina_daily", lambda: _fetch_sina_daily(symbol, datalen=120)))
            if source != "tencent_daily":
                fallbacks.append(("tencent_daily", lambda: _fetch_tencent_daily(symbol, datalen=120)))
            for fallback_name, fetcher in fallbacks:
                try:
                    candidate_raw = _try_live_source("sina", fetcher) if fallback_name == "sina_daily" else fetcher()
                    if candidate_raw is None:
                        continue
                    candidate = filter_confirmed_daily(_normalize_columns(candidate_raw)).tail(120).reset_index(drop=True)
                    candidate_day = str(candidate.iloc[-1].get("date") or "")[:10] if not candidate.empty else ""
                    if candidate_day == expected_day:
                        candidate.attrs["data_source"] = fallback_name
                        return candidate
                    app_logger.warning(
                        "%s daily still stale: symbol=%s date=%s expected=%s",
                        fallback_name,
                        symbol,
                        candidate_day or "missing",
                        expected_day,
                    )
                except Exception as fallback_exc:
                    app_logger.warning(
                        "%s current-day fallback failed: symbol=%s error=%s",
                        fallback_name,
                        symbol,
                        fallback_exc,
                    )
        return result

    period = _period_for_timeframe(timeframe)
    end_date = datetime.now()
    start_date = end_date - timedelta(days=10)
    raw = _fetch_minute(ak, symbol, period, start_date, end_date)
    data = _normalize_columns(raw).reset_index(drop=True)
    if "datetime" not in data.columns and "date" in data.columns:
        data["datetime"] = data["date"]
    return data.tail(200).reset_index(drop=True)


def safe_fetch_kline(symbol: str, timeframe: str) -> Optional[pd.DataFrame]:
    try:
        data = fetch_kline(symbol, timeframe)
        if data.empty:
            app_logger.warning("empty kline data: symbol=%s timeframe=%s", symbol, timeframe)
            return None
        return data
    except Exception as exc:
        app_logger.exception("fetch kline failed: symbol=%s timeframe=%s error=%s", symbol, timeframe, exc)
        return None


# ---------- 回测专用数据获取（更长历史） ----------


def _tencent_symbol(symbol: str) -> str:
    return _sina_symbol(symbol)


def _fetch_sina_history_minute(symbol: str, period: str) -> pd.DataFrame:
    """Read unadjusted minute JSON directly, without AkShare's JS daily decoder.

    stock_zh_a_minute also fetches/decodes adjusted daily history even when
    adjust="". Concurrent native JS decoding can terminate the server process.
    The raw minute endpoint supplies exactly the unadjusted data we need.
    """
    response = requests.get(
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData",
        params={"symbol": _sina_symbol(symbol), "scale": period, "ma": "no", "datalen": "1970"},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=20,
    )
    response.raise_for_status()
    payload = response.text.split("=(", 1)[1].rsplit(");", 1)[0]
    data = pd.DataFrame(json.loads(payload)).rename(columns={"day": "datetime"})
    if data.empty:
        return data
    for column in ["open", "close", "high", "low", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    return data.dropna(subset=["open", "close", "high", "low"]).reset_index(drop=True)


# 记录最近一次回测取数所用的数据源和降级告警（供 API 返回给前端）
last_backtest_source: Optional[str] = None
last_backtest_warning: Optional[str] = None


def _retry(fn, attempts: int = 3, delay: float = 2.0) -> pd.DataFrame:
    """网络接口偶发断连，重试几次再放弃。"""
    last_exc = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    raise last_exc


def _cache_path(symbol: str) -> Path:
    return CACHE_DIR / f"daily_{symbol}.csv"


def _read_cache(symbol: str) -> Optional[pd.DataFrame]:
    path = _cache_path(symbol)
    if not path.exists():
        return None
    try:
        data = pd.read_csv(path, dtype={"date": str})
        for column in ["open", "close", "high", "low"]:
            data[column] = pd.to_numeric(data[column], errors="coerce")
        return data.dropna(subset=["open", "close", "high", "low"])
    except Exception as exc:
        app_logger.warning("read daily cache failed: symbol=%s error=%s", symbol, exc)
        return None


def _write_cache(symbol: str, data: pd.DataFrame) -> None:
    try:
        CACHE_DIR.mkdir(exist_ok=True)
        keep = [c for c in ["date", "open", "close", "high", "low", "volume"] if c in data.columns]
        data[keep].to_csv(_cache_path(symbol), index=False)
    except Exception as exc:
        app_logger.warning("write daily cache failed: symbol=%s error=%s", symbol, exc)


def fetch_backtest_daily(symbol: str, start_date: str = "2010-01-01") -> pd.DataFrame:
    """日线长历史，三级策略：

    1. 东财等实时全历史源（带重试），成功则更新本地缓存；
    2. 实时源全部失败 → 本地缓存（上次成功抓取的全历史），保证刷新结果一致；
    3. 无缓存 → 新浪日线（仅约千根），标记降级告警。
    """
    global last_backtest_source, last_backtest_warning
    import akshare as ak

    last_backtest_source = None
    last_backtest_warning = None

    sina_sym = _sina_symbol(symbol)
    primaries = []
    if symbol in {"000001", "000016", "000300", "000905", "000852"}:
        primaries.extend([
            ("akshare em index daily", lambda: _normalize_columns(
                ak.stock_zh_index_daily_em(symbol=sina_sym, start_date=start_date.replace("-", ""),
                                           end_date=datetime.now().strftime("%Y%m%d")))),
            ("akshare sina index daily", lambda: _normalize_columns(
                ak.stock_zh_index_daily(symbol=sina_sym))),
            ("akshare csindex", lambda: _normalize_columns(
                ak.stock_zh_index_hist_csindex(symbol=symbol, start_date=start_date.replace("-", ""),
                                               end_date=datetime.now().strftime("%Y%m%d")))),
        ])
    else:
        primaries.append(("akshare em stock daily", lambda: _normalize_columns(
            ak.stock_zh_a_hist(symbol=symbol, period="daily",
                               start_date=start_date.replace("-", ""),
                               end_date=datetime.now().strftime("%Y%m%d"), adjust="", timeout=10))))

    for name, fn in primaries:
        try:
            data = _retry(fn)
            if data is not None and not data.empty:
                data = filter_confirmed_daily(data)
                data = data[data["date"].astype(str) >= start_date].reset_index(drop=True)
                if not data.empty:
                    _write_cache(symbol, data)
                    last_backtest_source = name
                    app_logger.info("backtest daily data via %s: symbol=%s bars=%d", name, symbol, len(data))
                    data.attrs.update(data_source=name)
                    return data
        except Exception as exc:
            app_logger.warning("backtest daily source %s failed after retries: symbol=%s error=%s", name, symbol, exc)

    cached = _read_cache(symbol)
    deferred_cache = None
    if cached is not None and not cached.empty:
        cached = filter_confirmed_daily(cached)
        cached = cached[cached["date"].astype(str) >= start_date].reset_index(drop=True)
        if not cached.empty:
            first_day = str(cached["date"].iloc[0])[:10]
            if first_day <= start_date:
                last_day = str(cached["date"].iloc[-1])[:10]
                last_backtest_source = f"local cache(截至{last_day})"
                last_backtest_warning = warning = (f"实时数据源暂不可用，本次使用本地缓存数据（{len(cached)} 根K线，"
                                         f"截至 {last_day}），结果基于缓存，可稍后刷新重试")
                app_logger.warning("backtest daily using local cache: symbol=%s bars=%d last=%s",
                                   symbol, len(cached), last_day)
                cached.attrs.update(data_source=f"local cache(截至{last_day})", warning=warning)
                return cached
            # The cache may have been created by a recent short-window query.
            # Keep it as a final fallback, but first try Sina's longer history.
            deferred_cache = cached
            app_logger.warning(
                "daily cache does not cover requested start; trying longer fallback: "
                "symbol=%s requested=%s cached_start=%s bars=%d",
                symbol, start_date, first_day, len(cached),
            )

    try:
        data = _retry(lambda: _fetch_sina_daily(symbol), attempts=2)
        if data is not None and not data.empty:
            data = filter_confirmed_daily(data)
            data = data[data["date"].astype(str) >= start_date].reset_index(drop=True)
            if not data.empty:
                if deferred_cache is not None:
                    data = pd.concat([deferred_cache, data], ignore_index=True)
                    data = data.drop_duplicates(subset=["date"], keep="last")
                    data = data.sort_values("date").reset_index(drop=True)
                _write_cache(symbol, data)
                last_backtest_source = "sina daily"
                first_day = str(data["date"].iloc[0])[:10]
                coverage_note = (
                    f"，未完整覆盖请求起点 {start_date}"
                    if first_day > start_date else ""
                )
                last_backtest_warning = warning = (
                    f"主长历史源不可用，已降级到 sina daily，共 {len(data)} 根K线（{first_day} 起）"
                    f"{coverage_note}；结果应结合实际覆盖区间解释"
                )
                app_logger.info("backtest daily data via sina daily: symbol=%s bars=%d", symbol, len(data))
                data.attrs.update(data_source="sina daily", warning=warning)
                return data
    except Exception as exc:
        app_logger.warning("backtest daily source sina daily failed: symbol=%s error=%s", symbol, exc)
    if deferred_cache is not None:
        first_day = str(deferred_cache["date"].iloc[0])[:10]
        last_day = str(deferred_cache["date"].iloc[-1])[:10]
        last_backtest_source = f"partial local cache({first_day}至{last_day})"
        last_backtest_warning = warning = (
            f"全部长历史源不可用，仅有 {len(deferred_cache)} 根本地缓存，"
            f"从 {first_day} 开始且未覆盖请求起点 {start_date}；不得解读为完整区间回测"
        )
        app_logger.warning(
            "backtest daily forced to partial cache: symbol=%s bars=%d range=%s~%s",
            symbol, len(deferred_cache), first_day, last_day,
        )
        deferred_cache.attrs.update(data_source=f"partial local cache({first_day}至{last_day})", warning=warning)
        return deferred_cache
    raise RuntimeError(f"所有日线数据源均不可用: {symbol}")


def fetch_backtest_minute(symbol: str, timeframe: str) -> pd.DataFrame:
    """分钟线历史：新浪1970根接口，失败则尝试1023根备用接口。"""
    period = _period_for_timeframe(timeframe)
    try:
        data = _fetch_sina_history_minute(symbol, period)
        if not data.empty:
            data.attrs["data_source"] = "sina minute history"
            return data
    except Exception as exc:
        app_logger.warning("sina minute history failed: symbol=%s period=%s error=%s", symbol, period, exc)
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketData.getKLineData"
    response = requests.get(
        url,
        params={"symbol": _sina_symbol(symbol), "scale": period, "ma": "no", "datalen": "1023"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    if not rows:
        raise RuntimeError(f"分钟线数据源均不可用: {symbol} {timeframe}")
    data = pd.DataFrame(rows).rename(columns={"day": "datetime"})
    for column in ["open", "close", "high", "low", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data = data.dropna(subset=["open", "close", "high", "low"]).reset_index(drop=True)
    data.attrs["data_source"] = "sina minute"
    return data


def fetch_backtest_kline(symbol: str, timeframe: str, start_date: str = "2010-01-01") -> pd.DataFrame:
    if timeframe == "1d":
        return fetch_backtest_daily(symbol, start_date)
    return fetch_backtest_minute(symbol, timeframe)
