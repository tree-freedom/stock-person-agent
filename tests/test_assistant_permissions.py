"""AI 投资助理权限：注册表与按账号长期授权存取（存 user_settings）。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import assistant_permissions
from stock_agent.database import Base, UserSetting


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        yield db


def test_registry_has_expected_permissions() -> None:
    assert set(assistant_permissions.PERMISSIONS) == {
        "auto_archive_security",
        "add_watchlist",
        "start_research",
        "manage_watchlist",
        "manage_research",
        "manage_triggers",
        "manage_signals",
        "manage_today",
        "manage_checkpoints",
        "manage_memory",
        "manage_reit_valuation",
        "add_research_note",
        "add_research_watch_item",
    }
    for info in assistant_permissions.PERMISSIONS.values():
        assert info["label"]
        assert info["description"]
    info = assistant_permissions.describe("add_watchlist")
    assert info is not None
    assert info["label"] == "加入自选"
    manage = assistant_permissions.describe("manage_triggers")
    assert manage is not None
    assert manage["label"] == "管理到价提醒"
    valuation = assistant_permissions.describe("manage_reit_valuation")
    assert valuation is not None
    assert valuation["label"] == "管理估值假设"
    note_perm = assistant_permissions.describe("add_research_note")
    assert note_perm is not None
    assert note_perm["label"] == "记研究笔记"
    watch_perm = assistant_permissions.describe("add_research_watch_item")
    assert watch_perm is not None
    assert watch_perm["label"] == "加要盯的事"
    assert assistant_permissions.describe("delete_everything") is None


def test_grant_persists_in_user_settings_and_lists(session) -> None:
    assert assistant_permissions.has_permission(session, "auto_archive_security") is False
    assert assistant_permissions.list_granted(session) == []
    granted = assistant_permissions.grant(session, "auto_archive_security")
    assert granted["granted"] is True
    assert granted["label"] == "自动补建档"
    assert granted["granted_at"]
    row = session.scalar(
        select(UserSetting).where(UserSetting.key == "assistant_perm:auto_archive_security")
    )
    assert row is not None and row.value == granted["granted_at"]
    assert assistant_permissions.has_permission(session, "auto_archive_security") is True
    items = assistant_permissions.list_granted(session)
    assert [item["permission"] for item in items] == ["auto_archive_security"]
    assert items[0]["granted_at"] == granted["granted_at"]
    # 再授权只更新时间，不新增一行
    again = assistant_permissions.grant(session, "auto_archive_security")
    assert again["granted_at"] >= granted["granted_at"]
    assert len(session.scalars(select(UserSetting)).all()) == 1


def test_grant_unknown_permission_raises(session) -> None:
    with pytest.raises(ValueError, match="未知权限"):
        assistant_permissions.grant(session, "nope")
    assert session.scalars(select(UserSetting)).all() == []


def test_revoke_removes_grant(session) -> None:
    assistant_permissions.grant(session, "start_research")
    assert assistant_permissions.revoke(session, "start_research") is True
    assert assistant_permissions.has_permission(session, "start_research") is False
    assert assistant_permissions.revoke(session, "start_research") is False
