from __future__ import annotations

from decimal import Decimal
from math import floor, isfinite
from typing import Any, Optional


def _day(value: Any) -> str:
    return str(value or "")[:10]


def _round_price(value: float) -> float:
    return round(max(0.0, float(value)) + 1e-9, 2)


def _floor_price(value: float) -> float:
    """Round a buy limit down to the A-share one-cent tick."""
    return floor(max(0.0, float(value)) * 100 + 1e-9) / 100


def _base_gap(rule: dict) -> float:
    return min(0.10, max(0.001, float(rule.get("buyback_gap_ratio") or 0.015)))


def buyback_terms(rule: dict, sale: float, previous_close: Optional[float],
                  prior_bars: list[dict]) -> dict:
    """Freeze the *sale's* tier, never the day's high or a later day's quote."""
    terms = {"gap": _base_gap(rule)}
    if not rule.get("adaptive_buyback"):
        return terms
    if not previous_close or not isfinite(previous_close) or previous_close <= 0:
        return {**terms, "review": "卖出日前收缺失，无法确认涨幅档位"}
    terms["previous_close"] = previous_close
    price, base = Decimal(str(sale)), Decimal(str(previous_close))
    if price > base * Decimal("1.03"):
        terms["gap"] = 0.02
    if price > base * Decimal("1.04"):
        # A range is context for review, not a forecast of a post-sale drawdown.
        bars = prior_bars[-6:]
        try:
            ranges = [(float(b["high"]) - float(b["low"])) / float(a["close"])
                      for a, b in zip(bars, bars[1:])]
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            ranges = []
        detail = (f"此前5日平均振幅{sum(ranges) / 5:.2%}"
                  if len(ranges) == 5 and all(isfinite(x) and x >= 0 for x in ranges)
                  else "此前5日振幅数据不足")
        terms["review"] = f"卖出涨幅超过4%，{detail}，2%仅供复核"
    return terms


def pending_buyback_layers(config: dict, ledger: dict) -> list[dict]:
    watch = config.get("buyback_watch") or {}
    prices = watch.get("prices") or {}
    reference_lows = watch.get("reference_lows") or {}
    review_only = watch.get("review_only") or {}
    layers = []
    for batch in ledger.get("pending_core_buyback_batches") or []:
        sell_price = float(batch["sell_price"])
        sale_id = batch.get("sell_trade_id")
        terms = batch.get("buyback_terms") or {}
        gap = terms.get("gap", _base_gap(config))
        layers.append({
            "sell_reference": _round_price(sell_price),
            "sell_date": batch.get("sell_date"),
            "sell_trade_id": sale_id,
            "lots": int(batch.get("lots") or 1),
            "profit_buyback": float(prices[sale_id]) if sale_id in prices else _floor_price(sell_price * (1 - gap)),
            "watched": sale_id in prices,
        })
        # A lower reference describes a price zone. It must not suppress a
        # quote that gaps below the zone or create a second batch of shares.
        low = reference_lows.get(sale_id)
        if (sale_id in prices and isinstance(low, (int, float)) and not isinstance(low, bool)
                and 0 < low < layers[-1]["profit_buyback"]):
            layers[-1]["buyback_reference_low"] = _round_price(low)
        if sale_id in review_only:
            layers[-1].update(review_only=True, armed_on=str(review_only[sale_id]))
        elif sale_id not in prices and terms.get("review"):
            layers[-1].update(review_only=True, armed_on=batch["sell_date"], review_reason=terms["review"])
        if terms and sale_id not in prices:
            layers[-1]["target_gap_ratio"] = gap
    if layers and all(layer["watched"] for layer in layers):
        layers.sort(key=lambda layer: layer["profit_buyback"], reverse=True)
    return layers


def watched_buybacks(config: dict, ledger: dict) -> list[dict]:
    """Only explicit price overrides; not the full outstanding inventory."""
    return sorted(
        (row for row in pending_buyback_layers(config, ledger) if row["watched"]),
        key=lambda row: row["profit_buyback"], reverse=True,
    )


def buyback_restore_lots(ledger: dict) -> int:
    """Restore actual sold inventory, not a stale watch or expansion target."""
    return int(ledger.get("total_lots", 0) or 0) + int(ledger.get("pending_core_buyback_lots", 0) or 0)


