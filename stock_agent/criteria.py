"""我的口径：按我的风格给全市场打分，产出今天值得看的候选。

和筛选器不是一回事。筛选器是 AND：条件全中才出票，全市场可能只剩几只，
看着精确，实际是把九成的票直接筛掉，剩下的还可能是运气。
口径是加权：每命中一条标签加一分，命中越多排越前，单条不排除任何一只票——
这样才能在我的风格里排出优先级。

标签按四个维度组织：安全边际、兜底回报、现金流、估值回归。
每个标签背后挂一个可计算的指标和阈值，所以我看得懂"命中了什么"，也能随时改。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.orm import Session

from stock_agent import auth, style
from stock_agent.brief import brief_map, refresh_briefs
from stock_agent.database import (
    Criterion,
    SentinelCandidate,
    SentinelEcho,
    SentinelFeedback,
    utcnow,
)
from stock_agent.screener import build_hk_panel, build_panel, cache_panel
from stock_agent.snapshots import freeze_features, sync_catalog

logger = logging.getLogger(__name__)

DIMENSIONS = ("安全边际", "兜底回报", "现金流", "估值回归", "流动性")

# 每天推给我看的张数。回音「上次推的 N 只」也只算这些——库里存着 50 条，
# 页面只给看 10 张，把没给我看过的也算进「后来怎样」是自欺。
PUSH_LIMIT = 10
# 「不感兴趣」的窗口：从最近一次表态算起，30 天内不再出现。
FEEDBACK_WINDOW_DAYS = 30
# 同类理由攒够这么多次，才值得给一条改口径的建议。
SUGGESTION_MIN_COUNT = 3
SUGGESTED_LIQUID = 1e8

# 理由只能是事实：看好看空不算理由，那是我自己的判断，不该喂回去。
# 后 6 个是待办页「不用了」用的：不是否定这只票，只是说清为什么这次不用。
FEEDBACK_REASONS: dict[str, str] = {
    "sector": "行业不想碰",
    "small": "太小不好动手",
    "seen": "已经看过",
    "unclear": "看不懂",
    # 只写一句话、给不出分类时用这个：不替用户挑一个理由，只如实记原话
    "other": "说不上来哪不对",
    "ignore": "不用管这个",
    "disagree": "判断不认同",
    "concluded": "已有结论",
    "later": "先放放",
    "done": "已经处理过了",
    "no_more": "不想再提醒这类",
}
FEEDBACK_ACTIONS = ("dismiss", "research")


@dataclass(frozen=True)
class CriterionSeed:
    tag_key: str
    dimension: str
    label: str
    metric: str
    op: str
    value: float


# 阈值取自我那两套预设「安全边际+估值回归」，维度按我说的四条风格归位。
# 预设里的 ROE > 10 不在这四条里，先不放进来。
DEFAULT_CRITERIA: tuple[CriterionSeed, ...] = (
    CriterionSeed("pe_pct_low", "安全边际", "PE 三年分位低", "pe_percentile_3y", "lte", 30.0),
    CriterionSeed("pb_pct_low", "安全边际", "PB 三年分位低", "pb_percentile_3y", "lte", 30.0),
    CriterionSeed("pe_low", "安全边际", "市盈率低", "pe_ttm", "lte", 15.0),
    CriterionSeed("pb_low", "安全边际", "市净率低", "pb", "lte", 3.0),
    CriterionSeed("debt_low", "安全边际", "负债率低", "debt_ratio", "lte", 60.0),
    CriterionSeed("yield_high", "兜底回报", "股东回报率高", "total_yield_pct", "gte", 3.0),
    CriterionSeed("net_cash", "兜底回报", "净现金为正", "net_cash_to_cap_pct", "gt", 0.0),
    CriterionSeed("ocf_positive", "现金流", "经营现金流为正", "ocf_per_share", "gt", 0.0),
    CriterionSeed("roe_trend_up", "估值回归", "ROE 在变好", "roe_trend_3y", "gte", 0.0),
    # 流动性是后来加的第五条：它不是我的风格，是「看得中、动得了」的门槛。
    # 做成加权而不是硬下限——小市值票不排除，只是往后排，风格那一票不因此丢掉。
    CriterionSeed("liquid", "流动性", "日成交额达标", "amount", "gte", 5e7),
)

# 已停用：快照改存那一刻面板的全部列（snapshots.freeze_features）。
# 留着是为了对账——老的 snapshot_json 里只有这 14 个字段，
# 港股实得 11 个（缺的那几列当时就没取），而且漏了成交额和换手率。
SNAPSHOT_METRICS = (
    "price",
    "pe_ttm",
    "pb",
    "pe_percentile_3y",
    "pb_percentile_3y",
    "total_yield_pct",
    "dividend_yield_pct",
    "buyback_yield_pct",
    "net_cash_to_cap_pct",
    "roe",
    "roe_trend_3y",
    "debt_ratio",
    "ocf_per_share",
    "market_cap",
)

OPS = ("gt", "gte", "lt", "lte")


class CriterionError(ValueError):
    """口径参数不对。"""


class CriterionNotFound(CriterionError):
    """要改的那条标签不存在。"""


def seed_defaults(db: Session) -> int:
    """把默认口径落库。已存在的标签不动——我改过的阈值不能被重新导入覆盖。"""
    existing = {row.tag_key for row in db.scalars(select(Criterion)).all()}
    added = 0
    for seed in DEFAULT_CRITERIA:
        if seed.tag_key in existing:
            continue
        db.add(Criterion(**seed.__dict__))
        added += 1
    db.commit()
    return added


def list_criteria(db: Session, *, enabled_only: bool = False) -> list[Criterion]:
    statement = select(Criterion)
    if enabled_only:
        statement = statement.where(Criterion.enabled.is_(True))
    return list(db.scalars(statement.order_by(Criterion.id)).all())


def criterion_json(row: Criterion) -> dict[str, Any]:
    return {
        "id": row.id,
        "tag_key": row.tag_key,
        "dimension": row.dimension,
        "label": row.label,
        "metric": row.metric,
        "op": row.op,
        "value": row.value,
        "enabled": row.enabled,
    }


def update_criterion(
    db: Session,
    criterion_id: int,
    *,
    value: float | None = None,
    enabled: bool | None = None,
    op: str | None = None,
) -> dict[str, Any]:
    """改阈值或开关一条标签。标签本身不能删——口径要能看出是怎么演进的。"""
    row = db.get(Criterion, criterion_id)
    if row is None:
        raise CriterionNotFound("这条标签不存在")
    if op is not None:
        if op not in OPS:
            raise CriterionError(f"比较方式只能是：{'、'.join(OPS)}")
        row.op = op
    if value is not None:
        row.value = float(value)
    if enabled is not None:
        row.enabled = bool(enabled)
    db.commit()
    return criterion_json(row)


class FeedbackError(ValueError):
    """表态参数不对。"""


def _aware(value: datetime) -> datetime:
    """SQLite 取回来的是 naive datetime，和 aware 的 utcnow() 比不了。"""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def feedback_json(row: SentinelFeedback) -> dict[str, Any]:
    return {
        "market": row.market,
        "code": row.code,
        "name": row.name,
        "industry": row.industry,
        "action": row.action,
        "reason": row.reason,
        "reason_label": FEEDBACK_REASONS.get(row.reason, ""),
        "price": row.price,
        "scan_date": row.scan_date,
        "updated_at": _aware(row.updated_at).isoformat(),
    }


def record_feedback(
    db: Session,
    *,
    market: str,
    code: str,
    action: str,
    reason: str = "",
    name: str = "",
    industry: str = "",
    price: float | None = None,
    scan_date: str = "",
) -> dict[str, Any]:
    """记下我对一只候选的表态。同一只票只留一条：再表态就覆盖，窗口重新数。"""
    if action not in FEEDBACK_ACTIONS:
        raise FeedbackError(f"表态只能是：{'、'.join(FEEDBACK_ACTIONS)}")
    if action == "dismiss" and reason not in FEEDBACK_REASONS:
        raise FeedbackError("不感兴趣要选一个理由")
    if action == "research":
        reason = ""
    row = db.scalar(
        select(SentinelFeedback).where(
            SentinelFeedback.market == market,
            SentinelFeedback.code == code,
        )
    )
    now = utcnow()
    if row is None:
        row = SentinelFeedback(market=market, code=code, created_at=now)
        db.add(row)
    row.name = name or row.name
    row.industry = industry or row.industry
    row.action = action
    row.reason = reason
    if price is not None:
        row.price = float(price)
    row.scan_date = scan_date or row.scan_date
    # 显式写时间：值没变时 onupdate 不一定触发，窗口却要从这次表态重新数
    row.updated_at = now
    db.commit()
    return feedback_json(row)


def _within_window(row: SentinelFeedback, now: datetime) -> bool:
    return now - _aware(row.updated_at) < timedelta(days=FEEDBACK_WINDOW_DAYS)


def active_feedback(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """窗口内还有效的表态：哪些票不再推、哪些行业不进今天给我看的位置。"""
    now = now or utcnow()
    codes: set[tuple[str, str]] = set()
    industries: set[str] = set()
    for row in db.scalars(select(SentinelFeedback)).all():
        if not _within_window(row, now) or row.action != "dismiss":
            continue
        codes.add((row.market, row.code))
        if row.reason == "sector" and row.industry:
            industries.add(row.industry)
    return {"codes": codes, "industries": industries}


def _all_feedback(db: Session) -> dict[tuple[str, str], SentinelFeedback]:
    return {(row.market, row.code): row for row in db.scalars(select(SentinelFeedback)).all()}


def _hit(panel: pd.DataFrame, metric: str, op: str, value: float) -> pd.Series:
    numeric = pd.to_numeric(panel[metric], errors="coerce")
    if op == "gt":
        return numeric > value
    if op == "gte":
        return numeric >= value
    if op == "lt":
        return numeric < value
    return numeric <= value


def score_panel(panel: pd.DataFrame, criteria: list[Criterion]) -> pd.DataFrame:
    """按口径给面板上每只票打分：命中几条标签就是几分。

    这个市场没有的指标（比如港股没有回购）不参与打分，也不扣分：
    分母是"这个市场能评的标签数"，写在 total 里。
    """
    if panel.empty or not criteria:
        return panel.assign(score=0, total=0, hits="", hit_keys="")
    evaluated = [row for row in criteria if row.metric in panel.columns]
    if not evaluated:
        return panel.assign(score=0, total=0, hits="", hit_keys="")
    hits = pd.DataFrame(
        {row.tag_key: _hit(panel, row.metric, row.op, row.value) for row in evaluated},
        index=panel.index,
    )
    labels = {row.tag_key: row.label for row in evaluated}
    scored = panel.copy()
    scored["score"] = hits.sum(axis=1).astype(int)
    scored["total"] = len(evaluated)
    scored["hits"] = hits.apply(
        lambda row: "、".join(labels[key] for key in hits.columns if row[key]), axis=1
    )
    scored["hit_keys"] = hits.apply(
        lambda row: ",".join(key for key in hits.columns if row[key]), axis=1
    )
    return scored


def _rank(frame: pd.DataFrame) -> pd.DataFrame:
    """按口径排序：命中数多优先，同分时兜底回报高的优先，再同就 PE 分位低的优先。

    只按命中数排的话，8/9 的几十只票谁进前 10 就看原始顺序——等于随机。
    """
    ordered = frame.copy()
    for column, fallback in (("total_yield_pct", -999.0), ("pe_percentile_3y", 999.0)):
        if column in ordered:
            ordered[column] = pd.to_numeric(ordered[column], errors="coerce").fillna(fallback)
        else:
            ordered[column] = fallback
    return ordered.sort_values(
        ["score", "total_yield_pct", "pe_percentile_3y"],
        ascending=[False, False, True],
    )


def _liquid(frame: pd.DataFrame, criteria: list[Criterion]) -> pd.DataFrame:
    """买得动才推：流动性那条是门槛——用户自己加的「看得中、动得了」。

    智能体推荐不再被口径卡死，但「买得动」这条留住了：没成交额的票推了也没用。
    零成交额是硬事实（停牌或者根本没交易），不是风格门槛，先挡掉；
    用户自己设的成交额下限照旧生效。
    """
    if "amount" not in frame:
        return frame
    amount = pd.to_numeric(frame["amount"], errors="coerce")
    frame = frame[amount > 0]
    gate = next(
        (row for row in criteria if row.tag_key == "liquid" and row.enabled), None
    )
    if gate is None:
        return frame
    return frame[amount >= gate.value]


def _style_profile(db: Session, panel: pd.DataFrame, market: str) -> dict[str, Any]:
    """画像：我的票在两个市场的特征。

    缺哪个市场的样本就现建那个市场的面板补上——否则第一次扫描只有一只样本，
    尺度算不出来，风格分全是 0，白扫一遍。
    """
    cached = style.load_profile(db)
    have = {sample.get("market") for sample in cached.get("samples", [])}
    have.add(market)
    codes = style.my_codes(db)
    extra: list[dict[str, Any]] = []
    for other in ("A", "HK"):
        if other in have:
            continue
        # 我在这个市场没有票，补了也是空：不用白建一次面板
        if not any(code_market == other for code_market, _ in codes):
            continue
        try:
            other_panel, _meta = build_hk_panel() if other == "HK" else build_panel()
        except Exception as exc:  # noqa: BLE001 - 补样本失败不该让整次扫描挂掉
            logger.warning("补 %s 的画像样本失败：%s", other, exc)
            continue
        extra.extend(style.samples_from_panel(other_panel, codes, other))
    return style.build_profile(db, panel, market, extra_samples=extra)


def _rank_by_style(frame: pd.DataFrame) -> pd.DataFrame:
    """智能体这一路：先看像不像我买过的，再看口径命中几条。"""
    if "style_score" not in frame:
        return frame
    ordered = frame.copy()
    if "score" not in ordered:
        ordered["score"] = 0
    percentile = (
        pd.to_numeric(ordered["pe_percentile_3y"], errors="coerce").fillna(999.0)
        if "pe_percentile_3y" in ordered
        else pd.Series(999.0, index=ordered.index)
    )
    ordered["pe_percentile_3y"] = percentile
    return ordered.sort_values(
        ["style_score", "score", "pe_percentile_3y"],
        ascending=[False, False, True],
    )


def _tradable(frame: pd.DataFrame) -> pd.Series:
    """不可交易的票不进候选：没有价、ST、退市。"""
    name = (
        frame["name"].fillna("").astype(str)
        if "name" in frame
        else pd.Series("", index=frame.index)
    )
    price = (
        pd.to_numeric(frame["price"], errors="coerce")
        if "price" in frame
        else pd.Series(float("nan"), index=frame.index)
    )
    return (price > 0) & ~name.str.upper().str.contains("ST") & ~name.str.contains("退")


def _price_map(panel: pd.DataFrame) -> dict[str, float]:
    """面板里的现价：回音要用全市场那份，不只是进了候选的那几只。"""
    if panel.empty or "code" not in panel or "price" not in panel:
        return {}
    prices = pd.to_numeric(panel["price"], errors="coerce")
    return {
        str(code): float(price)
        for code, price in zip(panel["code"], prices, strict=False)
        if pd.notna(price) and price > 0
    }


def _change_pct(entry: float | None, last: float | None) -> float | None:
    if not entry or last is None or entry <= 0:
        return None
    return round((last - entry) / entry * 100, 2)


def _echo_rows(
    db: Session,
    market: str,
    scan_date: str,
    prices: dict[str, float],
    feedback: dict[tuple[str, str], SentinelFeedback],
) -> list[SentinelEcho]:
    """扫描时顺手把「上次推的」和「我否掉的」现在怎样了算出来。

    没有这一步，闭环只是系统自我感觉良好：我没法知道它给的东西后来对不对。
    """
    rows: list[SentinelEcho] = []
    previous = db.scalar(
        select(func.max(SentinelCandidate.scan_date)).where(
            SentinelCandidate.market == market,
            SentinelCandidate.scan_date < scan_date,
        )
    )
    if previous:
        pushed = db.scalars(
            select(SentinelCandidate)
            .where(
                SentinelCandidate.scan_date == previous,
                SentinelCandidate.market == market,
                SentinelCandidate.rank <= PUSH_LIMIT,
            )
            .order_by(SentinelCandidate.rank)
        ).all()
        for cand in pushed:
            mine = feedback.get((market, cand.code))
            # 既推过又被我否掉：只留「否掉」那条，不然同一只票在回音里出现两次
            if mine is not None and mine.action == "dismiss":
                continue
            entry = json.loads(cand.snapshot_json or "{}").get("price")
            last = prices.get(cand.code)
            rows.append(
                SentinelEcho(
                    scan_date=scan_date,
                    market=market,
                    code=cand.code,
                    name=cand.name,
                    industry=cand.industry,
                    kind="pushed",
                    entry_price=entry,
                    entry_date=previous,
                    last_price=last,
                    change_pct=_change_pct(entry, last),
                    researched=bool(mine is not None and mine.action == "research"),
                )
            )
    for (row_market, code), mine in feedback.items():
        if row_market != market or mine.action != "dismiss":
            continue
        last = prices.get(code)
        rows.append(
            SentinelEcho(
                scan_date=scan_date,
                market=market,
                code=code,
                name=mine.name,
                industry=mine.industry,
                kind="dismissed",
                entry_price=mine.price,
                entry_date=mine.scan_date,
                last_price=last,
                change_pct=_change_pct(mine.price, last),
                reason=mine.reason,
            )
        )
    return rows


def _today() -> str:
    """按应用时区算「今天」。

    容器跑在 UTC：北京时间凌晨触发扫描时 date.today() 会给出前一天，
    「今天」页上就会写着昨天的日期。
    """
    from stock_agent.config import get_settings

    return datetime.now(ZoneInfo(get_settings().app_timezone)).date().isoformat()


def _snapshot(row: pd.Series) -> dict[str, Any]:
    """那一刻这一行的全部列。

    以前只取固定的 14 个字段，漏了成交额——而打分正在用成交额。
    现在整行都存：存的时候不知道哪一列以后有用。
    """
    return freeze_features(row)


def run_scan(
    db: Session,
    market: str = "A",
    *,
    limit: int = 50,
    scan_date: str = "",
    panel: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """按口径给这个市场打分，把前 N 名落库。

    panel 传进来就不重新拉数（测试、复用筛选页刚建好的面板都走这条）。
    """
    # 每次扫描前补一遍默认标签：新加的口径会自动出现，我改过的阈值不会被覆盖
    seed_defaults(db)
    criteria = list_criteria(db, enabled_only=True)
    meta: dict[str, Any] = {}
    if panel is None:
        panel, meta = build_hk_panel() if market == "HK" else build_panel()
        # 顺手把面板放进筛选器的缓存：晚上想自己筛的时候不用再等一分钟拉数
        cache_panel(market, panel, meta)
    # 面板的列就是字典：加一列数据源，字典自己长出来
    sync_catalog(db, market, panel)
    scored = score_panel(panel, criteria)
    scored = scored[_tradable(scored)]
    scan_date = scan_date or _today()

    # 已经在我手里的票不进推荐：推荐是新主意，不是在让我重看一遍持仓
    held = style.held_codes(db)
    if held:
        # 按行 apply 会慢几千倍，这里只比对代码
        keep = [
            (market, code) not in held for code in scored["code"].astype(str).tolist()
        ]
        scored = scored[pd.Series(keep, index=scored.index)]

    # 我否掉的票，窗口内不再出现——这是「学」那一环真正起作用的地方
    window = active_feedback(db)
    feedback = _all_feedback(db)
    dismissed = {code for row_market, code in window["codes"] if row_market == market}
    if dismissed:
        scored = scored[~scored["code"].astype(str).isin(dismissed)]

    # 智能体这一路：像不像我买过的。画像来自我的交易和纠正，不是写死的规则
    profile = _style_profile(db, panel, market)
    style_scores = style.score_panel(
        panel, profile["samples"], profile["negatives"], market
    )
    scored = scored.assign(
        style_score=style_scores["style_score"],
        style_match=style_scores["style_match"],
    )

    # 两条路都留着：智能体按像不像我买过的排，用户自己筛的按口径命中排
    agent = _rank_by_style(_liquid(scored, criteria)).head(limit)
    criteria_rows = _rank(scored[scored["score"] > 0]).head(limit)
    agent_codes = set(agent["code"].astype(str))
    extra = criteria_rows[~criteria_rows["code"].astype(str).isin(agent_codes)]
    ranked = pd.concat([agent, extra])

    if window["industries"] and "industry" in ranked:
        # 整个行业我都不想碰：这些票仍可能排在后面，但不占今天给我看的位置
        blocked = ranked["industry"].fillna("").astype(str).isin(window["industries"])
        front = ranked[~blocked].head(PUSH_LIMIT)
        rest = ranked.drop(front.index).head(max(limit - len(front), 0))
        ranked = pd.concat([front, rest])
    scored = ranked

    # 写库段整段上锁：定时任务和改完口径后的重扫万一撞在一起，
    # 也不会两个扫描交错「删 + 插」把唯一约束撞出异常
    with _write_lock:
        rows = _write_candidates(db, scored, market, scan_date, panel, feedback)
    if profile["samples"]:
        style.save_profile(db, profile)
    return {
        "market": market,
        "scan_date": scan_date,
        "scanned": int(len(panel)),
        "kept": len(rows),
        "labels": [row.label for row in criteria],
        "evaluated": sorted({row.metric for row in criteria if row.metric in panel.columns}),
        "meta": meta,
        "style": {
            "summary": profile["summary"],
            "sample_count": profile["sample_count"],
            "market_counts": profile["market_counts"],
        },
        "top": rows[:10],
    }


def _snapshot_with_style(row: pd.Series) -> dict[str, Any]:
    """快照里多带风格分和最像的那一只：像不像我买过的。"""
    snapshot = _snapshot(row)
    if "style_score" in row and pd.notna(row["style_score"]):
        snapshot["style_score"] = round(float(row["style_score"]), 1)
    if "style_match" in row and isinstance(row["style_match"], str):
        snapshot["style_match"] = row["style_match"]
    return snapshot


def _write_candidates(
    db: Session,
    scored: pd.DataFrame,
    market: str,
    scan_date: str,
    panel: pd.DataFrame,
    feedback: dict[tuple[str, str], SentinelFeedback],
) -> list[dict[str, Any]]:
    """把这次扫描的候选和回音落库：先清掉今天这个市场的旧行，再整批写入。"""
    db.execute(
        delete(SentinelCandidate).where(
            SentinelCandidate.scan_date == scan_date,
            SentinelCandidate.market == market,
        )
    )
    rows: list[dict[str, Any]] = []
    for rank, (_, row) in enumerate(scored.iterrows(), start=1):
        record = SentinelCandidate(
            scan_date=scan_date,
            market=market,
            code=str(row.get("code", "")),
            name=str(row.get("name", "")),
            industry=str(row.get("industry", "") or ""),
            rank=rank,
            score=int(row["score"]),
            total=int(row["total"]),
            hits_json=json.dumps(
                row["hit_keys"].split(",") if row["hit_keys"] else [],
                ensure_ascii=False,
            ),
            snapshot_json=json.dumps(_snapshot_with_style(row), ensure_ascii=False),
        )
        db.add(record)
        rows.append(
            {
                "rank": rank,
                "code": record.code,
                "name": record.name,
                "industry": record.industry,
                "score": record.score,
                "total": record.total,
                "hits": row["hits"],
            }
        )
    db.execute(
        delete(SentinelEcho).where(
            SentinelEcho.scan_date == scan_date,
            SentinelEcho.market == market,
        )
    )
    for echo in _echo_rows(db, market, scan_date, _price_map(panel), feedback):
        db.add(echo)
    db.commit()
    return rows


def markets_to_rescan(db: Session, scan_date: str = "") -> tuple[str, ...]:
    """改完口径要重扫哪些市场。

    两个市场都扫。港股面板实测 2.7 秒（2785 只），不再是负担；
    以前这里只扫「今天已经有候选的市场」，而港股一直没有候选——
    于是改一次口径，港股就掉队一天，你真正买卖的那个市场永远看不到新结果。
    """
    return ("A", "HK")


_scan_lock = threading.Lock()
_write_lock = threading.Lock()
# pending 存的是「排队的那个请求要扫什么」，不是一个布尔：18:10 的 A+HK 正在跑的时候
# 我在设置页改了口径，排队的那一遍得按我改完的来，不能把 A+HK 原样再跑一遍。
_scan_state: dict[str, Any] = {"running": False, "pending": None, "error": ""}
_ScanJob = tuple[tuple[str, ...], int, str]


def scan_status() -> dict[str, Any]:
    """有没有扫描在跑、后面还排着一个没有、上一次有没有出错。"""
    with _scan_lock:
        return {
            "running": _scan_state["running"],
            "pending": _scan_state["pending"] is not None,
            "error": _scan_state["error"],
        }


def _scan_markets(markets: tuple[str, ...], limit: int, scan_date: str = "") -> dict[str, Any]:
    """一个市场失败不影响另一个市场：各用各的会话，失败的那个回滚掉。"""
    from stock_agent.database import SessionLocal, bind_owner_scope

    results: dict[str, Any] = {}
    for market in markets:
        db = SessionLocal()
        bind_owner_scope(db)
        try:
            summary = run_scan(db, market, limit=limit, scan_date=scan_date)
            results[market] = {"kept": summary["kept"], "scanned": summary["scanned"]}
        except Exception as exc:  # noqa: BLE001 - 一个市场挂掉不该连累另一个
            logger.exception("口径打分失败 market=%s", market)
            db.rollback()
            results[market] = {"error": str(exc)[:300]}
            with _scan_lock:
                _scan_state["error"] = f"{market}：{str(exc)[:200]}"
        finally:
            db.close()
    return results


_brief_lock = threading.Lock()


def _brief_worker(markets: tuple[str, ...]) -> None:
    """扫描跑完后另起一条：给候选卡生成一句话，不拖住扫描状态。

    一次只跑一个：两次扫描挨着来时，第二条线程直接退出——
    第一轮结束时已经把这批票的句子写好了，重复跑只是白花钱。
    """
    if not _brief_lock.acquire(blocking=False):
        return
    try:
        from stock_agent.database import SessionLocal, bind_owner_scope

        for market in markets:
            db = SessionLocal()
            bind_owner_scope(db)
            try:
                refresh_briefs(db, market)
            except Exception:  # noqa: BLE001 - 一句话失败不该影响扫描
                logger.exception("候选一句话失败 market=%s", market)
            finally:
                db.close()
    finally:
        _brief_lock.release()


def _scan_loop(markets: tuple[str, ...], limit: int, scan_date: str = "") -> dict[str, Any]:
    """跑一遍；排队中的按它自己的参数再跑一遍；跑完把状态放掉。"""
    results: dict[str, Any] = {}
    with _scan_lock:
        _scan_state["error"] = ""
    try:
        while True:
            results = _scan_markets(markets, limit, scan_date)
            # 名单已经落库了，一句话慢慢补：扫描状态先放掉，页面不用等它
            threading.Thread(
                target=_brief_worker, args=(tuple(markets),), daemon=True
            ).start()
            with _scan_lock:
                failed = [
                    market
                    for market, item in results.items()
                    if isinstance(item, dict) and "error" in item
                ]
                if not failed:
                    _scan_state["error"] = ""
            with _scan_lock:
                queued: _ScanJob | None = _scan_state["pending"]
                _scan_state["pending"] = None
                if queued is None:
                    _scan_state["running"] = False
                    return results
            markets, limit, scan_date = queued
    finally:
        with _scan_lock:
            _scan_state["running"] = False


def run_scheduled_scan(
    markets: tuple[str, ...] = ("A", "HK"), limit: int = 50
) -> dict[str, Any]:
    """定时任务入口，也是改完口径后重扫的同一个入口。

    同一时刻只允许一个扫描：正在跑的时候又来一个请求，就记一笔、跑完再跑一遍。
    """
    with _scan_lock:
        if _scan_state["running"]:
            _scan_state["pending"] = (tuple(markets), limit, "")
            return {"queued": True}
        _scan_state["running"] = True
    return _scan_loop(markets, limit)


def request_rescan(
    markets: tuple[str, ...] = ("A", "HK"), limit: int = 50, scan_date: str = ""
) -> dict[str, Any]:
    """改完口径后重扫今天的候选：后台跑，不占着这次请求。

    scan_date 在请求这一刻就定下来：扫描要跑几分钟，跨过零点也不会把结果写到「昨天」。
    全局扫描只允许主人请求触发；普通账号与测试账号改自己的口径照常保存，
    但不会启动主人工作区的全市场重扫。
    """
    if not auth.owner_or_background():
        return {"started": False, "queued": False}
    job: _ScanJob = (tuple(markets), limit, scan_date or _today())
    with _scan_lock:
        if _scan_state["running"]:
            _scan_state["pending"] = job
            return {"started": False, "queued": True}
        _scan_state["running"] = True
    threading.Thread(target=_scan_loop, args=job, daemon=True).start()
    return {"started": True, "queued": False}


def _candidate_rows(
    db: Session,
    *,
    scan_date: str = "",
    market: str = "",
    mode: str = "agent",
) -> list[dict[str, Any]]:
    """这份名单的全量（已去掉我否掉的、已带上一句话）。分页交给调用处切。"""
    # market 空着或 ALL：两个市场当一个池子看，翻页才有一个统一的名次
    scope = '' if market in ('', 'ALL') else market
    statement = select(SentinelCandidate)
    if scan_date:
        statement = statement.where(SentinelCandidate.scan_date == scan_date)
        if scope:
            statement = statement.where(SentinelCandidate.market == scope)
    else:
        # 每个市场各取各的最近一次扫描。A 和港股不一定同一天扫，
        # 只留一个全局日期会把另一个市场整段丢掉。
        latest_stmt = select(
            SentinelCandidate.market, func.max(SentinelCandidate.scan_date)
        ).group_by(SentinelCandidate.market)
        if scope:
            latest_stmt = latest_stmt.where(SentinelCandidate.market == scope)
        dated = [(row[0], row[1]) for row in db.execute(latest_stmt).all() if row[0] and row[1]]
        if not dated:
            return []
        statement = statement.where(
            or_(
                *[
                    and_(SentinelCandidate.market == name, SentinelCandidate.scan_date == day)
                    for name, day in dated
                ]
            )
        )
    # 两条通道都存在库里：智能体那一路排前面，用户自己筛的那些接在后面。
    # 不再预截断：翻页要能取到后面的，一个市场的候选也就一两百行。
    # A 股在前、港股接在后面；顺序必须稳定，不然同一行会在两页里重复出现。
    rows = db.scalars(
        statement.order_by(
            case((SentinelCandidate.market == 'A', 0), else_=1),
            SentinelCandidate.rank,
            SentinelCandidate.code,
        )
    ).all()
    window = active_feedback(db)
    feedback = _all_feedback(db)
    items: list[dict[str, Any]] = []
    for row in rows:
        # 扫描之后我才表的态：这次名单里也要当场生效，不用等明天重扫
        if (row.market, row.code) in window["codes"]:
            continue
        if row.industry and row.industry in window["industries"]:
            continue
        mine = feedback.get((row.market, row.code))
        snapshot = json.loads(row.snapshot_json or "{}")
        items.append(
            {
                "id": row.id,
                "scan_date": row.scan_date,
                "market": row.market,
                "code": row.code,
                "name": row.name,
                "industry": row.industry,
                "rank": row.rank,
                "score": row.score,
                "total": row.total,
                "hits": json.loads(row.hits_json or "[]"),
                "snapshot": snapshot,
                "style_score": float(snapshot.get("style_score", 0) or 0),
                "style_match": str(snapshot.get("style_match", "") or ""),
                "feedback": None
                if mine is None
                else {
                    "action": mine.action,
                    "reason": mine.reason,
                    "reason_label": FEEDBACK_REASONS.get(mine.reason, ""),
                },
            }
        )
    # 卡片上那一句话：模型产出、缓存七天，可能还没有（没 key 或刚换票）
    briefs = brief_map(db, [(item["market"], item["code"]) for item in items])
    for item in items:
        item["brief"] = briefs.get((item["market"], item["code"]), "")
    if mode == "criteria":
        # 用户自己筛的那条路：只留命中口径的，按命中数排
        picked = [item for item in items if item["score"] > 0]
        picked.sort(key=lambda item: (-item["score"], -item["style_score"]))
        return picked
    return items


def list_candidates(
    db: Session,
    *,
    scan_date: str = "",
    market: str = "",
    limit: int = 50,
    offset: int = 0,
    mode: str = "agent",
) -> list[dict[str, Any]]:
    """按页取：offset 给「翻页 / 加载更多」用，全量在 _candidate_rows 里算。"""
    rows = _candidate_rows(db, scan_date=scan_date, market=market, mode=mode)
    start = max(offset, 0)
    return rows[start : start + max(limit, 0)]


def candidates_page(
    db: Session,
    *,
    scan_date: str = "",
    market: str = "",
    limit: int = 50,
    offset: int = 0,
    mode: str = "agent",
) -> dict[str, Any]:
    """一页候选 + 总数：前端要总数才能画「已显示几张 / 共多少」和翻页器。"""
    rows = _candidate_rows(db, scan_date=scan_date, market=market, mode=mode)
    start = max(offset, 0)
    return {"items": rows[start : start + max(limit, 0)], "total": len(rows)}


def list_echo(db: Session, *, scan_date: str = "") -> dict[str, Any]:
    """回音：上次推的票、我否掉的票，后来怎样了。"""
    if not scan_date:
        scan_date = db.scalar(select(func.max(SentinelEcho.scan_date))) or ""
    rows = (
        db.scalars(select(SentinelEcho).where(SentinelEcho.scan_date == scan_date)).all()
        if scan_date
        else []
    )

    def _summary(items: list[SentinelEcho], *, researched: bool = False) -> dict[str, Any]:
        changes = sorted(row.change_pct for row in items if row.change_pct is not None)
        # 中位数：一只翻倍的票就能把均值带偏，复盘看的是「大多数怎样」
        middle: float | None = None
        if changes:
            half = len(changes) // 2
            middle = (
                changes[half]
                if len(changes) % 2
                else (changes[half - 1] + changes[half]) / 2
            )
        payload: dict[str, Any] = {
            "count": len(items),
            "priced": len(changes),
            "up": sum(1 for value in changes if value > 0),
            "down": sum(1 for value in changes if value < 0),
            "flat": sum(1 for value in changes if value == 0),
            "avg_change_pct": round(sum(changes) / len(changes), 2) if changes else None,
            "median_change_pct": round(middle, 2) if middle is not None else None,
            "entry_date": items[0].entry_date if items else "",
        }
        if researched:
            payload["researched"] = sum(1 for row in items if row.researched)
        return payload

    dismissed_rows = [row for row in rows if row.kind == "dismissed"]
    dismissed = _summary(dismissed_rows)
    # 复盘页上要写「名字 · 理由」，所以把明细带上
    dismissed["items"] = [
        {
            "market": row.market,
            "code": row.code,
            "name": row.name,
            "reason_label": FEEDBACK_REASONS.get(row.reason, ""),
            "change_pct": row.change_pct,
        }
        for row in dismissed_rows
    ]
    return {
        "scan_date": scan_date,
        "pushed": _summary([row for row in rows if row.kind == "pushed"], researched=True),
        "dismissed": dismissed,
    }


def _amount_text(value: float) -> str:
    if value >= 1e8:
        return f"{value / 1e8:g} 亿"
    return f"{value / 1e4:g} 万"


def criteria_suggestions(db: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    """同类理由攒够了，给一条改口径的建议——只建议，改不改是我的事。"""
    now = now or utcnow()
    small = [
        row
        for row in db.scalars(select(SentinelFeedback)).all()
        if row.action == "dismiss" and row.reason == "small" and _within_window(row, now)
    ]
    if len(small) < SUGGESTION_MIN_COUNT:
        return []
    liquid = next((row for row in list_criteria(db) if row.tag_key == "liquid"), None)
    if liquid is None or not liquid.enabled or liquid.value >= SUGGESTED_LIQUID:
        return []
    return [
        {
            "tag_key": liquid.tag_key,
            "criterion_id": liquid.id,
            "label": liquid.label,
            "current_value": liquid.value,
            "suggested_value": SUGGESTED_LIQUID,
            "reason": "small",
            "reason_label": FEEDBACK_REASONS["small"],
            "count": len(small),
            "message": (
                f"你 {len(small)} 次因为「{FEEDBACK_REASONS['small']}」否掉小票，"
                f"要不要把「{liquid.label}」从 {_amount_text(liquid.value)}"
                f"提到 {_amount_text(SUGGESTED_LIQUID)}？"
            ),
        }
    ]
