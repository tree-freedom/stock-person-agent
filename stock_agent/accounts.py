"""账号管理（批 2）：主人建号、停用/启用、改角色、重置密码与命令行入口。

约束：
- 不开放注册；只由主人通过管理接口或命令行建号；
- 角色只有 owner / user / test，主人唯一且不能停用或改角色，旧 guest 不纳入管理；
- 密码只保存 scrypt 哈希，接口与管理页不回显密码；停用或重置密码会立即清掉该账号全部会话。

命令行默认使用 DATABASE_URL 指向的数据库；验证时可把环境变量指向临时库：
    python -m stock_agent.accounts list
    python -m stock_agent.accounts create alice --role user --generate-password
    python -m stock_agent.accounts disable alice
    python -m stock_agent.accounts enable alice
    python -m stock_agent.accounts set-role alice --role test
    python -m stock_agent.accounts reset-password alice --generate-password
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stock_agent import auth, database
from stock_agent.database import AuthSession, AuthUser

ROLES = ("owner", "user", "test")
MANAGED_ROLES = ("user", "test")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")


class AccountError(ValueError):
    """账号管理业务错误基类（参数不合法 / 冲突 / 策略限制）。"""


class AccountValidationError(AccountError):
    """用户名、密码、角色等输入不合法。"""


class AccountConflict(AccountError):
    """账号名已存在。"""


class AccountPolicyError(AccountError):
    """不允许的操作（例如停用主人、把账号改成 owner）。"""


class AccountNotFound(LookupError):
    """账号不存在，或属于不纳入管理的旧 guest。"""


def validate_username(username: str) -> str:
    value = (username or "").strip()
    if not USERNAME_PATTERN.fullmatch(value):
        raise AccountValidationError(
            "用户名需为 2-64 位字母、数字、点、下划线或连字符，且以字母或数字开头"
        )
    return value


def validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise AccountValidationError(f"密码至少 {MIN_PASSWORD_LENGTH} 位")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountValidationError(f"密码最多 {MAX_PASSWORD_LENGTH} 位")
    return password


def validate_managed_role(role: str) -> str:
    value = (role or "").strip()
    if value not in MANAGED_ROLES:
        raise AccountValidationError("角色只能是 user 或 test")
    return value


def validate_display_name(display_name: str | None, username: str) -> str:
    value = (display_name or "").strip()
    if not value:
        return username
    if len(value) > 64:
        raise AccountValidationError("显示名最多 64 个字符")
    return value


def generate_password() -> str:
    """系统生成随机密码（URL 安全字符，24 位）。"""
    return secrets.token_urlsafe(18)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def user_public(user: AuthUser) -> dict[str, Any]:
    """对外返回的账号字段白名单：永不包含 password 或 password_hash。"""
    return {
        "id": int(user.id),
        "username": user.username,
        "display_name": user.display_name or user.username,
        "role": user.role,
        "disabled": bool(user.disabled),
        "created_at": _iso(user.created_at),
        "last_login_at": _iso(user.last_login_at),
    }


def list_users(session: Session) -> list[AuthUser]:
    """列出 owner / user / test；旧 guest 账号不展示。"""
    return list(
        session.scalars(
            select(AuthUser).where(AuthUser.role.in_(ROLES)).order_by(AuthUser.id)
        )
    )


def get_user(session: Session, user_id: int) -> AuthUser:
    user = session.get(AuthUser, user_id)
    if user is None or user.role not in ROLES:
        raise AccountNotFound("账号不存在")
    return user


def find_user_by_username(session: Session, username: str) -> AuthUser:
    name = (username or "").strip()
    user = session.scalar(select(AuthUser).where(AuthUser.username == name))
    if user is None or user.role not in ROLES:
        raise AccountNotFound("账号不存在")
    return user


def _revoke_sessions(session: Session, user_id: int) -> None:
    session.execute(delete(AuthSession).where(AuthSession.user_id == user_id))


def create_user(
    session: Session,
    *,
    username: str,
    password: str,
    role: str = "user",
    display_name: str = "",
) -> AuthUser:
    name = validate_username(username)
    secret = validate_password(password)
    managed_role = validate_managed_role(role)
    display = validate_display_name(display_name, name)
    existing = session.scalar(select(AuthUser.id).where(AuthUser.username == name))
    if existing is not None:
        raise AccountConflict("账号已存在")
    user = AuthUser(
        username=name,
        password_hash=auth.hash_password(secret),
        role=managed_role,
        display_name=display,
        disabled=False,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise AccountConflict("账号已存在") from exc
    session.refresh(user)
    return user


def update_user(
    session: Session,
    user_id: int,
    *,
    disabled: bool | None = None,
    role: str | None = None,
) -> AuthUser:
    if disabled is None and role is None:
        raise AccountValidationError("没有要修改的内容")
    user = get_user(session, user_id)
    if user.role == "owner":
        raise AccountPolicyError("主人账号不能停用或修改角色")
    target_role = validate_managed_role(role) if role is not None else None
    if target_role is not None:
        user.role = target_role
    if disabled is not None:
        user.disabled = bool(disabled)
        if user.disabled:
            _revoke_sessions(session, user.id)
    session.commit()
    session.refresh(user)
    return user


def reset_user_password(session: Session, user_id: int, password: str) -> AuthUser:
    secret = validate_password(password)
    user = get_user(session, user_id)
    user.password_hash = auth.hash_password(secret)
    _revoke_sessions(session, user.id)
    session.commit()
    session.refresh(user)
    return user


# ---------------------------------------------------------------- 命令行


def _add_password_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--password", help="主人设置的密码（至少 8 位）")
    group.add_argument(
        "--generate-password",
        action="store_true",
        help="由系统生成随机密码，只在本次终端输出一次",
    )


def _read_password(args: argparse.Namespace) -> tuple[str, bool]:
    if args.password is not None:
        return args.password, False
    return generate_password(), True


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="账户管理：主人建号、停用/启用、改角色与重置密码（不开放注册）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出账号（不含旧 guest）")

    p_create = sub.add_parser("create", help="新建账号（角色 user 或 test）")
    p_create.add_argument("username")
    p_create.add_argument("--role", default="user", choices=MANAGED_ROLES)
    p_create.add_argument("--display-name", default="")
    _add_password_options(p_create)

    p_disable = sub.add_parser("disable", help="停用账号并清掉它的登录会话")
    p_disable.add_argument("username")
    p_enable = sub.add_parser("enable", help="启用已停用的账号")
    p_enable.add_argument("username")

    p_role = sub.add_parser("set-role", help="修改账号角色（user / test）")
    p_role.add_argument("username")
    p_role.add_argument("--role", required=True, choices=MANAGED_ROLES)

    p_reset = sub.add_parser("reset-password", help="重置密码并清掉该账号全部登录会话")
    p_reset.add_argument("username")
    _add_password_options(p_reset)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        with database.real_session_factory()() as session:
            if args.command == "list":
                users = list_users(session)
                _emit({"ok": True, "items": [user_public(user) for user in users]})
                return 0
            if args.command == "create":
                password, generated = _read_password(args)
                user = create_user(
                    session,
                    username=args.username,
                    password=password,
                    role=args.role,
                    display_name=args.display_name,
                )
                payload: dict[str, Any] = {"ok": True, "user": user_public(user)}
                if generated:
                    payload["generated_password"] = password
                    payload["notice"] = "随机密码只显示这一次，请立即转交账号使用者"
                _emit(payload)
                return 0
            user = find_user_by_username(session, args.username)
            if args.command == "disable":
                user = update_user(session, user.id, disabled=True)
                _emit({"ok": True, "user": user_public(user)})
            elif args.command == "enable":
                user = update_user(session, user.id, disabled=False)
                _emit({"ok": True, "user": user_public(user)})
            elif args.command == "set-role":
                user = update_user(session, user.id, role=args.role)
                _emit({"ok": True, "user": user_public(user)})
            elif args.command == "reset-password":
                password, generated = _read_password(args)
                user = reset_user_password(session, user.id, password)
                payload = {"ok": True, "user": user_public(user)}
                if generated:
                    payload["generated_password"] = password
                    payload["notice"] = "随机密码只显示这一次，请立即转交账号使用者"
                _emit(payload)
            return 0
    except (AccountError, AccountNotFound) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 要输出可读错误，但绝不带出密码
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
