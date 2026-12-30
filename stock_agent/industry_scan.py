"""行业机会扫描：按行业聚合估值分位与 ROE 趋势，找出「便宜且在变好」的行业。

口径是确定性的，不调模型：
- 样本：security_industries.level1 非空 + valuation_metrics 里有 PE 三年分位的股票；
- 行业入选门槛：有分位的股票数 >= min_stocks（默认 5）；
- 便宜度 = 成分股 PE 三年分位的中位数（越低越便宜）；
- 改善度 = 成分股 ROE 三年趋势（百分点）的中位数，以及 ROE 改善的占比；
- 排序分 = (100 - 中位 PE 分位) + 5 × clip(中位 ROE 趋势, -10, 10)。

这是「按我的数据筛出来的候选」，不是涨跌预测，也不构成买卖建议。
"""

from __future__ import annotations

import statistics
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from stock_agent.database import Security, SecurityIndustry, SecurityUniverse, ValuationMetric

DEFAULT_MARKET = "A"
DEFAULT_LIMIT = 5
DEFAULT_MIN_STOCKS = 5
CHEAP_THRESHOLD = 30.0
MAX_PICKS = 3
MAX_DETAIL = 1500
MARKET_LABELS = {"A": "A 股", "HK": "港股"}


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def scan(
    db: Session,
    *,
    market: str = DEFAULT_MARKET,
    limit: int = DEFAULT_LIMIT,
    min_stocks: int = DEFAULT_MIN_STOCKS,
) -> dict[str, Any]:
    """按行业聚合，返回排序后的行业机会清单。空数据返回空清单，不抛异常。"""
    clean_market = (market or DEFAULT_MARKET).upper()
    if clean_market not in MARKET_LABELS:
        clean_market = DEFAULT_MARKET
    try:
        top = max(1, min(20, int(limit)))
    except (TypeError, ValueError):
        top = DEFAULT_LIMIT
    try:
        floor = max(1, int(min_stocks))
    except (TypeError, ValueError):
        floor = DEFAULT_MIN_STOCKS

    rows = db.execute(
        select(
            SecurityIndustry.level1,
            SecurityIndustry.code,
            ValuationMetric.pe_percentile_3y,
            ValuationMetric.pb_percentile_3y,
            ValuationMetric.roe_trend_3y,
        )
        .join(
            ValuationMetric,
            and_(
                ValuationMetric.market == SecurityIndustry.market,
                ValuationMetric.code == SecurityIndustry.code,
            ),
        )
        .where(
            SecurityIndustry.market == clean_market,
            SecurityIndustry.level1.is_not(None),
            SecurityIndustry.level1 != "",
        )
    ).all()
    from stock_agent.reit_registry import reit_codes

    excluded = reit_codes(session=db, market=clean_market)
    # 候选多数不在已建档的 Security 里，先用全市场标的池兜底，再用已建档名称覆盖。
    names = {
        str(code): name
        for code, name in db.execute(
            select(SecurityUniverse.code, SecurityUniverse.name).where(
                SecurityUniverse.market == clean_market,
                SecurityUniverse.is_active.is_(True),
            )
        ).all()
        if name
    }
    names.update(
        {
            str(code): name
            for code, name in db.execute(
                select(Security.code, Security.name).where(Security.market == clean_market)
            ).all()
        }
    )
    by_industry: dict[str, list[Any]] = {}
    for level1, code, pe_pct, pb_pct, roe_trend in rows:
        if str(code) in excluded:
            continue
        by_industry.setdefault(str(level1), []).append((code, pe_pct, pb_pct, roe_trend))

    industries: list[dict[str, Any]] = []
    for level1, items in by_industry.items():
        pe_values = [float(item[1]) for item in items if item[1] is not None]
        if len(pe_values) < floor:
            continue
        pb_values = [float(item[2]) for item in items if item[2] is not None]
        roe_values = [float(item[3]) for item in items if item[3] is not None]
        median_pe = round(statistics.median(pe_values), 1)
        median_roe = round(statistics.median(roe_values), 2) if roe_values else None
        cheap_share = round(
            sum(1 for value in pe_values if value <= CHEAP_THRESHOLD) / len(pe_values), 2
        )
        improving_share = (
            round(sum(1 for value in roe_values if value > 0) / len(roe_values), 2)
            if roe_values
            else None
        )
        score = (100.0 - median_pe) + 5.0 * _clip(median_roe or 0.0, -10.0, 10.0)
        ranked = sorted(
            [item for item in items if item[1] is not None],
            key=lambda item: (
                float(item[1]) - (float(item[3]) * 8.0 if item[3] is not None else 0.0),
                str(item[0]),
            ),
        )[:MAX_PICKS]
        industries.append(
            {
                "market": clean_market,
                "level1": level1,
                "stock_count": len(items),
                "valued_count": len(pe_values),
                "median_pe_percentile": median_pe,
                "median_pb_percentile": (
                    round(statistics.median(pb_values), 1) if pb_values else None
                ),
                "cheap_share": cheap_share,
                "median_roe_trend": median_roe,
                "improving_share": improving_share,
                "score": round(score, 1),
                "picks": [
                    {
                        "code": str(item[0]),
                        "name": names.get(str(item[0]), str(item[0])),
                        "pe_percentile": round(float(item[1]), 1),
                        "roe_trend": (
                            round(float(item[3]), 2) if item[3] is not None else None
                        ),
                    }
                    for item in ranked
                ],
            }
        )
    industries.sort(key=lambda item: (-item["score"], item["level1"]))
    as_of_row = db.execute(
        select(ValuationMetric.as_of)
        .where(ValuationMetric.market == clean_market, ValuationMetric.as_of != "")
        .order_by(ValuationMetric.as_of.desc())
        .limit(1)
    ).first()
    return {
        "market": clean_market,
        "market_label": MARKET_LABELS[clean_market],
        "as_of": str(as_of_row[0]) if as_of_row is not None else "",
        "min_stocks": floor,
        "industries": industries[:top],
    }


def describe(result: dict[str, Any]) -> str:
    """把扫描结果写成一段可读 detail（任务执行记录 / 活动页展示用）。"""
    industries = result.get("industries") or []
    label = str(result.get("market_label") or result.get("market") or "")
    if not industries:
        return f"行业机会扫描（{label}）：没有满足门槛的行业"
    parts: list[str] = []
    for item in industries:
        roe = item.get("median_roe_trend")
        roe_text = f"ROE 趋势 {roe:+.2f}pp" if roe is not None else "ROE 趋势无数据"
        parts.append(
            f"{item['level1']}（PE 三年分位中位 "
            f"{item['median_pe_percentile']:.0f}%，{roe_text}，"
            f"{item['valued_count']} 只）"
        )
    as_of = result.get("as_of") or "最新"
    lines = [f"行业机会扫描（{label}，{as_of}）：" + "；".join(parts)]
    for item in industries:
        picks = "、".join(
            f"{pick['name']} {pick['pe_percentile']:.0f}%" for pick in item.get("picks") or []
        )
        if picks:
            lines.append(f"- {item['level1']} 候选：{picks}")
    return "\n".join(lines)[:MAX_DETAIL]
