"""像不像我买过的：从我自己的交易里学一个画像，给每只票打个相似度。

口径是我写下来的，不一定等于我实际动手买的那一类——所以这一层从事实里学：
- 我买过、现在拿着的票，在当前面板上的特征（绝对值为主）；
- 我否过的票：纠正时存了当时那票的特征快照，当负样本，像它的往后排。

只做比较，不给买卖建议。缺失的指标不当成 0，只是不参与比较。
"""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    ACCOUNT_REAL,
    PositionSnapshot,
    PreferenceNote,
    StyleProfile,
    Trade,
)

# 参与比较的特征。绝对值为主：三年分位会随窗口漂移，
# 买入时的分位说明不了今天这家公司长什么样。
FEATURES: tuple[str, ...] = (
    "pe_ttm",
    "pb",
    "dividend_yield_pct",
    "pe_percentile_3y",
    "pb_percentile_3y",
    "roe_trend_3y",
    "market_cap",
    "amount",
)

# 权重：股息率和 PB 对区分风格最有用；市值、成交额只作弱参考
WEIGHTS: dict[str, float] = {
    "pe_ttm": 1.2,
    "pb": 1.2,
    "dividend_yield_pct": 1.6,
    "pe_percentile_3y": 1.0,
    "pb_percentile_3y": 1.0,
    "roe_trend_3y": 0.6,
    "market_cap": 0.8,
    "amount": 0.4,
}

# 这两个跨数量级，先取对数再比
LOG_FEATURES = {"market_cap", "amount"}

# 市场不同算一点距离：历史买入集中在单一市场时，也不该把另一市场全灭掉
MARKET_PENALTY = 0.12

# 样本较少时取平均会被拉平：按「最近的那一笔有多像」算更贴近直觉，
# 也扛得住样本少的情况（两簇风格不会被平均成中间值）。


MARKET_LABELS = {"A": "A 股", "HK": "港股"}


def market_label(market: str) -> str:
    return MARKET_LABELS.get(market, market)


