"""排序层：把我自己的判断算出来的证据，变成每只票的一个分数。

为什么不写死权重：style.py 里的权重（股息率 1.6、PB 1.2…）是我手写的猜。
这一层没有猜的余地——权重只来自证据本身：|AUC - 0.5|。
一个维度在我这儿分不开（AUC ≈ 0.5），它在排序里就没有发言权；
证据不到 3 只、置信区间含 0.5，一律不进排序（门槛和 evidence.compute 一致）。

灰度阶段只做两件事，不动今天页的顺序（run_scan 仍然走 style + 口径）：
1. 打分：在同一个宇宙里，按证据分给每只票算一个 0~1 的数；
2. 回放：留一法——用另外 N-1 只票建证据，看被留出的那只排第几；
   同一折里把旧的 style 分也排一遍，两套名次在同一张表上比。

为什么用留一法而不是按时间切：按时间切，早期 6 只、2026-07 之后 5 只，
其中 4 只是同一批票的重复买入，切完只剩 1 只可测。留一法每折都有 N-1 只建证据、
1 只被测，7 只买入能出 7 折。

只做统计，不给买卖建议。
"""

from __future__ import annotations

import json
import logging
import random
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stock_agent import evidence, snapshots, style
from stock_agent.database import FeatureEvidence, JudgmentSnapshot, RankingReplay, utcnow

logger = logging.getLogger(__name__)

MARKETS = evidence.MARKETS
MARKET_LABELS = evidence.MARKET_LABELS
# 0.5 = 和掷硬币一样：这就是「分得开」的参照点
NULL_AUC = evidence.NULL_AUC
# 回放要凑得出留一：N 只买入里留一只，剩下的还要够 MIN_EVIDENCE 只
MIN_FOLDS = evidence.MIN_EVIDENCE + 1
# 「前十命中」的那个十
TOP_N = 10
# 两套宇宙：生产真正会推的那批（能买动），和全市场可交易的
VIEW_LIQUID = "liquid"
VIEW_ALL = "all"
VIEW_LABELS = {VIEW_LIQUID: "能买动的", VIEW_ALL: "全市场"}


@dataclass(frozen=True)
class DimWeight:
    """一个维度在排序里的话份：方向从 AUC 的正负来，权重就是区分度本身。"""

    dim: str
    weight: float
    direction: int


def _json(raw: str | None) -> dict[str, Any]:
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def usable_rows(db: Session, market: str = "", version: int = 0) -> list[FeatureEvidence]:
    """最新一版里进了排序的证据行。"""
    version = version or (db.scalar(select(func.max(FeatureEvidence.version))) or 0)
    if not version:
        return []
    statement = select(FeatureEvidence).where(
        FeatureEvidence.version == version,
        FeatureEvidence.usable.is_(True),
    )
    if market:
        statement = statement.where(FeatureEvidence.market == market)
    return list(db.scalars(statement).all())


def dim_weights(rows: list[FeatureEvidence]) -> list[DimWeight]:
    """证据行 → 维度权重。只认 usable 的行：没进排序的维度不给发言权。"""
    dims: list[DimWeight] = []
    for row in rows:
        if not row.usable or row.discrimination is None:
            continue
        auc = float(row.discrimination)
        dims.append(
            DimWeight(
                dim=row.dim,
                weight=round(abs(auc - NULL_AUC), 4),
                # 我用得着的方向：AUC 大于 0.5 说明这个维度越大越像我买的
                direction=1 if auc >= NULL_AUC else -1,
            )
        )
    # 说得响的排前面：画像页先看到权重大的
    dims.sort(key=lambda item: (-item.weight, item.dim))
    return dims


def _percentile(values: pd.Series) -> pd.Series:
    """在这个宇宙里排第几成：0~1，哨兵值和空值当没有。"""
    numbers = pd.to_numeric(values, errors="coerce")
    numbers = numbers.where(numbers > snapshots.SENTINEL_FLOOR)
    numbers = numbers.replace([float("inf"), float("-inf")], float("nan"))
    return numbers.rank(pct=True, method="average")


def score_frame(frame: pd.DataFrame, dims: list[DimWeight]) -> pd.Series:
    """每只票的证据分：0~1，越大越像我买过的。

    缺的维度不记 0 分，只从分母里去掉——没有这个数就是没有，不是零。
    一个维度都算不出来时返回 NaN，不返回 0：0 分是自己的结论，NaN 才是「不知道」。
    """
    if frame is None or frame.empty:
        return pd.Series(dtype="float64")
    empty = pd.Series(float("nan"), index=frame.index, dtype="float64")
    if not dims:
        return empty
    total = pd.Series(0.0, index=frame.index)
    weights = pd.Series(0.0, index=frame.index)
    for item in dims:
        if item.dim not in frame.columns:
            continue
        share = _percentile(frame[item.dim])
        part = share if item.direction > 0 else 1.0 - share
        present = part.notna()
        if not present.any():
            continue
        total[present] += part[present] * item.weight
        weights[present] += item.weight
    known = weights > 0
    if not known.any():
        return empty
    return (total / weights.where(known)).clip(0.0, 1.0)


