"""证据层：哪个维度真的分得开「我买的」和「全市场」，由我自己的判断算出来。

不预设我喜欢什么：维度来自面板实际的列（feature_catalog），
证据来自判断快照（judgment_snapshots）。一个维度值不值得进排序，看两件事：
- 证据够不够：至少 3 只票在这个维度上有值；
- 分不分得开：AUC 的 95% 区间不含 0.5（0.5 = 和掷硬币一样）。

我的判断有先后：一年前买的和上个月买的，后者更能代表我现在怎么挑。所以每个
正样本带一个时间权重（半衰期一年，HALF_LIFE_DAYS），旧判断变轻，但不会被当成没有。

「我否掉的票」是反例，不是第二个口径：够 5 只才单独算一条「我买的 vs 我否掉的」，
它只在方向明确相反时行使否决权——算不出区分度不算异议，「没有证据」和
「证据反对」不是一回事。它不参与权重，因为反例的快照是否决当时的值，
和买入时点的值本来就不是同一天。

来源必须分开算：
- 买入时点的 PE/PB（backfill_valuation）是「当时」的数，可以进排序；
- 今天面板的整行（live / backfill_today / backfill_candidate）只用来展示，
  永远不进排序——否则就是把今天的数当成买入当时的结论。
A 股和港股同一个列名定义不同，也分开算。

只做统计，不给买卖建议。
"""

from __future__ import annotations

import json
import logging
import random
import statistics
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stock_agent import screener, snapshots
from stock_agent.database import (
    FeatureCatalog,
    FeatureEvidence,
    JobRun,
    JudgmentSnapshot,
    SessionLocal,
    bind_owner_scope,
    utcnow,
)

logger = logging.getLogger(__name__)

MARKETS = ("A", "HK")
MARKET_LABELS = {"A": "A 股", "HK": "港股"}

# 只有「我买过」算正样本；卖出、否掉、深研都不算
BUY_ACTIONS = ("buy", "add")
# 买入时点的数（可以进排序）
BUY_SOURCES = (snapshots.BACKFILL_VALUATION,)
# 今天的数（只展示，不进排序）
TODAY_SOURCES = (
    snapshots.LIVE,
    snapshots.BACKFILL_TODAY,
    snapshots.BACKFILL_CANDIDATE,
)
SOURCE_BUY = snapshots.BACKFILL_VALUATION
SOURCE_TODAY = "today"

# 这些列不是「这只票长什么样」，是排序和显示用的中间产物
NON_FEATURES = frozenset(
    {"price", "score", "total", "hits", "hit_keys", "style_score", "style_match"}
)

# 证据少于这么多只票，只展示不进排序
MIN_EVIDENCE = 3
# 置信区间含 0.5 就不进排序
NULL_AUC = 0.5
# 置信水平 95%，bootstrap 重采样次数和随机种子（固定种子：同一天重跑结果一致）
ALPHA = 0.05
BOOTSTRAP = 1000
SEED = 20261213
# 负样本（全市场）少于这么多只就不算，样本太少算出来的区间没意义
MIN_NEGATIVES = 30
# 我自己否掉的票要攒够这么多只，才单独算一条「我买的 vs 我否掉的」。
# 一只两只算出来的 AUC 不是 0 就是 1，看着很强，其实什么都没有。
MIN_NEGATIVES_MINE = 5
# 时间衰减的半衰期（天）：一年前的判断权重减半，两年后剩四分之一。
# 这是口径不是实现细节，改这里就是改口径。
HALF_LIFE_DAYS = 365
# 我否掉的票只认 dismiss：深研（research）是我去看了一眼，不是否定
NEGATIVE_ACTIONS = ("dismiss",)
# 否掉的快照取当时的值（live）或回填当时的（backfill_candidate/today）
NEGATIVE_SOURCES = (snapshots.LIVE, snapshots.BACKFILL_CANDIDATE, snapshots.BACKFILL_TODAY)
# 留最近这么多版证据：旧版本留着能回看，但别无限长
KEEP_VERSIONS = 30


