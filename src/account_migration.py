"""Explicit, offline migration of one legacy broadcast receiver to a member.

Only explicitly selected stocks and mechanical indicator parameters are copied;
never holdings, executions, personal prices, memory or notification history.
Credentials remain local and are never printed. Stop the service before the CLI.
"""
from __future__ import annotations

import os
from copy import deepcopy
from datetime import datetime

from .account_context import OWNER, ROOT, account_scope, scoped_path
from . import accounts
from .accounts import create_account, multi_account_enabled
from .config import CONFIG_PATH, load_config, save_config
from .notifier import get_pushplus_tokens


def migrate_legacy_second_receiver(account_id: str = "wechat2", name: str = "微信账号2",
                                   *, symbols: list[dict] | None = None) -> dict:
    with account_scope(OWNER):
        config = load_config()
        tokens = get_pushplus_tokens(config)
        primary = os.environ.get("KDJ_PUSHPLUS_TOKEN", "").strip()
        if multi_account_enabled():
            raise ValueError("多账号已启用，不重复迁移；请在账号管理中维护")
        if len(tokens) != 2 or primary not in tokens:
            raise ValueError("须恰有两个接收者且单token明确指定原账号，无法确定时不自动拆分")
        secondary = next(token for token in tokens if token != primary)
        backup = accounts.REGISTRY_PATH.parent / "migration_backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
        backup.mkdir(parents=True, exist_ok=False, mode=0o700)
        backup_file = backup / "config.yaml"
        backup_file.write_bytes(CONFIG_PATH.read_bytes())
        backup_file.chmod(0o600)
        # The service is offline; no worker can send in the middle of this setup.
        created = create_account(account_id, name)
        from .optimizer import get_best
        best_params = {s["code"]: get_best(s["code"]) for s in (symbols or [])}
        updated_owner = deepcopy(config)
        updated_owner["pushplus"] = {"token": primary, "tokens": [], "use_environment": False}
        save_config(updated_owner)
    with account_scope(account_id):
        member = load_config()
        member["pushplus"] = {"token": secondary, "tokens": [], "use_environment": False}
        member["symbols"] = deepcopy(symbols or [])
        member["kdj"] = deepcopy(config.get("kdj") or member["kdj"])
        # Only mechanical numeric parameters are transferable. Stops, target
        # prices, cash, openings and executions belong to the original account.
        for symbol in member["symbols"]:
            code = symbol["code"]
            old = next((v for k, v in config.get("trade_plan", {}).get("positions", {}).items() if str(k) == code), {})
            source = old.get("reverse_t") or {}
            reverse = {key: deepcopy(source[key]) for key in (
                "allocation_ratio", "quota_rounding", "sell_spike_ratio", "buyback_gap_ratio",
                "intraday_k_high", "max_lots_per_trade", "max_daily_cycles", "trend_filter_enabled",
            ) if key in source}
            reverse.update(enabled=False, protective_buyback_enabled=False)
            if "allocation_ratio" in reverse:
                # Match the existing engine's effective cap, not an older
                # out-of-range configuration value that the editor rejects.
                reverse["allocation_ratio"] = min(0.5, max(0.01, float(reverse["allocation_ratio"])))
            member["trade_plan"]["positions"][code] = {
                "strategy_mode": "long_term", "trade_history": [], "reverse_t": reverse,
            }
            personal = (config.get("symbol_rules") or {}).get(code)
            if personal:
                member["symbol_rules"][code] = {key: deepcopy(personal[key]) for key in (
                    "kdj_enabled", "threshold_mode", "kdj_lower", "kdj_upper",
                ) if key in personal}
        save_config(member)
        from .optimizer import save_best
        for code, best in best_params.items():
            if best:
                save_best(code, best)
        key_file = scoped_path(ROOT / "onboarding-access-key.txt")
        key_file.write_text(f"账号：{account_id}\n登录密钥：{created['access_key']}\n仅交给账号本人，请勿提交到Git。\n", encoding="utf-8")
        key_file.chmod(0o600)
    return {"owner_recipients": 1, "member_account": account_id, "member_recipients": 1,
            "member_symbols": [s["code"] for s in member["symbols"]], "member_has_trades": False, "onboarding_file": str(key_file),
            "backup": str(backup_file)}
