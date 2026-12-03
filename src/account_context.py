"""Request/job-local account identity. Never select an account from a stock code.

The original owner keeps the original paths, so enabling accounts cannot reset
the owner's ledger, notification receipts or performance history.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACCOUNTS_DIR = ROOT / "accounts"
OWNER = "owner"
_account: ContextVar[str] = ContextVar("kdj_account", default=OWNER)


def validate_account_id(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(value)):
        raise ValueError("账号ID须为1—32位小写字母、数字、下划线或横线，且以字母开头")
    return str(value)


def current_account_id() -> str:
    return _account.get()


@contextmanager
def account_scope(account_id: str):
    token = _account.set(validate_account_id(account_id))
    try:
        yield
    finally:
        _account.reset(token)


def scoped_path(legacy: Path) -> Path:
    """Private state/config is namespaced; public market caches are not."""
    if current_account_id() == OWNER:
        return legacy
    relative = legacy.relative_to(ROOT)
    return ACCOUNTS_DIR / current_account_id() / relative
