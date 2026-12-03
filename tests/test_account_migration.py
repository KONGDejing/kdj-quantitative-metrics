from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import yaml

from src import account_context, account_migration, accounts, config
from src.account_context import account_scope, current_account_id
from src.notifier import get_pushplus_tokens


class AccountMigrationTests(unittest.TestCase):
    def test_offline_migration_preserves_owner_and_does_not_copy_personal_data(self):
        live_digest = hashlib.sha256(config.CONFIG_PATH.read_bytes()).hexdigest()
        original_load, original_save = config.load_config, config.save_config
        owner = {
            "symbols": [{"code": "002179", "name": "中航光电"}, {"code": "600498", "name": "烽火通信"}],
            "kdj": {"n": 9, "m1": 3, "m2": 3, "lower": 15, "upper": 80},
            "pushplus": {}, "strategy_notes": "OWNER PRIVATE MEMORY",
            "symbol_rules": {"600498": {"threshold_mode": "manual", "kdj_lower": 12, "kdj_upper": 85}},
            "trade_plan": {"positions": {"600498": {
                "opening": {"core_lots": 5, "cost_per_share": 38},
                "stop_loss": 35, "target_sell": 41,
                "trade_history": [{"id": "owner-private-trade"}],
                "reverse_t": {"enabled": True, "buyback_gap_ratio": 0.022,
                              "allocation_ratio": 1.0, "pending_buyback_price": 38, "max_lots_per_trade": 1},
            }}},
        }
        before = deepcopy(owner)

        def load():
            return deepcopy(owner) if current_account_id() == "owner" else original_load()

        def save(value):
            if current_account_id() == "owner":
                owner.clear()
                owner.update(deepcopy(value))
            else:
                original_save(value)

        with tempfile.TemporaryDirectory(prefix="kdj-migration-test-") as temp, ExitStack() as stack:
            root = Path(temp)
            backup_source = root / "owner.yaml"
            backup_source.write_text(yaml.safe_dump(owner), encoding="utf-8")
            for item in (
                patch.object(account_context, "ACCOUNTS_DIR", root / "accounts"),
                patch.object(accounts, "REGISTRY_PATH", root / "accounts" / "registry.json"),
                patch.object(config, "load_config", side_effect=load),
                patch.object(config, "save_config", side_effect=save),
                patch.object(account_migration, "CONFIG_PATH", backup_source),
                patch.object(account_migration, "load_config", side_effect=load),
                patch.object(account_migration, "save_config", side_effect=save),
                patch("src.optimizer.get_best", return_value={"buy": 10, "sell": 80}),
                patch.dict(os.environ, {"KDJ_PUSHPLUS_TOKEN": "primary", "KDJ_PUSHPLUS_TOKENS": "primary,secondary"}),
            ):
                stack.enter_context(item)
            result = account_migration.migrate_legacy_second_receiver(
                symbols=[{"code": "600498", "name": "烽火通信"}])
            self.assertEqual(owner["trade_plan"], before["trade_plan"])
            self.assertEqual({k: v for k, v in owner.items() if k != "pushplus"},
                             {k: v for k, v in before.items() if k != "pushplus"})
            self.assertEqual(get_pushplus_tokens(owner), ["primary"])
            with account_scope("wechat2"):
                member = original_load()
                self.assertEqual(get_pushplus_tokens(member), ["secondary"])
                self.assertEqual(member["symbols"], [{"code": "600498", "name": "烽火通信"}])
                self.assertEqual(member["symbol_rules"]["600498"], before["symbol_rules"]["600498"])
                pos = member["trade_plan"]["positions"]["600498"]
                self.assertEqual(pos["trade_history"], [])
                for key in ("opening", "stop_loss", "target_sell"):
                    self.assertNotIn(key, pos)
                self.assertEqual(pos["reverse_t"]["buyback_gap_ratio"], 0.022)
                self.assertEqual(pos["reverse_t"]["allocation_ratio"], 0.5)
                self.assertFalse(pos["reverse_t"]["enabled"])
                self.assertNotIn("pending_buyback_price", pos["reverse_t"])
                self.assertEqual(member["strategy_notes"], "")
            key_file = Path(result["onboarding_file"])
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
            secret = key_file.read_text().split("登录密钥：", 1)[1].splitlines()[0]
            self.assertTrue(accounts.verify_credential("wechat2", secret))
            self.assertNotIn(secret, str(result))
            with self.assertRaisesRegex(ValueError, "不重复迁移"):
                account_migration.migrate_legacy_second_receiver()
        self.assertEqual(hashlib.sha256(config.CONFIG_PATH.read_bytes()).hexdigest(), live_digest)
