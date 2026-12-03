"""Private account registry and credentials; new accounts start with no trades."""
from __future__ import annotations

import hashlib
import json
import secrets
from copy import deepcopy
from datetime import datetime
from hmac import compare_digest
from threading import RLock

from .account_context import OWNER, ROOT, account_scope, current_account_id, scoped_path, validate_account_id

REGISTRY_PATH = ROOT / "accounts" / "registry.json"
_lock = RLock()


def _registry() -> dict:
    if not REGISTRY_PATH.exists():
        return {"version": 1, "enabled": False, "accounts": {}}
    # Corrupt identity data must fail closed, never silently restore owner access.
    data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("accounts"), dict):
        raise ValueError("账号注册表损坏，请由管理员恢复备份")
    return data


def _save(data: dict) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    REGISTRY_PATH.parent.chmod(0o700)
    tmp = REGISTRY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(REGISTRY_PATH)


def multi_account_enabled() -> bool:
    with _lock:
        return bool(_registry().get("enabled"))


def list_accounts(*, enabled_only: bool = False) -> list[dict]:
    with _lock:
        data = _registry()
        owner = {"id": OWNER, "name": data.get("owner_name") or "我的账号", "role": "admin", "enabled": True}
        rows = [owner] + [
            {key: row.get(key) for key in ("id", "name", "role", "enabled", "created_at")}
            for row in data["accounts"].values()
        ]
    return [r for r in rows if r["enabled"] or not enabled_only]


def account_info(account_id: str | None = None) -> dict:
    account_id = account_id or current_account_id()
    for row in list_accounts():
        if row["id"] == account_id:
            return row
    raise ValueError("账号不存在")


def resolve_login_account(identifier: str) -> str | None:
    """Map a readable name to a stable ID without guessing ambiguous names.

    Canonical IDs always win, so another account's display name can never
    shadow an existing login ID. Credentials are still checked for that ID.
    """
    value = str(identifier).strip().casefold()
    if not value:
        return None
    rows = list_accounts()
    for row in rows:
        if row["id"].casefold() == value:
            return row["id"]
    matches = [row["id"] for row in rows if str(row.get("name") or "").casefold() == value]
    return matches[0] if len(matches) == 1 else None


def is_enabled(account_id: str) -> bool:
    try:
        return bool(account_info(account_id)["enabled"])
    except ValueError:
        return False


def _digest(secret: str) -> str:
    # Credentials are server-generated 256-bit secrets, not human passwords.
    return hashlib.sha256(secret.encode()).hexdigest()


def _display_name(value: str) -> str:
    name = str(value).strip()
    if not name or len(name) > 60 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("显示名称须为1—60个字符，不能包含换行或控制字符")
    return name


def verify_credential(account_id: str, credential: str) -> bool:
    if not credential or len(credential) > 256:
        return False
    if account_id == OWNER:
        from .auth import verify_write_token
        return verify_write_token(credential)
    with _lock:
        row = _registry()["accounts"].get(account_id) or {}
    return bool(row.get("enabled")) and compare_digest(str(row.get("credential_hash", "")), _digest(credential))


def new_account_config() -> dict:
    """Copy shared infrastructure only, never owner's portfolios/rules/secrets."""
    from .config import load_config
    with account_scope(OWNER):
        owner = load_config()
    shared = {key: deepcopy(owner[key]) for key in (
        "market", "poll_interval_seconds", "quote_poll_interval_seconds", "quote_max_age_seconds",
        "data_provider", "market_calendar", "timeframes",
    ) if key in owner}
    return {
        **shared,
        "symbols": [], "trade_plan": {"positions": {}}, "price_alerts": {},
        "kdj": {"n": 9, "m1": 3, "m2": 3, "lower": 20, "upper": 80},
        "kdj_alerts": {"enabled": True, "excluded_symbols": []},
        "symbol_rules": {}, "use_llm_advice": False,
        "alert": {"cooldown_seconds": 600, "channels": ["pushplus"]},
        "pushplus": {"token": "", "tokens": []},
        "web": {"require_write_token": True},
        "strategy_notes": "", "candidate_digest": {"enabled": False},
    }


def create_account(account_id: str, name: str) -> dict:
    from .config import save_config
    account_id = validate_account_id(account_id)
    name = _display_name(name)
    if account_id == OWNER:
        raise ValueError("新账号ID不能为owner")
    with _lock:
        data = _registry()
        with account_scope(account_id):
            already_exists = scoped_path(ROOT / "config.yaml").exists()
        if account_id in data["accounts"] or already_exists:
            raise ValueError("账号ID已存在，请使用其他ID")
        secret = secrets.token_urlsafe(32)
        row = {"id": account_id, "name": name, "role": "member", "enabled": True,
               "created_at": datetime.now().isoformat(timespec="seconds"), "credential_hash": _digest(secret)}
        with account_scope(account_id):
            save_config(new_account_config())
        data["accounts"][account_id] = row
        data["enabled"] = True
        _save(data)
    return {"account": {k: v for k, v in row.items() if k != "credential_hash"}, "access_key": secret}


def update_account(account_id: str, *, enabled: bool | None = None, reset_key: bool = False,
                   name: str | None = None) -> dict:
    name = _display_name(name) if name is not None else None
    if account_id == OWNER:
        if enabled is not None or reset_key or name is None:
            raise ValueError("管理员只能修改显示名称，不能通过此接口停用或重置密钥")
        with _lock:
            data = _registry()
            data["owner_name"] = name
            _save(data)
        return {"account": account_info(OWNER)}
    with _lock:
        data = _registry()
        row = data["accounts"].get(account_id)
        if row is None:
            raise ValueError("账号不存在")
        if enabled is not None:
            row["enabled"] = bool(enabled)
        if name is not None:
            row["name"] = name
        secret = secrets.token_urlsafe(32) if reset_key else None
        if secret:
            row["credential_hash"] = _digest(secret)
        _save(data)
    return {"account": account_info(account_id), **({"access_key": secret} if secret else {})}