def _number(value: Any) -> float | None:
    """能用的数才算数：布尔、NaN、无穷、哨兵值一律当没有。"""
    return snapshots._number(value)


def _auc(
    positives: list[float],
    negatives: list[float],
    weights: list[float] | None = None,
) -> float:
    """AUC：随便挑一个我买的、一个市场上的，前者在这个维度上更大的概率。

    并列按 0.5 计：AUC 只看顺序，不看数值绝对大小。
    weights 是每个正样本的时间权重：老判断只算它该算的那一份，
    但也不会因为旧就被当成不存在。
    """
    if not positives or not negatives:
        return 0.0
    ordered = sorted(negatives)
    total = 0.0
    weight_sum = 0.0
    for index, value in enumerate(positives):
        share = 1.0 if weights is None else weights[index]
        if share <= 0:
            continue
        low = bisect_left(ordered, value)
        high = bisect_right(ordered, value)
        total += share * (low + 0.5 * (high - low))
        weight_sum += share
    if weight_sum <= 0:
        return 0.0
    return total / (weight_sum * len(ordered))


def _interval(
    positives: list[float],
    negatives: list[float],
    rng: random.Random,
    weights: list[float] | None = None,
) -> tuple[float, float]:
    """bootstrap 置信区间：从我买的那几只里反复重抽，看 AUC 能飘到哪。

    重抽按时间权重抽：近的判断更容易被抽到，权重在重抽这一步就体现完了，
    所以重抽出来的样本按等权算 AUC。
    """
    count = len(positives)
    if count < 2:
        return 0.0, 1.0
    picks: list[float] | None = None
    if weights is not None:
        total = sum(weights)
        if total > 0:
            picks = [weight / total for weight in weights]
    draws: list[float] = []
    for _ in range(BOOTSTRAP):
        if picks is None:
            sample = [positives[rng.randrange(count)] for _ in range(count)]
        else:
            sample = [
                positives[index]
                for index in rng.choices(range(count), weights=picks, k=count)
            ]
        draws.append(_auc(sample, negatives))
    draws.sort()
    low = draws[int(ALPHA / 2 * len(draws))]
    high = draws[min(len(draws) - 1, int((1 - ALPHA / 2) * len(draws)))]
    return round(low, 4), round(high, 4)


def deduped_buy_rows(
    db: Session, market: str, sources: tuple[str, ...]
) -> list[JudgmentSnapshot]:
    """我买过的票在这个市场上的快照：同一只票只取最近一次买入。

    重复买入不该让同一只票在统计里算好几票；取最近一次，
    这样值和我最后一次的判断一致，last_seen 也是真的新。
    留一法回放要按票把样本拆开，所以这里返回整行（要 code / name），
    算 AUC 的那条路再用 _deduped_buys 把特征解出来。
    """
    rows = db.scalars(
        select(JudgmentSnapshot)
        .where(
            JudgmentSnapshot.market == market,
            JudgmentSnapshot.action.in_(BUY_ACTIONS),
            JudgmentSnapshot.features_source.in_(sources),
        )
        .order_by(JudgmentSnapshot.event_date.desc(), JudgmentSnapshot.id.desc())
    ).all()
    picked: list[JudgmentSnapshot] = []
    seen: set[str] = set()
    for row in rows:
        if row.code in seen:
            continue
        seen.add(row.code)
        picked.append(row)
    return picked


@dataclass(frozen=True)
class Assessment:
    """一个维度在一次统计里的全部结论：区分度、区间、反例、能不能进排序。"""

    auc: float | None
    ci_low: float | None
    ci_high: float | None
    negative_auc: float | None
    negative_ci_low: float | None
    negative_ci_high: float | None
    n_negative: int
    conflict: bool
    usable: bool


