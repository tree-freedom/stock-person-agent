"""哨兵信号：按我自己的口径盯着市场，有票穿过我的线时提醒我。

只记事实，不给买卖建议。线不是我拍的：它来自我自己的历史买入分位，
所以这条线会随着我自己的记录变化——这就是「越用越懂我」的地方。

两个门槛，缺一不可：
- 现在分位低于我的线；
- 而且是这几天刚穿下来的（一直便宜的票不重复提醒，那是噪音）。
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent.config import Settings
from stock_agent.database import (
    ACCOUNT_REAL,
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    Alert,
    AlertAck,
    JobRun,
    Security,
    SessionLocal,
    Trade,
    ValuationSample,
    Watchlist,
    bind_owner_scope,
)
from stock_agent.notifier import build_notifier
from stock_agent.trades import (
    behavior_features,
    latest_position_snapshot,
    valuation_percentile,
)

# 没有交易记录时的兜底线：低于 30% 分位算便宜。
DEFAULT_CHEAP_PERCENTILE = 30.0
# 穿越判断回看几天：PE 样本是周频的，回看 7 天刚好覆盖一个样本周期。
LOOKBACK_DAYS = 7
# 同一只票多少天内不重复提醒。
COOLDOWN_DAYS = 14
# 一次最多算几条信号。
MAX_SIGNALS = 3
# 信号在告警表里长这样：document_id 为空的就是信号（公告告警一定有 document_id）。
SIGNAL_LEVEL = "important"
# 信号正文里的两行事实，拼待办卡的人话理由时从这里取数。
_SIGNAL_TRIGGER_RE = re.compile(r"PE 三年分位从\s*([0-9.]+)%\s*降到\s*([0-9.]+)%")
_SIGNAL_LINE_RE = re.compile(r"你的线：\s*([0-9.]+)%")


def my_buy_percentiles(db: Session) -> dict[tuple[str, str], float]:
    """我买入每只票时的 PE 三年分位，同一只票以最近一次买入为准。"""
    result: dict[tuple[str, str], float] = {}
    trades = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date, Trade.id)
    ).all()
    for row in trades:
        if row.side not in {"buy", "add"}:
            continue
        percent = valuation_percentile(db, row.market, row.code, row.trade_date)
        if percent is not None:
            result[(row.market, row.code)] = percent
    return result


def my_buy_dates(db: Session) -> dict[tuple[str, str], str]:
    """我买入每只票的日期（最近一次）。"""
    result: dict[tuple[str, str], str] = {}
    trades = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date, Trade.id)
    ).all()
    for row in trades:
        if row.side in {"buy", "add"} and row.trade_date:
            result[(row.market, row.code)] = row.trade_date
    return result


def my_line(db: Session) -> float:
    """我的「便宜」线：历史买入时 PE 分位的中位数。

    没有买入记录就退回 30——那时还没有我的口径可言，先用个保守默认值。
    """
    median = behavior_features(db).get("pe_percentile_median")
    if median is None:
        return DEFAULT_CHEAP_PERCENTILE
    return float(median)


def watch_universe(db: Session) -> list[dict[str, Any]]:
    """要盯的票：我的持仓 + 我的自选。持仓排在前面。"""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    snapshot = latest_position_snapshot(db)
    if snapshot:
        for holding in snapshot["holdings"]:
            key = (holding["market"], holding["code"])
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "market": holding["market"],
                    "code": holding["code"],
                    "name": holding["name"],
                    "holding": True,
                }
            )
    for row in db.scalars(select(Watchlist).where(Watchlist.active.is_(True))).all():
        security = db.get(Security, row.security_id)
        if security is None:
            continue
        key = (security.market, security.code)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "market": security.market,
                "code": security.code,
                "name": security.name,
                "holding": False,
            }
        )
    return items


def _security_of(db: Session, market: str, code: str) -> Security | None:
    """信号要挂到票上：没有这条记录就不发（告警表要外键）。"""
    return db.scalar(
        select(Security).where(Security.market == market, Security.code == code)
    )


def _in_cooldown(db: Session, security_id: int, days: int) -> bool:
    """这只票最近提醒过没有。"""
    since = datetime.now(UTC) - timedelta(days=days)
    row = db.scalar(
        select(Alert.id)
        .where(
            Alert.security_id == security_id,
            Alert.document_id.is_(None),
            # 判断点提醒、研究复核提醒也挂在 alerts 里（document_id 为空），不能算成估值信号
            ~Alert.fingerprint.like(f"{CHECKPOINT_ALERT_PREFIX}%"),
            ~Alert.fingerprint.like(f"{RESEARCH_ALERT_PREFIX}%"),
            Alert.created_at >= since,
        )
        .limit(1)
    )
    return row is not None


def _sample_date(db: Session, market: str, code: str) -> str:
    """估值样本到哪一天：信号里要写清楚，不能拿旧数据说「现在」。"""
    return (
        db.scalar(
            select(ValuationSample.date)
            .where(ValuationSample.market == market, ValuationSample.code == code)
            .order_by(ValuationSample.date.desc())
            .limit(1)
        )
        or ""
    )


def compute_valuation_signals(
    db: Session,
    *,
    as_of: str | None = None,
    threshold: float | None = None,
    lookback_days: int = LOOKBACK_DAYS,
    cooldown_days: int = COOLDOWN_DAYS,
) -> list[dict[str, Any]]:
    """算今天有哪些票穿过了我的线。只算，不写库。

    只报「刚穿下来的」：一直便宜的票不重复提醒。
    """
    today = as_of or date.today().isoformat()
    line = threshold if threshold is not None else my_line(db)
    previous_day = (
        date.fromisoformat(today) - timedelta(days=lookback_days)
    ).isoformat()
    my_percentiles = my_buy_percentiles(db)
    my_dates = my_buy_dates(db)
    signals: list[dict[str, Any]] = []
    for item in watch_universe(db):
        market = item["market"]
        code = item["code"]
        security = _security_of(db, market, code)
        if security is None:
            continue
        current = valuation_percentile(db, market, code, today)
        if current is None or current > line:
            continue
        previous = valuation_percentile(db, market, code, previous_day)
        if previous is None or previous <= line:
            # 不是这几天穿下来的：一直便宜，不算新信号
            continue
        if _in_cooldown(db, security.id, cooldown_days):
            continue
        key = (market, code)
        mine = my_percentiles.get(key)
        mine_date = my_dates.get(key, "")
        lines = [
            f"- 触发：PE 三年分位从 {previous:.1f}% 降到 {current:.1f}%",
            f"- 你的线：{line:.1f}%（你历史买入的分位中位数）",
        ]
        if mine is not None:
            lines.append(f"- 你上次买它时：{mine:.1f}%（{mine_date}）")
        lines.append(f"- 估值样本截至：{_sample_date(db, market, code) or '未知'}")
        signals.append(
            {
                "security_id": security.id,
                "market": market,
                "code": code,
                "name": security.name,
                "symbol": security.symbol,
                "holding": bool(item["holding"]),
                "percentile": current,
                "previous_percentile": previous,
                "threshold": line,
                "my_percentile": mine,
                "my_buy_date": mine_date,
                "title": (
                    f"[估值] {security.name}（{security.symbol}）："
                    f"PE 三年分位 {previous:.1f}% → {current:.1f}%"
                ),
                "body": "\n".join(lines),
                "fingerprint": hashlib.sha1(
                    f"sig|valuation|{market}|{code}|{today}".encode()
                ).hexdigest(),
            }
        )
    signals.sort(key=lambda item: item["percentile"])
    return signals[:MAX_SIGNALS]


def signal_why(body: str) -> str:
    """从信号正文拼一句人话：为什么提醒你。解析不出来时返回空串。"""
    trigger = _SIGNAL_TRIGGER_RE.search(body or "")
    line = _SIGNAL_LINE_RE.search(body or "")
    if trigger is None or line is None:
        return ""
    previous, current = trigger.group(1), trigger.group(2)
    line_value = line.group(1)
    # current == line 时是刚踩到线，不是跌破
    cross = "跌破" if float(current) < float(line_value) else "跌到"
    return (
        f"PE 三年分位从 {previous}% 降到 {current}%，"
        f"刚{cross}你的线 {line_value}%（你历史买入的分位中位数）。"
    )


def signal_json(db: Session, alert: Alert) -> dict[str, Any]:
    """一条信号给前端看。"""
    security = db.get(Security, alert.security_id)
    return {
        "id": alert.id,
        "security_id": alert.security_id,
        "market": security.market if security else "",
        "code": security.code if security else "",
        "name": security.name if security else "",
        "symbol": security.symbol if security else "",
        "title": alert.title,
        "body": alert.body,
        "why": signal_why(alert.body),
        "level": alert.level,
        "sent": alert.sent,
        "created_at": alert.created_at.isoformat() if alert.created_at else "",
    }


def pending_signals(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    """待办列表：所有还没处理的信号，最新的在前。

    原来只返回一条（今天页顶部那一条）；改成列表是因为待办要能一次看全，
    而不是处理完一条才冒出下一条。
    """
    rows = db.scalars(
        select(Alert)
        .where(Alert.document_id.is_(None))
        # 判断点提醒、研究复核提醒不算估值信号，今天页各有各的卡片
        .where(~Alert.fingerprint.like(f"{CHECKPOINT_ALERT_PREFIX}%"))
        .where(~Alert.fingerprint.like(f"{RESEARCH_ALERT_PREFIX}%"))
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(limit)
    ).all()
    return [
        signal_json(db, alert)
        for alert in rows
        if db.get(AlertAck, alert.id) is None
    ]


def watching_summary(db: Session) -> dict[str, int]:
    """盯盘规模：总只数、其中持仓几只、自选几只。

    待办空的时候要能说清「我在上班，不是没数据」——没有这个数，
    一片空白和一个坏掉的页面长得一模一样。
    """
    universe = watch_universe(db)
    holding = sum(1 for item in universe if item["holding"])
    return {
        "total": len(universe),
        "holding": holding,
        "watchlist": len(universe) - holding,
    }


def pending_signal(db: Session) -> dict[str, Any] | None:
    """最新一条还没处理的信号。没有就空着。

    待办页改用 pending_signals（列表）之后生产代码里没有调用者了，
    但测试还在用它锁「飞书推的和待办顶的是同一只票」，先留着。
    """
    rows = db.scalars(
        select(Alert)
        .where(Alert.document_id.is_(None))
        .where(~Alert.fingerprint.like(f"{CHECKPOINT_ALERT_PREFIX}%"))
        .where(~Alert.fingerprint.like(f"{RESEARCH_ALERT_PREFIX}%"))
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(20)
    ).all()
    for alert in rows:
        if db.get(AlertAck, alert.id) is None:
            return signal_json(db, alert)
    return None


def scan_valuation_signals(settings: Settings) -> str:
    """信号扫描流水线：算信号 → 写库 → 飞书推一条。"""
    session = SessionLocal()
    bind_owner_scope(session)
    run = JobRun(job_name="signal_scan")
    session.add(run)
    session.commit()
    created = 0
    sent = 0
    details: list[str] = []
    written: list[tuple[Alert, dict[str, Any]]] = []
    try:
        signals = compute_valuation_signals(session)
        notifier = build_notifier(settings)
        # 反着写：最值得提醒的那条（分位最低）留到最后写。
        # 今天页顶的是最新一条，飞书也推最新一条——两边指同一只票。
        for item in reversed(signals):
            existing = session.scalar(
                select(Alert.id).where(Alert.fingerprint == item["fingerprint"])
            )
            if existing is not None:
                continue
            alert = Alert(
                security_id=item["security_id"],
                document_id=None,
                fingerprint=item["fingerprint"],
                level=SIGNAL_LEVEL,
                title=item["title"],
                body=item["body"],
            )
            session.add(alert)
            session.commit()
            session.refresh(alert)
            created += 1
            written.append((alert, item))
        # 飞书每次只推一条：一次给我推三条就是噪音了。
        # 推最后写的那条，也就是最值得提醒的那条（分位最低）。
        if written and notifier.configured:
            alert, item = written[-1]
            try:
                ok = notifier.send(
                    alert.title,
                    alert.body,
                    f"{settings.app_base_url}/security/{alert.security_id}",
                )
                alert.sent = bool(ok)
                session.commit()
                if ok:
                    sent += 1
                else:
                    details.append(f"{item['name']}: 通知未发送")
            except Exception as exc:
                details.append(f"{item['name']}: {exc}")
        run.status = "success" if not details else "failed"
        run.detail = (
            f"算出 {len(signals)} 条信号，写入 {created} 条，通知发出 {sent} 条。"
            + ("\n" + "\n".join(details[:5]) if details else "")
        )
        return run.detail
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()