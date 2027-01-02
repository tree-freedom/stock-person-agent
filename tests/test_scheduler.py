"""定时任务必须按北京时间跑，不能跟着容器的 UTC 走。

这个坑在本机测不出来（宿主时区就是 Asia/Shanghai），
用 `TZ=UTC pytest tests/test_scheduler.py` 模拟容器才看得见。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from stock_agent import hk_fundamentals as hkf
from stock_agent.config import Settings, get_settings
from stock_agent.scheduler import build_scheduler

SHANGHAI = ZoneInfo("Asia/Shanghai")
UTC = ZoneInfo("UTC")


def test_cron_triggers_carry_shanghai_timezone():
    scheduler = build_scheduler(get_settings())
    jobs = [job for job in scheduler.get_jobs() if job.trigger.__class__.__name__ == "CronTrigger"]
    assert jobs
    for job in jobs:
        # 不带 timezone 时 CronTrigger 用进程本地时区（容器里是 UTC），会整体晚 8 小时
        assert job.trigger.timezone == SHANGHAI, f"{job.id} 没带时区，会按容器 UTC 跑"


def test_probe_runs_on_a_fixed_hourly_minute():
    """体检按墙上时钟走，不按「容器启动后 60 分钟」。

    interval 计时器在容器重启时清零：部署一次往后推最多 60 分钟，
    连着部署几次就能攒出 3 小时的空档，体检数据一旧就被当成异常。
    """
    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "datasource_probe")
    assert job.trigger.__class__.__name__ == "CronTrigger", "体检还在用 interval，重启就会往后推"
    fire_at = job.trigger.get_next_fire_time(None, datetime(2026, 12, 4, 3, 0, tzinfo=UTC))
    # 北京 11:07 == UTC 03:07
    assert fire_at.astimezone(UTC).strftime("%H:%M") == "03:07"
    assert fire_at.astimezone(SHANGHAI).strftime("%H:%M") == "11:07"


def test_funnel_scan_and_digest_are_stopped():
    """漏斗扫描和候选邮件已停：机会池页面没了，邮件里的票在应用里打不开。"""
    scheduler = build_scheduler(get_settings())
    ids = {job.id for job in scheduler.get_jobs()}
    assert not [job_id for job_id in ids if job_id.startswith("market_scan")]
    assert "candidate_digest" not in ids


def test_criteria_scan_still_runs_daily():
    """停的是漏斗那套，哨兵每天收盘后的口径打分必须还在。"""
    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "criteria_scan")
    fire_at = job.trigger.get_next_fire_time(None, datetime(2026, 12, 4, 0, 0, tzinfo=UTC))
    assert fire_at.astimezone(SHANGHAI).strftime("%H:%M") == "18:10"


def test_daily_screen_runs_at_1815_after_criteria_scan():
    """每日规则筛在 18:10 口径扫描之后 18:15 跑，0 模型、不发消息。"""
    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "daily_screen")
    assert job.trigger.__class__.__name__ == "CronTrigger"
    assert job.trigger.timezone == SHANGHAI
    fire_at = job.trigger.get_next_fire_time(None, datetime(2026, 12, 4, 0, 0, tzinfo=UTC))
    assert fire_at.astimezone(SHANGHAI).strftime("%H:%M") == "18:15"
    criteria = next(job for job in scheduler.get_jobs() if job.id == "criteria_scan")
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    criteria_fire = criteria.trigger.get_next_fire_time(None, start)
    assert criteria_fire.astimezone(SHANGHAI).strftime("%H:%M") == "18:10"


def test_memory_maintenance_runs_every_half_hour():
    """记忆自动整理每半小时跑一次（错开整点和 :30 的监控任务）。"""
    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "memory_maintenance")
    assert job.trigger.__class__.__name__ == "CronTrigger"
    fire_at = job.trigger.get_next_fire_time(None, datetime(2026, 12, 4, 0, 0, tzinfo=UTC))
    assert fire_at.astimezone(SHANGHAI).strftime("%H:%M") == "08:05"


def test_plans_and_today_feed_run_after_memory_maintenance():
    """计划 :10/:40、今日推荐 :20/:50，都错开记忆整理（:05/:35）和整点任务。"""
    scheduler = build_scheduler(get_settings())
    jobs = {job.id: job for job in scheduler.get_jobs()}
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    plan_fire = jobs["agent_plan"].trigger.get_next_fire_time(None, start)
    feed_fire = jobs["today_feed"].trigger.get_next_fire_time(None, start)
    assert plan_fire.astimezone(SHANGHAI).strftime("%H:%M") == "08:10"
    assert feed_fire.astimezone(SHANGHAI).strftime("%H:%M") == "08:20"


def test_opportunity_mail_runs_only_at_0800_and_1700_shanghai():
    """机会邮件只在每天 08:00、17:00 跑；旧每小时 :25 不再注册 / 触发。"""
    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "opportunity_mail")
    assert job.trigger.__class__.__name__ == "CronTrigger"
    assert job.trigger.timezone == SHANGHAI
    assert job.coalesce is True
    assert job.max_instances == 1
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    fires = []
    cursor = start
    for _ in range(4):
        fire_at = job.trigger.get_next_fire_time(None, cursor)
        assert fire_at is not None
        fires.append(fire_at.astimezone(SHANGHAI))
        cursor = fire_at + timedelta(seconds=1)
    assert [fire.strftime("%H:%M") for fire in fires] == [
        "08:00",
        "17:00",
        "08:00",
        "17:00",
    ]
    # 旧每小时 :25（如 13:25）不再触发
    old_slot = datetime(2027, 1, 2, 5, 25, tzinfo=UTC)  # 北京 13:25
    next_after_old_slot = job.trigger.get_next_fire_time(None, old_slot)
    assert next_after_old_slot is not None
    assert next_after_old_slot.astimezone(SHANGHAI).strftime("%H:%M") == "17:00"
    # 其他定时任务不受影响
    ids = {item.id for item in scheduler.get_jobs()}
    assert {"daily_screen", "agent_plan", "memory_maintenance", "valuation_refresh"} <= ids


def test_no_auto_research_job_left():
    """自动深研已经删掉：调度器里不该再有研究流水线任务。"""
    scheduler = build_scheduler(get_settings())
    assert not [job for job in scheduler.get_jobs() if job.id.startswith("research_pipeline")]


def test_hk_fundamentals_jobs_are_off_by_default():
    """新数据底座默认关闭：开关没开时调度器里不注册这两个任务。"""
    assert Settings().enable_hk_fundamentals_sync is False
    settings = replace(get_settings(), enable_hk_fundamentals_sync=False)
    ids = {job.id for job in build_scheduler(settings).get_jobs()}
    assert "hk_meta_sync" not in ids
    assert "hk_fundamentals_sync" not in ids


def test_hk_fundamentals_jobs_follow_switch_and_shanghai_schedule():
    """打开开关后注册 09:00 / 17:40 任务，按北京时间跑且不挤掉旧任务。"""
    base_ids = {
        job.id
        for job in build_scheduler(
            replace(get_settings(), enable_hk_fundamentals_sync=False)
        ).get_jobs()
    }
    scheduler = build_scheduler(
        replace(get_settings(), enable_hk_fundamentals_sync=True)
    )
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) - base_ids == {"hk_meta_sync", "hk_fundamentals_sync"}
    expected = {
        "hk_meta_sync": ("09:00", hkf.run_hk_meta_sync_job),
        "hk_fundamentals_sync": ("17:40", hkf.run_hk_fundamentals_sync_job),
    }
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    for job_id, (clock, func) in expected.items():
        job = jobs[job_id]
        assert job.func is func
        assert job.trigger.__class__.__name__ == "CronTrigger"
        assert job.trigger.timezone == SHANGHAI
        fire_at = job.trigger.get_next_fire_time(None, start)
        assert fire_at.astimezone(SHANGHAI).strftime("%H:%M") == clock
        assert job.coalesce is True
        assert job.max_instances == 1
        assert job.misfire_grace_time is not None
        assert job.misfire_grace_time > 0
    # 旧任务不受影响
    for old_id in ("universe_sync", "hk_industry_sync", "valuation_refresh", "criteria_scan"):
        assert old_id in jobs
