"""Validated settings edits that cannot overwrite a ledger or another account."""
from __future__ import annotations

import re
from copy import deepcopy
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .account_context import current_account_id
from .accounts import account_info
from .config import save_config
from .kdj_policy import kdj_alerts_enabled
from .state import state
from .stop_loss import entry_stop_error, stop_price
from .trade_ledger import apply_ledger_summary, replay_position


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Settings(StrictModel):
    pushplus_token: str | None = Field(None, max_length=200)
    strategy_notes: str | None = Field(None, max_length=4000)
    observation_capital_limit: float | None = Field(None, gt=0, le=10_000_000)
    candidate_digest_enabled: bool | None = None


class ReverseRules(StrictModel):
    enabled: bool | None = None
    allocation_ratio: float | None = Field(None, gt=0, le=0.5)
    sell_spike_ratio: float | None = Field(None, ge=0.001, le=0.10)
    buyback_gap_ratio: float | None = Field(None, ge=0.001, le=0.10)
    intraday_k_high: float | None = Field(None, ge=50, le=100)
    max_lots_per_trade: int | None = Field(None, ge=1, le=100)
    max_daily_cycles: int | None = Field(None, ge=1, le=20)


class Rules(StrictModel):
    kdj_enabled: bool | None = None
    threshold_mode: Literal["manual", "optimized"] | None = None
    kdj_lower: float | None = Field(None, ge=0, le=99)
    kdj_upper: float | None = Field(None, gt=0, le=100)
    entry_enabled: bool | None = None
    entry_price: float | None = Field(None, ge=0, le=100000)
    stop_loss: float | None = Field(None, ge=0, le=100000)
    target_sell: float | None = Field(None, ge=0, le=100000)
    reverse_t: ReverseRules | None = None


class Opening(StrictModel):
    as_of: date
    lots: int = Field(ge=0, le=100000)
    cost_per_share: float = Field(gt=0, le=100000)
    stop_loss: float | None = Field(None, gt=0, le=100000)
    confirm: bool = False


def _symbol(config: dict, code: str) -> dict:
    if not re.fullmatch(r"\d{6}", str(code)):
        raise ValueError("股票代码须为6位数字")
    symbol = next((s for s in config.get("symbols", []) if str(s["code"]) == code), None)
    if symbol is None:
        raise ValueError("请先将该股票添加到本账号的观察列表")
    return symbol


def _position(config: dict, code: str) -> dict:
    positions = config.setdefault("trade_plan", {}).setdefault("positions", {})
    key = next((k for k in positions if str(k) == code), code)
    return positions.setdefault(key, {"strategy_mode": "long_term", "trade_history": [], "fee_per_lot": 5})


def settings_view(config: dict) -> dict:
    from .notifier import get_pushplus_tokens
    from .observation_discipline import observation_discipline
    return {"account": account_info(), "pushplus_configured": bool(get_pushplus_tokens(config)),
            "strategy_notes": config.get("strategy_notes", ""),
            "observation_capital_limit": observation_discipline(config)["total_capital_limit"],
            "candidate_digest_enabled": bool(config.get("candidate_digest", {}).get("enabled", True)),
            "llm_enabled": bool(config.get("use_llm_advice", False)),
            "symbols": deepcopy(config.get("symbols", []))}


def update_settings(payload: dict) -> dict:
    values = Settings.model_validate(payload).model_dump(exclude_none=True, exclude_unset=True)
    with state._lock:
        config = deepcopy(state.config)
        if "pushplus_token" in values:
            token = values["pushplus_token"].strip()
            if token and not re.fullmatch(r"[A-Za-z0-9_-]{16,200}", token):
                raise ValueError("Pushplus凭据格式无效")
            config["pushplus"] = {"token": token, "tokens": [], "use_environment": False}
            channels = config.setdefault("alert", {}).setdefault("channels", [])
            if "pushplus" not in channels:
                channels.append("pushplus")
        if "strategy_notes" in values:
            config["strategy_notes"] = values["strategy_notes"]
        if "observation_capital_limit" in values:
            config.setdefault("observation_discipline", {})["total_capital_limit"] = values["observation_capital_limit"]
        if "candidate_digest_enabled" in values:
            config.setdefault("candidate_digest", {})["enabled"] = values["candidate_digest_enabled"]
        save_config(config)
        state.config = config
    return settings_view(config)


