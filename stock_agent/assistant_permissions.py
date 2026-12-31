"""AI 助理的可申请权限：助理主动申请 → 你点允许 → 长期有效。

存 `user_settings`：按当前账号隔离，一个权限一行，key 前缀 `assistant_perm:`，
value 是授权时间（ISO）。测试账号不会继承主人的授权。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from stock_agent.database import UserSetting, get_user_setting

KEY_PREFIX = "assistant_perm:"

# 新权限先加在这里，再在工具与提示词里接上。
PERMISSIONS: dict[str, dict[str, str]] = {
    "auto_archive_security": {
        "label": "自动补建档",
        "description": "允许助理查未建档股票时，从标的池补建一条标的记录（只认权威条目）。",
    },
    "add_watchlist": {
        "label": "加入自选",
        "description": "允许助理按你的要求把股票加入自选（未建档的会先从标的池补建）。",
    },
    "start_research": {
        "label": "发起研究",
        "description": "允许助理按你的要求对股票发起深度研究（会调用模型并生成研报）。",
    },
    "manage_watchlist": {
        "label": "管理自选",
        "description": (
            "允许助理按你的要求把股票移出自选或修改关注理由"
            "（移出时会同时暂停该标的的到价提醒）。"
        ),
    },
    "manage_research": {
        "label": "停止研究",
        "description": "允许助理按你的要求停止正在进行的深度研究（当前步骤结束后退出）。",
    },
    "manage_triggers": {
        "label": "管理到价提醒",
        "description": (
            "允许助理按你的要求暂停、恢复或删除到价提醒，"
            "以及把到价事件标为已处理或恢复未处理。"
        ),
    },
    "manage_signals": {
        "label": "处理估值信号",
        "description": "允许助理按你的要求把估值信号标为已处理或恢复未处理。",
    },
    "manage_today": {
        "label": "处理今日待办",
        "description": "允许助理按你的要求对今日推荐和阻碍表态（知道了 / 不用了）。",
    },
    "manage_checkpoints": {
        "label": "判定判断点",
        "description": (
            "允许助理按你的要求更新研报判断点的状态"
            "（已成立 / 已推翻 / 已放弃 / 重新打开）并写备注。"
        ),
    },
    "manage_memory": {
        "label": "记进记忆",
        "description": "允许助理按你的要求把一句话追加进你的记忆文档。",
    },
    "manage_reit_valuation": {
        "label": "管理估值假设",
        "description": (
            "允许助理按你的要求保存、修改或删除公募 REIT 的估值假设方案"
            "（只改假设方案，不改变「按假设算的现值区间、不构成投资建议」的口径）。"
        ),
    },
    "add_research_note": {
        "label": "记研究笔记",
        "description": (
            "允许助理按你的要求把一段话追加进某只股票研究项目的笔记"
            "（只追加不覆盖已有内容，留改动历史）。"
        ),
    },
    "add_research_watch_item": {
        "label": "加要盯的事",
        "description": (
            "允许助理按你的要求往某只股票研究项目的「要盯的事」清单加一条（可填到期日）。"
        ),
    },
}


def _key(name: str) -> str:
    return f"{KEY_PREFIX}{name}"


def describe(name: str) -> dict[str, str] | None:
    """按权限名取展示信息（label / description）；未知权限返回 None。"""
    key = (name or "").strip()
    info = PERMISSIONS.get(key)
    if info is None:
        return None
    return {"permission": key, "label": info["label"], "description": info["description"]}


def granted_at(session: Session, name: str) -> str | None:
    """已授权返回授权时间字符串；未授权或未知权限返回 None。"""
    key = (name or "").strip()
    if key not in PERMISSIONS:
        return None
    row = get_user_setting(session, _key(key))
    if row is None or not (row.value or "").strip():
        return None
    return row.value.strip()


def has_permission(session: Session, name: str) -> bool:
    return granted_at(session, name) is not None


def list_granted(session: Session) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name, info in PERMISSIONS.items():
        at = granted_at(session, name)
        if at is None:
            continue
        items.append(
            {
                "permission": name,
                "label": info["label"],
                "description": info["description"],
                "granted_at": at,
            }
        )
    return items


def grant(session: Session, name: str) -> dict[str, Any]:
    """写入一条长期有效的授权；未知权限抛 ValueError。"""
    key = (name or "").strip()
    info = PERMISSIONS.get(key)
    if info is None:
        raise ValueError("未知权限；可选：" + " / ".join(PERMISSIONS))
    at = datetime.now(UTC).isoformat(timespec="seconds")
    row = get_user_setting(session, _key(key))
    if row is None:
        session.add(UserSetting(key=_key(key), value=at))
    else:
        row.value = at
    session.commit()
    return {
        "permission": key,
        "label": info["label"],
        "description": info["description"],
        "granted": True,
        "granted_at": at,
    }


def revoke(session: Session, name: str) -> bool:
    """撤销一条授权；本来就没有返回 False。"""
    row = get_user_setting(session, _key((name or "").strip()))
    if row is None:
        return False
    session.delete(row)
    session.commit()
    return True
