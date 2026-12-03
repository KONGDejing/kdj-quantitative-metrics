from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from src import account_context, accounts, account_auth, runner
from src.account_context import account_scope
from src.account_rules import initialize_opening, rules_view, settings_view, update_rules, update_settings
from src.config import CONFIG_PATH, load_config
from src.notifier import get_pushplus_tokens, send_pushplus
from src.runtime_state import claim_observation_entry, load_runtime_state, mark_task_channel, task_channel_complete
from src.state import _states, state
from src.trade_ledger import replay_position


class AccountFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kdj-accounts-test-")
        self.root = Path(self.temp.name)
        self.patches = [
            patch.object(account_context, "ACCOUNTS_DIR", self.root / "accounts"),
            patch.object(accounts, "REGISTRY_PATH", self.root / "accounts" / "registry.json"),
            patch.dict(os.environ, {"KDJ_API_WRITE_TOKEN": "owner-test-key", "KDJ_PUSHPLUS_TOKEN": "owner-private-token",
                                    "KDJ_PUSHPLUS_TOKENS": "", "KDJ_EMAIL_PASSWORD": "owner-private-mail"}),
        ]
        for item in self.patches:
            item.start()
        self.owner_config_hash = hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest()
        self.credentials = {}
        for account_id in ("alice", "bob"):
            _states.pop(account_id, None)
            self.credentials[account_id] = accounts.create_account(account_id, account_id)["access_key"]

    def tearDown(self):
        self.assertEqual(hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest(), self.owner_config_hash,
                         "tests must never edit the live owner's config")
        for key in self.credentials:
            _states.pop(key, None)
            account_auth.revoke_sessions(key)
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def add_stock(self, account_id, code="600498", name="烽火通信"):
        with account_scope(account_id):
            state.add_symbol(code, name)


