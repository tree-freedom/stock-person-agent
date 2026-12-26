"""赛道计划的增删改查：参数校验、唯一性、状态枚举。"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent.database import Base
from stock_agent.sector_plans import (
    PlanError,
    PlanNotFound,
    create_plan,
    delete_plan,
    list_plans,
    update_plan,
)


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_create_and_list():
    db = _session()
    plan = create_plan(
        db,
        market="HK",
        level1="资讯科技业",
        thesis="AI 资本开支还没到顶",
        focus="算力链",
        status="dive",
    )
    assert plan["level1"] == "资讯科技业"
    assert plan["status"] == "dive"
    assert [item["id"] for item in list_plans(db)] == [plan["id"]]
    assert [item["id"] for item in list_plans(db, "HK")] == [plan["id"]]
    assert list_plans(db, "A") == []


def test_same_sector_cannot_be_created_twice():
    db = _session()
    create_plan(db, market="HK", level1="金融业")
    try:
        create_plan(db, market="HK", level1="金融业")
    except PlanError as exc:
        assert "已经有计划" in str(exc)
    else:
        raise AssertionError("同一个赛道不该能建两条计划")


def test_second_level_makes_a_different_sector():
    db = _session()
    create_plan(db, market="A", level1="电子")
    create_plan(db, market="A", level1="电子", level2="半导体")
    assert len(list_plans(db)) == 2


def test_update_and_delete():
    db = _session()
    plan = create_plan(db, market="A", level1="电子")
    updated = update_plan(
        db, plan["id"], thesis="先看估值", status="verified", review_note="分位回到 30%"
    )
    assert updated["thesis"] == "先看估值"
    assert updated["status"] == "verified"
    assert updated["review_note"] == "分位回到 30%"
    delete_plan(db, plan["id"])
    assert list_plans(db) == []


def test_bad_status_is_rejected():
    db = _session()
    plan = create_plan(db, market="A", level1="电子")
    try:
        update_plan(db, plan["id"], status="buy")
    except PlanError as exc:
        assert "状态只能是" in str(exc)
    else:
        raise AssertionError("状态必须走枚举")


def test_missing_plan_raises_not_found():
    db = _session()
    try:
        update_plan(db, 999, thesis="x")
    except PlanNotFound:
        pass
    else:
        raise AssertionError("改不存在的计划该报找不到")
