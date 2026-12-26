"""数据源体检的存储与读取。

体检本身在 sources/health.py，这里只负责落库、清理和给接口组装视图。
不写 JobRun：每小时一条会把「最近任务」时间线刷满，数据源状态有自己的表。
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stock_agent.database import DataSourceCheck, SecurityUniverse, SessionLocal
from stock_agent.sources import health

logger = logging.getLogger(__name__)

RETENTION_DAYS = 7
# 超过这么久没体检，就认为体检调度本身挂了——比"数据源挂了"更值得报警
STALE_MINUTES = 150
# 展示顺序按兜底链来，别按数据库返回顺序
ORDER = {check.key: index for index, check in enumerate(health.checks())}
ORDER["universe_size"] = len(ORDER)

# 标的池下限。分市场看是为了挡住"某个板块被整批过滤掉"（北交所 358 只曾被误判退市）
# 和"某个市场同步失败还照着做去激活"。留了余量，不会因为几只退市就报。
UNIVERSE_MINIMUM = {"A": 5400, "HK": 2700}


def _universe_check(session: Session) -> dict[str, Any]:
    counts = dict(
        session.execute(
            select(SecurityUniverse.market, func.count(SecurityUniverse.id))
            .where(SecurityUniverse.is_active.is_(True))
            .group_by(SecurityUniverse.market)
        ).all()
    )
    short = [
        (market, counts.get(market, 0), minimum)
        for market, minimum in UNIVERSE_MINIMUM.items()
        if counts.get(market, 0) < minimum
    ]
    detail = " / ".join(f"{market} {counts.get(market, 0)}" for market in UNIVERSE_MINIMUM)
    return {
        "source": "universe_size",
        "label": "标的池规模",
        "group": "标的池",
        "role": "primary",
        "ok": not short,
        "latency_ms": 0,
        "detail": detail
        if not short
        else f"{detail}（{'、'.join(f'{m} 低于 {n}' for m, _, n in short)}）",
        "checked_at": None,
    }


def probe_and_store() -> dict[str, Any]:
    results = health.run_checks()
    now = datetime.now(UTC)
    session = SessionLocal()
    try:
        results.append(_universe_check(session))
        report = health.summarize(results)
        for item in report["sources"]:
            session.add(
                DataSourceCheck(
                    source=item["source"],
                    label=item["label"],
                    group_name=item["group"],
                    role=item["role"],
                    ok=bool(item["ok"]),
                    latency_ms=int(item["latency_ms"]),
                    detail=item["detail"][:400],
                    checked_at=now,
                )
            )
        session.execute(
            delete(DataSourceCheck).where(
                DataSourceCheck.checked_at < now - timedelta(days=RETENTION_DAYS)
            )
        )
        session.commit()
        logger.info(
            "数据源体检完成：%s，失败 %s", report["status"], report["failed"] or "无"
        )
    finally:
        session.close()
    report["checked_at"] = now.isoformat()
    return report


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite 读回来是不带时区的，比较前统一补上 UTC。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _latest_rows(session: Session) -> dict[str, DataSourceCheck]:
    rows = session.scalars(
        select(DataSourceCheck).order_by(DataSourceCheck.checked_at.desc()).limit(200)
    ).all()
    latest: dict[str, DataSourceCheck] = {}
    for row in rows:
        # 检查项改名或删除后，旧记录还会留在表里（保留 7 天），
        # 面板上会出现一个永远失败的幽灵项——之前的 akshare_hist 就是这样，
        # 它在代码里已经不存在了。只认当前检查列表里的源。
        if row.source not in ORDER:
            continue
        latest.setdefault(row.source, row)
    return latest


def status(session: Session) -> dict[str, Any]:
    latest = _latest_rows(session)
    if not latest:
        return {
            "status": "unknown",
            "healthy": False,
            "checked_at": None,
            "age_minutes": None,
            "sources": [],
            "down_groups": [],
            "message": "还没有体检记录",
        }

    newest = max(_as_utc(row.checked_at) for row in latest.values())  # type: ignore[type-var]
    age_minutes = int((datetime.now(UTC) - newest).total_seconds() // 60)

    sources: list[dict[str, Any]] = []
    for row in latest.values():
        sources.append(
            {
                "source": row.source,
                "label": row.label,
                "group": row.group_name,
                "role": row.role,
                "ok": bool(row.ok),
                "latency_ms": row.latency_ms,
                "detail": row.detail,
                "checked_at": (
                    _as_utc(row.checked_at).isoformat() if row.checked_at else None
                ),
            }
        )
    sources.sort(key=lambda item: (ORDER.get(item["source"], 99), item["source"]))

    report = health.verdict(sources)

    if report["status"] == "down":
        # 整组真的挂了要报出来，不能被"数据过期"盖住——
        # 过期只说明体检调度没跟上，不代表数据源是好的。
        overall = "down"
        message = f"数据源不可用：{'、'.join(report['down_groups'])}"
    elif age_minutes > STALE_MINUTES:
        # 体检数据过期是"体检调度"的问题，不是数据源的问题，不算不健康。
        # 容器重启一次就把每小时体检往后推最多 60 分钟，为此报警是误报。
        overall = "stale"
        message = f"体检数据已 {age_minutes} 分钟未更新，体检调度可能停了"
    elif report["status"] == "degraded":
        overall = "degraded"
        # 说清"哪一组、现在靠谁在出数"，别只报个"降级"让人自己去猜
        switches = []
        for group in report["primary_down"]:
            alive = "、".join(
                item["label"] for item in sources if item["group"] == group and item["ok"]
            )
            switches.append(f"{group}改用{alive}")
        message = "主源不可用，" + "；".join(switches)
    else:
        overall = "ok"
        failed_labels = [item["label"] for item in sources if not item["ok"]]
        message = "全部数据源正常"
        if failed_labels:
            # 备用/加速源掉线不影响出数，但要说出来，否则"没退路"这事没人知道
            message = f"全部正常，{'、'.join(failed_labels)} 不可用（不影响出数）"

    return {
        "status": overall,
        # 给探针用的布尔值：只有"整组不可用"才算不健康。
        # Gatus 的 pat() 不支持正则里的 |，用布尔字段比在条件里拼字符串可靠。
        # 体检数据过期不算：那是"体检调度"的问题，不是数据源的问题——
        # 容器重启一次就把每小时体检往后推最多 60 分钟，为这个报警是误报。
        # 真有问题才报：整组数据源挂了。
        "healthy": overall in ("ok", "degraded", "stale"),
        "checked_at": newest.isoformat(),
        "age_minutes": age_minutes,
        "sources": sources,
        "down_groups": report["down_groups"],
        "failed": report["failed"],
        "message": message,
    }


def probe_in_background() -> None:
    """启动时调用：上一次体检过期就在后台补一次，不阻塞服务启动。"""

    def _job() -> None:
        try:
            session = SessionLocal()
            try:
                current = status(session)
            finally:
                session.close()
            if current["status"] not in ("unknown", "stale"):
                return
            probe_and_store()
        except Exception as exc:  # pragma: no cover - 后台任务只记录
            logger.warning("数据源体检补跑失败: %s", exc)

    threading.Thread(target=_job, name="datasource-probe", daemon=True).start()
