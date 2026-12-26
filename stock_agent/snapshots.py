"""判断快照：我在什么时候、对哪只票做了什么，当时它长什么样。

为什么要有这一层：特征只有判断发生的那一刻才算得出来。面板今天 26 列、
明天可能多一列——存的时候不知道哪一列以后有用，所以整行都存。
画像以后只从这里学，不再从「今天的面板」现取。

边界（用户定的）：
- 只记事实，不给买卖建议；
- 每条必须带 features_source：买入时点的值和今天的值不能混进同一个统计；
- 补不回来的列就不补——宁可少几个数，也不拿今天的值冒充当时；
- 快照是附加记录：它写失败，不能把已经成功的表态或交易弄挂。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stock_agent import screener
from stock_agent.database import (
    ACCOUNT_REAL,
    FeatureCatalog,
    JudgmentSnapshot,
    PreferenceNote,
    SentinelCandidate,
    SentinelFeedback,
    StyleProfile,
    Trade,
    ValuationSample,
    utcnow,
)

logger = logging.getLogger(__name__)

# 面板里 -999 是「这项没算出来」的哨兵值，不能当真数存下来
SENTINEL_FLOOR = -900
# 已经在列里的标识，不重复进 features
IDENTITY_KEYS = ("market", "code", "name", "symbol")
# 买入日 ±这么多天内的周频估值都算「当时」：估值样本是周频，不是每天都有
VALUATION_WINDOW_DAYS = 3
# 口径排序给「没有分位」的票填的占位值是 999（criteria._rank）。分位不可能超过 100，
# 超过就是占位值——存进快照就是假数，以后会污染统计。
PERCENTILE_MAX = 100.0

LIVE = "live"
BACKFILL_VALUATION = "backfill_valuation"
BACKFILL_TODAY = "backfill_today"
BACKFILL_CANDIDATE = "backfill_candidate"
FEATURES_SOURCES = (LIVE, BACKFILL_VALUATION, BACKFILL_TODAY, BACKFILL_CANDIDATE)

# 交易里只有这些方向是我做的判断；分红、申购、送转是事实，不是判断
JUDGMENT_SIDES = ("buy", "add", "sell", "reduce")


def _today() -> str:
    """按应用时区算「今天」：容器跑在 UTC，北京时间凌晨会差一天。"""
    from stock_agent.config import get_settings

    return datetime.now(ZoneInfo(get_settings().app_timezone)).date().isoformat()


def _number(value: Any) -> float | None:
    """能用的数才算数：布尔、NaN、无穷、-999 哨兵值一律当没有。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or number <= SENTINEL_FLOOR:
        return None
    return number


def freeze_features(row: Any) -> dict[str, Any]:
    """把面板的一整行冻成快照：数值列存数，文字列存字，缺的不补。

    存全量列是故意的——存的时候不知道哪一列以后有用，
    少存一列，以后那个维度就永远算不出来。
    """
    items = row.items() if hasattr(row, "items") else dict(row).items()
    features: dict[str, Any] = {}
    for key, value in items:
        name = str(key)
        if name in IDENTITY_KEYS:
            continue
        if isinstance(value, bool):
            features[name] = value
            continue
        number = _number(value)
        if number is not None:
            if name.endswith("_percentile_3y") and not 0 <= number <= PERCENTILE_MAX:
                continue
            features[name] = round(number, 4)
        elif isinstance(value, str) and value.strip():
            features[name] = value.strip()
    return features


def panel_features(market: str, code: str) -> dict[str, Any]:
    """从手上已有的面板里取这一只此刻的样子。

    面板没建就返回空：记一条快照不值得去拉一次全市场（几十秒）。
    """
    cached = screener.current_panel(market)
    if cached is None:
        return {}
    panel = cached[0]
    if "code" not in panel.columns:
        return {}
    hit = panel[panel["code"].astype(str) == str(code)]
    if hit.empty:
        return {}
    return freeze_features(hit.iloc[0])


def valuation_features(
    db: Session, market: str, code: str, on_date: str
) -> dict[str, Any]:
    """那天 ±3 天内的周频 PE/PB。

    只有这两个维度有历史，其余列补不回来——所以回填的快照只带这两列，
    不拿今天的市值、成交额冒充买入当时。
    """
    try:
        day = date.fromisoformat(on_date)
    except (TypeError, ValueError):
        return {}
    start = (day - timedelta(days=VALUATION_WINDOW_DAYS)).isoformat()
    end = (day + timedelta(days=VALUATION_WINDOW_DAYS)).isoformat()
    rows = db.execute(
        select(ValuationSample.date, ValuationSample.pe, ValuationSample.pb).where(
            ValuationSample.market == market,
            ValuationSample.code == code,
            ValuationSample.date >= start,
            ValuationSample.date <= end,
        )
    ).all()
    best: tuple[int, float | None, float | None] | None = None
    for sample_date, pe, pb in rows:
        if _number(pe) is None and _number(pb) is None:
            continue
        gap = abs((date.fromisoformat(sample_date) - day).days)
        if best is None or gap < best[0]:
            best = (gap, pe, pb)
    if best is None:
        return {}
    features: dict[str, Any] = {}
    for key, value in (("pe_ttm", best[1]), ("pb", best[2])):
        number = _number(value)
        if number is not None:
            features[key] = round(number, 4)
    return features