def assess(
    values: list[float],
    weights: list[float],
    negatives: list[float],
    mine: list[float],
    rng: random.Random,
) -> Assessment:
    """一个维度值不值得进排序，只在这里判一次。

    证据层和回放层都调这里：门槛写两遍，两边的数字就没法比了。
    mine 是我自己否掉的票（反例）——它当否决票用，不当权重用。
    """
    n_negative = len(mine)
    conflict = False
    empty = Assessment(
        None, None, None, None, None, None, n_negative, conflict, False
    )
    if len(values) < 2:
        # 一只票的 AUC 不是 0 就是 1，看着很强，其实什么都没有
        return empty
    auc = round(_auc(values, negatives, weights), 4)
    low, high = _interval(values, negatives, rng, weights)
    neg_auc: float | None = None
    neg_low: float | None = None
    neg_high: float | None = None
    if n_negative >= MIN_NEGATIVES_MINE:
        neg_auc = round(_auc(values, mine, weights), 4)
        neg_low, neg_high = _interval(values, mine, rng, weights)
        # 反例明确指向相反的结论才否决；它自己算不出区分度不算异议——
        # 「没有证据」和「证据反对」不是一回事。
        conflict = (high < NULL_AUC and neg_low > NULL_AUC) or (
            low > NULL_AUC and neg_high < NULL_AUC
        )
    usable = (
        len(values) >= MIN_EVIDENCE
        and (high < NULL_AUC or low > NULL_AUC)
        and not conflict
    )
    return Assessment(
        auc, low, high, neg_auc, neg_low, neg_high, n_negative, conflict, usable
    )


def _decay(event_date: str, today: date, half_life: int = HALF_LIFE_DAYS) -> float:
    """时间衰减：半衰期一过，这条判断的分量减半。

    日期读不出来就给满权重：宁可把它当新的，也不因为一行坏数据把判断抹掉。
    """
    if half_life <= 0:
        return 1.0
    try:
        day = date.fromisoformat(event_date)
    except (TypeError, ValueError):
        return 1.0
    days = max((today - day).days, 0)
    return 0.5 ** (days / half_life)


def _dismissed(db: Session, market: str) -> list[tuple[str, dict[str, Any]]]:
    """我否掉的票，和我当时看到的样子：这是「反例」。

    同一个市场里同一只票只取最近一次否掉。时刻用的是否决当时的值——
    和买入时点的值本来就不是同一天，这个偏差消不掉，所以它只当否决票用，
    不参与权重的计算。

    深研（research）不算：那是我去看了一眼，不是否定。
    """
    rows = db.scalars(
        select(JudgmentSnapshot)
        .where(
            JudgmentSnapshot.market == market,
            JudgmentSnapshot.action.in_(NEGATIVE_ACTIONS),
            JudgmentSnapshot.features_source.in_(NEGATIVE_SOURCES),
        )
        .order_by(JudgmentSnapshot.event_date.desc(), JudgmentSnapshot.id.desc())
    ).all()
    picked: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in rows:
        if row.code in seen:
            continue
        seen.add(row.code)
        try:
            features = json.loads(row.features_json or "{}")
        except json.JSONDecodeError:
            continue
        picked.append((row.event_date, features))
    return picked


def _deduped_buys(
    db: Session, market: str, sources: tuple[str, ...]
) -> list[tuple[str, dict[str, Any]]]:
    """同样的样本，只留（日期, 特征）：算 AUC 那一层不需要代码。"""
    picked: list[tuple[str, dict[str, Any]]] = []
    for row in deduped_buy_rows(db, market, sources):
        try:
            features = json.loads(row.features_json or "{}")
        except json.JSONDecodeError:
            continue
        picked.append((row.event_date, features))
    return picked


def _market_values(panel: pd.DataFrame, dim: str) -> list[float]:
    if panel is None or dim not in panel.columns:
        return []
    values = []
    for raw in panel[dim].tolist():
        number = _number(raw)
        if number is not None:
            values.append(number)
    return values


