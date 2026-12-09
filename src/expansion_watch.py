"""Account-owned expansion limits; never reinterpret reverse-T buybacks as adds."""
from __future__ import annotations

from datetime import datetime
from math import ceil, floor, isfinite

from .market_risk import quote_fresh
from .trade_fees import estimate_trade_fee


def expansion_settings(position: dict) -> dict | None:
    raw = position.get("expansion_watch") or {}
    if not raw.get("enabled"):
        return None
    try:
        lower, upper = float(raw["lower"]), float(raw["upper"])
        target = float(raw["target_lots"])
        if not all(isfinite(v) for v in (lower, upper, target)):
            raise ValueError()
        if not 0 < lower <= upper or target < 1 or not target.is_integer():
            raise ValueError()
        return {"lower": lower, "upper": upper, "target_lots": int(target)}
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise ValueError("扩仓区间或目标手数配置无效") from exc


def apply_expansion_limits(plan: dict, position: dict, live_quote: dict | None) -> None:
    """Constrain only a new core purchase, leaving exits and existing layers alone."""
    if position.get("strategy_mode") != "expand_base":
        return
    error = None
    try:
        rule = expansion_settings(position)
    except ValueError as exc:
        rule, error = None, str(exc)
    if rule is None and error is None:
        return
    plan["expansion_watch"] = {"enabled": True, **(rule or {}), "error": error}
    if plan["decision"].get("action") != "buy_core":
        return

    ledger = plan["facts"]["ledger"]
    zone = plan.get("price_plan") or {}
    price = float(plan["market"].get("close") or 0)
    if live_quote is not None:
        try:
            price = float(live_quote.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        if not isfinite(price) or price <= 0 or not quote_fresh(live_quote, datetime.now()):
            error = "实时报价缺失或过期，不能授权新增扩仓"
    if rule:
        # Pending sold shares are already part of the original position size.
        basis = max(int(ledger["core_target_lots"]), int(ledger["total_lots"]))
        lots = min(int(plan["decision"].get("max_lots") or 0), max(0, rule["target_lots"] - basis))
        lower = ceil(max(float(zone.get("lower") or 0), rule["lower"]) * 100 - 1e-8) / 100
        upper = floor(min(float(zone.get("upper") or 0), rule["upper"]) * 100 + 1e-8) / 100
        if not rule["lower"] <= price <= rule["upper"]:
            error = f"新增扩仓仅限{rule['lower']:.2f}—{rule['upper']:.2f}元，当前参考价{price:.2f}元在区间外"
        elif lots <= 0:
            error = f"已有仓位与待补回合计已达到{rule['target_lots']}手目标，不再新增扩仓"
        elif lower > upper:
            error = "正式信号买入区间与约定扩仓区间没有交集"
    if error:
        plan["gates"].append({"name": "expansion_limits", "passed": False, "severity": "block", "detail": error})
        plan["decision"] = {"status": "blocked", "action": "hold", "bucket": None, "max_lots": 0,
                            "reason_codes": ["EXPANSION_LIMITS"], "summary": error}
        plan["price_plan"], plan["after_action"] = None, None
        return

    plan["gates"].append({"name": "expansion_limits", "passed": True, "severity": "block",
                          "detail": f"新增扩仓限定{rule['lower']:.2f}—{rule['upper']:.2f}元，目标不超过{rule['target_lots']}手"})
    plan["decision"].update(max_lots=lots, summary=f"原扩仓条件通过，在约定区间内最多分批新增{lots}手，不重复挂单。")
    zone.update(lower=lower, upper=upper, do_not_chase_above=min(float(zone["do_not_chase_above"]), rule["upper"]))
    performance = plan.get("performance") or {}
    amount = lots * upper * 100 + estimate_trade_fee(upper, lots, fee_per_lot=float(position.get("fee_per_lot") or 5))
    budget = float(performance.get("strategy_budget") or 0)
    plan["after_action"] = {"core_lots": int(ledger["core_lots"]) + lots, "t_lots": int(ledger["t_lots"]),
                            "estimated_cash": round(float(performance.get("cash") or 0) - amount, 2),
                            "deployed_ratio": round((float(performance.get("market_value") or 0) + lots * upper * 100) / budget, 6) if budget else None}
    plan["cancel_conditions"].append(f"现价离开{rule['lower']:.2f}—{rule['upper']:.2f}元即暂停新增扩仓；原反T盈利回补不受此区间限制")


def expansion_message(*, code: str, name: str, rule: dict, ledger: dict,
                      quote: dict, plan: dict | None, inside: bool) -> str:
    held, pending = int(ledger["total_lots"]), int(ledger["pending_core_buyback_lots"])
    basis = max(int(ledger["core_target_lots"]), held + pending)
    lines = [f"{name}（{code}）扩仓区间提醒",
             f"现价：{float(quote['price']):.2f}元；行情时间：{quote['quote_time']}。",
             f"约定新增扩仓区间：{rule['lower']:.2f}—{rule['upper']:.2f}元（含边界）。",
             f"真实持仓{held}手，原卖出待补{pending}手；下一阶段目标{rule['target_lots']}手，新增扩仓余量{max(0, rule['target_lots'] - basis)}手。"]
    if not inside:
        lines.append("此前已进入扩仓区间，通知发送失败后补发；当前已离开区间，暂不新增扩仓。")
    else:
        lines.append("已到你约定的价位，开始评估分批扩仓；到价不等于无条件买入，也不是一次买齐目标仓位。")
        if plan is None:
            lines.append("正式计划尚不可用，暂不能确定可买手数，等待数据和原有条件核验。")
        else:
            decision = plan.get("decision") or {}
            if pending:
                lines.append("仍有原卖出仓位待回补，原系统优先处理回补；本条不把回补手数算作新增扩仓许可。")
            else:
                lines.append("正式计划复核：" + str(decision.get("summary") or "暂无可执行扩仓计划"))
            market = plan.get("market") or {}
            if market.get("k") is not None:
                lines.append(f"正式日线日期{plan.get('signal_date') or '未知'}，K={float(market['k']):.2f}；不是盘中折算值。")
            failures = [g["detail"] for g in plan.get("gates", []) if not g.get("passed")]
            if failures:
                lines.append("未通过检查：" + "；".join(failures))
    lines.extend(["具体新增买价和手数仍须通过原有扩仓条件；不因多次做T成功放宽风控。",
                  "原有反T盈利回补独立执行，不受上述新增扩仓区间限制。",
                  "本条为区间提醒，不自动下单；实际成交后才更新持仓，新买仓位遵守T+1。"])
    return "\n".join(lines)