class AccountIsolationTests(AccountFixture):
    def test_new_accounts_are_empty_not_owner_clones(self):
        for account_id in self.credentials:
            with account_scope(account_id):
                config = load_config()
                self.assertEqual(config["symbols"], [])
                self.assertEqual(config["trade_plan"]["positions"], {})
                self.assertEqual(get_pushplus_tokens(config), [])
                self.assertFalse(config["use_llm_advice"])
                self.assertNotIn("llm", config)
                self.assertNotIn("email", config)

    def test_registry_stores_hash_not_access_key_and_is_private(self):
        raw = accounts.REGISTRY_PATH.read_text()
        for key in self.credentials.values():
            self.assertNotIn(key, raw)
        self.assertEqual(accounts.REGISTRY_PATH.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("credential_hash", json.dumps(accounts.list_accounts()))

    def test_same_stock_has_different_thresholds_and_reverse_t_rules(self):
        for account_id, low, gap in (("alice", 10, 0.015), ("bob", 25, 0.022)):
            self.add_stock(account_id)
            with account_scope(account_id):
                update_rules("600498", {"threshold_mode": "manual", "kdj_lower": low,
                                        "stop_loss": 9, "reverse_t": {"enabled": True, "buyback_gap_ratio": gap}})
                self.assertEqual(runner._best_thresholds("600498", state.config["kdj"])["buy"], low)
        with account_scope("alice"):
            self.assertEqual(rules_view(state.config, "600498")["reverse_t"]["buyback_gap_ratio"], 0.015)
        with account_scope("bob"):
            self.assertEqual(rules_view(state.config, "600498")["reverse_t"]["buyback_gap_ratio"], 0.022)

    def test_trade_and_first_empty_opening_do_not_double_count_or_cross_accounts(self):
        self.add_stock("alice")
        with account_scope("alice"):
            result = state.report_trade("600498", "buy", 1, price=10, stop_loss=9)
            self.assertEqual(result["ledger"]["total_lots"], 1)
            self.assertEqual(state.trade_ledgers("600498")["600498"]["total_lots"], 1)
            self.assertEqual(state.trade_ledgers("600498")["600498"]["locked_t1_lots"], 1)
        with account_scope("bob"):
            self.assertEqual(state.trade_ledgers(), {})
            self.assertEqual(state.symbols, [])
        _states.pop("alice")
        with account_scope("alice"):
            self.assertEqual(state.trade_ledgers("600498")["600498"]["total_lots"], 1)

    def test_opening_cannot_overwrite_recorded_position(self):
        self.add_stock("alice")
        with account_scope("alice"):
            initialize_opening("600498", {"as_of": "2026-01-01", "lots": 5, "cost_per_share": 10,
                                          "stop_loss": 9, "confirm": True})
            with self.assertRaises(ValueError):
                initialize_opening("600498", {"as_of": "2026-01-01", "lots": 6, "cost_per_share": 10, "confirm": True})
            state.report_trade("600498", "sell", 1, price=11)
            self.assertEqual(state.trade_ledgers("600498")["600498"]["pending_core_buyback_lots"], 1)

    def test_ledger_cannot_be_overwritten_through_settings_or_rules(self):
        self.add_stock("alice")
        with account_scope("alice"):
            for payload in ({"trade_plan": {}}, {"account_id": "owner"}, {"web": {"require_write_token": False}}, {"llm": {}}):
                with self.assertRaises(ValueError):
                    update_settings(payload)
            with self.assertRaises(ValueError):
                update_rules("600498", {"opening": {"core_lots": 100}})

    def test_invalid_rules_are_atomic_and_do_not_enable_missing_stop(self):
        self.add_stock("alice")
        with account_scope("alice"):
            before = deepcopy(state.config)
            for payload in ({"kdj_lower": 90, "kdj_upper": 80}, {"entry_enabled": True, "entry_price": 10},
                            {"reverse_t": {"allocation_ratio": 0.9}}, {"stop_loss": float("nan")},
                            {"stop_loss_exempt": True}, {"reverse_t": {"enabled": True}}):
                with self.assertRaises(ValueError):
                    update_rules("600498", payload)
                self.assertEqual(state.config, before)

    def test_cannot_lower_held_stop_or_remove_held_monitor(self):
        self.add_stock("alice")
        with account_scope("alice"):
            state.report_trade("600498", "buy", 1, price=10, stop_loss=9)
            with self.assertRaises(ValueError):
                update_rules("600498", {"stop_loss": 8})
            with self.assertRaises(ValueError):
                state.remove_symbol("600498")

    def test_unsubscribe_disables_only_own_entry_rule(self):
        for account_id in self.credentials:
            self.add_stock(account_id)
            with account_scope(account_id):
                update_rules("600498", {"entry_enabled": True, "entry_price": 10, "stop_loss": 9})
        with account_scope("alice"):
            state.remove_symbol("600498")
            self.assertFalse(state.config["price_alerts"]["600498"]["enabled"])
        with account_scope("bob"):
            self.assertTrue(state.config["price_alerts"]["600498"]["enabled"])

    def test_receipts_entry_claims_and_cooldowns_are_account_private(self):
        with account_scope("alice"):
            mark_task_channel("next_day_plan", "2026-12-02", "pushplus", True)
            self.assertTrue(claim_observation_entry("2026-12-02", "600498", 1000))
            self.assertTrue(state.should_alert("600498:1d_est", "low", 600))
        with account_scope("bob"):
            self.assertFalse(task_channel_complete("next_day_plan", "2026-12-02", "pushplus"))
            self.assertTrue(claim_observation_entry("2026-12-02", "600498", 1000))
            self.assertTrue(state.should_alert("600498:1d_est", "low", 600))
        with account_scope("alice"):
            self.assertTrue(task_channel_complete("next_day_plan", "2026-12-02", "pushplus"))
            self.assertFalse(state.should_alert("600498:1d_est", "low", 600))

    def test_pushplus_never_falls_back_to_owners_environment(self):
        for account_id in self.credentials:
            with account_scope(account_id):
                update_settings({"pushplus_token": account_id + "-private-push-token"})
                self.assertNotIn("private-push-token", json.dumps(settings_view(state.config)))
                with patch("src.notifier.requests.post") as post:
                    post.return_value.json.return_value = {"code": 200}
                    self.assertTrue(send_pushplus(state.config, "test", account_id))
                    self.assertEqual(post.call_args.kwargs["json"]["token"], account_id + "-private-push-token")
                    self.assertEqual(post.call_count, 1)

    def test_disabled_account_does_not_send_even_if_job_was_already_running(self):
        accounts.update_account("alice", enabled=False)
        with account_scope("alice"), patch("src.notifier.requests.post") as post:
            self.assertFalse(send_pushplus({"pushplus": {"token": "x"}}, "title", "body"))
            post.assert_not_called()

    def test_member_context_never_reads_owner_memory(self):
        with account_scope("alice"):
            _ = state.config
            with patch("builtins.open", side_effect=AssertionError("must not open owner memory")):
                context = runner._load_strategy_context("600498")
            self.assertNotIn("中航核心仓", context)

    def test_async_and_thread_contexts_do_not_leak(self):
        async def check(account_id):
            with account_scope(account_id):
                await asyncio.sleep(0)
                return await asyncio.to_thread(lambda: state.account_id)
        async def main():
            return await asyncio.gather(check("alice"), check("bob"))
        self.assertEqual(asyncio.run(main()), ["alice", "bob"])
        self.assertEqual(account_context.current_account_id(), "owner")

    def test_performance_and_shadow_stores_are_separate(self):
        from src.performance_store import get_performance, upsert_snapshot
        from src.shadow_tracker import get_shadow_decisions
        from src.stage_research import report_path
        self.add_stock("alice")
        with account_scope("alice"):
            pos = {"opening": {"as_of": "2026-01-01", "core_lots": 1, "cost_per_share": 10}, "strategy_budget": 10000}
            upsert_snapshot("600498", "2026-12-02", 11, pos)
            self.assertEqual(len(get_performance("600498")["snapshots"]), 1)
            path_a = report_path("600498")
        with account_scope("bob"):
            self.assertEqual(get_performance("600498")["snapshots"], [])
            self.assertEqual(get_shadow_decisions()["records"], [])
            self.assertNotEqual(path_a, report_path("600498"))

    def test_bad_account_ids_and_duplicate_ids_fail(self):
        for bad in ("../owner", "owner", "A", "", "a/b"):
            with self.assertRaises(ValueError):
                accounts.create_account(bad, "test")
        with self.assertRaises(ValueError):
            accounts.create_account("alice", "same")

    def test_actual_indicator_routes_only_to_account_whose_rule_matches(self):
        from src.notifier import notify
        for who, low in (("alice", 10), ("bob", 25)):
            self.add_stock(who)
            with account_scope(who):
                update_settings({"pushplus_token": who + "-private-push-token"})
                update_rules("600498", {"threshold_mode": "manual", "kdj_lower": low})
        with patch("src.notifier.requests.post") as post:
            post.return_value.json.return_value = {"code": 200}
            for who in ("alice", "bob"):
                with account_scope(who):
                    runner._maybe_send_kdj_indicator_alert(
                        state.symbols[0], {"k": 15, "d": 20, "j": 5, "close": 10, "date": "2026-12-02"},
                        runner._best_thresholds("600498", state.config["kdj"]), state.config,
                        {"block_new_buys": False}, 600)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.kwargs["json"]["token"], "bob-private-push-token")

    def test_failed_delivery_does_not_repeat_another_accounts_daily_message(self):
        day = "2026-12-02"
        with patch("src.notifier.send_pushplus", side_effect=[True, False, True]) as push:
            with account_scope("alice"):
                self.assertTrue(runner._deliver_persisted("daily", day, "a", "a", state.config))
            with account_scope("bob"):
                self.assertFalse(runner._deliver_persisted("daily", day, "b", "b", state.config))
            with account_scope("alice"):
                self.assertTrue(runner._deliver_persisted("daily", day, "a", "a", state.config))
                self.assertEqual(push.call_count, 2)
            with account_scope("bob"):
                self.assertTrue(runner._deliver_persisted("daily", day, "b", "b", state.config))
                self.assertEqual(push.call_count, 3)


if __name__ == "__main__":
    unittest.main()