def _num(value: Any) -> float | None:
    """能用的数才算数：NaN、无穷、-999 这类哨兵值一律当没有。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or number <= -900:
        return None
    return number


def _feature(row: dict[str, Any], key: str) -> float | None:
    number = _num(row.get(key))
    if number is None:
        return None
    if key in LOG_FEATURES:
        return math.log10(max(number, 0) + 1)
    return number


def _features_of(record: dict[str, Any]) -> dict[str, Any]:
    return {key: _feature(record, key) for key in FEATURES}


def my_codes(db: Session) -> set[tuple[str, str]]:
    """我买过和我现在拿着的票：画像的来源。"""
    codes: set[tuple[str, str]] = set()
    for market, code, side in db.execute(
        select(Trade.market, Trade.code, Trade.side).where(Trade.account == ACCOUNT_REAL)
    ).all():
        if side in ("buy", "add"):
            codes.add((market, code))
    for market, code in db.execute(
        select(PositionSnapshot.market, PositionSnapshot.code)
    ).all():
        codes.add((market, code))
    return codes


def held_codes(db: Session) -> set[tuple[str, str]]:
    """我现在拿着的票：推荐的是新主意，已经在手里的不用再推给我。"""
    latest = db.scalar(select(func.max(PositionSnapshot.as_of)))
    if not latest:
        return set()
    rows = db.execute(
        select(PositionSnapshot.market, PositionSnapshot.code).where(
            PositionSnapshot.as_of == latest
        )
    ).all()
    return {(market, code) for market, code in rows}


def buy_market_counts(db: Session) -> dict[str, int]:
    """按市场统计历史买入笔数，例如「港股 N 笔、A 股 M 笔」。"""
    counts: dict[str, int] = {}
    for market, side in db.execute(
        select(Trade.market, Trade.side).where(Trade.account == ACCOUNT_REAL)
    ).all():
        if side not in ("buy", "add"):
            continue
        counts[market] = counts.get(market, 0) + 1
    return {market_label(market): count for market, count in counts.items()}


def samples_from_panel(
    panel: pd.DataFrame, codes: set[tuple[str, str]], market: str
) -> list[dict[str, Any]]:
    """画像样本：我的票在当前面板上的特征。"""
    samples: list[dict[str, Any]] = []
    if panel is None or panel.empty:
        return samples
    for _, row in panel.iterrows():
        code = str(row.get("code", ""))
        if (market, code) not in codes:
            continue
        record = row.to_dict()
        sample: dict[str, Any] = {
            "market": market,
            "code": code,
            "name": str(row.get("name", "")),
        }
        sample.update(_features_of(record))
        samples.append(sample)
    return samples


def negative_samples(db: Session) -> list[dict[str, Any]]:
    """我否过的票：纠正时存了当时那票的特征快照，当负样本用。"""
    negatives: list[dict[str, Any]] = []
    rows = db.scalars(
        select(PreferenceNote).where(
            PreferenceNote.source == "candidate",
            PreferenceNote.active.is_(True),
        )
    ).all()
    for row in rows:
        try:
            snapshot = json.loads(row.snapshot_json or "{}")
        except json.JSONDecodeError:
            continue
        if not snapshot:
            continue
        sample: dict[str, Any] = {
            "market": row.market,
            "code": row.code,
            "name": row.name,
        }
        sample.update(_features_of(snapshot))
        if any(sample.get(key) is not None for key in FEATURES):
            negatives.append(sample)
    return negatives


def _scale(samples: list[dict[str, Any]]) -> dict[str, tuple[float, float]]:
    """每个特征的尺度：样本的 p10~p90，差满这一整段算 1 倍距离。"""
    stats: dict[str, tuple[float, float]] = {}
    for key in FEATURES:
        values = [sample[key] for sample in samples if sample.get(key) is not None]
        if len(values) < 2:
            continue
        series = pd.Series(values, dtype="float64")
        low = float(series.quantile(0.1))
        high = float(series.quantile(0.9))
        if high - low < 1e-9:
            high = low + 1e-9
        stats[key] = (low, high)
    return stats


def _distance(
    left: dict[str, Any], right: dict[str, Any], stats: dict[str, tuple[float, float]]
) -> float | None:
    """两个票差多远：差在样本 p10~p90 一整段算 1。缺的那项不计入距离。"""
    total = 0.0
    weight = 0.0
    for key, (low, high) in stats.items():
        first, second = left.get(key), right.get(key)
        if first is None or second is None:
            continue
        total += WEIGHTS[key] * min(abs(first - second) / (high - low), 3.0)
        weight += WEIGHTS[key]
    if weight <= 0:
        return None
    distance = total / weight
    if left.get("market") and right.get("market") and left["market"] != right["market"]:
        distance += MARKET_PENALTY
    return distance


def _same_security(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """是不是同一只票。同一只票不和自己比。

    不排掉自己的话，我买过的票会「最像我自己」——距离 0、满分 100。
    榜首于是变成我已经买过的那只，而那是身份，不是相似度。
    """
    left_code = str(left.get("code") or "")
    right_code = str(right.get("code") or "")
    if not left_code or left_code != right_code:
        return False
    left_market = str(left.get("market") or "")
    right_market = str(right.get("market") or "")
    # 有一边没写市场就按同一只算：宁可漏比，也别让它跟自己拿满分
    return not left_market or not right_market or left_market == right_market


def _score_one(
    candidate: dict[str, Any],
    samples: list[dict[str, Any]],
    stats: dict[str, tuple[float, float]],
    negatives: list[dict[str, Any]],
    negative_stats: dict[str, tuple[float, float]],
) -> tuple[float, str]:
    """像不像：看最近几笔我买过的。像我否过的那只，直接砍一半。

    返回分数和「最像我买过的哪一只」——分数抽象，配上名字才说得清。
    negative_stats 和 stats 传的是同一套尺度：只有一只被否的票时也要算得出来。
    候选自己也是样本时跳过它：只在其他票上找最近邻。
    """
    pairs = [
        (distance, sample)
        for sample in samples
        if not _same_security(candidate, sample)
        and (distance := _distance(candidate, sample, stats)) is not None
    ]
    if not pairs:
        return 0.0, ""
    pairs.sort(key=lambda pair: pair[0])
    positive = pairs[0][0]
    match = str(pairs[0][1].get("name") or pairs[0][1].get("code") or "")
    score = max(0.0, min(100.0, 100.0 * (1.0 - positive)))
    if negatives and negative_stats:
        negative_distances = [
            distance
            for distance in (_distance(candidate, item, negative_stats) for item in negatives)
            if distance is not None
        ]
        if negative_distances and min(negative_distances) < positive:
            score *= 0.5
    return round(score, 1), match


def score_panel(
    panel: pd.DataFrame,
    samples: list[dict[str, Any]],
    negatives: list[dict[str, Any]] | None = None,
    market: str = "",
) -> pd.DataFrame:
    """给面板上每只票打「像你买过的」分：0~100，外加最像的是我买过的哪一只。"""
    empty = pd.DataFrame(
        {"style_score": pd.Series(dtype="float64"), "style_match": pd.Series(dtype="object")},
        index=panel.index if panel is not None else None,
    )
    if panel is None or panel.empty:
        return empty
    stats = _scale(samples)
    scores: list[float] = []
    matches: list[str] = []
    for _, row in panel.iterrows():
        record = row.to_dict()
        candidate: dict[str, Any] = {
            "market": market or str(record.get("market", "")),
            "code": str(record.get("code", "")),
        }
        candidate.update(_features_of(record))
        score, match = _score_one(candidate, samples, stats, negatives or [], stats)
        scores.append(score)
        matches.append(match)
    return pd.DataFrame(
        {
            "style_score": pd.Series(scores, index=panel.index, dtype="float64"),
            "style_match": pd.Series(matches, index=panel.index, dtype="object"),
        },
        index=panel.index,
    )


def profile_summary(
    samples: list[dict[str, Any]], market_counts: dict[str, int]
) -> list[str]:
    """画像写成人话：这几句就是智能体现在按什么在挑。"""
    parts: list[str] = []
    for key, label, unit in (
        ("pb", "PB", " 倍"),
        ("pe_ttm", "PE", " 倍"),
        ("dividend_yield_pct", "股息率", "%"),
        ("roe_trend_3y", "ROE 三年", " 个百分点"),
    ):
        values = [sample[key] for sample in samples if sample.get(key) is not None]
        if not values:
            continue
        median = float(pd.Series(values, dtype="float64").median())
        parts.append(f"{label} {median:.1f}{unit}")
    # 市值在比较时取过对数，这里要还原成真的数再换算亿
    caps = [
        10 ** sample["market_cap"] - 1
        for sample in samples
        if sample.get("market_cap") is not None
    ]
    if caps:
        median = float(pd.Series(caps, dtype="float64").median())
        parts.append(f"市值 {median / 1e8:.0f} 亿")
    lines: list[str] = []
    if parts:
        lines.append("、".join(parts))
    if market_counts:
        lines.append("、".join(f"{name} {count} 笔" for name, count in market_counts.items()))
    return lines


def load_profile(db: Session) -> dict[str, Any]:
    """上一次算出来的画像。摘要一律是数组：前端按数组用。"""
    row = db.scalars(select(StyleProfile).order_by(StyleProfile.id.desc()).limit(1)).first()
    if row is None:
        return {}
    try:
        payload = json.loads(row.payload_json or "{}")
    except json.JSONDecodeError:
        return {}
    summary = payload.get("summary")
    if not isinstance(summary, list):
        # 老行只有拼好的文本，按分隔符拆回来
        summary = [part for part in (row.summary or "").split(" · ") if part]
    payload["summary"] = summary
    return payload


def save_profile(db: Session, payload: dict[str, Any]) -> None:
    """把画像存下来：页面要秒开，不能每次都现建面板算一遍。"""
    samples = payload.get("samples", [])
    summary_lines = payload.get("summary", [])
    row = StyleProfile(
        samples_count=len(samples),
        payload_json=json.dumps(
            {
                "samples": samples,
                "negatives": payload.get("negatives", []),
                "summary": summary_lines,
            },
            ensure_ascii=False,
        ),
        summary=" · ".join(summary_lines),
    )
    db.add(row)
    db.commit()


def build_profile(
    db: Session,
    panel: pd.DataFrame,
    market: str,
    extra_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """算出我的画像：样本 + 负样本 + 人话摘要。

    这个市场的样本现算，另一个市场的样本沿用上次算好的（缓存里），
    这样一次扫描不用把两个市场的面板都建一遍。
    extra_samples 是补进来的：缓存里还没有那个市场时，先把样本凑齐再算。
    """
    cached = load_profile(db)
    codes = my_codes(db)
    fresh = samples_from_panel(panel, codes, market)
    others = [
        sample
        for sample in cached.get("samples", [])
        if sample.get("market") != market
    ]
    samples = others + list(extra_samples or []) + fresh
    negatives = negative_samples(db)
    market_counts = buy_market_counts(db)
    summary = profile_summary(samples, market_counts)
    return {
        "samples": samples,
        "negatives": negatives,
        "summary": summary,
        "sample_count": len(samples),
        "market_counts": market_counts,
    }
