from __future__ import annotations

from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from stock_agent import kernel
from stock_agent.backup import run_backup
from stock_agent.config import Settings
from stock_agent.criteria import run_scheduled_scan
from stock_agent.daily_screen import run_scheduled_daily_screen
from stock_agent.datasource import probe_and_store
from stock_agent.evidence import refresh_evidence
from stock_agent.hk_fundamentals import (
    run_hk_fundamentals_sync_job,
    run_hk_meta_sync_job,
)
from stock_agent.industry_data import sync_a_industries_job, sync_hk_industries
from stock_agent.memory_maintenance import run_scheduled_refresh
from stock_agent.opportunity_mail import run_scheduled_opportunity_mail
from stock_agent.plans import run_scheduled_plans
from stock_agent.research_reminders import run_research_reminders
from stock_agent.services import monitor_all, send_weekly_digest
from stock_agent.signals import scan_valuation_signals
from stock_agent.thesis import review_checkpoints
from stock_agent.today_feed import run_scheduled_today_feed
from stock_agent.triggers import dispatch_notifications, poll_price_triggers
from stock_agent.universe import sync_universe
from stock_agent.valuation import refresh_valuation


def build_scheduler(settings: Settings) -> BackgroundScheduler:
    # CronTrigger 不继承 scheduler 的时区：不带 timezone 就按进程本地时区算，
    # 而容器里是 UTC——"每天 09:00 出报告"会变成北京时间 17:00。必须显式传。
    tz = ZoneInfo(settings.app_timezone)
    scheduler = BackgroundScheduler(timezone=tz)
    for hour, minute in ((8, 30), (12, 30), (18, 30), (22, 30)):
        scheduler.add_job(
            monitor_all,
            CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone=tz),
            args=[settings],
            id=f"monitor_{hour}_{minute}",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=6 * 3600,
        )
    # 哨兵每天收盘后按我的口径给全市场打分，不等我打开页面
    scheduler.add_job(
        run_scheduled_scan,
        CronTrigger(hour=18, minute=10, timezone=tz),
        id="criteria_scan",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=6 * 3600,
    )
    # 每日规则筛（L1，0 模型）：等 18:10 的扫描把面板放进缓存后，18:15 跑红利 /
    # 破净 / 低估值 / 港股烟蒂四类硬筛，结果落 daily_screen_hits，供找股页「每日筛选」
    # 与今天页摘要用；不调模型、不发邮件或外部消息。
    scheduler.add_job(
        run_scheduled_daily_screen,
        CronTrigger(hour=18, minute=15, timezone=tz),
        args=[settings],
        id="daily_screen",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3 * 3600,
    )
    # 机会邮件：每天 08:00、17:00（Asia/Shanghai）各发一次，不再每小时 :25 跑。
    # 错开 17:00 的估值刷新等任务由各自独立调度处理；开关默认关闭；关闭 / 预算未配置或
    # 超限 / 没有新机会也没有关注更新时安静不动作；新机会优先，剩余位置给关注股票更新，
    # 每封合计 ≤10 条；新命中规则的关注更新同样走第 4 批模型流水线与预算闸门。
    scheduler.add_job(
        run_scheduled_opportunity_mail,
        CronTrigger(hour="8,17", minute=0, timezone=tz),
        args=[settings],
        id="opportunity_mail",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=1800,
    )
    # 重算证据：等 18:10 的扫描跑完（面板那时已经在内存里），
    # 看哪些维度真的分得开我买的和全市场。只写证据，不改今天的顺序。
    scheduler.add_job(
        refresh_evidence,
        CronTrigger(hour=18, minute=20, timezone=tz),
        id="evidence_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3 * 3600,
    )
    # 记忆自动整理：每半小时看一次事实有没有变化，变了才调模型重写文档。
    # 错开整点和 :30（监控任务在 :30），避免同时打外部接口。
    scheduler.add_job(
        run_scheduled_refresh,
        CronTrigger(minute="5,35", timezone=tz),
        args=[settings],
        id="memory_maintenance",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    # 计划与阻碍：紧跟记忆整理之后，按记忆与事实更新当前计划和待确认的操作意见。
    scheduler.add_job(
        run_scheduled_plans,
        CronTrigger(minute="10,40", timezone=tz),
        args=[settings],
        id="agent_plan",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    # 今日推荐：等计划更新完（:10/:40），再从候选池里按记忆挑出今天值得看的条目。
    scheduler.add_job(
        run_scheduled_today_feed,
        CronTrigger(minute="20,50", timezone=tz),
        args=[settings],
        id="today_feed",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    scheduler.add_job(
        send_weekly_digest,
        CronTrigger(day_of_week="sun", hour=20, minute=0, timezone=tz),
        args=[settings],
        id="weekly_digest",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        sync_universe,
        CronTrigger(hour=8, minute=40, timezone=tz),
        id="universe_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        probe_and_store,
        # 固定在每小时第 7 分，不要用「每 60 分钟」。
        # interval 计时器在容器重启时清零：部署一次就往后推最多 60 分钟，
        # 连着部署几次能攒出 3 小时的空档，体检数据一旧就被当成异常。
        # 按墙上时钟走，重启只推迟当前这一轮，后面的节奏不受影响。
        CronTrigger(minute=7, timezone=tz),
        id="datasource_probe",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        # 错过就错过，别补跑——补跑等于额外打东财一次。
        # 只给 60 秒宽限：容器刚好在第 7 分后重启才补，晚一点就等下一个整点。
        misfire_grace_time=60,
    )
    # 旧漏斗扫描和候选邮件已下线（机会池页面已移除），调度器不再注册这两类任务。
    scheduler.add_job(
        poll_price_triggers,
        IntervalTrigger(minutes=settings.price_poll_minutes),
        args=[settings],
        id="price_polling",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        dispatch_notifications,
        IntervalTrigger(seconds=settings.notification_dispatch_seconds),
        args=[settings],
        id="notification_dispatch",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=60,
    )
    # 判断的复核放在收盘后、监控任务之后：先收公告，再更新清单状态。
    # 跑在每天（含周末），因为"到期"跟交易日无关，周末也该把过期项标出来。
    scheduler.add_job(
        review_checkpoints,
        CronTrigger(hour=18, minute=40, timezone=tz),
        args=[settings],
        id="thesis_review",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3 * 3600,
    )
    # 研究复核提醒：排在判断点复核之后，到期要盯的事 / 到了复核日 / 失效条件进今天页。
    scheduler.add_job(
        run_research_reminders,
        CronTrigger(hour=18, minute=45, timezone=tz),
        args=[settings],
        id="research_reminders",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3 * 3600,
    )
    # 港股行业增量：标的池 08:40 同步完，08:50 补新上市港股的东财一级行业。
    # 不每晚全量重刷 —— 全量是 113 个请求、约两分钟，行业分类本身也很少变。
    scheduler.add_job(
        sync_hk_industries,
        CronTrigger(hour=8, minute=50, timezone=tz),
        id="hk_industry_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    # 申万行业落库：每天一次，排在标的池同步（08:40）之后。
    # 申万分类一年才改几次，更勤只是多打东财；这一轮复用面板那份缓存，不额外发请求。
    scheduler.add_job(
        sync_a_industries_job,
        CronTrigger(hour=8, minute=45, timezone=tz),
        id="a_industry_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    # 估值分位：收盘后刷新当天 PE/PB，再重算分位。
    # 港股改成日频全市场后要跑两千八百多只、五千多次请求（实测约七分钟，
    # 慢的时候半小时也可能），所以从 18:50 提前到 17:00 —— 港股 16:00 收盘，
    # 给足一个多小时再让 19:05 的信号扫描用，不至于拿半截数据去算。
    scheduler.add_job(
        refresh_valuation,
        CronTrigger(hour=17, minute=0, timezone=tz),
        id="valuation_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3 * 3600,
    )
    # 港股烟蒂股数据底座（默认关闭）：09:00 元数据排在 08:40 标的池与 08:50
    # 港股行业增量之后；17:40 财报/行情快照排在 17:00 估值刷新之后、18:10 哨兵之前。
    if settings.enable_hk_fundamentals_sync:
        scheduler.add_job(
            run_hk_meta_sync_job,
            CronTrigger(hour=9, minute=0, timezone=tz),
            id="hk_meta_sync",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        scheduler.add_job(
            run_hk_fundamentals_sync_job,
            CronTrigger(hour=17, minute=40, timezone=tz),
            id="hk_fundamentals_sync",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3 * 3600,
        )
    # 信号扫描：等 17:00 的估值刷新跑完，再看有没有票穿过我的线。
    # 线来自我自己的历史买入分位，所以它会跟着我的记录变。
    scheduler.add_job(
        scan_valuation_signals,
        CronTrigger(hour=19, minute=5, timezone=tz),
        args=[settings],
        id="signal_scan",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=2 * 3600,
    )
    # 每天 03:00 备份 SQLite：数据全在这一个文件里，丢了就是全丢
    scheduler.add_job(
        run_backup,
        CronTrigger(hour=3, minute=0, timezone=tz),
        args=[settings],
        id="db_backup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=6 * 3600,
    )
    if settings.enable_kernel:
        # 常驻智能体内核：每分钟廉价检查一次（到点任务 / 到点醒来），没事不调模型；
        # 按墙上时钟走，容器重启只影响当前这一分钟。
        scheduler.add_job(
            kernel.check,
            CronTrigger(minute="*", second=5, timezone=tz),
            args=[settings],
            id="agent_kernel",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=30,
        )
    return scheduler
