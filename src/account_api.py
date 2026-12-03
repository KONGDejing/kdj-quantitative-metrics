"""Account management and per-account settings. Never exposes stored secrets."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .account_context import OWNER, current_account_id
from .account_auth import COOKIE, allow_login, logout, revoke_sessions, set_session_cookie
from .accounts import account_info, create_account, list_accounts, resolve_login_account, update_account, verify_credential
from .state import state

router = APIRouter(prefix="/api")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Login(StrictModel):
    account_id: str = Field(min_length=1, max_length=60)
    access_key: str = Field(min_length=1, max_length=256)


class NewAccount(StrictModel):
    account_id: str
    name: str


class AccountUpdate(StrictModel):
    enabled: bool | None = None
    reset_key: bool = False
    name: str | None = Field(None, min_length=1, max_length=60)


def _admin() -> None:
    if current_account_id() != OWNER:
        raise HTTPException(403, "只有管理员可以管理账号")


@router.post("/auth/login")
def login(payload: Login, request: Request, response: Response):
    if not allow_login(request.client.host if request.client else "unknown"):
        raise HTTPException(429, "尝试过于频繁，请一分钟后再试")
    account_id = resolve_login_account(payload.account_id)
    if not account_id or not verify_credential(account_id, payload.access_key):
        raise HTTPException(401, "账号名称/ID或登录密钥错误，或账号已停用；名称重名时请使用账号ID")
    set_session_cookie(response, account_id, secure=request.url.scheme == "https")
    return {"ok": True, "account": account_info(account_id)}


@router.post("/auth/logout")
def sign_out(request: Request, response: Response):
    logout(request.cookies.get(COOKIE, ""))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/accounts")
def accounts_list():
    _admin()
    return {"accounts": list_accounts()}


@router.post("/accounts")
def account_create(payload: NewAccount, request: Request, response: Response):
    _admin()
    try:
        result = create_account(payload.account_id, payload.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    set_session_cookie(response, OWNER, secure=request.url.scheme == "https")
    return result


@router.patch("/accounts/{account_id}")
def account_update(account_id: str, payload: AccountUpdate):
    _admin()
    try:
        result = update_account(account_id, **payload.model_dump())
        if payload.enabled is not None or payload.reset_key:
            revoke_sessions(account_id)
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/account/settings")
def own_settings():
    from .account_rules import settings_view
    return settings_view(state.config)


@router.patch("/account/settings")
def edit_settings(payload: dict):
    from .account_rules import update_settings
    try:
        return update_settings(payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/account/rules/{code}")
def own_rules(code: str):
    from .account_rules import rules_view
    try:
        return rules_view(state.config, code)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.patch("/account/rules/{code}")
def edit_rules(code: str, payload: dict):
    from .account_rules import update_rules
    try:
        return update_rules(code, payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/account/notification-test")
def test_notification():
    from .notifier import send_pushplus
    if not send_pushplus(state.config, "微信账号绑定测试", f"账号：{account_info()['name']}\n只发送本账号关注股票和交易计划，不代表买卖指令。"):
        raise HTTPException(502, "微信发送失败，请检查本账号的Pushplus凭据")
    return {"ok": True}


@router.post("/account/opening/{code}")
def set_opening(code: str, payload: dict):
    from .account_rules import initialize_opening
    try:
        return initialize_opening(code, payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
