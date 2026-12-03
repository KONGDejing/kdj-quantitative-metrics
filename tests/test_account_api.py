from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from src import account_auth, accounts
from src.api import app
from src.account_context import account_scope
from src.account_rules import update_settings
from src.state import state
from tests.test_accounts import AccountFixture


class AccountApiTests(AccountFixture):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)  # no lifespan: tests never start live sending
        account_auth._attempts.clear()

    def tearDown(self):
        self.client.close()
        super().tearDown()

    def headers(self, account_id="alice"):
        key = "owner-test-key" if account_id == "owner" else self.credentials[account_id]
        return {"Authorization": f"Bearer {account_id}:{key}"}

    def test_all_private_reads_and_writes_require_login(self):
        for path in ("/api/status", "/api/trade-ledger", "/api/trades?symbol=002179", "/api/runtime-status",
                     "/api/account/settings", "/api/accounts", "/api/shadow-decisions"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(self.client.post("/api/symbols", json={"code": "600498"}).status_code, 401)
        result = self.client.get("/api/auth/status").json()
        self.assertTrue(result["login_required"])
        self.assertNotIn("token_file", result)
        self.assertIsNone(result["account"])

    def test_member_sees_only_own_data_and_cannot_select_another_account(self):
        self.add_stock("alice", "600498", "alice-stock")
        self.add_stock("bob", "002179", "bob-stock")
        result = self.client.get("/api/status?account_id=bob", headers={**self.headers(), "X-Account-ID": "owner"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(result.json()["account"]["id"], "alice")
        self.assertEqual(result.json()["symbols"], [{"code": "600498", "name": "alice-stock"}])
        self.assertNotIn("bob-stock", result.text)
        self.assertEqual(self.client.get("/api/trades?symbol=002179", headers=self.headers()).status_code, 404)

    def test_member_cannot_create_or_disable_accounts(self):
        self.assertEqual(self.client.post("/api/accounts", headers=self.headers(), json={"account_id": "eve", "name": "eve"}).status_code, 403)
        self.assertEqual(self.client.patch("/api/accounts/bob", headers=self.headers(), json={"enabled": False}).status_code, 403)
        self.assertEqual(self.client.get("/api/accounts", headers=self.headers()).status_code, 403)
        self.assertEqual(self.client.patch("/api/accounts/owner", headers=self.headers(), json={"name": "not-owner"}).status_code, 403)

    def test_friendly_names_are_persistent_metadata_not_account_or_ledger_changes(self):
        from src.account_context import ROOT, scoped_path
        self.add_stock("alice")
        with account_scope("alice"):
            update_settings({"pushplus_token": "alice-private-push-token"})
            path = scoped_path(ROOT / "config.yaml")
            before = path.read_bytes()
        owner = self.client.patch("/api/accounts/owner", headers=self.headers("owner"), json={"name": "Gavink"})
        self.assertEqual(owner.status_code, 200)
        self.assertEqual(owner.json()["account"], {"id": "owner", "name": "Gavink", "role": "admin", "enabled": True})
        result = self.client.patch("/api/accounts/alice", headers=self.headers("owner"), json={"name": "弟弟（烽火通信）"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(accounts.account_info("alice")["name"], "弟弟（烽火通信）")
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(accounts.verify_credential("alice", self.credentials["alice"]))
        self.assertEqual(accounts.account_info("bob")["name"], "bob")
        raw = json.loads(accounts.REGISTRY_PATH.read_text())
        self.assertEqual(raw["owner_name"], "Gavink")
        self.assertEqual(raw["accounts"]["alice"]["name"], "弟弟（烽火通信）")
        with patch("src.notifier.requests.post") as sender:
            sender.return_value.json.return_value = {"code": 200}
            self.assertEqual(self.client.post("/api/account/notification-test", headers=self.headers(), json={}).status_code, 200)
            self.assertIn("账号：弟弟（烽火通信）", sender.call_args.kwargs["json"]["content"])
            self.assertEqual(sender.call_args.kwargs["json"]["content"].count("账号：弟弟（烽火通信）"), 1)
            self.assertEqual(sender.call_args.kwargs["json"]["token"], "alice-private-push-token")
            from src.notifier import send_pushplus
            with account_scope("alice"):
                self.assertTrue(send_pushplus(state.config, "烽火通信提醒", "烽火通信指标测试"))
            self.assertEqual(sender.call_args.kwargs["json"]["content"], "账号：弟弟（烽火通信）\n\n烽火通信指标测试")

    def test_rename_does_not_invalidate_existing_session(self):
        self.client.post("/api/auth/login", json={"account_id": "alice", "access_key": self.credentials["alice"]}).raise_for_status()
        admin = TestClient(app)  # No lifespan: never start real monitoring jobs.
        try:
            response = admin.patch("/api/accounts/alice", headers=self.headers("owner"), json={"name": "弟弟"})
            self.assertEqual(response.status_code, 200)
            status = self.client.get("/api/status")
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.json()["account"]["id"], "alice")
            self.assertEqual(status.json()["account"]["name"], "弟弟")
        finally:
            admin.close()

    def test_invalid_names_and_owner_disable_are_rejected(self):
        for value in ("   ", "a\nb", "a\x00b", "x" * 61):
            response = self.client.patch("/api/accounts/alice", headers=self.headers("owner"), json={"name": value})
            self.assertIn(response.status_code, (400, 422))
        response = self.client.patch("/api/accounts/owner", headers=self.headers("owner"), json={"name": "wrong", "enabled": False})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(accounts.account_info("owner")["name"], "我的账号")
        self.assertEqual(accounts.account_info("alice")["name"], "alice")

    def test_cookie_login_and_logout_and_invalid_key(self):
        bad = self.client.post("/api/auth/login", json={"account_id": "alice", "access_key": "wrong"})
        self.assertEqual(bad.status_code, 401)
        result = self.client.post("/api/auth/login", json={"account_id": "alice", "access_key": self.credentials["alice"]})
        self.assertEqual(result.status_code, 200)
        self.assertIn("httponly", result.headers["set-cookie"].lower())
        self.assertIn("samesite=strict", result.headers["set-cookie"].lower())
        self.assertEqual(self.client.get("/api/status").json()["account"]["id"], "alice")
        # An old write key cannot change the identity selected by the cookie.
        self.assertEqual(self.client.get("/api/status", headers={"X-API-Key": "owner-test-key"}).json()["account"]["id"], "alice")
        self.assertEqual(self.client.post("/api/auth/logout", json={}).status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_owner_can_login_by_display_name_or_original_id(self):
        accounts.update_account("owner", name="Gavink")
        for identifier in ("Gavink", " gavink ", "owner"):
            result = self.client.post("/api/auth/login", json={"account_id": identifier, "access_key": "owner-test-key"})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["account"]["id"], "owner")
            self.assertEqual(self.client.get("/api/status").json()["account"]["name"], "Gavink")
            self.client.post("/api/auth/logout", json={}).raise_for_status()

    def test_display_name_still_requires_own_credential_and_selects_own_state(self):
        accounts.update_account("alice", name="弟弟（烽火通信）")
        self.add_stock("alice", "600498", "烽火通信")
        rejected = self.client.post("/api/auth/login", json={"account_id": "弟弟（烽火通信）", "access_key": "owner-test-key"})
        self.assertEqual(rejected.status_code, 401)
        accepted = self.client.post("/api/auth/login", json={"account_id": "弟弟（烽火通信）", "access_key": self.credentials["alice"]})
        self.assertEqual(accepted.status_code, 200)
        status = self.client.get("/api/status").json()
        self.assertEqual(status["account"]["id"], "alice")
        self.assertEqual(status["symbols"], [{"code": "600498", "name": "烽火通信"}])
        self.assertEqual(self.client.get("/api/accounts").status_code, 403)

    def test_duplicate_names_do_not_guess_and_cannot_shadow_an_account_id(self):
        for who in ("alice", "bob"):
            accounts.update_account(who, name="同名")
        rejected = self.client.post("/api/auth/login", json={"account_id": "同名", "access_key": self.credentials["alice"]})
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(accounts.resolve_login_account("alice"), "alice")
        accounts.update_account("alice", name="owner")
        rejected = self.client.post("/api/auth/login", json={"account_id": "owner", "access_key": self.credentials["alice"]})
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(accounts.resolve_login_account("owner"), "owner")

    def test_disabled_account_cannot_login_through_display_name(self):
        accounts.update_account("alice", name="弟弟", enabled=False)
        rejected = self.client.post("/api/auth/login", json={"account_id": "弟弟", "access_key": self.credentials["alice"]})
        self.assertEqual(rejected.status_code, 401)

    def test_disable_and_key_reset_revoke_access(self):
        old_key = self.credentials["alice"]
        accounts.update_account("alice", enabled=False)
        self.assertEqual(self.client.get("/api/status", headers=self.headers()).status_code, 401)
        result = accounts.update_account("alice", enabled=True, reset_key=True)
        self.assertFalse(accounts.verify_credential("alice", old_key))
        self.assertTrue(accounts.verify_credential("alice", result["access_key"]))

    def test_cross_origin_write_and_path_traversal_are_rejected(self):
        response = self.client.post("/api/symbols", json={"code": "600498"},
                                    headers={**self.headers(), "Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        response = self.client.get("/api/research/stage-capital", params={"symbol": "../../owner"}, headers=self.headers())
        self.assertEqual(response.status_code, 400)

    def test_settings_never_return_push_token_or_accept_ledger(self):
        response = self.client.patch("/api/account/settings", headers=self.headers(),
                                    json={"pushplus_token": "alice-private-push-token"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("alice-private-push-token", response.text)
        self.assertEqual(self.client.patch("/api/account/settings", headers=self.headers(), json={"trade_plan": {}}).status_code, 400)

    def test_notification_test_routes_to_authenticated_account_only(self):
        for who in self.credentials:
            with account_scope(who):
                update_settings({"pushplus_token": who + "-private-push-token"})
        with patch("src.notifier.requests.post") as sender:
            sender.return_value.json.return_value = {"code": 200}
            for who in self.credentials:
                response = self.client.post("/api/account/notification-test", headers=self.headers(who), json={})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(sender.call_args.kwargs["json"]["token"], who + "-private-push-token")
            self.assertEqual(sender.call_count, 2)

    def test_concurrent_api_requests_keep_identity(self):
        def request(who):
            client = TestClient(app)
            try:
                return client.get("/api/status", headers=self.headers(who)).json()["account"]["id"]
            finally:
                client.close()
        ids = ["alice", "bob"] * 10
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(request, ids)), ids)

    def test_rule_change_and_trade_replay_via_api(self):
        self.add_stock("alice")
        response = self.client.patch("/api/account/rules/600498", headers=self.headers(),
                                    json={"threshold_mode": "manual", "kdj_lower": 12, "stop_loss": 9,
                                          "entry_price": 10, "entry_enabled": True})
        self.assertEqual(response.status_code, 200)
        response = self.client.post("/api/trade-report", headers=self.headers(),
                                   json={"code": "600498", "side": "buy", "lots": 1, "price": 10, "stop_loss": 9})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["position"]["ledger"]["total_lots"], 1)
        ledger = self.client.get("/api/trade-ledger?symbol=600498", headers=self.headers()).json()
        self.assertEqual(ledger["ledgers"]["600498"]["total_lots"], 1)
        self.assertEqual(self.client.get("/api/trade-ledger", headers=self.headers("bob")).json(), {"ledgers": {}})