def _catalog_labels(db: Session) -> dict[tuple[str, str], tuple[str, str]]:
    rows = db.scalars(select(FeatureCatalog)).all()
    return {(row.market, row.key): (row.label, row.unit) for row in rows}


def compute(
    db: Session, panels: dict[str, pd.DataFrame] | None = None
) -> dict[str, Any]:
    """算一版证据：每个市场、每个来源、每个维度一条，写一个新版本。

    panels 传进来就用传的（测试）；不传就用手上已有的面板，不去拉数。
    """
    panels = _cached_panels() if panels is None else panels
    if not panels:
        # 面板不在内存里（容器刚重启）：今天先不算，等下一次
        logger.info("没有可用面板，证据今天不算")
        return {"skipped": "no panel"}
    version = int(db.scalar(select(func.max(FeatureEvidence.version))) or 0) + 1
    labels = _catalog_labels(db)
    rng = random.Random(SEED)
    today = datetime.now(UTC).date()
    written = 0
    usable = 0
    for market in MARKETS:
        panel = panels.get(market)
        if panel is None or panel.empty:
            continue
        # 我否掉的票：反例。不够 5 只时下面会算不出来，但只数照样记下来——
        # 页面要能看出来「这条证据有没有被我的否掉检验过」。
        mine = _dismissed(db, market)
        for source, sources in (
            (SOURCE_BUY, BUY_SOURCES),
            (SOURCE_TODAY, TODAY_SOURCES),
        ):
            samples = _deduped_buys(db, market, sources)
            if not samples:
                continue
            dims: dict[str, list[float]] = {}
            shares: dict[str, list[float]] = {}
            last_seen: dict[str, str] = {}
            for event_date, features in samples:
                # 越远的判断越轻：半衰期一年，两年后只剩四分之一
                share = _decay(event_date, today)
                for dim, raw in features.items():
                    if dim in NON_FEATURES:
                        continue
                    number = _number(raw)
                    if number is None:
                        continue
                    dims.setdefault(dim, []).append(number)
                    shares.setdefault(dim, []).append(share)
                    if event_date > last_seen.get(dim, ""):
                        last_seen[dim] = event_date
            for dim, values in sorted(dims.items()):
                weights = shares[dim]
                negatives = _market_values(panel, dim)
                if len(negatives) < MIN_NEGATIVES:
                    continue
                # 我否掉的票：够 5 只才算一条反例证据，不够就只记个数
                my_negative = [
                    number
                    for number in (_number(features.get(dim)) for _, features in mine)
                    if number is not None
                ]
                verdict = assess(values, weights, negatives, my_negative, rng)
                # 只有买入时点的证据、且这一维度自己通过了门槛，才进排序
                can_rank = source == SOURCE_BUY and verdict.usable
                label, unit = labels.get((market, dim), (dim, ""))
                db.add(
                    FeatureEvidence(
                        version=version,
                        dim=dim,
                        market=market,
                        source=source,
                        direction="high"
                        if statistics.median(values) >= statistics.median(negatives)
                        else "low",
                        my_median=round(statistics.median(values), 4),
                        market_median=round(statistics.median(negatives), 4),
                        discrimination=verdict.auc,
                        ci_low=verdict.ci_low,
                        ci_high=verdict.ci_high,
                        n_evidence=len(values),
                        last_seen=last_seen.get(dim, ""),
                        decay_half_life=HALF_LIFE_DAYS,
                        n_negative=verdict.n_negative,
                        negative_discrimination=verdict.negative_auc,
                        negative_ci_low=verdict.negative_ci_low,
                        negative_ci_high=verdict.negative_ci_high,
                        usable=can_rank,
                        created_at=utcnow(),
                    )
                )
                written += 1
                usable += 1 if can_rank else 0
    db.commit()
    # 版面有限：只留最近 KEEP_VERSIONS 版，旧的清掉，库不会无限长
    cutoff = version - KEEP_VERSIONS
    if cutoff > 0:
        db.execute(delete(FeatureEvidence).where(FeatureEvidence.version <= cutoff))
        db.commit()
    result = {"version": version, "rows": written, "usable": usable}
    logger.info("证据算完：%s", result)
    return result