def _dims_from_features(
    samples: list[tuple[str, dict[str, Any]]],
    panel: pd.DataFrame,
    rng: random.Random,
    mine: list[tuple[str, dict[str, Any]]] | tuple[()] = (),
) -> list[DimWeight]:
    """用给定的这几只票现算一版权重：门槛和 evidence.compute 走同一个 assess。

    留一法的每一折都走这里：只用「其余几只」建证据，被留出的那只不参与。
    时间衰减也一样算——回放和证据不是同一套规则的话，灰度数字就没有意义。
    """
    today = datetime.now(UTC).date()
    by_dim: dict[str, list[float]] = {}
    shares: dict[str, list[float]] = {}
    for event_date, record in samples:
        share = evidence._decay(event_date, today)
        for dim, raw in record.items():
            if dim in evidence.NON_FEATURES:
                continue
            number = snapshots._number(raw)
            if number is None:
                continue
            by_dim.setdefault(dim, []).append(number)
            shares.setdefault(dim, []).append(share)
    dims: list[DimWeight] = []
    for dim, values in sorted(by_dim.items()):
        # 负样本是全市场：和 evidence.compute 用同一份面板同一条口径
        negatives = evidence._market_values(panel, dim)
        if len(negatives) < evidence.MIN_NEGATIVES:
            continue
        my_negative = [
            number
            for number in (snapshots._number(record.get(dim)) for _, record in mine)
            if number is not None
        ]
        verdict = evidence.assess(values, shares[dim], negatives, my_negative, rng)
        if not verdict.usable or verdict.auc is None:
            continue
        auc = verdict.auc
        dims.append(
            DimWeight(
                dim=dim,
                weight=round(abs(auc - NULL_AUC), 4),
                direction=1 if auc >= NULL_AUC else -1,
            )
        )
    dims.sort(key=lambda item: (-item.weight, item.dim))
    return dims