def profile_version(db: Session) -> int | None:
    """当时用的画像版本：style_profiles 里最新的一条。没有就是 None。"""
    return db.scalar(select(StyleProfile.id).order_by(StyleProfile.id.desc()).limit(1))


def _dedupe_key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def record_snapshot(
    db: Session,
    *,
    market: str,
    code: str,
    trigger: str,
    action: str,
    features: dict[str, Any],
    name: str = "",
    event_date: str = "",
    reason: str = "",
    text: str = "",
    features_source: str = LIVE,
    version: int | None = None,
) -> dict[str, Any] | None:
    """落一条判断快照。同一件事重复触发不会变成两条。

    调用方要先把自己的主记录提交了再来：这里自己 commit，
    万一撞唯一约束要回滚，不能把别人的写入一起回滚掉。
    """
    if not market or not code or not features:
        # 没有特征就没什么可冻结的：记一条空行只会污染统计
        return None
    event_date = event_date or _today()
    key = _dedupe_key(
        trigger, market, str(code), action, event_date, reason, text, features_source
    )
    if db.scalar(
        select(JudgmentSnapshot.id).where(JudgmentSnapshot.dedupe_key == key)
    ):
        return None
    row = JudgmentSnapshot(
        event_date=event_date,
        market=market,
        code=str(code),
        name=name,
        trigger=trigger,
        action=action,
        reason=reason,
        text=text,
        features_json=json.dumps(features, ensure_ascii=False),
        features_source=features_source,
        profile_version=version,
        dedupe_key=key,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # 两个请求同时记同一件事：后到的那个直接放弃
        db.rollback()
        return None
    return {
        "id": row.id,
        "event_date": event_date,
        "features_source": features_source,
        "features": len(features),
    }


def record_judgment(
    db: Session,
    *,
    trigger: str,
    action: str,
    market: str,
    code: str,
    name: str = "",
    reason: str = "",
    text: str = "",
    event_date: str = "",
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """表态类判断：优先取此刻面板里这一只的整行；面板没有就用卡片带来的快照。

    卡片上的快照是今天扫描时存的，也是「当时」——两者都标 live。
    """
    features = panel_features(market, code)
    if not features:
        features = freeze_features(fallback or {})
    return record_snapshot(
        db,
        market=market,
        code=code,
        name=name,
        trigger=trigger,
        action=action,
        event_date=event_date,
        reason=reason,
        text=text,
        features=features,
        features_source=LIVE,
        version=profile_version(db),
    )


def record_trade_judgment(
    db: Session,
    *,
    market: str,
    code: str,
    side: str,
    trade_date: str,
    name: str = "",
    price: float | None = None,
    reason: str = "",
) -> dict[str, Any] | None:
    """一笔交易：今天的交易取此刻面板；过去的交易只能取当时的 PE/PB。

    过去那笔的成交价是事实，和买入时点的 PE/PB 放在一起不违反「不混算」——
    它们都是那一刻的东西。
    """
    if side not in JUDGMENT_SIDES:
        return None
    if trade_date >= _today():
        return record_snapshot(
            db,
            market=market,
            code=code,
            name=name,
            trigger="trade",
            action=side,
            event_date=trade_date,
            text=reason,
            features=panel_features(market, code),
            features_source=LIVE,
            version=profile_version(db),
        )
    features = valuation_features(db, market, code, trade_date)
    number = _number(price)
    if number is not None:
        features = {"price": round(number, 4), **features}
    return record_snapshot(
        db,
        market=market,
        code=code,
        name=name,
        trigger="trade",
        action=side,
        event_date=trade_date,
        text=reason,
        features=features,
        features_source=BACKFILL_VALUATION,
    )


def sync_catalog(db: Session, market: str, panel: pd.DataFrame) -> int:
    """把面板实际的列写进字典：label / unit / group 取筛选器已有的指标目录。

    字典不手写：面板加一列，这里就多一行；港股缺的列在 coverage 上直接看得见。
    """
    if panel is None or panel.empty:
        return 0
    registry = screener.METRIC_BY_KEY if market == "A" else screener.HK_METRIC_BY_KEY
    total = len(panel)
    written = 0
    for column in panel.columns:
        key = str(column)
        series = panel[column]
        if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(
            series
        ):
            kind = "number"
            usable = int(series.map(lambda value: _number(value) is not None).sum())
        else:
            kind = "text"
            usable = int(
                series.map(
                    lambda value: isinstance(value, str) and bool(value.strip())
                ).sum()
            )
        metric = registry.get(key)
        row = db.scalar(
            select(FeatureCatalog).where(
                FeatureCatalog.market == market, FeatureCatalog.key == key
            )
        )
        if row is None:
            row = FeatureCatalog(market=market, key=key)
            db.add(row)
        row.label = metric.label if metric else key
        row.unit = metric.unit if metric else ""
        row.group = metric.group if metric else ""
        row.kind = kind
        row.source = "panel"
        row.coverage = round(usable / total, 4) if total else 0.0
        row.updated_at = utcnow()
        written += 1
    db.commit()
    return written


def _candidate_features(
    db: Session, market: str, code: str, scan_date: str = ""
) -> dict[str, Any]:
    """那次扫描给这只票留的快照。历史候选里存着当时面板的整行。

    表态记的 scan_date 可能比候选晚一天（当天重扫后这只票没再进候选），
    所以取该日期之前最近的一次，而不是精确匹配——宁可早一天，也别拿今天的面板冒充。
    """
    statement = select(SentinelCandidate).where(
        SentinelCandidate.market == market, SentinelCandidate.code == code
    )
    if scan_date:
        statement = statement.where(SentinelCandidate.scan_date <= scan_date)
    row = db.scalars(
        statement.order_by(SentinelCandidate.scan_date.desc(), SentinelCandidate.id.desc())
        .limit(1)
    ).first()
    if row is None:
        return {}
    try:
        return json.loads(row.snapshot_json or "{}")
    except json.JSONDecodeError:
        return {}


def _count(counts: dict[str, int], result: dict[str, Any] | None) -> None:
    if result:
        source = result["features_source"]
        counts[source] = counts.get(source, 0) + 1


def backfill(db: Session) -> dict[str, int]:
    """一次性回填：历史上做过的判断，能补到什么程度就补到什么程度。幂等，重复跑不多一行。

    - 过去的交易写两条：买入时点的 PE/PB（backfill_valuation）、
      今天面板的整行（backfill_today）。一条快照只带一个来源，所以拆开。
    - 表态和纠正：当时候选里留着的快照（backfill_candidate），没有就取今天的面板。
    - 历史候选只是系统推过的曝光记录，不是我的判断，不回填。
    """
    counts: dict[str, int] = {}
    today = _today()
    panels: dict[str, pd.DataFrame] = {}

    def today_features(market: str, code: str) -> dict[str, Any]:
        if market not in panels:
            cached = screener.current_panel(market)
            panels[market] = cached[0] if cached else pd.DataFrame()
        panel = panels[market]
        if panel.empty or "code" not in panel.columns:
            return {}
        hit = panel[panel["code"].astype(str) == str(code)]
        return freeze_features(hit.iloc[0]) if not hit.empty else {}

    for row in db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL, Trade.side.in_(JUDGMENT_SIDES))
        .order_by(Trade.id)
    ).all():
        _count(
            counts,
            record_trade_judgment(
                db,
                market=row.market,
                code=row.code,
                name=row.name,
                side=row.side,
                trade_date=row.trade_date,
                price=row.price,
                reason=row.reason,
            ),
        )
        if row.trade_date >= today:
            continue
        # 其余列只有今天的面板：单独一条，标明它不是买入当时
        _count(
            counts,
            record_snapshot(
                db,
                market=row.market,
                code=row.code,
                name=row.name,
                trigger="trade",
                action=row.side,
                event_date=row.trade_date,
                text=row.reason,
                features=today_features(row.market, row.code),
                features_source=BACKFILL_TODAY,
            ),
        )

    for row in db.scalars(select(SentinelFeedback).order_by(SentinelFeedback.id)).all():
        features = _candidate_features(db, row.market, row.code, row.scan_date)
        source = BACKFILL_CANDIDATE
        if not features:
            features = today_features(row.market, row.code)
            source = BACKFILL_TODAY
        _count(
            counts,
            record_snapshot(
                db,
                market=row.market,
                code=row.code,
                name=row.name,
                trigger="candidate",
                action=row.action,
                event_date=row.scan_date or today,
                reason=row.reason,
                features=features,
                features_source=source,
            ),
        )

    for row in db.scalars(select(PreferenceNote).order_by(PreferenceNote.id)).all():
        try:
            features = json.loads(row.snapshot_json or "{}")
        except json.JSONDecodeError:
            features = {}
        source = BACKFILL_CANDIDATE
        if not features:
            features = today_features(row.market, row.code)
            source = BACKFILL_TODAY
        _count(
            counts,
            record_snapshot(
                db,
                market=row.market,
                code=row.code,
                name=row.name,
                trigger="signal" if row.source == "signal" else "candidate",
                action="dismiss",
                event_date=row.created_at.date().isoformat() if row.created_at else today,
                reason=row.reason,
                text=row.text,
                features=features,
                features_source=source,
            ),
        )
    return counts


def snapshot_stats(db: Session) -> dict[str, Any]:
    """按来源和触发点各有多少条：第 1 步的验收只看这个。"""
    by_source = {
        key: count
        for key, count in db.execute(
            select(JudgmentSnapshot.features_source, func.count())
            .group_by(JudgmentSnapshot.features_source)
        ).all()
    }
    by_trigger = {
        key: count
        for key, count in db.execute(
            select(JudgmentSnapshot.trigger, func.count()).group_by(
                JudgmentSnapshot.trigger
            )
        ).all()
    }
    return {
        "total": sum(by_source.values()),
        "by_source": by_source,
        "by_trigger": by_trigger,
    }