def _cached_panels() -> dict[str, pd.DataFrame]:
    panels: dict[str, pd.DataFrame] = {}
    for market in MARKETS:
        cached = screener.current_panel(market)
        if cached is not None:
            panels[market] = cached[0]
    return panels


def _row_json(row: FeatureEvidence, label: str, unit: str) -> dict[str, Any]:
    return {
        "dim": row.dim,
        "label": label or row.dim,
        "unit": unit,
        "market": row.market,
        "source": row.source,
        "direction": row.direction,
        "my_median": row.my_median,
        "market_median": row.market_median,
        "discrimination": row.discrimination,
        "ci_low": row.ci_low,
        "ci_high": row.ci_high,
        "n_evidence": row.n_evidence,
        "last_seen": row.last_seen,
        "decay_half_life": row.decay_half_life,
        "n_negative": row.n_negative,
        "negative_discrimination": row.negative_discrimination,
        "negative_ci_low": row.negative_ci_low,
        "negative_ci_high": row.negative_ci_high,
        "usable": row.usable,
    }


def latest(db: Session, *, limit: int = 0) -> dict[str, Any]:
    """最新一版证据。limit 大于 0 时只给排在前面的那些（画像页用）。"""
    version = db.scalar(select(func.max(FeatureEvidence.version)))
    if not version:
        return {"version": 0, "computed_at": "", "total": 0, "usable": 0, "rows": []}
    rows = db.scalars(
        select(FeatureEvidence).where(FeatureEvidence.version == version)
    ).all()
    labels = _catalog_labels(db)
    items = [
        _row_json(
            row,
            *labels.get((row.market, row.dim), ("", "")),
        )
        for row in rows
    ]
    # 进排序的排最前；再按「有没有算得出区分度」；最后按区分度从高到低。
    # 只有一只票的维度排在最后：它只有中位数，没有区分度。
    items.sort(
        key=lambda item: (
            not item["usable"],
            item["discrimination"] is None,
            -float(item["discrimination"] or NULL_AUC),
        )
    )
    usable = sum(1 for item in items if item["usable"])
    computed_at = max(
        (row.created_at for row in rows if row.created_at), default=None
    )
    return {
        "version": version,
        "computed_at": computed_at.isoformat() if computed_at else "",
        "total": len(items),
        "usable": usable,
        "rows": items[:limit] if limit else items,
    }


def refresh_evidence() -> dict[str, Any]:
    """定时任务入口：18:20 算一版，排在 18:10 的扫描之后（那时面板已在内存里）。

    跑没跑、跑成没跑成写在 job_runs 里：失败要在「系统」页看得见，不能悄悄没算。
    """
    session = SessionLocal()
    bind_owner_scope(session)
    run = JobRun(job_name="evidence_refresh")
    session.add(run)
    session.commit()
    try:
        result = compute(session)
        if "skipped" in result:
            run.status = "skipped"
            run.detail = "面板还没建，今天不算"
        else:
            run.status = "success"
            run.detail = (
                f"第 {result['version']} 版：{result['rows']} 条证据，"
                f"{result['usable']} 条进排序"
            )
            # 回放单独兜一层：证据已经写进去了，回放挂了不该把这一版标成失败
            try:
                from stock_agent import ranking  # 局部导入：ranking 依赖 evidence，模块级会成环

                result["replay"] = ranking.run_replay(session)
                skipped = result["replay"].get("skipped")
                detail = f"；回放跳过：{skipped}" if skipped else "；回放已存"
                run.detail += detail
            except Exception as exc:  # noqa: BLE001 - 回放失败不推翻证据
                session.rollback()
                logger.exception("回放失败")
                run.detail += f"；回放失败：{str(exc)[:200]}"
        return result
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)[:500]
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()
