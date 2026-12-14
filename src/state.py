from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
from threading import Lock, RLock
from typing import Any, Optional
from uuid import uuid4

from .config import load_config, save_config
from .account_context import OWNER, current_account_id
from .runtime_state import add_correction_audit, load_runtime_state, save_monitor_state
from .trade_fees import estimate_trade_fee
from .trade_ledger import apply_ledger_summary, replay_position
from .reverse_t_engine import buyback_terms, pending_buyback_layers
from .live_quotes import market_session, quote_time, quote_view
from .stop_loss import entry_stop_error, stop_latched, stop_price


class DuplicateTradeError(ValueError):
    def __init__(self, existing_trade: dict[str, Any]):
        super().__init__("同一交易日已有方向、手数、价格和仓位类别相同的成交")
        self.existing_trade = deepcopy(existing_trade)


class TradePreviewChanged(ValueError):
    """A preview must be refreshed after another write or a date change."""


class AppState:
    def __init__(self) -> None:
        self._lock = Lock()
        self.account_id = current_account_id()
        self.config = load_config()
        self.symbols = list(self.config.get("symbols", []))
        configured_default = str((self.config.get("web") or {}).get("default_symbol") or "")
        self.current_symbol = (
            configured_default
            if any(str(item.get("code")) == configured_default for item in self.symbols)
            else (self.symbols[0]["code"] if self.symbols else "")
        )
        self.latest: dict[str, dict[str, Any]] = {}
        self.series: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.quotes: dict[str, dict[str, Any]] = {}
        self.quote_monitor: dict[str, Any] = {}
        persisted = load_runtime_state()
        self.alerts: list[dict[str, Any]] = list(persisted.get("alerts") or [])[-2000:]
        self.cooldowns: dict[str, datetime] = {}
        for key, value in (persisted.get("cooldowns") or {}).items():
            try:
                self.cooldowns[str(key)] = datetime.fromisoformat(str(value))
            except ValueError:
                continue
        self.alert_zones: dict[str, str] = {
            str(key): str(value) for key, value in (persisted.get("alert_zones") or {}).items()
        }
        if self._ensure_trade_ids():
            save_config(self.config)

    @staticmethod
    def _legacy_trade_id(code: str, trade: dict[str, Any], index: int) -> str:
        raw = "|".join([
            str(code), str(index), str(trade.get("reported_at") or ""),
            str(trade.get("side") or ""), str(trade.get("lots") or ""), str(trade.get("price") or ""),
        ])
        return f"legacy-{sha256(raw.encode('utf-8')).hexdigest()[:16]}"

    def _ensure_trade_ids(self) -> bool:
        changed = False
        positions = ((self.config.get("trade_plan") or {}).get("positions") or {})
        for code, position in positions.items():
            history = position.get("trade_history") or []
            for index, trade in enumerate(history):
                if not trade.get("id"):
                    trade["id"] = self._legacy_trade_id(str(code), trade, index)
                    changed = True
            if history:
                position["last_report"] = history[-1]
        return changed

    def _persist_monitor_state(self) -> None:
        save_monitor_state(alerts=self.alerts, cooldowns=self.cooldowns, alert_zones=self.alert_zones)

    def _alerts_for_date(self, date_text: str) -> list[dict[str, Any]]:
        return [alert for alert in self.alerts if str(alert.get("created_at", "")).startswith(date_text)]

    def snapshot(self) -> dict[str, Any]:
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        with self._lock:
            positions = ((self.config.get("trade_plan") or {}).get("positions") or {})
            ledgers = {
                str(code): replay_position(position, as_of=today)
                for code, position in positions.items()
            }
            alert_dates = sorted(
                {str(alert.get("created_at", ""))[:10] for alert in self.alerts if alert.get("created_at")},
                reverse=True,
            )
            return {
                "symbols": list(self.symbols),
                "current_symbol": self.current_symbol,
                "latest": self.latest,
                "series": self.series,
                "quotes": {
                    str(symbol["code"]): quote_view(getattr(self, "quotes", {}).get(str(symbol["code"])), now, self.config)
                    for symbol in self.symbols
                },
                "market_session": market_session(now, self.config),
                "quote_monitor": dict(getattr(self, "quote_monitor", {})),
                "alerts": list(reversed(self._alerts_for_date(today)[-100:])),
                "alert_dates": alert_dates,
                "config": {
                    "poll_interval_seconds": self.config.get("poll_interval_seconds"),
                    "timeframes": self.config.get("timeframes", []),
                    "kdj": self.config.get("kdj", {}),
                    "kdj_alerts": self.config.get("kdj_alerts", {}),
                    "price_alerts": self.config.get("price_alerts", {}),
                    "observation_discipline": self.config.get("observation_discipline", {}),
                    "web": self.config.get("web", {}),
                    "trade_plan": self.config.get("trade_plan", {}),
                    "trade_ledgers": ledgers,
                },
            }

    def alerts_for_date(self, date_text: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self._alerts_for_date(date_text)[-100:]))

    def discard_alert(
        self,
        symbol: str,
        created_at: str,
        *,
        timeframe: Optional[str] = None,
    ) -> bool:
        """Delete one invalid alert without retaining its superseded values."""
        with self._lock:
            original_size = len(self.alerts)
            self.alerts = [
                alert for alert in self.alerts
                if not (
                    str(alert.get("symbol")) == str(symbol)
                    and str(alert.get("created_at")) == str(created_at)
                    and (timeframe is None or str(alert.get("timeframe")) == str(timeframe))
                )
            ]
            removed = len(self.alerts) != original_size
            if removed:
                zone_key = f"{symbol}:{timeframe}" if timeframe else None
                if zone_key:
                    self.alert_zones.pop(zone_key, None)
                    self.cooldowns.pop(zone_key, None)
                self._persist_monitor_state()
            return removed

    def add_symbol(self, code: str, name: Optional[str] = None) -> dict[str, str]:
        normalized = code.strip()
        if not normalized:
            raise ValueError("股票代码不能为空")

        with self._lock:
            existing = next((item for item in self.symbols if item["code"] == normalized), None)
            if existing:
                self.current_symbol = normalized
                normalized_name = str(name or "").strip()
                if normalized_name and normalized_name != str(existing.get("name") or ""):
                    existing["name"] = normalized_name
                    self.config["symbols"] = self.symbols
                    save_config(self.config)
                    add_correction_audit(normalized, "symbol", ["name"], "replace")
                return existing

            symbol = {"code": normalized, "name": name or normalized}
            self.symbols.append(symbol)
            self.current_symbol = normalized
            self.config["symbols"] = self.symbols
            save_config(self.config)
            return symbol

    def update_symbol_name(self, code: str, name: str) -> dict[str, str]:
        normalized_name = str(name or "").strip()
        if not normalized_name:
            raise ValueError("股票名称不能为空")
        with self._lock:
            symbol = next((item for item in self.symbols if str(item.get("code")) == str(code)), None)
            if symbol is None:
                raise ValueError("股票不在观察列表中")
            symbol["name"] = normalized_name
            self.config["symbols"] = self.symbols
            save_config(self.config)
        add_correction_audit(str(code), "symbol", ["name"], "replace")
        return symbol

    def remove_symbol(self, code: str) -> None:
        with self._lock:
            if current_account_id() != OWNER:
                positions = (self.config.get("trade_plan") or {}).get("positions") or {}
                pos = next((v for k, v in positions.items() if str(k) == code), {})
                ledger = replay_position(pos)
                if ledger["total_lots"] or ledger["pending_core_buyback_lots"]:
                    raise ValueError("该股票仍有持仓或待回补，不能直接停止监控；请先核对交易状态")
            self.symbols = [item for item in self.symbols if item["code"] != code]
            self.config["symbols"] = self.symbols
            if self.current_symbol == code:
                self.current_symbol = self.symbols[0]["code"] if self.symbols else ""
            self.latest.pop(code, None)
            self.series.pop(code, None)
            getattr(self, "quotes", {}).pop(code, None)
            for key, rule in (self.config.get("price_alerts") or {}).items():
                if str(key) == code:
                    rule["enabled"] = False
            save_config(self.config)

    def switch_symbol(self, code: str) -> None:
        with self._lock:
            if not any(item["code"] == code for item in self.symbols):
                raise ValueError("股票不在观察列表中")
            self.current_symbol = code

    def update_latest(self, symbol: str, timeframe: str, data: dict[str, Any]) -> None:
        with self._lock:
            self.latest.setdefault(symbol, {})[timeframe] = data

    def update_quotes(self, quotes: dict, *, error: Optional[str] = None) -> None:
        from math import isfinite

        now = datetime.now()
        with self._lock:
            if not hasattr(self, "quotes"):
                self.quotes = {}
            watched = {str(item["code"]) for item in self.symbols}
            for code, quote in quotes.items():
                if str(code) not in watched:
                    continue
                stamp = quote_time(quote.get("timestamp"))
                old_stamp = quote_time(self.quotes.get(str(code), {}).get("timestamp"))
                try:
                    price = float(quote["price"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not isfinite(price) or price <= 0 or not stamp or stamp > now + timedelta(seconds=30):
                    continue
                if old_stamp and stamp < old_stamp:
                    continue
                self.quotes[str(code)] = dict(quote)
            self.quote_monitor = {"checked_at": now.isoformat(timespec="seconds"), "error": error}

    def _sale_terms(self, code: str, position: dict, day: str, price: float,
                    prior: Optional[dict] = None) -> Optional[dict]:
        """Use only a matching session's comparison base, including for backfills."""
        from .trading_calendar import next_session
        rule = position.get("reverse_t") or {}
        if not (rule.get("enabled") and rule.get("adaptive_buyback")):
            return None
        rows = (self.series.get(code) or {}).get("1d") or []
        dated = {str(r.get("timestamp") or r.get("date") or "")[:10]: r for r in rows}
        days = sorted(d for d in dated if d and d < day)
        quote = self.quotes.get(code) or {}
        stamp = quote_time(quote.get("timestamp"))
        base = (prior or {}).get("previous_close")
        if not base and stamp and stamp.date().isoformat() == day:
            base = quote.get("previous_close")
        if not base and days and next_session(days[-1], self.config) == day:
            base = dated[days[-1]].get("close")
        try:
            previous = float(base or 0)
        except (TypeError, ValueError):
            previous = 0
        return buyback_terms(rule, price, previous, [dated[d] for d in days[-6:]])

    def report_trade(self, code: str, side: str, lots: int, price: Optional[float] = None,
                     note: Optional[str] = None, bucket: str = "auto",
                     confirm_duplicate: bool = False, stop_loss: Optional[float] = None,
                     trade_date: Optional[str] = None, buyback_sell_ids: Optional[list[str]] = None,
                     preview: bool = False, expected_revision: Optional[str] = None) -> dict[str, Any]:
        side = side.strip().lower()
        if side not in {"buy", "sell"}:
            raise ValueError("side 必须是 buy 或 sell")
        if lots <= 0:
            raise ValueError("lots 必须大于 0")
        if price is None or not isfinite(float(price)) or float(price) <= 0:
            raise ValueError("price 必须是有效成交价")

        with self._lock:
            now = datetime.now()
            today = now.date().isoformat()
            actual_day = trade_date if trade_date is not None else today
            try:
                valid_date = isinstance(actual_day, str) and date.fromisoformat(actual_day).isoformat() == actual_day and actual_day <= today
            except ValueError:
                valid_date = False
            if not valid_date:
                raise ValueError("成交日期须为YYYY-MM-DD且不晚于今天")
            from .trading_calendar import calendar_status
            calendar = calendar_status(actual_day, self.config)
            if trade_date is not None and calendar["verified"] and not calendar["is_session"]:
                raise ValueError("成交日期不是A股交易日")
            positions = ((self.config.get("trade_plan") or {}).get("positions") or {})
            position_key = next((key for key in positions if str(key) == code), code)
            pos = deepcopy(positions.get(position_key) or {})
            normalized_bucket = str(bucket or "auto").strip().lower()
            if normalized_bucket not in {"auto", "core", "tactical"}:
                raise ValueError("bucket 必须是 auto、core 或 tactical")
            terms = (self._sale_terms(code, pos, actual_day, float(price))
                     if side == "sell" and normalized_bucket != "tactical" else None)
            revision = sha256(json.dumps([pos, today, code, side, lots, float(price), note, normalized_bucket,
                                          actual_day, confirm_duplicate, stop_loss, buyback_sell_ids, terms],
                                         sort_keys=True, default=str).encode()).hexdigest()
            if expected_revision is not None and expected_revision != revision:
                raise TradePreviewChanged("成交内容或账本已变化，请重新预览后再提交")

            # A first trade must start from an explicit empty ledger. Otherwise
            # the compatibility summary becomes the next replay's opening and
            # incorrectly counts this first buy twice.
            if not pos.get("opening") and not pos.get("trade_history") and not (
                pos.get("base_lots_remaining", pos.get("base_lots", 0)) or pos.get("t_lots_held", 0)
            ):
                pos["opening"] = {"as_of": actual_day,
                                  "core_lots": 0, "t_lots": 0, "cost_per_share": 0}
            if actual_day < str((pos.get("opening") or {}).get("as_of") or "1900-01-01")[:10]:
                raise ValueError("成交日期早于起始账本，不能补录")

            if stop_loss is not None:
                if side != "buy":
                    raise ValueError("卖出成交不能修改买入止损价")
                if pos.get("stop_loss_exempt") is True:
                    raise ValueError("该股票明确不设固定价格止损，请保留止损输入为空")
                error = entry_stop_error({"stop_loss": stop_loss}, float(price))
                if error:
                    raise ValueError(error)
                existing_stop = stop_price(pos)
                existing_lots = replay_position(pos, as_of=today)["total_lots"]
                if existing_lots and existing_stop is not None and float(stop_loss) < existing_stop:
                    raise ValueError("已有持仓止损不得随补仓下移；请保留原止损价")

            recorded_at = now.strftime("%Y-%m-%d %H:%M:%S")
            # Legacy readers use reported_at as execution date. A date-only fill
            # must not invent an intraday time; keep the write clock separately.
            reported_at = actual_day if trade_date is not None else recorded_at
            history = list(pos.get("trade_history") or [])
            if not confirm_duplicate:
                for existing in reversed(history):
                    if str(existing.get("reported_at") or "")[:10] != actual_day:
                        continue
                    existing_bucket = str(existing.get("bucket") or "auto").strip().lower()
                    same_bucket = (
                        existing_bucket == normalized_bucket
                        or "auto" in {existing_bucket, normalized_bucket}
                    )
                    if (
                        str(existing.get("side") or "").strip().lower() == side
                        and int(existing.get("lots") or 0) == lots
                        and abs(float(existing.get("price") or 0) - float(price)) < 0.0001
                        and same_bucket
                    ):
                        raise DuplicateTradeError(existing)

            fee = estimate_trade_fee(
                float(price), lots, fee_per_lot=float(pos.get("fee_per_lot", 5) or 5)
            )
            report = {
                "id": uuid4().hex,
                "side": side,
                "lots": lots,
                "price": float(price),
                "fee": round(fee, 2),
                "note": note,
                "reported_at": reported_at,
                "recorded_at": recorded_at,
            }
            if normalized_bucket != "auto":
                report["bucket"] = normalized_bucket
            matched_batches = []
            if buyback_sell_ids is not None and (
                not isinstance(buyback_sell_ids, list) or not buyback_sell_ids
                or any(not isinstance(item, str) or not item for item in buyback_sell_ids)
                or len(set(buyback_sell_ids)) != len(buyback_sell_ids)
                or side != "buy" or normalized_bucket != "core"
            ):
                raise ValueError("指定回补批次须为核心仓买入，卖出ID不能为空或重复")
            if side == "buy":
                report["stop_loss"] = float(stop_loss) if stop_loss is not None else stop_price(pos)
                # Pin fills at an agreed buyback price to their sale(s). Persist the
                # IDs so changing a watch later cannot re-pair historical fills.
                rule = pos.get("reverse_t") or {}
                if rule.get("enabled") and normalized_bucket != "tactical":
                    before_buy = replay_position(pos, as_of=actual_day, strict=True)
                    matched_ids = [
                        row["sell_trade_id"] for row in pending_buyback_layers(rule, before_buy)
                        if abs(row["profit_buyback"] - float(price)) < 0.0001
                    ]
                    batches = before_buy["pending_core_buyback_batches"]
                    if buyback_sell_ids is not None:
                        selected = [row for row in batches if row["sell_trade_id"] in buyback_sell_ids]
                        if len(selected) != len(buyback_sell_ids) or sum(row["lots"] for row in selected) < lots:
                            raise ValueError("指定卖出批次当天不存在、已补完或手数不足")
                        matched_ids = buyback_sell_ids
                    auto_tactical = normalized_bucket == "auto" and any(word in (note or "") for word in ("T仓", "机动"))
                    if not auto_tactical:
                        batches = sorted(batches, key=lambda row: row["sell_trade_id"] not in matched_ids)
                        remaining = lots
                        for row in batches:
                            if remaining <= 0:
                                break
                            taken = min(remaining, row["lots"])
                            matched_batches.append({**row, "lots": taken})
                            remaining -= taken
                        if matched_batches:
                            report["buyback_sell_ids"] = [row["sell_trade_id"] for row in matched_batches]
                elif buyback_sell_ids is not None:
                    raise ValueError("当前没有启用反T回补规则")
            if side == "sell":
                if terms:
                    report["buyback_terms"] = terms
                before_sale = replay_position(pos, as_of=actual_day, strict=True)
                bucket_lots = (
                    int(before_sale.get("total_lots", 0) or 0)
                    if normalized_bucket == "auto" else
                    int(before_sale.get(f"{normalized_bucket}_lots", 0) or 0)
                )
                if bucket_lots > 0 and lots == bucket_lots:
                    # Selling an entire selected position is a completed exit,
                    # not a reverse-T layer that the user must buy back later.
                    report["position_exit"] = True
                if actual_day == today and pos.get("stop_loss_exempt") is not True and stop_latched(
                    pos, (load_runtime_state().get("stop_loss_breaches") or {}).get(code)
                ):
                    # Selling only the unlocked part is still a risk exit, not
                    # a reverse-T layer to replenish while tomorrow's shares lock.
                    report["position_exit"] = True
            # Keep an append-only record so next-day guidance can use today's
            # actual executions instead of inferring them from current totals.
            index = next((i for i, row in enumerate(history) if str(row.get("reported_at") or "")[:10] > actual_day), len(history))
            if any(str(row.get("reported_at") or "")[:10] <= actual_day for row in history[index:]):
                raise ValueError("现有成交流水的日期顺序不一致，请先核对再补录")
            history.insert(index, report)
            pos["trade_history"] = history
            ledger = replay_position(pos, as_of=today, strict=True)
            new_layer = next((row for row in pending_buyback_layers(pos.get("reverse_t") or {}, ledger)
                              if row.get("sell_trade_id") == report["id"]), None) if terms else None

            if stop_loss is not None:
                pos["stop_loss"] = float(stop_loss)
                pos["stop_loss_note"] = "本轮买入时明确录入的强制止损价，不因下跌或加仓自动放宽"
            pos["last_report"] = history[-1]
            apply_ledger_summary(pos, ledger)
            warning = entry_stop_error(pos, float(price)) if side == "buy" else None
            if not preview:
                updated = deepcopy(self.config)
                updated.setdefault("trade_plan", {}).setdefault("positions", {})[position_key] = pos
                save_config(updated)
                # Preserve references used by the account's running monitors.
                stored = self.config.setdefault("trade_plan", {}).setdefault("positions", {}).setdefault(position_key, {})
                stored.update(pos)
            return {**pos, "ledger": ledger, "risk_warning": warning, "recorded_trade": report,
                    "matched_buybacks": matched_batches, "new_buyback_layer": new_layer, "revision": revision}

    def correct_trade(
        self,
        code: str,
        trade_id: str,
        *,
        replacement: Optional[dict[str, Any]] = None,
        delete: bool = False,
    ) -> dict[str, Any]:
        replacement = replacement or {}
        allowed = {
            "side", "lots", "price", "fee", "note", "bucket", "reported_at",
            "position_exit",
        }
        unexpected = set(replacement) - allowed
        if unexpected:
            raise ValueError(f"不允许纠正字段：{', '.join(sorted(unexpected))}")
        if delete and replacement:
            raise ValueError("删除成交时不能同时提交替换字段")
        if not delete and not replacement:
            raise ValueError("至少提供一个需要纠正的字段")

        with self._lock:
            positions = ((self.config.get("trade_plan") or {}).get("positions") or {})
            position_key = next((key for key in positions if str(key) == str(code)), None)
            if position_key is None:
                raise ValueError("股票没有配置交易账本")
            pos = positions[position_key]
            history = deepcopy(pos.get("trade_history") or [])
            index = next((i for i, item in enumerate(history) if str(item.get("id")) == str(trade_id)), None)
            if index is None:
                raise ValueError("没有找到指定成交ID")
            changed_fields = list(replacement)
            if delete:
                history.pop(index)
                changed_fields = ["trade"]
            else:
                corrected = {**history[index], **replacement, "id": str(trade_id)}
                if "lots" in replacement and "fee" not in replacement:
                    corrected["fee"] = estimate_trade_fee(
                        float(corrected.get("price") or 0), float(corrected["lots"]),
                        fee_per_lot=float(pos.get("fee_per_lot", 5) or 5),
                    )
                if "side" in corrected:
                    corrected["side"] = str(corrected["side"]).strip().lower()
                if "bucket" in corrected:
                    bucket = str(corrected["bucket"] or "auto").strip().lower()
                    if bucket not in {"auto", "core", "tactical"}:
                        raise ValueError("bucket 必须是 auto、core 或 tactical")
                    if bucket == "auto":
                        corrected.pop("bucket", None)
                    else:
                        corrected["bucket"] = bucket
                if {"price", "side", "reported_at", "bucket"}.intersection(replacement):
                    prior = corrected.pop("buyback_terms", None)
                    day = str(corrected["reported_at"])[:10]
                    if corrected["side"] == "sell" and corrected.get("bucket") != "tactical":
                        terms = self._sale_terms(
                            code, pos, day, float(corrected["price"]),
                            prior if day == str(history[index]["reported_at"])[:10] else None,
                        )
                        if terms:
                            corrected["buyback_terms"] = terms
                history[index] = corrected

            candidate = deepcopy(pos)
            candidate["trade_history"] = history
            ledger = replay_position(candidate, as_of=datetime.now().strftime("%Y-%m-%d"), strict=True)
            pos["trade_history"] = history
            pos["last_report"] = history[-1] if history else None
            apply_ledger_summary(pos, ledger)
            save_config(self.config)
            result = {**pos, "ledger": ledger}

        add_correction_audit(str(code), str(trade_id), changed_fields, "delete" if delete else "replace")
        return result

    def trade_ledgers(self, code: Optional[str] = None, as_of: Optional[str] = None) -> dict[str, Any]:
        cutoff = as_of or datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            positions = ((self.config.get("trade_plan") or {}).get("positions") or {})
            result = {
                str(key): replay_position(position, as_of=cutoff)
                for key, position in positions.items()
                if code is None or str(key) == str(code)
            }
        if code is not None and str(code) not in result:
            raise ValueError("股票没有配置交易账本")
        return result

    def update_position(self, code: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            trade_plan = self.config.setdefault("trade_plan", {})
            positions = trade_plan.setdefault("positions", {})
            position_key = next((key for key in positions if str(key) == code), code)
            pos = positions.setdefault(position_key, {})
            pos.update(kwargs)
            if "base_lots" in kwargs and "base_lots_remaining" not in pos:
                pos["base_lots_remaining"] = int(kwargs["base_lots"])
            self.config["trade_plan"] = trade_plan
            save_config(self.config)
            return pos

    def update_series(self, symbol: str, timeframe: str, data: list[dict[str, Any]]) -> None:
        with self._lock:
            self.series.setdefault(symbol, {})[timeframe] = data

    def should_alert(self, key: str, direction: str, cooldown_seconds: int) -> bool:
        now = datetime.now()
        with self._lock:
            current_zone = self.alert_zones.get(key)
            if current_zone == direction:
                return False

            last_time = self.cooldowns.get(key)
            if last_time and now - last_time < timedelta(seconds=cooldown_seconds):
                return False

            self.alert_zones[key] = direction
            self.cooldowns[key] = now
            self._persist_monitor_state()
            return True

    def clear_alert_zone(self, key: str) -> None:
        with self._lock:
            removed = self.alert_zones.pop(key, None)
            if removed is not None:
                self._persist_monitor_state()

    def add_alert(self, alert: dict[str, Any]) -> None:
        with self._lock:
            self.alerts.append(alert)
            self.alerts = self.alerts[-2000:]
            self._persist_monitor_state()


_states_lock = RLock()
_states: dict[str, AppState] = {OWNER: AppState()}


def account_state() -> AppState:
    account_id = current_account_id()
    with _states_lock:
        if account_id not in _states:
            _states[account_id] = AppState()
        return _states[account_id]


class AccountStateProxy:
    """Resolve the same API/strategy code against the authenticated account.

    ContextVars propagate through asyncio.to_thread and FastAPI's thread pool;
    manually created worker threads must explicitly copy their context.
    """
    def __getattr__(self, name: str):
        return getattr(account_state(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(account_state(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(account_state(), name)


state = AccountStateProxy()