def rules_view(config: dict, code: str) -> dict:
    symbol = _symbol(config, code)
    position = next((v for k, v in (config.get("trade_plan", {}).get("positions", {})).items() if str(k) == code), {})
    rule = (config.get("symbol_rules") or {}).get(code) or {}
    price_rule = next((v for k, v in (config.get("price_alerts") or {}).items() if str(k) == code), {})
    kdj = config.get("kdj") or {}
    reverse = dict(position.get("reverse_t") or {})
    if "allocation_ratio" in reverse:
        reverse["allocation_ratio"] = min(0.5, max(0.0, float(reverse["allocation_ratio"])))
    return {"code": code, "name": symbol.get("name") or code,
            "kdj_enabled": kdj_alerts_enabled(config, code),
            "threshold_mode": rule.get("threshold_mode", "optimized"),
            "kdj_lower": rule.get("kdj_lower", kdj.get("lower", 20)),
            "kdj_upper": rule.get("kdj_upper", kdj.get("upper", 80)),
            "entry_enabled": bool(price_rule.get("enabled", bool(price_rule))),
            "entry_price": price_rule.get("target_price", 0),
            "stop_loss": stop_price(position) or price_rule.get("stop_loss", 0),
            "stop_loss_exempt": position.get("stop_loss_exempt") is True,
            "target_sell": position.get("target_sell", 0),
            "reverse_t": {key: reverse.get(key, default) for key, default in {
                "enabled": False, "allocation_ratio": 0.3, "sell_spike_ratio": 0.02,
                "buyback_gap_ratio": 0.015, "intraday_k_high": 80,
                "max_lots_per_trade": 1, "max_daily_cycles": 1}.items()},
            "ledger": replay_position(position)}


def update_rules(code: str, payload: dict) -> dict:
    values = Rules.model_validate(payload).model_dump(exclude_none=True, exclude_unset=True)
    with state._lock:
        config = deepcopy(state.config)
        symbol = _symbol(config, code)
        rule = config.setdefault("symbol_rules", {}).setdefault(code, {})
        for key in ("kdj_enabled", "threshold_mode", "kdj_lower", "kdj_upper"):
            if key in values:
                rule[key] = values[key]
        kdj = config.get("kdj") or {}
        if rule.get("kdj_lower", kdj.get("lower", 20)) >= rule.get("kdj_upper", kdj.get("upper", 80)):
            raise ValueError("K值低位阈值必须小于高位阈值")
        pos = _position(config, code)
        ledger = replay_position(pos, strict=True)
        held = int(ledger["total_lots"])
        if "stop_loss" in values:
            new_stop = values["stop_loss"]
            if abs(new_stop - round(new_stop, 2)) > 1e-8:
                raise ValueError("止损价最多两位小数")
            if pos.get("stop_loss_exempt") is True and new_stop:
                raise ValueError("本股票已有明确止损豁免，本页面不隐式更改该约定")
            old_stop = stop_price(pos)
            if held and old_stop and new_stop < old_stop:
                raise ValueError("持仓期间不能下移或取消已确认止损")
            pos["stop_loss"] = new_stop
        if "target_sell" in values:
            pos["target_sell"] = values["target_sell"]
            # Do not silently move the owner's separate full-exit strategy.
        if "reverse_t" in values:
            reverse = pos.setdefault("reverse_t", {})
            reverse.update(values["reverse_t"])
            reverse.setdefault("quota_rounding", "nearest")
            reverse.setdefault("protective_buyback_enabled", False)
            if reverse.get("enabled") and not pos.get("stop_loss_exempt") and not stop_price(pos):
                raise ValueError("启用反T前须设置本股票的止损价；不会继承其他账号的止损豁免")
        price_rules = config.setdefault("price_alerts", {})
        price_key = next((k for k in price_rules if str(k) == code), code)
        entry = price_rules.setdefault(price_key, {"enabled": False, "name": symbol.get("name") or code,
                                                   "lots": 1, "only_when_flat": True})
        if "entry_price" in values:
            entry["target_price"] = values["entry_price"]
        if "entry_enabled" in values:
            entry["enabled"] = values["entry_enabled"]
        if "stop_loss" in values:
            entry["stop_loss"] = values["stop_loss"]
        if entry.get("enabled"):
            error = entry_stop_error(entry, float(entry.get("target_price") or 0))
            if error:
                raise ValueError(error)
        save_config(config)
        state.config = config
        # A newly chosen threshold must be reevaluated, not suppressed by the
        # previous threshold's zone; this changes no other account's cooldown.
        for key in list(state.alert_zones):
            if key.startswith(code + ":"):
                state.alert_zones.pop(key, None)
                state.cooldowns.pop(key, None)
        state._persist_monitor_state()
    return rules_view(config, code)


def initialize_opening(code: str, payload: dict) -> dict:
    value = Opening.model_validate(payload)
    if not value.confirm or value.as_of > date.today():
        raise ValueError("须确认起始持仓，日期不能晚于今天")
    with state._lock:
        config = deepcopy(state.config)
        _symbol(config, code)
        pos = _position(config, code)
        if pos.get("opening") or pos.get("trade_history") or replay_position(pos)["total_lots"]:
            raise ValueError("已有起始仓位或成交，不能覆盖；后续变化请录入成交")
        if value.stop_loss is not None:
            pos["stop_loss"] = value.stop_loss
        if value.lots:
            error = entry_stop_error(pos, value.cost_per_share)
            if error:
                raise ValueError(error)
        pos["opening"] = {"as_of": value.as_of.isoformat(), "core_lots": value.lots,
                          "t_lots": 0, "cost_per_share": value.cost_per_share}
        ledger = replay_position(pos, strict=True)
        apply_ledger_summary(pos, ledger)
        save_config(config)
        state.config = config
    return {"ok": True, "ledger": ledger}