def _view_frames(db: Session, panel: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """两套宇宙：买得动的那批，和全市场可交易的。

    交易门槛只在生产里生效，回放两套都算：能买动的只有 3 只我的票，
    全市场 7 只都在——两个数摆出来才看得清是排序变了还是池子变了。
    """
    from stock_agent import criteria  # 局部导入：criteria 以后可能要反过来用 ranking

    rows = criteria.list_criteria(db, enabled_only=True)
    tradable = panel[criteria._tradable(panel)]
    return {VIEW_LIQUID: criteria._liquid(tradable, rows), VIEW_ALL: tradable}


def _fold_table(
    view: pd.DataFrame, old_scores: pd.Series, new_scores: pd.Series | None
) -> pd.DataFrame:
    """一折里、一个宇宙里，每只票的旧分/新分和名次（1 最好，并列取平均）。"""
    table = pd.DataFrame(
        {
            "code": view["code"].astype(str).to_numpy(),
            "old_score": old_scores.to_numpy(),
        },
        index=view.index,
    )
    if new_scores is not None:
        table["new_score"] = new_scores.to_numpy()
    for column in ("old_score", "new_score"):
        if column not in table:
            continue
        rank_column = column.replace("_score", "_rank")
        table[rank_column] = float("nan")
        known = table[column].notna()
        if known.any():
            table.loc[known, rank_column] = (
                table.loc[known, column].rank(ascending=False, method="average")
            )
    return table


def _pick(table: pd.DataFrame, code: str, column: str) -> float | None:
    if table.empty or column not in table:
        return None
    hit = table[table["code"] == code]
    if hit.empty:
        return None
    value = hit[column].iloc[0]
    return None if pd.isna(value) else float(value)


def _view_summary(key: str, size: int, stocks: list[dict[str, Any]], folds: int) -> dict[str, Any]:
    """一个宇宙的汇总：名次只比「两套都算得出来」的那些票，口径要说清。"""
    pairs = []
    for stock in stocks:
        item = stock["views"].get(key) or {}
        if item.get("old_rank") is None or item.get("new_rank") is None:
            continue
        pairs.append((float(item["old_rank"]), float(item["new_rank"])))
    old_ranks = [old for old, _ in pairs]
    new_ranks = [new for _, new in pairs]
    return {
        "key": key,
        "label": VIEW_LABELS.get(key, key),
        "size": size,
        "folds": folds,
        "ranked_old": sum(
            1 for stock in stocks if (stock["views"].get(key) or {}).get("old_rank") is not None
        ),
        "paired": len(pairs),
        "old_median_rank": round(statistics.median(old_ranks), 1) if old_ranks else None,
        "new_median_rank": round(statistics.median(new_ranks), 1) if new_ranks else None,
        "old_top10": sum(1 for rank in old_ranks if rank <= TOP_N),
        "new_top10": sum(1 for rank in new_ranks if rank <= TOP_N),
    }


def _market_replay(
    db: Session, market: str, panel: pd.DataFrame, version: int
) -> dict[str, Any]:
    """一个市场的回放：几折、每折新谁的证据、两套名次。"""
    buys: list[JudgmentSnapshot] = evidence.deduped_buy_rows(db, market, evidence.BUY_SOURCES)
    base = {"market": market, "label": MARKET_LABELS.get(market, market), "buys": len(buys)}
    if len(buys) < MIN_FOLDS:
        # 少到凑不出留一法也要说出来，不能悄悄没有这个市场
        return {**base, "skipped": f"买入样本 {len(buys)} 只，凑不出留一法（要 {MIN_FOLDS} 只）"}
    views = _view_frames(db, panel)
    negatives = style.negative_samples(db)
    # 我否掉的票：和证据层同一份反例
    mine = evidence._dismissed(db, market)
    my_codes = style.my_codes(db)
    labels = evidence._catalog_labels(db)
    stocks: list[dict[str, Any]] = []
    for row in buys:
        others = [
            (other.event_date, _json(other.features_json))
            for other in buys
            if other.code != row.code
        ]
        # 每一折自己一个随机源：同一天重跑两次，结果要一样
        dims = _dims_from_features(
            others, panel, random.Random(evidence.SEED), mine
        )
        # 旧打分：样本同样把这只票拿掉，衡量的是「没见过的票它排第几」
        samples = style.samples_from_panel(panel, my_codes - {(market, row.code)}, market)
        old_all = style.score_panel(panel, samples, negatives, market)["style_score"]
        item: dict[str, Any] = {
            "code": row.code,
            "name": row.name,
            # 这一折用了哪些维度：留一只出去，证据就变，方向也可能跟着变
            "dims": [
                {"dim": dim.dim, "weight": dim.weight, "direction": dim.direction}
                for dim in dims
            ],
            "views": {},
        }
        for key, frame in views.items():
            if frame.empty:
                item["views"][key] = {}
                continue
            new_scores = score_frame(frame, dims) if dims else None
            table = _fold_table(frame.loc[frame.index], old_all.loc[frame.index], new_scores)
            item["views"][key] = {
                "old_rank": _pick(table, row.code, "old_rank"),
                "new_rank": _pick(table, row.code, "new_rank"),
                "old_score": _pick(table, row.code, "old_score"),
                "new_score": _pick(table, row.code, "new_score"),
            }
        stocks.append(item)
    full = dim_weights(usable_rows(db, market, version))
    return {
        **base,
        "folds": len(stocks),
        "dims": [
            {
                "dim": dim.dim,
                "weight": dim.weight,
                "direction": dim.direction,
                "label": (labels.get((market, dim.dim)) or ("", ""))[0] or dim.dim,
            }
            for dim in full
        ],
        "views": [
            _view_summary(key, int(len(frame)), stocks, len(stocks))
            for key, frame in views.items()
        ],
        "stocks": stocks,
    }


def replay(db: Session, panels: dict[str, pd.DataFrame] | None = None) -> dict[str, Any]:
    """留一法回放：每个市场一份，两套宇宙各一套名次。

    panels 传进来就用传的（测试）；不传就用手上已有的面板，不去拉数。
    """
    panels = evidence._cached_panels() if panels is None else panels
    if not panels:
        return {"skipped": "没有可用面板"}
    version = int(db.scalar(select(func.max(FeatureEvidence.version))) or 0)
    if not version:
        return {"skipped": "还没有证据"}
    markets = [
        _market_replay(db, market, panel, version)
        for market, panel in ((market, panels.get(market)) for market in MARKETS)
        if panel is not None and not panel.empty
    ]
    if not markets:
        return {"skipped": "没有可用面板"}
    return {"version": version, "markets": markets}


def run_replay(db: Session, panels: dict[str, pd.DataFrame] | None = None) -> dict[str, Any]:
    """算出回放并落库：画像页读最近一份，不现算。"""
    result = replay(db, panels)
    if "skipped" in result:
        return result
    db.add(
        RankingReplay(
            version=result["version"],
            payload_json=json.dumps(result, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    # 只留最近 KEEP_VERSIONS 版，和证据表同一个尺度
    cutoff = result["version"] - evidence.KEEP_VERSIONS
    if cutoff > 0:
        db.execute(delete(RankingReplay).where(RankingReplay.version <= cutoff))
        db.commit()
    logger.info("回放算完：第 %s 版，%s 个市场", result["version"], len(result["markets"]))
    return result


def latest_replay(db: Session) -> dict[str, Any]:
    """最近一份回放。还没有就返回空，页面按空处理。"""
    # 按写入顺序取最新那份，不按 version：证据表重建过之后版本号会从头数，
    # 按版本排会把上一轮的旧回放当成最新的
    row = db.scalars(
        select(RankingReplay).order_by(RankingReplay.id.desc()).limit(1)
    ).first()
    if row is None:
        return {}
    return _json(row.payload_json)
