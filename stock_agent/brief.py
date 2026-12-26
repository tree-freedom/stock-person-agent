"""推荐卡上那一句话：用我已有的信息，让模型说清这只票为什么在名单里。

为什么要有这一层：规则能算出「命中几条、像谁」，但说不出人话。
这里明确不让模型参与排名——排名仍是规则 + 相似度（criteria / style）。
模型只负责解释一句话：解释错了名单不会错，最坏情况是这句话没用。

「进化」的第一层就落在这里：喂给模型的是我自己的存量信息——
我写的口径、我买过的票、我否掉别人时的原话、它推过之后实际怎么样了。
资料越攒越多，这句话会越来越像对我说的；这里不碰任何阈值和权重，
口径只能我自己改。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import style
from stock_agent.app_settings import research_effort, research_model
from stock_agent.config import Settings, get_settings
from stock_agent.connections import llm_configured
from stock_agent.database import (
    ACCOUNT_REAL,
    CandidateBrief,
    Criterion,
    PreferenceNote,
    SentinelCandidate,
    SentinelEcho,
    Trade,
)

logger = logging.getLogger(__name__)

# 同一只票七天内复用同一句：扫描每天都跑，句子不必每天重写一遍，省钱也稳定
BRIEF_TTL_DAYS = 7
# 每天只给前几名写：后面那些本来就排在十名开外，没人看
BRIEF_LIMIT = 10
# 一句话的上限：超过就是模型没听话，直接砍短，卡片上不铺开
MAX_SENTENCE = 60
# 记忆文档进推荐卡上下文的上限：只要用得上的那部分
MAX_MEMORY_CHARS = 2000


def my_context(db: Session) -> dict[str, Any]:
    """我已有的信息：口径、买过的票、否掉过的原话、回音、画像摘要。

    全部取自库里存量数据，不新拉行情、不额外花钱。
    """
    from stock_agent.criteria import FEEDBACK_REASONS

    criteria = [
        {
            "label": row.label,
            "metric": row.metric,
            "op": row.op,
            "value": row.value,
        }
        for row in db.scalars(select(Criterion).where(Criterion.enabled.is_(True))).all()
    ]

    bought: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL, Trade.side.in_(("buy", "add")))
        .order_by(Trade.trade_date.desc())
        .limit(80)
    ).all():
        key = (row.market, row.code)
        if key in seen:
            continue
        seen.add(key)
        bought.append({"name": row.name, "market": row.market, "last_buy": row.trade_date})
        if len(bought) >= 6:
            break

    dismissed = [
        {
            "name": row.name,
            "industry": row.industry,
            "reason": FEEDBACK_REASONS.get(row.reason, row.reason),
            "said": (row.text or "").strip()[:80],
        }
        for row in db.scalars(
            select(PreferenceNote)
            .where(PreferenceNote.active.is_(True))
            .order_by(PreferenceNote.created_at.desc())
            .limit(5)
        ).all()
    ]

    echo: dict[str, Any] = {}
    latest = db.scalar(select(func.max(SentinelEcho.scan_date)))
    if latest:
        rows = db.scalars(select(SentinelEcho).where(SentinelEcho.scan_date == latest)).all()
        pushed = [
            row.change_pct
            for row in rows
            if row.kind == "pushed" and row.change_pct is not None
        ]
        if pushed:
            echo = {
                "pushed": len(pushed),
                "avg_change_pct": round(sum(pushed) / len(pushed), 1),
            }

    summary = ""
    try:
        summary = "；".join(style.load_profile(db).get("summary") or [])
    except Exception:  # noqa: BLE001 - 画像读不出来不该挡住一句话
        logger.debug("画像摘要读不出来，按没有处理")

    # 训练场里我点过「采纳」的偏好规则：当上下文用，不改任何打分和排序
    training_rules: list[dict[str, str]] = []
    try:
        from stock_agent.training import adopted_preference_rules

        training_rules = [
            {"text": row["text"], "basis": row["basis"]}
            for row in adopted_preference_rules(db)
        ]
    except Exception:  # noqa: BLE001 - 规则读不出来不该挡住一句话
        logger.debug("训练场规则读不出来，按没有处理")

    # 近 90 天「说的 vs 做的」差距事实：与助理、研报同一来源（user_context）
    recent_90d: list[str] = []
    try:
        from stock_agent import user_context

        recent_90d = user_context.gap_findings(db)
    except Exception:  # noqa: BLE001 - 差距取不到不该挡住一句话
        logger.debug("近 90 天差距读不出来，按没有处理")

    # 我的记忆文档：和助理 / 研报共用同一份真源，只作背景不作排名
    memory = ""
    try:
        from stock_agent.memory_document import effective_content

        memory = effective_content(db)
        if len(memory) > MAX_MEMORY_CHARS:
            memory = memory[: MAX_MEMORY_CHARS - 1].rstrip() + "…"
    except Exception:  # noqa: BLE001 - 记忆读不出来不该挡住一句话
        logger.debug("记忆文档读不出来，按没有处理")

    return {
        "my_criteria": criteria,
        "i_bought": bought,
        "i_dismissed": dismissed,
        "how_it_went": echo,
        "my_style_in_one_line": summary,
        "my_training_rules": training_rules,
        "my_recent_90d": recent_90d,
        "my_memory": memory,
        "rules": "只给我事实和判断依据，不要买卖建议、不要目标价。",
    }


def _is_fresh(row: CandidateBrief | None, ttl_days: int = BRIEF_TTL_DAYS) -> bool:
    """这句还新鲜吗。库里存的是无时区时间，比较前补上 UTC。"""
    if row is None or not row.sentence or not row.updated_at:
        return False
    stamp = row.updated_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return datetime.now(UTC) - stamp < timedelta(days=ttl_days)


def _save(
    db: Session,
    row: CandidateBrief | None,
    *,
    candidate: SentinelCandidate,
    note: Any,
    model: str,
) -> bool:
    """写一句。返回真的写进去了没有（模型给空句就当没写）。"""
    raw = (getattr(note, "sentence", "") or "").strip()
    # 超长就砍断并留省略号：宁可少半句，也别在卡片上摆一截断词
    sentence = raw if len(raw) <= MAX_SENTENCE else raw[: MAX_SENTENCE - 1] + "…"
    if not sentence:
        return False
    if row is None:
        row = CandidateBrief(market=candidate.market, code=candidate.code)
        db.add(row)
    row.name = candidate.name
    row.sentence = sentence
    row.basis = (getattr(note, "basis", "") or "").strip()[:200]
    row.model = model
    # 核心语句写库不触发 onupdate：显式写，否则 TTL 永远判过期，每天白打请求
    row.updated_at = datetime.now(UTC)
    return True


def refresh_briefs(
    db: Session,
    market: str,
    *,
    limit: int = BRIEF_LIMIT,
    codes: tuple[str, ...] | None = None,
    settings: Settings | None = None,
    client: Any = None,
    ttl_days: int = BRIEF_TTL_DAYS,
) -> dict[str, Any]:
    """给这个市场最新一次扫描的前几名补一句话。已经新鲜的不再花钱。

    codes 给了就只处理这几只：重写某一句时不用把整批重新花钱跑一遍。
    """
    settings = settings or get_settings()
    if client is None:
        if not llm_configured(settings):
            # 没配 key 就安静跳过：卡片上少一行，别的都照常
            return {"written": 0, "reused": 0, "errors": 0, "skipped": "no-key"}
        from stock_agent.agent import ArkResearchClient

        client = ArkResearchClient(
            settings,
            model=research_model(db, settings),
            effort=research_effort(db, settings),
        )

    scan_date = (
        db.scalar(
            select(func.max(SentinelCandidate.scan_date)).where(
                SentinelCandidate.market == market
            )
        )
        or ""
    )
    if not scan_date:
        return {"written": 0, "reused": 0, "errors": 0, "skipped": "no-candidates"}

    candidates = db.scalars(
        select(SentinelCandidate)
        .where(
            SentinelCandidate.market == market,
            SentinelCandidate.scan_date == scan_date,
        )
        .order_by(SentinelCandidate.rank)
        .limit(limit)
    ).all()

    if codes:
        wanted = set(codes)
        candidates = [row for row in candidates if row.code in wanted]

    labels = {row.tag_key: row.label for row in db.scalars(select(Criterion)).all()}
    existing = {
        (row.market, row.code): row
        for row in db.scalars(
            select(CandidateBrief).where(CandidateBrief.market == market)
        ).all()
    }
    context = my_context(db)

    written = reused = errors = 0
    for candidate in candidates:
        row = existing.get((market, candidate.code))
        if _is_fresh(row, ttl_days):
            reused += 1
            continue
        payload = {
            "code": candidate.code,
            "name": candidate.name,
            "market": candidate.market,
            "industry": candidate.industry,
            "hit_criteria": [
                labels.get(key, key) for key in json.loads(candidate.hits_json or "[]")
            ],
            "hit_count": candidate.score,
            "criteria_count": candidate.total,
            "metrics": json.loads(candidate.snapshot_json or "{}"),
        }
        try:
            note = client.candidate_note(payload, context)
        except Exception as exc:  # noqa: BLE001 - 一句话失败不能影响扫描结果
            logger.warning("候选一句话生成失败 %s %s：%s", market, candidate.code, exc)
            errors += 1
            continue
        if _save(
            db,
            row,
            candidate=candidate,
            note=note,
            model=getattr(client, "model", "") or "",
        ):
            written += 1
        else:
            errors += 1

    db.commit()
    return {"written": written, "reused": reused, "errors": errors, "skipped": ""}


def brief_map(
    db: Session, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """候选列表要用的那句话：一次查完，不逐条打库。"""
    if not keys:
        return {}
    markets = {market for market, _ in keys}
    rows = db.scalars(
        select(CandidateBrief).where(CandidateBrief.market.in_(markets))
    ).all()
    wanted = set(keys)
    return {
        (row.market, row.code): row.sentence
        for row in rows
        if (row.market, row.code) in wanted
    }