def format_buyback_price(row: dict) -> str:
    low = row.get("buyback_reference_low")
    high = row["profit_buyback"]
    return f"{low:.2f}–{high:.2f}" if low is not None else f"{high:.2f}"


def format_buyback_layer(row: dict, *, current_price: Optional[float] = None) -> str:
    if row.get("review_only"):
        reason = f"；{row['review_reason']}" if row.get("review_reason") else ""
        return (f"{row['sell_date']} 卖出 {row['sell_reference']:.2f} 元"
                f" → {row['profit_buyback']:.2f} 元到价观察，{row['lots']} 手{reason}；不是买入指令")
    note = ""
    low = row.get("buyback_reference_low")
    if low is not None:
        note = ("（当前已低于区间）" if current_price is not None and current_price < low
                else f"（{row['profit_buyback']:.2f} 元及以下提醒）")
    return (f"{row['sell_date']} 卖出 {row['sell_reference']:.2f} 元"
            f" → 回补 {format_buyback_price(row)} 元，{row['lots']} 手{note}")


def _mean(values: list[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _prepared_daily(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for item in series:
        try:
            result.append({
                "date": _day(item.get("timestamp") or item.get("date")),
                "close": float(item["close"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "k": float(item.get("k", 0) or 0),
                "d": float(item.get("d", 0) or 0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return sorted((item for item in result if item["date"]), key=lambda item: item["date"])[-120:]


def _prepared_intraday(series: list[dict[str, Any]], day: str) -> list[dict[str, Any]]:
    result = []
    for item in series:
        timestamp = str(item.get("timestamp") or item.get("datetime") or "")
        if _day(timestamp) != day:
            continue
        try:
            result.append({
                "timestamp": timestamp,
                "close": float(item["close"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "k": float(item.get("k", 0) or 0),
                "d": float(item.get("d", 0) or 0),
                "j": float(item.get("j", 0) or 0),
                "complete": item.get("complete") is not False,
            })
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(result, key=lambda item: item["timestamp"])


def _atr(bars: list[dict[str, Any]], period: int = 14) -> float:
    if len(bars) < 2:
        return 0.0
    ranges = []
    for index in range(max(1, len(bars) - period), len(bars)):
        current = bars[index]
        previous_close = float(bars[index - 1]["close"])
        ranges.append(max(
            float(current["high"]) - float(current["low"]),
            abs(float(current["high"]) - previous_close),
            abs(float(current["low"]) - previous_close),
        ))
    return float(_mean(ranges) or 0.0)


def build_reverse_t_plan(
    *,
    position: dict[str, Any],
    ledger: dict[str, Any],
    daily_series: list[dict[str, Any]],
    intraday_series: Optional[list[dict[str, Any]]] = None,
    decision_date: str,
    execution_enabled: bool = False,
) -> dict[str, Any]:
    """Build a sell-first reverse-T plan without changing the confirmed ledger."""
    config = position.get("reverse_t") or {}
    enabled = bool(config.get("enabled", False))
    ratio = min(0.5, max(0.0, float(config.get("allocation_ratio", 0.20) or 0.20)))
    buyback_gap_ratio = _base_gap(config)
    sell_spike_ratio = min(0.10, max(0.001, float(config.get("sell_spike_ratio", 0.020) or 0.020)))
    # The ledger target includes outstanding reverse-T buybacks.  Selling old
    # shares must not shrink the quota before those shares have been restored.
    target_lots = max(int(ledger.get("core_target_lots", 0) or 0), int(ledger.get("core_lots", 0) or 0))
    quota_rounding = "nearest" if config.get("quota_rounding") == "nearest" else "floor"
    rounding_offset = 0.5 if quota_rounding == "nearest" else 0.0
    quota_lots = floor(target_lots * ratio + rounding_offset + 1e-9)
    core_floor_lots = target_lots - quota_lots
    if config.get("fixed_quota_lots") is not None:
        quota_lots = min(target_lots, max(0, int(config.get("fixed_quota_lots") or 0)))
        ratio = quota_lots / target_lots if target_lots else 0.0
        quota_rounding = "fixed"
    if config.get("core_floor_lots") is not None:
        core_floor_lots = min(target_lots, max(0, int(config.get("core_floor_lots") or 0)))
    max_per_trade = max(1, int(config.get("max_lots_per_trade", 1) or 1))
    max_daily_cycles = max(1, int(config.get("max_daily_cycles", 1) or 1))
    trend_filter_enabled = bool(config.get("trend_filter_enabled", False))
    k_high = float(config.get("intraday_k_high", 80) or 80)
    protective_buyback_enabled = bool(config.get("protective_buyback_enabled", False))
    daily = _prepared_daily(daily_series)
    intraday = _prepared_intraday(intraday_series or [], decision_date)

    plan: dict[str, Any] = {
        "enabled": enabled,
        "mode": "simple_spike_reverse_t",
        "quota_kind": "existing_core_shares_operational_quota",
        "allocation_ratio": ratio,
        "quota_basis_lots": target_lots,
        "quota_rounding": quota_rounding,
        "buyback_gap_ratio": round(buyback_gap_ratio, 6),
        "sell_spike_ratio": round(sell_spike_ratio, 6),
        "quota_lots": quota_lots,
        "core_floor_lots": core_floor_lots,
        "total_position_lots": int(ledger.get("total_lots", 0) or 0),
        "buyback_restore_lots": buyback_restore_lots(ledger),
        "completed_roundtrip_cycles": int(ledger.get("completed_core_roundtrip_events", 0) or 0),
        "completed_roundtrip_lots": int(ledger.get("completed_core_roundtrip_lots", 0) or 0),
        "completed_roundtrip_net_pnl": float(ledger.get("core_roundtrip_net_pnl", 0) or 0),
        "max_lots_per_trade": max_per_trade,
        "max_daily_cycles": max_daily_cycles,
        "trend_filter_enabled": trend_filter_enabled,
        "protective_buyback_enabled": protective_buyback_enabled,
        "rule": {
            "summary": (
                f"价格较前收冲高约{sell_spike_ratio * 100:.1f}%，"
                f"且10分钟K从{k_high:g}以上拐头时最多卖出{max_per_trade}手；不使用MA均线。"
            ),
        },
        "signal": {},
        "decision": {
            "status": "disabled" if not enabled else "watch",
            "action": "hold",
            "max_lots": 0,
            "summary": "反T功能未开启。" if not enabled else "等待价格冲高和10分钟K高位拐头。",
        },
        "price_plan": None,
        "cancel_conditions": [],
    }
    if not enabled:
        return plan
    if config.get("adaptive_buyback"):
        plan["buyback_policy"] = (
            f"按卖价较前收涨幅分档：≤3%回补价差{buyback_gap_ratio:.1%}，"
            "超过3%用2%，超过4%仅按2%提示复核；指定价优先。"
        )

    # Retain the original MA trend filter as a parked, configurable rule.
    # It is calculated for future review but does not affect execution while
    # trend_filter_enabled is false.
    short_window = max(2, int(config.get("trend_ma_short", 20) or 20))
    long_window = max(short_window + 1, int(config.get("trend_ma_long", 60) or 60))
    slope_days = max(1, int(config.get("trend_slope_days", 5) or 5))
    closes = [float(item["close"]) for item in daily]
    enough_daily = len(closes) >= long_window
    ma_short = _mean(closes[-short_window:]) if enough_daily else None
    ma_long = _mean(closes[-long_window:]) if enough_daily else None
    prior_values = closes[-short_window - slope_days:-slope_days] if len(closes) >= short_window + slope_days else []
    prior_ma_short = _mean(prior_values)
    latest_daily = daily[-1] if daily else None
    uptrend = bool(
        latest_daily and ma_short is not None and ma_long is not None and prior_ma_short is not None
        and float(latest_daily["close"]) > ma_short > ma_long
        and ma_short > prior_ma_short
    )
    plan["trend"] = {
        "filter_enabled": trend_filter_enabled,
        "passed": uptrend,
        "close": round(float(latest_daily["close"]), 4) if latest_daily else None,
        "ma_short": round(float(ma_short), 4) if ma_short is not None else None,
        "ma_long": round(float(ma_long), 4) if ma_long is not None else None,
        "ma_short_prior": round(float(prior_ma_short), 4) if prior_ma_short is not None else None,
    }
    if trend_filter_enabled:
        plan["rule"]["summary"] = (
            f"备用趋势过滤已启用；在价格较前收冲高约{sell_spike_ratio * 100:.1f}%、"
            f"10分钟K从{k_high:g}以上拐头时最多卖出{max_per_trade}手。"
        )

    atr = _atr(daily)
    protection_spread = max(
        float(config.get("min_protection_amount", 0.20) or 0.20),
        atr * float(config.get("atr_protection_fraction", 0.20) or 0.20),
    )
    pending = int(ledger.get("pending_core_buyback_lots", 0) or 0)
    layers = pending_buyback_layers(config, ledger)
    active_batch = next((row for row in layers if not row.get("review_only")), {})
    review_ids = {row["sell_trade_id"] for row in layers if row.get("review_only")}
    reference_sell = active_batch.get("sell_reference", ledger.get("pending_core_sell_reference_price"))
    active_batch_lots = int(active_batch.get("lots", pending) or pending)
    latest_intraday = intraday[-1] if intraday else None

    # Outstanding sell-first lots occupy only their matching part of the
    # operational quota.  A 2-lot quota with 1 lot still waiting to buy back
    # therefore retains 1 lot for a later, independent signal.
    total_position_lots = int(ledger.get("total_lots", ledger.get("core_lots", 0)) or 0)
    sellable_core = int(ledger.get("sellable_core_lots_today", 0) or 0)
    remaining_quota_lots = max(0, quota_lots - pending)
    available_lots = max(0, min(
        remaining_quota_lots,
        sellable_core,
        total_position_lots - core_floor_lots,
    ))
    sell_cycles_today = sum(
        1
        for trade in position.get("trade_history") or []
        if _day(trade.get("reported_at")) == decision_date
        and str(trade.get("side") or "").lower() == "sell"
        and str(trade.get("bucket") or "core").lower() != "tactical"
    )
    buyback_cycles_today = int(ledger.get("completed_core_roundtrip_events_today", 0) or 0)
    cycles_today = max(sell_cycles_today, buyback_cycles_today)
    k_high = float(config.get("intraday_k_high", 80) or 80)
    previous_close = float(daily[-1]["close"]) if daily else None
    current = float(latest_intraday["close"]) if latest_intraday else None
    prior_intraday = intraday[-2] if len(intraday) >= 2 else None
    spike_price = _round_price(previous_close * (1.0 + sell_spike_ratio)) if previous_close is not None else None
    turn_down = bool(
        latest_intraday and prior_intraday
        and float(prior_intraday["k"]) >= k_high
        and float(latest_intraday["k"]) < float(prior_intraday["k"])
    )
    price_extended = bool(current is not None and spike_price is not None and current >= spike_price)
    plan["signal"] = {
        "intraday_date": _day(latest_intraday.get("timestamp")) if latest_intraday else None,
        "intraday_timestamp": latest_intraday.get("timestamp") if latest_intraday else None,
        "intraday_forming": latest_intraday.get("complete") is False if latest_intraday else False,
        "close": round(current, 4) if current is not None else None,
        "k": round(float(latest_intraday["k"]), 2) if latest_intraday else None,
        "d": round(float(latest_intraday["d"]), 2) if latest_intraday else None,
        "j": round(float(latest_intraday["j"]), 2) if latest_intraday else None,
        "previous_k": round(float(prior_intraday["k"]), 2) if prior_intraday else None,
        "turn_down_from_high": turn_down,
        "previous_close": round(previous_close, 4) if previous_close is not None else None,
        "spike_ratio": round(sell_spike_ratio, 6),
        "spike_price": spike_price,
        "price_extended": price_extended,
        "pending_buyback_lots": pending,
        "remaining_quota_lots": remaining_quota_lots,
        "available_lots": available_lots,
        "sell_cycles_today": sell_cycles_today,
        "buyback_cycles_today": buyback_cycles_today,
        "cycles_today": cycles_today,
    }
    sell_ready = (
        execution_enabled and (not trend_filter_enabled or uptrend) and turn_down and price_extended
        and available_lots > 0 and cycles_today < max_daily_cycles
    )

    def apply_sell_decision(*, existing_buyback_plan: Optional[dict] = None) -> None:
        lots = min(max_per_trade, available_lots)
        terms = buyback_terms(config, current, previous_close, daily)
        expected_buyback = _floor_price(float(current) * (1.0 - terms["gap"]))
        minimum_spread = float(current) - expected_buyback
        pending_note = (
            f"；已有{pending}手待补回，本次使用剩余{remaining_quota_lots}手额度"
            if pending else ""
        )
        plan["decision"] = {
            "status": "executable",
            "action": "sell_core_for_reverse_t",
            "max_lots": lots,
            "summary": (
                f"价格较前收冲高约{sell_spike_ratio * 100:.1f}%，"
                f"10分钟K从{int(k_high)}以上拐头，卖出{lots}手可卖老仓做反T{pending_note}。"
            ),
        }
        plan["price_plan"] = {
            "sell_limit": _round_price(float(current)),
            "expected_buyback": expected_buyback,
            "target_gap_ratio": round(terms["gap"], 6),
            "buyback_review": terms.get("review"),
            "minimum_spread": _round_price(minimum_spread),
            "existing_buyback_layers": layers,
        }
        if existing_buyback_plan:
            plan["price_plan"]["existing_buyback_order"] = existing_buyback_plan
        if protective_buyback_enabled:
            plan["price_plan"]["protective_buyback"] = _round_price(
                float(current) + protection_spread
            )
        resulting_pending = pending + lots
        quota_note = (
            f"新卖出后待补回达到{resulting_pending}/{quota_lots}手，额度占满；"
            "任一层补回前不再继续卖出"
            if resulting_pending >= quota_lots else
            f"新卖出后待补回达到{resulting_pending}/{quota_lots}手，仍余{quota_lots - resulting_pending}手额度"
        )
        plan["cancel_conditions"] = [
            f"低于{_round_price(float(current)):.2f}不追卖",
            "成交后必须按核心仓卖出录入，系统才能建立独立待补回层",
            quota_note,
        ]
        if protective_buyback_enabled:
            plan["cancel_conditions"].append(
                f"价格向上突破{plan['price_plan']['protective_buyback']:.2f}时执行保护性补回"
            )

    if pending > 0:
        if (
            int(ledger.get("total_lots", 0) or 0) == 0
            and bool(config.get("flat_exit_is_not_pending_buyback", False))
        ):
            plan["decision"] = {
                "status": "watch",
                "action": "wait_new_entry",
                "max_lots": 0,
                "summary": "当前已经完整止盈退出，不建立强制补回任务；等待下一次独立买入信号。",
            }
            plan["cancel_conditions"] = ["空仓期间不因上一笔卖出价格强行追回"]
            return plan
        if layers and not active_batch:
            if sell_ready:
                apply_sell_decision()
            else:
                plan["decision"] = {"status": "watch", "action": "review_core_buyback", "max_lots": 0,
                                    "summary": "待补回批次仅做价格观察，到价不生成买入建议。"}
                plan["price_plan"] = {"buyback_layers": layers}
            return plan
        open_buy_order = next((
            item for item in position.get("pending_orders") or []
            if str(item.get("status") or "open").lower() == "open"
            and str(item.get("side") or "").lower() == "buy"
            and str(item.get("bucket") or "core").lower() != "tactical"
            and item.get("linked_sell_trade_id") not in review_ids
        ), None)
        if open_buy_order:
            linked_sell_id = open_buy_order.get("linked_sell_trade_id")
            linked_batch = next((
                item for item in layers
                if linked_sell_id and str(item.get("sell_trade_id")) == str(linked_sell_id)
            ), None)
            if linked_batch:
                active_batch = linked_batch
                reference_sell = linked_batch["sell_reference"]
                active_batch_lots = int(linked_batch.get("lots", 1) or 1)
            lots = max(1, int(open_buy_order.get("lots", 1) or 1))
            buy_limit = _round_price(float(open_buy_order.get("limit_price", 0) or 0))
            formula_target = active_batch.get("profit_buyback")
            if formula_target is None and reference_sell is not None:
                formula_target = _floor_price(float(reference_sell) * (1.0 - buyback_gap_ratio))
            max_order_lots = min(lots, pending, active_batch_lots, max_per_trade)
            order_tolerance = max(
                0.05,
                float(reference_sell or buy_limit) * 0.002,
            )
            within_tolerance = bool(
                formula_target is not None
                and abs(buy_limit - formula_target) <= order_tolerance + 1e-9
            )
            plan["price_plan"] = {
                "execution": "existing_limit_buy",
                "watched": bool(active_batch.get("watched")),
                "sell_reference": _round_price(float(reference_sell)) if reference_sell is not None else None,
                "profit_buyback": formula_target,
                "target_gap_ratio": active_batch.get("target_gap_ratio", buyback_gap_ratio),
                "existing_order_price": buy_limit,
                "existing_order_gap_ratio": (
                    round((float(reference_sell) - buy_limit) / float(reference_sell), 6)
                    if reference_sell else None
                ),
                "order_within_tolerance": within_tolerance,
                "order_tolerance": _round_price(order_tolerance),
                "lots": lots,
                "order_id": open_buy_order.get("id"),
                "user_directed": True,
            }
            if active_batch.get("watched"):
                plan["price_plan"]["target_gap_ratio"] = round((reference_sell - formula_target) / reference_sell, 6)
            if "buyback_reference_low" in active_batch:
                plan["price_plan"]["buyback_reference_low"] = active_batch["buyback_reference_low"]
            target_label = "指定提醒位" if active_batch.get("watched") else "公式回补位"
            if execution_enabled and current is not None and formula_target is not None and current <= formula_target and max_order_lots > 0:
                price_note = ("价格已低于区间" if current < active_batch.get("buyback_reference_low", 0)
                              else f"价格已进入{target_label}{formula_target:.2f}元")
                plan["decision"] = {
                    "status": "executable",
                    "action": "manage_existing_buyback",
                    "max_lots": max_order_lots,
                    "summary": (
                        f"{price_note}，已有{buy_limit:.2f}元回补挂单，"
                        "不要新增第二张，先确认原单是否成交，未成交时只调整原单。"
                    ),
                }
            elif sell_ready:
                existing_buyback_plan = dict(plan["price_plan"])
                apply_sell_decision(existing_buyback_plan=existing_buyback_plan)
            else:
                relation = "属于同一合理回补区间" if within_tolerance else "不重复挂单"
                plan["decision"] = {
                    "status": "watch",
                    "action": "wait_limit_buy",
                    "max_lots": 0,
                    "summary": (
                        f"{target_label}{formula_target:.2f}元；已有{buy_limit:.2f}元回补{lots}手挂单，"
                        f"{relation}，继续等待。"
                    ),
                }
            if plan["decision"]["action"] != "sell_core_for_reverse_t":
                plan["cancel_conditions"] = [
                    "挂单成交或撤销后及时更新状态；未成交不得记入真实持仓",
                    f"当前待补回{pending}/{quota_lots}手，仍保留{remaining_quota_lots}手反T额度",
                ]
            return plan
        if reference_sell is None:
            plan["decision"] = {
                "status": "blocked",
                "action": "review",
                "max_lots": 0,
                "summary": "存在待补回仓位，但账本缺少对应卖出价，停止自动给价并人工复核。",
            }
            return plan
        target = _floor_price(float(reference_sell) * (1.0 - buyback_gap_ratio))
        target = active_batch.get("profit_buyback", target)
        minimum_spread = float(reference_sell) - target
        plan["price_plan"] = {
            "sell_reference": _round_price(float(reference_sell)),
            "profit_buyback": target,
            "target_gap_ratio": active_batch.get("target_gap_ratio", buyback_gap_ratio),
            "minimum_spread": _round_price(minimum_spread),
            "buyback_layers": layers,
            "watched": bool(active_batch.get("watched")),
        }
        if protective_buyback_enabled:
            plan["price_plan"]["protective_buyback"] = _round_price(
                float(reference_sell) + protection_spread
            )
        lots = min(pending, active_batch_lots, max_per_trade)
        if active_batch.get("watched"):
            plan["price_plan"]["target_gap_ratio"] = round(minimum_spread / reference_sell, 6)
        if "buyback_reference_low" in active_batch:
            plan["price_plan"]["buyback_reference_low"] = active_batch["buyback_reference_low"]
        if lots > 0 and execution_enabled and current is not None and current <= target:
            below_range = current < active_batch.get("buyback_reference_low", 0)
            price_note = "价格已低于区间" if below_range else "价格已回落到盈利回补位"
            plan["decision"] = {
                "status": "executable",
                "action": "buyback_core",
                "max_lots": lots,
                "summary": f"{price_note}，补回{lots}手核心仓，完成反T。",
            }
        elif (
            protective_buyback_enabled
            and execution_enabled
            and current is not None
            and current >= float(plan["price_plan"]["protective_buyback"])
        ):
            plan["decision"] = {
                "status": "executable",
                "action": "protective_buyback",
                "max_lots": lots,
                "summary": f"卖出后价格向上突破保护位，补回{lots}手，限制踏空损失。",
            }
        elif sell_ready:
            apply_sell_decision()
        else:
            daily_cycle_note = (
                f"今日已占用{cycles_today}轮反T额度，达到每日{max_daily_cycles}轮上限；"
                if cycles_today >= max_daily_cycles else ""
            )
            plan["decision"] = {
                "status": "watch",
                "action": "wait_buyback",
                "max_lots": lots,
                "summary": (
                    f"已有{pending}手待补回；反T总额度{quota_lots}手，仍有{remaining_quota_lots}手额度。"
                    f"{daily_cycle_note}没有新的冲高拐头信号时继续等待。"
                ),
            }
        if plan["decision"]["action"] != "sell_core_for_reverse_t":
            plan["cancel_conditions"] = [
                (
                    f"今日已达到{max_daily_cycles}轮反T上限，本交易日不再开启新的卖出层；"
                    "既有待补回层仍按各自目标价处理"
                    if cycles_today >= max_daily_cycles else
                    f"待补回已占满{quota_lots}手反T额度，任一层补回前不再卖出"
                    if remaining_quota_lots <= 0 else
                    f"可继续使用剩余{remaining_quota_lots}手额度，但必须重新满足冲高和10分钟K拐头信号"
                )
            ]
        return plan

    open_sell_order = next((
        item for item in position.get("pending_orders") or []
        if str(item.get("status") or "open").lower() == "open"
        and str(item.get("side") or "").lower() == "sell"
        and str(item.get("bucket") or "core").lower() != "tactical"
    ), None)
    if open_sell_order:
        lots = max(1, int(open_sell_order.get("lots", 1) or 1))
        sell_limit = _round_price(float(open_sell_order.get("limit_price", 0) or 0))
        configured_buyback = open_sell_order.get("conditional_buyback_price")
        terms = buyback_terms(config, sell_limit, previous_close, daily)
        expected_buyback = (
            _round_price(float(configured_buyback))
            if configured_buyback is not None
            else _floor_price(sell_limit * (1.0 - terms["gap"]))
        )
        plan["decision"] = {
            "status": "watch",
            "action": "wait_limit_sell",
            "max_lots": 0,
            "summary": f"已有{sell_limit:.2f}元卖出{lots}手挂单，尚未成交；不重复提示卖出。",
        }
        plan["price_plan"] = {
            "execution": "existing_limit_sell",
            "sell_limit": sell_limit,
            "lots": lots,
            "expected_buyback": expected_buyback,
            "target_gap_ratio": (terms["gap"] if configured_buyback is None else
                                 round((sell_limit - expected_buyback) / sell_limit, 6) if sell_limit else 0),
            "buyback_review": terms.get("review") if configured_buyback is None else None,
            "order_id": open_sell_order.get("id"),
            "user_directed": True,
        }
        plan["cancel_conditions"] = ["挂单成交或撤销后及时更新状态；未成交不得记入真实持仓"]
        return plan

    if sell_ready:
        apply_sell_decision()
    else:
        blockers = []
        if trend_filter_enabled and not uptrend:
            blockers.append("备用上升趋势过滤未通过")
        if available_lots <= 0:
            blockers.append(f"必须保留至少{core_floor_lots}手核心仓")
        if cycles_today >= max_daily_cycles:
            blockers.append(f"今日已达到{max_daily_cycles}轮反T上限")
        if not intraday:
            blockers.append("没有当日10分钟线")
        elif not turn_down:
            blockers.append(f"10分钟K尚未从{int(k_high)}以上拐头")
        if spike_price is not None and not price_extended:
            blockers.append(f"价格尚未达到前收上方约{sell_spike_ratio * 100:.1f}%的{spike_price:.2f}")
        plan["decision"] = {
            "status": "watch",
            "action": "hold",
            "max_lots": 0,
            "summary": "；".join(blockers) if blockers else "等待反T信号。",
        }
    return plan
