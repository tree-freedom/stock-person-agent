"""访客只读示例库的合成数据。

全部数据在代码里写死生成，不读取真实库、不调用模型；每次建库只灌一次。
示例库里的证券名称是公开上市公司，但自选、交易、研报、提醒、候选全部是合成示例，
页面上会标记「示例数据」，不构成任何投资建议。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from stock_agent.database import (
    ACCOUNT_REAL,
    ACCOUNT_SIM,
    Alert,
    Analysis,
    CandidateBrief,
    Checkpoint,
    Document,
    JobRun,
    PositionSnapshot,
    PreferenceNote,
    PriceTrigger,
    Security,
    SecurityUniverse,
    SentinelCandidate,
    SentinelEcho,
    SentinelFeedback,
    SimAccount,
    SimOrder,
    Trade,
    TrainingRule,
    TriggerEvent,
    ValuationMetric,
    Watchlist,
)
from stock_agent.models import ResearchReport

CN_TZ = ZoneInfo("Asia/Shanghai")

# 示例库里的股票池与估值快照（公开代码 + 合成数字）
STOCKS: list[dict[str, Any]] = [
    {
        "market": "A",
        "code": "600519",
        "symbol": "600519.SH",
        "name": "贵州茅台",
        "industry": "白酒",
        "sector_template": "consumer",
        "pinyin": "gzmt",
        "price": 1580.0,
        "pe": 25.8,
        "pb": 7.2,
        "pe_pct": 38.0,
        "pb_pct": 42.0,
        "total_yield": 3.2,
        "div_yield": 2.9,
        "buyback": 0.3,
        "net_cash": 12.5,
        "roe": 32.5,
        "roe_trend": 0.6,
        "debt": 16.2,
        "ocf": 58.4,
        "mcap": 1.98e12,
        "hits": ["yield_high", "net_cash", "ocf_positive", "roe_trend_up", "liquid"],
        "style_score": 82.0,
        "style_match": "样本·消费龙头",
    },
    {
        "market": "A",
        "code": "000333",
        "symbol": "000333.SZ",
        "name": "美的集团",
        "industry": "家用电器",
        "sector_template": "consumer",
        "pinyin": "mdjt",
        "price": 67.8,
        "pe": 13.6,
        "pb": 2.7,
        "pe_pct": 24.0,
        "pb_pct": 28.0,
        "total_yield": 4.8,
        "div_yield": 4.2,
        "buyback": 0.6,
        "net_cash": 15.8,
        "roe": 22.4,
        "roe_trend": 0.4,
        "debt": 58.0,
        "ocf": 12.6,
        "mcap": 4.7e11,
        "hits": [
            "pe_pct_low",
            "pb_pct_low",
            "pe_low",
            "pb_low",
            "debt_low",
            "yield_high",
            "net_cash",
            "ocf_positive",
            "roe_trend_up",
            "liquid",
        ],
        "style_score": 91.0,
        "style_match": "样本·白电龙头",
    },
    {
        "market": "A",
        "code": "600036",
        "symbol": "600036.SH",
        "name": "招商银行",
        "industry": "银行",
        "sector_template": "financials",
        "pinyin": "zsyh",
        "price": 36.9,
        "pe": 6.2,
        "pb": 0.92,
        "pe_pct": 28.0,
        "pb_pct": 31.0,
        "total_yield": 5.6,
        "div_yield": 5.2,
        "buyback": 0.4,
        "net_cash": 0.0,
        "roe": 14.8,
        "roe_trend": -0.2,
        "debt": 91.0,
        "ocf": 3.6,
        "mcap": 9.3e11,
        "hits": ["pe_pct_low", "pe_low", "pb_low", "yield_high", "ocf_positive", "liquid"],
        "style_score": 73.0,
        "style_match": "样本·低估金融",
    },
    {
        "market": "A",
        "code": "600900",
        "symbol": "600900.SH",
        "name": "长江电力",
        "industry": "电力",
        "sector_template": "utility",
        "pinyin": "cjdl",
        "price": 27.8,
        "pe": 18.9,
        "pb": 3.1,
        "pe_pct": 52.0,
        "pb_pct": 64.0,
        "total_yield": 3.7,
        "div_yield": 3.5,
        "buyback": 0.2,
        "net_cash": 8.0,
        "roe": 15.2,
        "roe_trend": 0.3,
        "debt": 59.5,
        "ocf": 2.4,
        "mcap": 6.8e11,
        "hits": ["debt_low", "yield_high", "net_cash", "ocf_positive", "roe_trend_up", "liquid"],
        "style_score": 61.0,
        "style_match": "样本·公用事业",
    },
    {
        "market": "HK",
        "code": "00700",
        "symbol": "00700.HK",
        "name": "腾讯控股",
        "industry": "互联网服务",
        "sector_template": "tech",
        "pinyin": "txkg",
        "price": 382.0,
        "pe": 16.4,
        "pb": 3.5,
        "pe_pct": 32.0,
        "pb_pct": 45.0,
        "total_yield": 2.6,
        "div_yield": 1.1,
        "buyback": 1.5,
        "net_cash": 5.2,
        "roe": 21.5,
        "roe_trend": 0.5,
        "debt": 44.0,
        "ocf": 21.5,
        "mcap": 3.5e12,
        "hits": ["debt_low", "net_cash", "ocf_positive", "roe_trend_up", "liquid"],
        "style_score": 84.0,
        "style_match": "样本·平台龙头",
    },
    {
        "market": "HK",
        "code": "09988",
        "symbol": "09988.HK",
        "name": "阿里巴巴-SW",
        "industry": "互联网服务",
        "sector_template": "tech",
        "pinyin": "albb",
        "price": 82.5,
        "pe": 12.8,
        "pb": 1.6,
        "pe_pct": 22.0,
        "pb_pct": 18.0,
        "total_yield": 3.4,
        "div_yield": 1.0,
        "buyback": 2.4,
        "net_cash": 14.0,
        "roe": 12.6,
        "roe_trend": 0.7,
        "debt": 36.0,
        "ocf": 8.8,
        "mcap": 1.6e12,
        "hits": [
            "pe_pct_low",
            "pb_pct_low",
            "pe_low",
            "pb_low",
            "debt_low",
            "yield_high",
            "net_cash",
            "ocf_positive",
            "roe_trend_up",
            "liquid",
        ],
        "style_score": 79.0,
        "style_match": "样本·中概平台",
    },
    {
        "market": "A",
        "code": "000858",
        "symbol": "000858.SZ",
        "name": "五粮液",
        "industry": "白酒",
        "sector_template": "consumer",
        "pinyin": "wly",
        "price": 128.0,
        "pe": 17.5,
        "pb": 4.2,
        "pe_pct": 44.0,
        "pb_pct": 51.0,
        "total_yield": 3.6,
        "div_yield": 3.3,
        "buyback": 0.3,
        "net_cash": 18.0,
        "roe": 24.0,
        "roe_trend": 0.2,
        "debt": 20.0,
        "ocf": 9.2,
        "mcap": 5.0e11,
        "hits": ["yield_high", "net_cash", "ocf_positive", "liquid"],
        "style_score": 68.0,
        "style_match": "样本·消费龙头",
    },
    {
        "market": "A",
        "code": "000002",
        "symbol": "000002.SZ",
        "name": "万科A",
        "industry": "房地产",
        "sector_template": "real_estate",
        "pinyin": "wka",
        "price": 8.9,
        "pe": 22.0,
        "pb": 0.45,
        "pe_pct": 55.0,
        "pb_pct": 12.0,
        "total_yield": 0.0,
        "div_yield": 0.0,
        "buyback": 0.0,
        "net_cash": -20.0,
        "roe": 2.1,
        "roe_trend": -1.5,
        "debt": 73.0,
        "ocf": 0.4,
        "mcap": 1.0e11,
        "hits": ["pb_pct_low", "pb_low"],
        "style_score": 21.0,
        "style_match": "",
    },
]

CANDIDATE_CODES = {"000333", "600036", "600900", "600519", "09988", "00700"}
WATCH_CODES = {"600519", "000333", "00700"}
REPORT_CODES = {"600519", "000333"}


def _iso_date(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _snapshot(stock: dict[str, Any]) -> dict[str, Any]:
    return {
        "price": stock["price"],
        "pe_ttm": stock["pe"],
        "pb": stock["pb"],
        "pe_percentile_3y": stock["pe_pct"],
        "pb_percentile_3y": stock["pb_pct"],
        "total_yield_pct": stock["total_yield"],
        "dividend_yield_pct": stock["div_yield"],
        "buyback_yield_pct": stock["buyback"],
        "net_cash_to_cap_pct": stock["net_cash"],
        "roe": stock["roe"],
        "roe_trend_3y": stock["roe_trend"],
        "debt_ratio": stock["debt"],
        "ocf_per_share": stock["ocf"],
        "market_cap": stock["mcap"],
        "style_score": stock["style_score"],
        "style_match": stock["style_match"],
    }


def _report_payload(stock: dict[str, Any], *, target_low: float, target_high: float) -> str:
    """构造一份通过 ResearchReport 校验的示例研报。"""
    report = {
        "company": stock["name"],
        "security_code": stock["code"],
        "market": stock["market"],
        "industry": stock["industry"],
        "sector_template": stock["sector_template"],
        "data_as_of": _iso_date(datetime.now(CN_TZ)),
        "one_line_view": "示例观点：现金流与股东回报稳定，估值处于合理区间。",
        "claim_statement": "示例判断：只要核心业务现金流保持稳定，估值中枢有望回到目标区间。",
        "research_priority": "medium",
        "business_model": "示例描述：主营业务清晰，依靠品牌、渠道或规模效应获得稳定现金流。",
        "financial_metrics": [
            {
                "name": "毛利率",
                "current_value": "示例 32.5%",
                "prior_value": "示例 31.8%",
                "trend": "improving",
                "interpretation": "示例解读：产品结构改善带动毛利率小幅提升。",
            },
            {
                "name": "经营现金流",
                "current_value": "示例 58.4 元/股",
                "prior_value": "示例 52.0 元/股",
                "trend": "improving",
                "interpretation": "示例解读：回款稳定，现金流覆盖利润。",
            },
        ],
        "strengths": [
            {
                "title": "现金流稳定",
                "analysis": "示例描述：经营现金流长期高于净利润，分红有基础。",
                "confidence": "high",
            }
        ],
        "risks": [
            {
                "title": "需求波动",
                "analysis": "示例描述：宏观消费或行业需求走弱会影响短期业绩。",
                "confidence": "medium",
            }
        ],
        "governance_and_accounting": [
            {
                "title": "治理结构",
                "analysis": "示例描述：信息披露较完整，关联交易规模可控。",
                "confidence": "medium",
            }
        ],
        "valuation_view": "示例估值：当前估值处于历史中低分位，目标区间按保守假设测算。",
        "target_price_status": "resolved",
        "target_price_low": target_low,
        "target_price_high": target_high,
        "target_price_basis": "示例算式：合理 PE × 预期每股收益，非真实测算。",
        "invalidation_condition": (
            "示例失效条件：核心业务收入连续两个季度明显下滑，或现金流持续恶化。"
        ),
        "valid_until": _iso_date(datetime.now(CN_TZ) + timedelta(days=180)),
        "undervaluation_hypotheses": [
            {
                "title": "情绪折价",
                "analysis": "示例假设：短期市场情绪压低了估值，但基本面没有恶化。",
                "confidence": "medium",
            }
        ],
        "value_trap_risks": [
            {
                "title": "增长停滞",
                "analysis": "示例风险：若行业增速长期停滞，低估值可能长期维持。",
                "confidence": "medium",
            }
        ],
        "catalysts": [
            {
                "title": "分红方案落地",
                "category": "股东回报",
                "time_window": "未来两个季度",
                "impact_path": "分红率提升有助于修复估值预期。",
                "priced_in": "partial",
                "confirmation_signals": ["年度分红率不低于上一年"],
                "invalidation_conditions": ["分红方案明显低于预期"],
                "confidence": "medium",
            }
        ],
        "scenarios": [
            {
                "name": "bull",
                "thesis": "示例乐观情景：需求恢复，估值回到目标区间上沿。",
                "assumptions": ["收入恢复增长"],
                "signposts": ["季度收入同比转正"],
            },
            {
                "name": "base",
                "thesis": "示例基准情景：业绩平稳，估值缓慢修复。",
                "assumptions": ["利润率保持稳定"],
                "signposts": ["现金流与利润同步"],
            },
            {
                "name": "bear",
                "thesis": "示例悲观情景：需求走弱，估值继续承压。",
                "assumptions": ["行业需求下滑"],
                "signposts": ["收入连续两个季度下滑"],
            },
        ],
        "verification_checklist": ["跟踪下一期经营现金流", "核对分红方案是否落地"],
        "missing_information": ["示例数据：未接入完整财报与公告原文"],
        "disclaimer": "示例数据，仅用于产品功能演示，不构成任何投资建议。",
    }
    return json.dumps(
        ResearchReport.model_validate(report).model_dump(mode="json"), ensure_ascii=False
    )


def _seed_stocks(db: Session, now: datetime) -> dict[str, Security]:
    securities: dict[str, Security] = {}
    for stock in STOCKS:
        existing = db.scalar(
            select(Security).where(
                Security.market == stock["market"], Security.code == stock["code"]
            )
        )
        if existing is None:
            existing = Security(
                market=stock["market"],
                code=stock["code"],
                symbol=stock["symbol"],
                name=stock["name"],
                industry=stock["industry"],
                sector_template=stock["sector_template"],
            )
            db.add(existing)
            db.flush()
        securities[stock["code"]] = existing
        db.add(
            SecurityUniverse(
                market=stock["market"],
                code=stock["code"],
                symbol=stock["symbol"],
                name=stock["name"],
                pinyin=stock["pinyin"],
                industry=stock["industry"],
                is_active=True,
                updated_at=now,
            )
        )
        db.add(
            ValuationMetric(
                market=stock["market"],
                code=stock["code"],
                pe_now=stock["pe"],
                pb_now=stock["pb"],
                roe_now=stock["roe"],
                pe_percentile_3y=stock["pe_pct"],
                pb_percentile_3y=stock["pb_pct"],
                roe_trend_3y=stock["roe_trend"],
                sample_count=156,
                window_start=_iso_date(now - timedelta(days=365 * 3)),
                window_end=_iso_date(now),
                as_of=_iso_date(now),
                updated_at=now,
            )
        )
    db.flush()
    return securities


def _seed_reports(
    db: Session, securities: dict[str, Security], now: datetime
) -> list[Checkpoint]:
    stock_by_code = {stock["code"]: stock for stock in STOCKS}
    targets = {"600519": (1800.0, 1950.0), "000333": (78.0, 86.0)}
    checkpoints: list[Checkpoint] = []
    for code in sorted(REPORT_CODES):
        stock = stock_by_code[code]
        security = securities[code]
        low, high = targets[code]
        payload = _report_payload(stock, target_low=low, target_high=high)
        analysis = Analysis(
            security_id=security.id,
            document_id=None,
            analysis_type="deep_research",
            version=1,
            model="demo-sample",
            data_as_of=_iso_date(now),
            payload_json=payload,
            created_at=now - timedelta(days=2),
        )
        db.add(analysis)
        db.flush()
        entries = [
            ("target", f"示例目标：估值修复到目标区间下沿 {low:.0f} 元", "示例目标价判断项"),
            ("invalidation", "核心业务收入连续两个季度明显下滑", "示例失效条件"),
            ("signpost", "下季度经营现金流与分红方案符合预期", "示例情景信号"),
        ]
        for kind, text, detail in entries:
            checkpoints.append(
                Checkpoint(
                    security_id=security.id,
                    analysis_id=analysis.id,
                    version=1,
                    kind=kind,
                    text=text,
                    detail=detail,
                    check_type="manual",
                    due_at=now + timedelta(days=60),
                    status="open",
                    created_at=now - timedelta(days=2),
                    updated_at=now - timedelta(days=2),
                )
            )
    db.add_all(checkpoints)
    db.flush()
    return checkpoints


def _seed_candidates(db: Session, today: str, now: datetime) -> None:
    stock_by_code = {stock["code"]: stock for stock in STOCKS}
    candidates = [stock for stock in STOCKS if stock["code"] in CANDIDATE_CODES]
    # A 股在前、港股在后，各自按命中数排一个稳定的名次
    a_rows = sorted(
        [stock for stock in candidates if stock["market"] == "A"],
        key=lambda item: (-len(item["hits"]), item["code"]),
    )
    hk_rows = sorted(
        [stock for stock in candidates if stock["market"] == "HK"],
        key=lambda item: (-len(item["hits"]), item["code"]),
    )
    ranked = [("A", row, idx + 1) for idx, row in enumerate(a_rows)] + [
        ("HK", row, idx + 1) for idx, row in enumerate(hk_rows)
    ]
    for market, stock, rank in ranked:
        db.add(
            SentinelCandidate(
                scan_date=today,
                market=market,
                code=stock["code"],
                name=stock["name"],
                industry=stock["industry"],
                rank=rank,
                score=len(stock["hits"]),
                total=10,
                hits_json=json.dumps(stock["hits"], ensure_ascii=False),
                snapshot_json=json.dumps(_snapshot(stock), ensure_ascii=False),
                created_at=now,
            )
        )
    briefs = {
        "000333": (
            "白电现金流稳、分红连续，PE 分位回到 24%，示例组合里的核心观察对象。",
            "示例依据：命中低估值分位、股东回报与净现金口径。",
        ),
        "09988": (
            "估值分位处于低位，回购与净现金提供缓冲；示例数据仅供演示。",
            "示例依据：命中低估值分位、股东回报与负债率口径。",
        ),
        "600036": (
            "低估值银行样本，股息率较高，关注资产质量与净息差变化。",
            "示例依据：命中市盈率低、股东回报高与经营现金流口径。",
        ),
    }
    for code, (sentence, basis) in briefs.items():
        stock = stock_by_code[code]
        db.add(
            CandidateBrief(
                market=stock["market"],
                code=code,
                name=stock["name"],
                sentence=sentence,
                basis=basis,
                model="demo-sample",
                created_at=now,
                updated_at=now,
            )
        )
    # 回音：上次推的与被我否掉的后来怎样
    pushed = [
        ("000333", 61.5, 67.8, 10.24, True),
        ("600036", 34.0, 36.9, 8.53, False),
        ("00700", 402.0, 382.0, -4.98, False),
    ]
    entry_date = _iso_date(now - timedelta(days=20))
    for code, entry_price, last_price, change_pct, researched in pushed:
        stock = stock_by_code[code]
        db.add(
            SentinelEcho(
                scan_date=today,
                market=stock["market"],
                code=code,
                name=stock["name"],
                industry=stock["industry"],
                kind="pushed",
                entry_price=entry_price,
                entry_date=entry_date,
                last_price=last_price,
                change_pct=change_pct,
                researched=researched,
                created_at=now,
            )
        )
    db.add(
        SentinelEcho(
            scan_date=today,
            market="A",
            code="000002",
            name="万科A",
            industry="房地产",
            kind="dismissed",
            entry_price=9.8,
            entry_date=entry_date,
            last_price=8.9,
            change_pct=-9.18,
            researched=False,
            reason="sector",
            created_at=now,
        )
    )
    # 一条「不感兴趣」表态与一条原话：复盘页和历史档案有可看内容，且不挡上面的候选
    db.add(
        SentinelFeedback(
            market="A",
            code="000002",
            name="万科A",
            industry="房地产",
            action="dismiss",
            reason="sector",
            price=8.9,
            scan_date=_iso_date(now - timedelta(days=10)),
            created_at=now - timedelta(days=10),
            updated_at=now - timedelta(days=10),
        )
    )
    db.add(
        PreferenceNote(
            market="A",
            code="000002",
            name="万科A",
            industry="房地产",
            reason="sector",
            text="示例记录：地产行业暂时不想碰，等现金流更清楚再说",
            snapshot_json=json.dumps(_snapshot(stock_by_code["000002"]), ensure_ascii=False),
            source="candidate",
            active=True,
            created_at=now - timedelta(days=10),
        )
    )
    db.flush()


def _seed_alerts_and_triggers(
    db: Session, securities: dict[str, Security], now: datetime, today: str
) -> None:
    doc = Document(
        security_id=securities["600519"].id,
        doc_type="announcement",
        title="示例公告：年度分红方案与经营情况说明",
        published_at=_iso_date(now - timedelta(days=1)),
        source_name="示例披露",
        source_url="https://example.invalid/demo/announcement/600519-1",
        text_content="",
        sha256="demo-doc-600519-1",
        fetched_at=now - timedelta(days=1),
    )
    db.add(doc)
    db.flush()
    db.add_all(
        [
            Alert(
                security_id=securities["600519"].id,
                document_id=doc.id,
                fingerprint="demo-notice-600519-1",
                level="important",
                title="公告提醒：年度分红方案已披露（示例）",
                body=(
                    "- 示例公告：年度分红方案与经营情况说明\n"
                    "- 本内容为产品演示数据，不构成投资建议"
                ),
                sent=False,
                created_at=now - timedelta(hours=5),
            ),
            Alert(
                security_id=securities["000333"].id,
                document_id=None,
                fingerprint="demo-signal-000333-1",
                level="important",
                title="[估值] 美的集团（000333）：PE 三年分位回到 24%",
                body="- 当前 PE 三年分位 24%，低于示例口径线\n- 示例数据，仅用于展示",
                sent=False,
                created_at=now - timedelta(hours=2),
            ),
        ]
    )
    trigger_active = PriceTrigger(
        security_id=securities["000333"].id,
        direction="at_or_below",
        target_price=62.5,
        status="active",
        note="示例到价提醒：回到 62.5 元附近再看一眼",
        source="manual",
        base_price=67.8,
        distance_pct=-7.8,
        last_checked_at=now - timedelta(minutes=10),
        created_at=now - timedelta(days=3),
    )
    trigger_done = PriceTrigger(
        security_id=securities["600519"].id,
        direction="at_or_below",
        target_price=1500.0,
        status="triggered",
        note="示例到价提醒：跌到 1500 元提醒",
        source="manual",
        base_price=1560.0,
        distance_pct=-3.8,
        last_checked_at=now - timedelta(days=1),
        triggered_at=now - timedelta(days=1),
        created_at=now - timedelta(days=5),
    )
    db.add_all([trigger_active, trigger_done])
    db.flush()
    db.add(
        TriggerEvent(
            trigger_id=trigger_done.id,
            security_id=securities["600519"].id,
            fingerprint="demo-trigger-event-600519-1",
            observed_price=1496.0,
            target_price=1500.0,
            direction="at_or_below",
            title="到价提醒（示例）：贵州茅台 1496.00 元 ≤ 1500.00 元",
            body="示例：这是产品演示用的到价事件，不是真实交易提醒。",
            sent=True,
            created_at=now - timedelta(days=1),
        )
    )


def _seed_trades_and_training(
    db: Session, securities: dict[str, Security], now: datetime, today: str
) -> None:
    trade_rows = [
        Trade(
            market="A",
            code="000333",
            name="美的集团",
            side="buy",
            trade_date=_iso_date(now - timedelta(days=40)),
            price=68.2,
            shares=1000,
            amount=68200.0,
            fee=17.05,
            reason="示例交易：白电现金流稳定、估值不高",
            source="manual",
            fingerprint="demo-trade-000333",
            account=ACCOUNT_REAL,
            reason_tag="估值便宜",
            horizon="1-3 年",
            invalidation="示例：核心业务现金流明显恶化",
            created_at=now - timedelta(days=40),
            updated_at=now - timedelta(days=40),
        ),
        Trade(
            market="A",
            code="600519",
            name="贵州茅台",
            side="buy",
            trade_date=_iso_date(now - timedelta(days=75)),
            price=1520.0,
            shares=100,
            amount=152000.0,
            fee=38.0,
            reason="示例交易：品牌壁垒与现金流稳定",
            source="manual",
            fingerprint="demo-trade-600519",
            account=ACCOUNT_REAL,
            reason_tag="看懂了业务",
            horizon="1-3 年",
            invalidation="示例：核心业务收入连续下滑",
            created_at=now - timedelta(days=75),
            updated_at=now - timedelta(days=75),
        ),
        Trade(
            market="A",
            code="600036",
            name="招商银行",
            side="buy",
            trade_date=_iso_date(now - timedelta(days=15)),
            price=36.8,
            shares=1000,
            amount=36800.0,
            fee=9.2,
            reason="示例模拟：练习分批买入",
            source="manual",
            fingerprint="demo-sim-trade-600036",
            account=ACCOUNT_SIM,
            reason_tag="估值便宜",
            horizon="6-12 个月",
            invalidation="示例：资产质量明显恶化",
            created_at=now - timedelta(days=15),
            updated_at=now - timedelta(days=15),
        ),
    ]
    db.add_all(trade_rows)
    as_of = _iso_date(now)
    db.add_all(
        [
            PositionSnapshot(
                market="A",
                code="000333",
                name="美的集团",
                shares=1000.0,
                cost_price=68.2,
                market_value=67800.0,
                as_of=as_of,
                source="demo",
                created_at=now,
            ),
            PositionSnapshot(
                market="A",
                code="600519",
                name="贵州茅台",
                shares=100.0,
                cost_price=1520.0,
                market_value=158000.0,
                as_of=as_of,
                source="demo",
                created_at=now,
            ),
        ]
    )
    account = SimAccount(
        initial_cash=1_000_000.0,
        buy_fee_rate=0.00025,
        sell_fee_rate=0.00075,
        created_at=now - timedelta(days=30),
    )
    db.add(account)
    db.add(
        SimOrder(
            account=ACCOUNT_SIM,
            market="A",
            code="600900",
            name="长江电力",
            side="buy",
            order_type="limit",
            price=26.5,
            shares=1000,
            status="pending",
            order_date=today,
            reason_tag="估值便宜",
            horizon="6-12 个月",
            invalidation="示例：来水偏枯导致现金流低于预期",
            created_at=now - timedelta(hours=3),
            updated_at=now - timedelta(hours=3),
        )
    )
    db.add_all(
        [
            TrainingRule(
                text="示例规则：优先看现金流稳定、持续分红的公司",
                basis="示例：来自模拟训练场的复盘",
                target="preference",
                status="adopted",
                created_at=now - timedelta(days=14),
                decided_at=now - timedelta(days=13),
            ),
            TrainingRule(
                text="示例草案：把 PE 三年分位阈值收紧到 25%？",
                basis="示例草案：仅为演示待确认流程",
                target="criterion",
                status="pending",
                created_at=now - timedelta(days=1),
            ),
        ]
    )


def _seed_jobs(db: Session, now: datetime) -> None:
    jobs = [
        ("market_scan", 600, "示例：A 股 / 港股口径扫描完成，候选 6 只"),
        ("price_polling", 5, "示例：到价检查 2 条"),
        ("notification_dispatch", 1, "示例：没有待发通知"),
        ("watchlist_monitor", 120, "示例：自选 3 只已检查"),
        ("deep_research:600519", 1440, "示例：深度研究完成"),
    ]
    for name, minutes_ago, detail in jobs:
        started = now - timedelta(minutes=minutes_ago)
        db.add(
            JobRun(
                job_name=name,
                started_at=started,
                finished_at=started + timedelta(seconds=12),
                status="success",
                detail=detail,
            )
        )


def seed_demo(engine: Engine) -> bool:
    """幂等灌示例数据；已有数据就跳过。返回是否本次写入。"""
    with Session(bind=engine, autoflush=False, expire_on_commit=False) as db:
        if db.scalar(select(func.count()).select_from(Security)) or 0:
            return False
        now = datetime.now(UTC)
        today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        securities = _seed_stocks(db, now)
        for code in sorted(WATCH_CODES):
            stock = next(item for item in STOCKS if item["code"] == code)
            db.add(
                Watchlist(
                    security_id=securities[code].id,
                    thesis_note=f"示例自选：{stock['industry']}样本，关注现金流与股东回报",
                    active=True,
                    added_at=now - timedelta(days=30),
                    last_checked_at=now - timedelta(hours=2),
                )
            )
        _seed_reports(db, securities, now)
        _seed_candidates(db, today, now)
        _seed_alerts_and_triggers(db, securities, now, today)
        _seed_trades_and_training(db, securities, now, today)
        _seed_jobs(db, now)
        db.flush()

        from stock_agent import criteria as criteria_module

        criteria_module.seed_defaults(db)
        db.commit()

    # 框架版本需要读刚提交的口径 / 规则 / 偏好；另开会话编译一次，进回看页就有内容
    with Session(bind=engine, autoflush=False, expire_on_commit=False) as db:
        from stock_agent import framework

        framework.ensure_framework(db, commit=True)
    return True
