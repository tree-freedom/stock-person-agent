"""机会邮件（每天 08:00/17:00 两次，第 4 批模型流水线与缓存 + 关注股票更新板块）。

范围：
- 复用 alert-mail 的 QQ SMTP 配置发信（mail_channel.py），不另起服务、不用 host cron；
- 设置页「机会邮件」开关持久化在 user_settings（默认关闭 = 最安全档，未开启不发信）；
- 调度只在每天 08:00、17:00（Asia/Shanghai）跑；其它时间不发机会邮件；
- 邮件分两个板块：「一、新筛出的机会」与「二、关注中的股票更新」（自选 / 持仓 /
  股票分析员关注清单的新命中规则、进入关注区间、新公告 / 估值 / 价格变动等，
  见 opportunity_watch.py；首次建池只记基线、不整池群发）；
- 去重：同一只股票（市场 + 代码）30 天内同一规则只发一次；主人点过「不用了」
  （todo_feedback 取消了 / 仍生效的 preference_notes）不再发；关注更新事件按 7 天冷却、
  同股同规则 30 天去重，持久化在 opportunity_watch_events（按账号隔离）；每封最多 10 条，
  新机会优先、剩余位置给关注更新，超出留待下一轮；
- 未开启 / 预算未配置或超限 / 没有新机会也没有关注更新时安静不动作；
  第 4 批起由调度入口注入 `opportunity_pipeline.run_opportunity_pipeline` 作为 composer
  （L2 粗看 → L3 独立核查 → 估值员 → L4 成稿，模型输入不变命中缓存），新命中规则的关注
  更新同样走该流水线；模型失败 / 解析失败 / 预算耗尽都优雅降级并留痕；明确标注【测试】
  的验证邮件可单独通过 send_test_email / 主人接口发送；
- 预算闸门先算再调：单位是 Agent 燃料值/天（不是 token），由
  OPPORTUNITY_DAILY_FUEL_BUDGET 配置，默认 14285（200 档 Medium 100,000/月 ÷7 取整）；
  未配置（0）或超限一律降级为只出 L1 规则筛结果、不发机会邮件，降级原因同时写日志
  （logger.warning）与 opportunity_mail_runs 留痕，设置页可见状态。
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import mail_channel, opportunity_watch, range_usage
from stock_agent.config import Settings, get_settings
from stock_agent.daily_screen import MARKET_LABELS, RULE_BY_KEY, RULE_KEYS
from stock_agent.database import (
    DailyScreenHit,
    OpportunityMailItem,
    OpportunityMailRun,
    PreferenceNote,
    Security,
    TodoFeedback,
    bind_owner_scope,
    get_user_setting,
    owner_session,
    set_user_setting,
    utcnow,
)
from stock_agent.repository import ensure_security

logger = logging.getLogger(__name__)

ENABLED_KEY = "opportunity_mail_enabled"
DEDUP_DAYS = 30
MAX_ITEMS_PER_EMAIL = 10
RUN_RETENTION_DAYS = 30
RUN_LIST_LIMIT = 8
SCHEDULE_HOURS: tuple[int, ...] = (8, 17)
SCHEDULE_MINUTE = 0

DISCLAIMER = (
    "以上内容仅为个人研究记录与公开信息整理，不构成投资建议；"
    "不预测涨跌、不写目标价、不推荐买卖、不自动下单。"
)

PIPELINE_NOTE = (
    "每天 08:00、17:00（Asia/Shanghai）检查；第 4 批已接入模型流水线："
    "L2 粗看硬伤 → L3 独立核查 → 估值员 → L4 成稿发信；邮件分「新筛出的机会」与"
    "「关注中的股票更新」两个板块（每封合计 ≤10 条，新机会优先）；"
    "仅在开关开启、有内容且每日 Agent 燃料值预算允许时运行，模型输入不变时命中缓存不重复调用；"
    "模型失败 / 超时 / 解析失败会降级跳过或整封不发，并写入检查留痕（detail.pipeline）。"
)

RULE_KEY_FIELDS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "dividend": (
        ("pe_ttm", "PE(TTM)", "{:.2f}"),
        ("dividend_yield_pct", "股息率", "{:.2f}%"),
        ("price", "现价", "{:.2f}"),
    ),
    "dividend_buyback": (
        ("total_yield_pct", "股息+回购收益率", "{:.2f}%"),
        ("dividend_yield_pct", "股息率", "{:.2f}%"),
        ("buyback_yield_pct", "回购收益率", "{:.2f}%"),
    ),
    "undervalued": (
        ("pb", "PB", "{:.2f}"),
        ("pb_self", "自算 PB", "{:.2f}"),
        ("price", "现价", "{:.2f}"),
    ),
    "low_valuation": (
        ("pe_percentile_3y", "PE 三年分位", "{:.1f}%"),
        ("pe_ttm", "PE(TTM)", "{:.2f}"),
    ),
    "hk_cigar": (
        ("price", "现价", "{:.2f}"),
        ("market_cap", "总市值", "{:,.0f}"),
        ("mc_to_ncav", "市值/净净资产", "{:.2f}"),
    ),
}

RULE_BASIS: dict[str, str] = {
    "dividend": "0 < PE(TTM) < 15 且股息率 > 4%；亏损股不命中",
    "dividend_buyback": (
        "持续回购（近 12 个月有已实施回购，近 24 个月 ≥2 个已实施方案或当前实施中）"
        "且（股息率 + 回购收益率）> 5%"
    ),
    "undervalued": "PB < 1（港股兼看自算 PB）",
    "low_valuation": "PE 三年分位 ≤ 30",
    "hk_cigar": "港股烟蒂 4 套研究预置（严格净净资产 / 净现金>市值 / 宽口径深价值 / 风险观察）",
}

RULE_RISKS: dict[str, tuple[str, ...]] = {
    "dividend": ("高股息可能来自股价下跌或一次性分红，需核对盈利与分红可持续性",),
    "dividend_buyback": ("回购方案可能变更或未完成，股息与回购收益率均按历史 / 公告数据计算",),
    "undervalued": ("低 PB 可能是价值陷阱（资产质量、盈利下滑或行业周期），需核对净资产质量",),
    "low_valuation": ("历史 PE 分位低不代表便宜，可能反映盈利下修或行业景气下行",),
    "hk_cigar": ("烟蒂股可能存在流动性不足、公司治理与价值陷阱风险",),
}

COMMON_RISK = (
    "仅按公开行情 / 财报数据做规则筛选，数据可能缺失、延迟或口径变化，缺数据不按 0 计；"
    "结论未经独立核查"
)
HK_RISK = "港股股息率覆盖不全、无回购数据；港股 PB 可能采用自算口径"


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return utcnow()
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(stamp: datetime | None) -> str:
    if stamp is None:
        return ""
    return _aware(stamp).isoformat()


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _local_day(settings: Settings, now: datetime) -> str:
    return _aware(now).astimezone(ZoneInfo(settings.app_timezone)).date().isoformat()


def next_scheduled_run(settings: Settings, now: datetime) -> datetime:
    """下一次 08:00 / 17:00（应用时区）的运行时间。"""
    tz = ZoneInfo(settings.app_timezone)
    local = _aware(now).astimezone(tz)
    for hour in SCHEDULE_HOURS:
        candidate = local.replace(
            hour=hour, minute=SCHEDULE_MINUTE, second=0, microsecond=0
        )
        if candidate > local:
            return candidate
    return (local + timedelta(days=1)).replace(
        hour=SCHEDULE_HOURS[0], minute=SCHEDULE_MINUTE, second=0, microsecond=0
    )


def schedule_payload(settings: Settings, now: datetime) -> dict[str, Any]:
    stamp = _aware(now)
    local_next = next_scheduled_run(settings, stamp)
    return {
        "hours": list(SCHEDULE_HOURS),
        "minute": SCHEDULE_MINUTE,
        "timezone": settings.app_timezone,
        "label": f"每天 08:00、17:00（{settings.app_timezone}）",
        "next_run_at": local_next.isoformat(),
        "next_run_label": local_next.strftime("%Y-%m-%d %H:%M"),
    }


def _format_number(value: Any, template: str) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return template.format(number)


def format_key_numbers(rule: str, market: str, snapshot: dict[str, Any]) -> list[str]:
    """按规则从命中快照里挑关键数字；缺数据就跳过，不补 0。"""
    parts: list[str] = []
    for key, label, template in RULE_KEY_FIELDS.get(rule, ()):
        if key == "pb_self" and market != "HK":
            continue
        text = _format_number(snapshot.get(key), template)
        if text is not None:
            parts.append(f"{label} {text}")
    if rule == "hk_cigar":
        presets = snapshot.get("matched_presets")
        if isinstance(presets, list) and presets:
            parts.append("命中预置 " + "、".join(str(item) for item in presets))
    if not parts:
        return ["缺数据"]
    return parts


def build_basis(rule: str, scan_date: str, notes: list[Any] | None = None) -> str:
    rule_text = RULE_BASIS.get(rule, RULE_BY_KEY.get(rule, {}).get("label", rule))
    basis = (
        f"每日规则筛 L1（daily_screen_hits，扫描日 {scan_date or '未知'}，0 模型）；"
        f"规则：{rule_text}；数据来自公开行情与财报快照"
    )
    extra = [str(item) for item in (notes or []) if str(item).strip()]
    if extra:
        basis += "；命中标注：" + "、".join(extra[:6])
    return basis


def default_risks(rule: str, market: str, snapshot: dict[str, Any]) -> list[str]:
    risks = [COMMON_RISK, *RULE_RISKS.get(rule, ())]
    if market == "HK":
        risks.append(HK_RISK)
    missing: list[str] = []
    for key, label, _template in RULE_KEY_FIELDS.get(rule, ()):
        if key == "pb_self" and market != "HK":
            continue
        if snapshot.get(key) is None:
            missing.append(label)
    if missing:
        risks.append("本次命中缺少字段：" + "、".join(missing))
    return risks


def _lookup_security_id(db: Session, market: str, code: str) -> int | None:
    return db.scalar(
        select(Security.id).where(
            Security.market == (market or "").upper(),
            Security.code == str(code or ""),
        )
    )


def security_link(settings: Settings, security_id: int) -> str:
    base = (settings.app_base_url or "").rstrip("/")
    return f"{base}/security/{int(security_id)}"


def _discover_fallback_link(settings: Settings, market: str, rule: str) -> str:
    base = (settings.app_base_url or "").rstrip("/")
    return f"{base}/discover?mode=daily&market={market}&rule={rule}"


def _materialize_link(
    db: Session | None, item: dict[str, Any], settings: Settings
) -> str:
    """拿到个股页链接；没有 security_id 时按标的池补建（只为链接可用，不进自选）。"""
    existing = str(item.get("link") or "").strip()
    if existing:
        return existing
    security_id = item.get("security_id")
    if security_id is None and db is not None:
        try:
            security = ensure_security(
                db,
                market=str(item.get("market") or "A").upper(),
                code=str(item.get("code") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 建档失败只降级成筛选页链接
            logger.warning("机会邮件建档失败 %s %s：%s", item.get("market"), item.get("code"), exc)
            db.rollback()
            security = None
        if security is not None:
            security_id = security.id
            item["security_id"] = security_id
    if security_id is not None:
        link = security_link(settings, int(security_id))
        item["link"] = link
        return link
    link = _discover_fallback_link(
        settings, str(item.get("market") or "A"), str(item.get("rule") or "")
    )
    item["link"] = link
    return link


def _item_from_hit(db: Session, hit: DailyScreenHit, settings: Settings) -> dict[str, Any]:
    snapshot = _json_dict(hit.snapshot_json)
    notes = _json_list(hit.notes_json)
    meta = RULE_BY_KEY.get(hit.rule, {})
    security_id = _lookup_security_id(db, hit.market, hit.code)
    item: dict[str, Any] = {
        "market": (hit.market or "A").upper(),
        "code": str(hit.code or ""),
        "name": str(hit.name or hit.code or ""),
        "industry": str(hit.industry or ""),
        "rule": hit.rule,
        "rule_label": meta.get("label", hit.rule),
        "scan_date": hit.scan_date,
        "rank": int(hit.rank or 0),
        "snapshot": snapshot,
        "notes": notes,
        "key_numbers": format_key_numbers(hit.rule, hit.market, snapshot),
        "basis": build_basis(hit.rule, hit.scan_date, notes),
        "risks": default_risks(hit.rule, hit.market, snapshot),
        "security_id": security_id,
        "link": security_link(settings, security_id) if security_id else "",
    }
    return item


def is_enabled(db: Session) -> bool:
    row = get_user_setting(db, ENABLED_KEY)
    if row is None:
        return False
    return (row.value or "").strip().lower() in {"1", "true", "yes", "on"}


def set_enabled(db: Session, enabled: bool) -> bool:
    set_user_setting(db, ENABLED_KEY, "1" if enabled else "0")
    db.commit()
    return bool(enabled)


def dismissed_codes(db: Session) -> set[tuple[str, str]]:
    """主人点过「不用了」的标的（市场 + 代码）：

    - todo_feedback 里 active 且 action=dismissed 的记录（撤销会置 active=False）；
    - preference_notes 里仍 active 的记录（撤销 / 停用后不再拦截）。
    两条口径与现有待办 / 偏好体系一致，不改动它们。
    """
    codes: set[tuple[str, str]] = set()
    feedback_rows = db.scalars(
        select(TodoFeedback).where(
            TodoFeedback.active.is_(True),
            TodoFeedback.action == "dismissed",
        )
    ).all()
    for row in feedback_rows:
        if row.market and row.code:
            codes.add((str(row.market).upper(), str(row.code)))
    note_rows = db.scalars(
        select(PreferenceNote).where(PreferenceNote.active.is_(True))
    ).all()
    for row in note_rows:
        if row.market and row.code:
            codes.add((str(row.market).upper(), str(row.code)))
    return codes


def _recent_sent(db: Session, now: datetime) -> set[tuple[str, str, str]]:
    since = _aware(now) - timedelta(days=DEDUP_DAYS)
    rows = db.scalars(
        select(OpportunityMailItem).where(OpportunityMailItem.sent_at >= since)
    ).all()
    return {
        (str(row.market).upper(), str(row.code), str(row.rule))
        for row in rows
    }


def select_candidates(
    db: Session,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    limit: int = MAX_ITEMS_PER_EMAIL,
) -> dict[str, Any]:
    """挑出这一轮可以发/待核查的候选（不写库、不建档、不发信）。

    每条规则每个市场取最新一次扫描日；排序固定为规则顺序 → A/港股 → rank → code；
    先过滤「不用了」，再过滤 30 天内同股票同规则已发送，最后按每封上限截断。
    """
    settings = settings or get_settings()
    stamp = _aware(now)
    max_items = max(1, min(int(limit), MAX_ITEMS_PER_EMAIL))
    raw: list[tuple[int, int, DailyScreenHit]] = []
    scan_dates: dict[str, str] = {}
    for rule_index, rule in enumerate(RULE_KEYS):
        meta = RULE_BY_KEY.get(rule, {})
        for market_index, market in enumerate(("A", "HK")):
            if market not in (meta.get("markets") or ()):
                continue
            day = db.scalar(
                select(func.max(DailyScreenHit.scan_date)).where(
                    DailyScreenHit.rule == rule,
                    DailyScreenHit.market == market,
                )
            )
            if not day:
                continue
            scan_dates[f"{rule}:{market}"] = str(day)
            hits = db.scalars(
                select(DailyScreenHit)
                .where(
                    DailyScreenHit.rule == rule,
                    DailyScreenHit.market == market,
                    DailyScreenHit.scan_date == day,
                )
                .order_by(DailyScreenHit.rank, DailyScreenHit.code)
            ).all()
            for hit in hits:
                raw.append((rule_index, market_index, hit))

    dismissed = dismissed_codes(db)
    recent_sent = _recent_sent(db, stamp)
    skipped_dismissed = 0
    skipped_dedup = 0
    eligible: list[DailyScreenHit] = []
    for _rule_index, _market_index, hit in raw:
        market = str(hit.market or "A").upper()
        code = str(hit.code or "")
        if (market, code) in dismissed:
            skipped_dismissed += 1
            continue
        if (market, code, str(hit.rule)) in recent_sent:
            skipped_dedup += 1
            continue
        eligible.append(hit)

    selected = eligible[:max_items]
    items = [_item_from_hit(db, hit, settings) for hit in selected]
    return {
        "items": items,
        "total_hits": len(raw),
        "eligible": len(eligible),
        "remaining": max(0, len(eligible) - len(items)),
        "skipped_dedup": skipped_dedup,
        "skipped_dismissed": skipped_dismissed,
        "scan_dates": scan_dates,
    }


def _normalize_list(value: Any, fallback: list[str]) -> list[str]:
    if isinstance(value, list):
        items = [str(item).strip() for item in value if str(item).strip()]
        if items:
            return items
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return list(fallback)


def _item_block(item: dict[str, Any], settings: Settings, day: str) -> str:
    market = str(item.get("market") or "A").upper()
    code = str(item.get("code") or "")
    name = str(item.get("name") or code or "未命名")
    rule = str(item.get("rule") or "")
    label = str(
        item.get("rule_label") or RULE_BY_KEY.get(rule, {}).get("label") or rule or "规则筛"
    )
    snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), dict) else {}
    key_numbers = item.get("key_numbers")
    if not key_numbers:
        key_numbers = format_key_numbers(rule, market, snapshot)
    if isinstance(key_numbers, list):
        numbers_text = "；".join(str(value) for value in key_numbers if str(value).strip())
    else:
        numbers_text = str(key_numbers)
    basis = str(item.get("basis") or "").strip()
    if not basis:
        basis = build_basis(rule, str(item.get("scan_date") or day), item.get("notes"))
    risks = _normalize_list(
        item.get("risks"),
        default_risks(rule, market, snapshot),
    )
    link = str(item.get("link") or "").strip()
    if not link:
        link = _discover_fallback_link(settings, market, rule)
    market_label = MARKET_LABELS.get(market, market)
    verification = str(item.get("verification") or "").strip()
    valuation = str(item.get("valuation") or "").strip()
    if str(item.get("section") or "") == "watch":
        sources = _normalize_list(item.get("watch_sources"), ["关注池"])
        update_label = str(
            item.get("watch_update_label") or item.get("rule_label") or "关注股票更新"
        )
        reasons = _normalize_list(item.get("watch_reasons"), [update_label])
        lines = [
            f"【标的】{name}（{code} · {market_label}）",
            f"【关注来源】{'、'.join(sources)}",
            f"【更新类型】{update_label}",
            f"【关注更新原因】{'；'.join(reasons)}",
            f"【关键数字】{numbers_text or '缺数据'}",
            f"【依据出处】{basis}",
        ]
        if verification:
            lines.append(f"【独立核查】{verification}")
        if valuation:
            lines.append(f"【估值参考】{valuation}")
        lines.extend(
            [
                f"【已知风险】{'；'.join(risks)}",
                f"【系统链接】{link}",
            ]
        )
        return "\n".join(lines)
    lines = [
        f"【标的】{name}（{code} · {market_label}）",
        f"【命中类别】{label}",
        f"【关键数字】{numbers_text or '缺数据'}",
        f"【依据出处】{basis}",
    ]
    if verification:
        lines.append(f"【独立核查】{verification}")
    if valuation:
        lines.append(f"【估值参考】{valuation}")
    lines.extend(
        [
            f"【已知风险】{'；'.join(risks)}",
            f"【系统链接】{link}",
        ]
    )
    return "\n".join(lines)


def compose_opportunity_email(
    items: list[dict[str, Any]],
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    test: bool = False,
    db: Session | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """把条目渲染成邮件（主题 / 正文 / 规范化后的条目）。

    正文固定包含：标的、命中类别和关键数字、依据出处、已知风险、系统链接（个股页）
    与固定声明「不构成投资建议」。测试邮件主题和正文都明确标注【测试】。
    """
    settings = settings or get_settings()
    stamp = _aware(now)
    day = _local_day(settings, stamp)
    normalized: list[dict[str, Any]] = []
    for raw in items[:MAX_ITEMS_PER_EMAIL]:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item["market"] = str(item.get("market") or "A").upper()
        item["code"] = str(item.get("code") or "").strip()
        item["name"] = str(item.get("name") or item["code"] or "未命名").strip()
        item["rule"] = str(item.get("rule") or "").strip()
        item.setdefault("scan_date", day)
        item["link"] = _materialize_link(db, item, settings)
        normalized.append(item)
    if not normalized:
        return "", "", []
    opportunity_items = [
        item for item in normalized if str(item.get("section") or "") != "watch"
    ]
    watch_items = [
        item for item in normalized if str(item.get("section") or "") == "watch"
    ]
    if test:
        subject = f"【测试】stock-person-agent 机会邮件通道验证（{day}）"
        header = (
            "【测试】本邮件仅用于验证机会邮件通道，不是真实机会提示，"
            "未经过第 4 批核查流程。\n"
        )
    else:
        subject = f"机会邮件：{len(normalized)} 条（{day}）"
        header = (
            f"机会邮件（{day}）共 {len(normalized)} 条"
            f"（新筛出的机会 {len(opportunity_items)} 条 · "
            f"关注中的股票更新 {len(watch_items)} 条）。\n"
        )
    blocks = [f"一、新筛出的机会（{len(opportunity_items)} 条）"]
    if opportunity_items:
        blocks.extend(_item_block(item, settings, day) for item in opportunity_items)
    else:
        blocks.append("本轮无新筛出的机会。")
    blocks.append(f"二、关注中的股票更新（{len(watch_items)} 条）")
    if watch_items:
        blocks.extend(_item_block(item, settings, day) for item in watch_items)
    else:
        blocks.append("本轮无关注股票更新。")
    body = header + "\n" + "\n\n".join(blocks) + f"\n\n声明：{DISCLAIMER}\n"
    return subject, body, normalized


def _run_json(row: OpportunityMailRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "status": row.status or "",
        "reason": row.reason or "",
        "candidate_count": int(row.candidate_count or 0),
        "sent_count": int(row.sent_count or 0),
        "skipped_dedup": int(row.skipped_dedup or 0),
        "skipped_dismissed": int(row.skipped_dismissed or 0),
        "fuel_budget": int(row.fuel_budget or 0),
        "fuel_used": int(row.fuel_used or 0),
        "budget_day": row.budget_day or "",
        "ran_at": _iso(row.ran_at),
        "detail": _json_dict(row.detail_json),
    }


def _prune_runs(db: Session, now: datetime) -> None:
    cutoff = _aware(now) - timedelta(days=RUN_RETENTION_DAYS)
    old = db.scalars(
        select(OpportunityMailRun).where(OpportunityMailRun.ran_at < cutoff)
    ).all()
    if not old:
        return
    for row in old:
        db.delete(row)
    db.commit()


def _record_run(
    db: Session,
    *,
    status: str,
    reason: str = "",
    candidate_count: int = 0,
    sent_count: int = 0,
    skipped_dedup: int = 0,
    skipped_dismissed: int = 0,
    budget: dict[str, Any] | None = None,
    now: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> OpportunityMailRun:
    stamp = _aware(now)
    row = OpportunityMailRun(
        ran_at=stamp,
        status=status,
        reason=(reason or "")[:2000],
        candidate_count=int(candidate_count),
        sent_count=int(sent_count),
        skipped_dedup=int(skipped_dedup),
        skipped_dismissed=int(skipped_dismissed),
        fuel_budget=int((budget or {}).get("daily_fuel_budget", 0) or 0),
        fuel_used=int((budget or {}).get("used_fuel", 0) or 0),
        budget_day=str((budget or {}).get("day", "") or ""),
        detail_json=json.dumps(detail or {}, ensure_ascii=False),
        created_at=stamp,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    try:
        _prune_runs(db, stamp)
    except Exception:  # noqa: BLE001 - 清理旧留痕失败不影响本轮结果
        db.rollback()
        logger.warning("清理机会检查旧留痕失败", exc_info=True)
    return row


def _extract_result(result: Any) -> tuple[bool, str, str]:
    if isinstance(result, mail_channel.MailResult):
        return result.ok, result.detail, result.receipt
    if hasattr(result, "ok"):
        return (
            bool(result.ok),
            str(getattr(result, "detail", "") or ""),
            str(getattr(result, "receipt", "") or ""),
        )
    ok = bool(result)
    return ok, "邮件已发送" if ok else "发信失败", ""


def _default_sender(
    settings: Settings,
) -> Callable[[str, str], mail_channel.MailResult]:
    def send(subject: str, body: str) -> mail_channel.MailResult:
        return mail_channel.send_mail(
            mail_channel.load_smtp_config(settings), subject, body
        )

    return send


def _parse_composer_result(
    raw: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None, str]:
    pipeline_report: dict[str, Any] = {}
    degraded: dict[str, Any] | None = None
    pipeline_reason = ""
    if isinstance(raw, dict):
        report_value = raw.get("report")
        pipeline_report = report_value if isinstance(report_value, dict) else {}
        degraded_value = raw.get("degraded")
        degraded = degraded_value if isinstance(degraded_value, dict) else None
        pipeline_reason = str(raw.get("reason") or "")
        raw_items = raw.get("items") or []
    else:
        raw_items = raw or []
    composed = [item for item in raw_items if isinstance(item, dict)]
    composed = composed[:MAX_ITEMS_PER_EMAIL]
    return composed, pipeline_report, degraded, pipeline_reason


def _watch_rule_item(
    db: Session, trigger: dict[str, Any], settings: Settings
) -> dict[str, Any]:
    member = trigger["member"]
    hit = trigger["hit"]
    item = _item_from_hit(db, hit, settings)
    event_key = str(trigger.get("event_key") or f"rule:{trigger.get('rule')}")
    reason = str(trigger.get("reason") or f"新命中{item.get('rule_label')}")
    item.update(
        {
            "section": "watch",
            "watch_sources": list(member.get("sources") or ["关注池"]),
            "watch_reasons": [reason],
            "watch_update_label": "新命中规则",
            "watch_event_keys": [event_key],
            "watch_event_types": ["rule_hit"],
            "watch_events": [
                {
                    "event_key": event_key,
                    "event_type": "rule_hit",
                    "reason": reason,
                }
            ],
            "watch_detail": {
                event_key: {
                    "rule": trigger.get("rule"),
                    "scan_date": str(getattr(hit, "scan_date", "") or ""),
                }
            },
        }
    )
    return item


def _watch_deterministic_item(
    update: dict[str, Any], settings: Settings, now: datetime
) -> dict[str, Any]:
    member = update["member"]
    day = _local_day(settings, now)
    return {
        "market": str(member.get("market") or "A").upper(),
        "code": str(member.get("code") or ""),
        "name": str(member.get("name") or member.get("code") or ""),
        "industry": str(member.get("industry") or ""),
        "rule": str(update.get("rule") or "watch_change"),
        "rule_label": str(update.get("rule_label") or "关注股票新变化"),
        "scan_date": day,
        "key_numbers": list(update.get("key_numbers") or []),
        "basis": str(update.get("basis") or ""),
        "risks": list(update.get("risks") or []),
        "security_id": member.get("security_id"),
        "link": "",
        "section": "watch",
        "watch_sources": list(member.get("sources") or ["关注池"]),
        "watch_reasons": list(update.get("reasons") or []),
        "watch_update_label": str(update.get("rule_label") or "关注股票新变化"),
        "watch_event_keys": list(update.get("event_keys") or []),
        "watch_event_types": list(update.get("event_types") or []),
        "watch_events": list(update.get("events") or []),
        "watch_detail": dict(update.get("detail") or {}),
    }


def run_opportunity_check(
    db: Session | None = None,
    settings: Settings | None = None,
    *,
    composer: Callable[[Session, list[dict[str, Any]], Settings, datetime], list[dict[str, Any]]]
    | None = None,
    sender: Callable[[str, str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """每天 08:00 / 17:00 机会检查：新机会优先 + 关注股票更新，合计每封 ≤10 条。

    顺序固定：开关（关 → 安静返回）→ 新机会候选 + 关注池触发评估（都为空 → 安静返回并
    更新基线）→ 每日 Agent 燃料值预算闸门（未配置 / 超限 → 降级留痕、不调模型不发信）→
    新机会先走模型流水线（第 4 批 composer；为空 → 只收集候选并留痕）→ 剩余位置给关注
    股票更新（新命中规则同样走 composer；区间 / 公告 / 估值价格变动 / 新增关注为 0 模型
    规则触发）→ 成稿发信（两板块、≤10 条、声明）→ 发送成功后写已发条目 + 关注事件 +
    基线（失败 / 降级不推进状态，下一轮可续发）。
    """
    settings = settings or get_settings()
    stamp = _aware(now)
    owns_session = db is None
    if db is None:
        db = owner_session()
    else:
        bind_owner_scope(db)
    try:
        if not is_enabled(db):
            return {
                "status": "disabled",
                "sent": 0,
                "reason": "机会邮件开关未开启（默认关闭），不检查、不发信",
            }

        selection = select_candidates(db, settings=settings, now=stamp)
        opportunity_candidates = selection["items"]
        recent_sent = _recent_sent(db, stamp)
        dismissed = dismissed_codes(db)
        watch_eval = opportunity_watch.evaluate_watch_pool(
            db,
            settings,
            now=stamp,
            recent_sent=recent_sent,
            dismissed=dismissed,
        )
        rule_triggers = list(watch_eval.get("rule_triggers") or [])
        watch_updates = list(watch_eval.get("updates") or [])
        total_considered = (
            len(opportunity_candidates) + len(rule_triggers) + len(watch_updates)
        )
        if not opportunity_candidates and not rule_triggers and not watch_updates:
            try:
                opportunity_watch.update_baselines(db, watch_eval, set(), now=stamp)
            except Exception:  # noqa: BLE001 - 基线更新失败不改变安静返回
                db.rollback()
                logger.warning("更新关注股票基线失败", exc_info=True)
            return {
                "status": "no_hits",
                "sent": 0,
                "reason": "没有新的机会命中或关注股票更新（去重 / 不用了过滤后为空）",
                "skipped_dedup": selection["skipped_dedup"],
                "skipped_dismissed": selection["skipped_dismissed"],
            }

        decision = range_usage.check_budget(
            db, settings, estimated_fuel=0, now=stamp
        )
        if not decision.allowed:
            reason = decision.reason
            logger.warning("机会邮件降级：%s", reason)
            status = (
                "degraded_budget_unconfigured"
                if decision.status == "unconfigured"
                else "degraded_budget_exceeded"
            )
            _record_run(
                db,
                status=status,
                reason=reason,
                candidate_count=total_considered,
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=decision.as_dict(),
                now=stamp,
            )
            return {
                "status": status,
                "sent": 0,
                "reason": reason,
                "budget": decision.as_dict(),
            }

        if composer is None and (opportunity_candidates or rule_triggers):
            reason = "第 4 批模型流水线尚未接入：已收集候选，不发送未经核查的选股结论邮件"
            logger.info("机会检查：%s（候选 %s 条）", reason, total_considered)
            _record_run(
                db,
                status="awaiting_pipeline",
                reason=reason,
                candidate_count=total_considered,
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=decision.as_dict(),
                now=stamp,
                detail={
                    "eligible": selection["eligible"],
                    "remaining": selection["remaining"],
                    "scan_dates": selection["scan_dates"],
                    "watch": {
                        "rule_candidates": len(rule_triggers),
                        "update_candidates": len(watch_updates),
                    },
                },
            )
            return {
                "status": "awaiting_pipeline",
                "sent": 0,
                "candidates": total_considered,
                "remaining": selection["remaining"],
                "reason": reason,
            }

        opportunity_composed: list[dict[str, Any]] = []
        pipeline_report: dict[str, Any] = {}
        pipeline_reason = ""
        if composer is not None and opportunity_candidates:
            raw_composed = composer(db, opportunity_candidates, settings, stamp)
            opportunity_composed, pipeline_report, degraded, pipeline_reason = (
                _parse_composer_result(raw_composed)
            )
            pipeline_detail: dict[str, Any] = (
                {"pipeline": pipeline_report} if pipeline_report else {}
            )
            if degraded:
                status = (
                    "degraded_budget_unconfigured"
                    if str(degraded.get("status") or "") == "unconfigured"
                    else "degraded_budget_exceeded"
                )
                reason = str(
                    degraded.get("reason")
                    or pipeline_reason
                    or "每日 Agent 燃料值预算不足，已降级"
                )
                logger.warning("机会邮件降级（流水线内）：%s", reason)
                _record_run(
                    db,
                    status=status,
                    reason=reason,
                    candidate_count=len(opportunity_candidates),
                    skipped_dedup=selection["skipped_dedup"],
                    skipped_dismissed=selection["skipped_dismissed"],
                    budget=degraded,
                    now=stamp,
                    detail=pipeline_detail,
                )
                return {
                    "status": status,
                    "sent": 0,
                    "reason": reason,
                    "budget": degraded,
                    "pipeline": pipeline_report,
                }
            if not opportunity_composed and pipeline_report.get("status") == "failed":
                reason = (
                    pipeline_reason
                    or pipeline_report.get("reason")
                    or "模型流水线失败，已降级不发信"
                )
                logger.warning("机会邮件降级：%s", reason)
                _record_run(
                    db,
                    status="degraded_pipeline_failed",
                    reason=reason,
                    candidate_count=len(opportunity_candidates),
                    skipped_dedup=selection["skipped_dedup"],
                    skipped_dismissed=selection["skipped_dismissed"],
                    budget=decision.as_dict(),
                    now=stamp,
                    detail=pipeline_detail,
                )
                return {
                    "status": "degraded_pipeline_failed",
                    "sent": 0,
                    "reason": reason,
                    "pipeline": pipeline_report,
                }

        watch_pipeline_report: dict[str, Any] = {}
        watch_pipeline_reason = ""
        selected_triggers: list[dict[str, Any]] = []
        watch_rule_composed: list[dict[str, Any]] = []
        used_stock_keys = {
            (str(item.get("market") or "A").upper(), str(item.get("code") or ""))
            for item in opportunity_composed
        }
        remaining = MAX_ITEMS_PER_EMAIL - len(opportunity_composed)
        opportunity_item_keys = {
            (
                str(item.get("market") or "A").upper(),
                str(item.get("code") or ""),
                str(item.get("rule") or ""),
            )
            for item in opportunity_candidates
        }
        if remaining > 0 and rule_triggers:
            eligible_triggers = [
                trigger
                for trigger in rule_triggers
                if (
                    trigger["member"]["market"],
                    trigger["member"]["code"],
                    trigger.get("rule") or "",
                )
                not in opportunity_item_keys
                and (
                    trigger["member"]["market"],
                    trigger["member"]["code"],
                )
                not in used_stock_keys
            ]
            selected_triggers = eligible_triggers[:remaining]
            if composer is not None and selected_triggers:
                rule_items = [
                    _watch_rule_item(db, trigger, settings)
                    for trigger in selected_triggers
                ]
                raw_watch = composer(db, rule_items, settings, stamp)
                (
                    watch_rule_composed,
                    watch_pipeline_report,
                    watch_degraded,
                    watch_pipeline_reason,
                ) = _parse_composer_result(raw_watch)
                watch_rule_composed = watch_rule_composed[:remaining]
                if watch_degraded:
                    status = (
                        "degraded_budget_unconfigured"
                        if str(watch_degraded.get("status") or "") == "unconfigured"
                        else "degraded_budget_exceeded"
                    )
                    reason = str(
                        watch_degraded.get("reason")
                        or watch_pipeline_reason
                        or "每日 Agent 燃料值预算不足，已降级"
                    )
                    logger.warning("机会邮件降级（关注更新流水线）：%s", reason)
                    degrade_detail: dict[str, Any] = {}
                    if pipeline_report:
                        degrade_detail["pipeline"] = pipeline_report
                    degrade_detail["watch_pipeline"] = watch_pipeline_report
                    _record_run(
                        db,
                        status=status,
                        reason=reason,
                        candidate_count=total_considered,
                        skipped_dedup=selection["skipped_dedup"],
                        skipped_dismissed=selection["skipped_dismissed"],
                        budget=watch_degraded,
                        now=stamp,
                        detail=degrade_detail,
                    )
                    return {
                        "status": status,
                        "sent": 0,
                        "reason": reason,
                        "budget": watch_degraded,
                        "pipeline": pipeline_report,
                        "watch_pipeline": watch_pipeline_report,
                    }
                if watch_pipeline_report.get("status") == "failed":
                    logger.warning(
                        "机会邮件关注股票规则核查失败：%s",
                        watch_pipeline_reason
                        or watch_pipeline_report.get("reason")
                        or "流水线失败",
                    )
        for item in watch_rule_composed:
            used_stock_keys.add(
                (str(item.get("market") or "A").upper(), str(item.get("code") or ""))
            )

        deterministic_items: list[dict[str, Any]] = []
        remaining = (
            MAX_ITEMS_PER_EMAIL - len(opportunity_composed) - len(watch_rule_composed)
        )
        for update in watch_updates:
            if remaining <= 0:
                break
            member = update["member"]
            key = (
                str(member.get("market") or "A").upper(),
                str(member.get("code") or ""),
            )
            if key in used_stock_keys:
                continue
            deterministic_items.append(
                _watch_deterministic_item(update, settings, stamp)
            )
            used_stock_keys.add(key)
            remaining -= 1

        combined_watch = watch_rule_composed + deterministic_items
        composed = (opportunity_composed + combined_watch)[:MAX_ITEMS_PER_EMAIL]
        watch_section_detail = {
            "baseline_mode": bool(watch_eval.get("baseline_mode")),
            "rule_candidates": len(rule_triggers),
            "rule_selected": len(selected_triggers),
            "rule_composed": len(watch_rule_composed),
            "update_candidates": len(watch_updates),
            "updates_composed": len(deterministic_items),
            "suppressed": int(watch_eval.get("suppressed") or 0),
        }
        pipeline_detail = {}
        if pipeline_report:
            pipeline_detail["pipeline"] = pipeline_report
        if watch_pipeline_report:
            pipeline_detail["watch_pipeline"] = watch_pipeline_report
        pipeline_detail["watch"] = watch_section_detail

        if not composed:
            watch_failed = watch_pipeline_report.get("status") == "failed"
            if pipeline_report.get("status") == "failed" or watch_failed:
                status = "degraded_pipeline_failed"
                reason = (
                    pipeline_reason
                    or watch_pipeline_reason
                    or pipeline_report.get("reason")
                    or watch_pipeline_report.get("reason")
                    or "模型流水线失败，已降级不发信"
                )
                logger.warning("机会邮件降级：%s", reason)
            else:
                status = "no_opportunity"
                reason = pipeline_reason or "候选经核查后没有可发送条目"
            try:
                opportunity_watch.update_baselines(db, watch_eval, set(), now=stamp)
            except Exception:  # noqa: BLE001 - 基线失败不掩盖本轮结果
                db.rollback()
                logger.warning("更新关注股票基线失败", exc_info=True)
            _record_run(
                db,
                status=status,
                reason=reason,
                candidate_count=total_considered,
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=decision.as_dict(),
                now=stamp,
                detail=pipeline_detail,
            )
            return {
                "status": status,
                "sent": 0,
                "reason": reason,
                "pipeline": pipeline_report,
            }

        # 成稿 / 核查阶段可能已经消耗预算：发信前再算一次，超限就不发
        post = range_usage.check_budget(db, settings, estimated_fuel=0, now=stamp)
        if not post.allowed:
            reason = post.reason
            logger.warning("机会邮件降级（成稿后复核）：%s", reason)
            status = (
                "degraded_budget_unconfigured"
                if post.status == "unconfigured"
                else "degraded_budget_exceeded"
            )
            _record_run(
                db,
                status=status,
                reason=reason,
                candidate_count=len(composed),
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=post.as_dict(),
                now=stamp,
                detail=pipeline_detail,
            )
            return {
                "status": status,
                "sent": 0,
                "reason": reason,
                "budget": post.as_dict(),
                "pipeline": pipeline_report,
            }

        subject, body, rendered = compose_opportunity_email(
            composed, settings=settings, now=stamp, db=db
        )
        if not rendered:
            return {"status": "no_opportunity", "sent": 0, "reason": "没有可渲染的条目"}

        mail_sender = sender or _default_sender(settings)
        mail_result = mail_sender(subject, body)
        ok, detail, receipt = _extract_result(mail_result)
        if not ok:
            reason = f"邮件发送失败：{detail or '未知错误'}"
            logger.warning("机会邮件发送失败：%s", detail or reason)
            failed_detail: dict[str, Any] = {"subject": subject}
            failed_detail.update(pipeline_detail)
            _record_run(
                db,
                status="failed",
                reason=reason,
                candidate_count=len(rendered),
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=post.as_dict(),
                now=stamp,
                detail=failed_detail,
            )
            return {
                "status": "failed",
                "sent": 0,
                "reason": reason,
                "budget": post.as_dict(),
                "pipeline": pipeline_report,
            }

        for item in rendered:
            db.add(
                OpportunityMailItem(
                    market=str(item.get("market") or "A").upper(),
                    code=str(item.get("code") or ""),
                    name=str(item.get("name") or ""),
                    rule=str(item.get("rule") or ""),
                    scan_date=str(item.get("scan_date") or ""),
                    email_subject=subject[:300],
                    sent_at=stamp,
                )
            )
        sent_watch_items = [
            item for item in rendered if str(item.get("section") or "") == "watch"
        ]
        watch_sent = len(sent_watch_items)
        opportunity_sent = len(rendered) - watch_sent
        if sent_watch_items:
            opportunity_watch.notify_events(
                db, sent_watch_items, now=stamp, subject=subject
            )
        sent_event_keys = {
            str(key)
            for item in sent_watch_items
            for key in (item.get("watch_event_keys") or [])
        }
        opportunity_watch.update_baselines(
            db, watch_eval, sent_event_keys, now=stamp, commit=False
        )
        db.commit()
        watch_section_detail.update(
            {
                "rule_sent": sum(
                    1
                    for item in sent_watch_items
                    if "rule_hit" in (item.get("watch_event_types") or [])
                ),
                "updates_sent": sum(
                    1
                    for item in sent_watch_items
                    if "rule_hit" not in (item.get("watch_event_types") or [])
                ),
                "sent": watch_sent,
            }
        )
        sent_detail: dict[str, Any] = {
            "subject": subject,
            "receipt": receipt,
            "opportunity_sent": opportunity_sent,
            "watch_sent": watch_sent,
            "items": [
                {
                    "market": item.get("market"),
                    "code": item.get("code"),
                    "rule": item.get("rule"),
                    "section": str(item.get("section") or "opportunity"),
                }
                for item in rendered
            ],
            "watch": watch_section_detail,
        }
        if pipeline_report:
            sent_detail["pipeline"] = pipeline_report
        if watch_pipeline_report:
            sent_detail["watch_pipeline"] = watch_pipeline_report
        _record_run(
            db,
            status="sent",
            reason=(
                f"已发送 {len(rendered)} 条"
                f"（新机会 {opportunity_sent} · 关注更新 {watch_sent}）"
            ),
            candidate_count=len(rendered),
            sent_count=len(rendered),
            skipped_dedup=selection["skipped_dedup"],
            skipped_dismissed=selection["skipped_dismissed"],
            budget=post.as_dict(),
            now=stamp,
            detail=sent_detail,
        )
        return {
            "status": "sent",
            "sent": len(rendered),
            "opportunity_sent": opportunity_sent,
            "watch_sent": watch_sent,
            "subject": subject,
            "receipt": receipt,
            "budget": post.as_dict(),
            "pipeline": pipeline_report,
        }
    except Exception as exc:  # noqa: BLE001 - 定时任务失败只记录，下一轮再试
        logger.exception("机会检查失败")
        try:
            db.rollback()
            _record_run(
                db,
                status="failed",
                reason=f"机会检查失败：{str(exc)[:300]}",
                now=stamp,
            )
        except Exception:  # noqa: BLE001 - 留痕失败不掩盖原始错误
            db.rollback()
        return {"status": "failed", "sent": 0, "reason": str(exc)[:300]}
    finally:
        if owns_session:
            db.close()


def send_test_email(
    db: Session | None = None,
    settings: Settings | None = None,
    *,
    sender: Callable[[str, str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """发一封明确标注【测试】的机会邮件通道验证邮件（仅主人调用）。

    不要求开关开启、不占预算、不写 opportunity_mail_items（不污染 30 天去重）。
    """
    settings = settings or get_settings()
    stamp = _aware(now)
    owns_session = db is None
    if db is None:
        db = owner_session()
    else:
        bind_owner_scope(db)
    try:
        selection = select_candidates(db, settings=settings, now=stamp, limit=1)
        if selection["items"]:
            item = dict(selection["items"][0])
        else:
            security = db.scalar(select(Security).order_by(Security.id))
            day = _local_day(settings, stamp)
            item = {
                "market": security.market if security else "A",
                "code": security.code if security else "600519",
                "name": security.name if security else "示例标的",
                "rule": "dividend",
                "rule_label": "红利·条件一（模板示例）",
                "scan_date": day,
                "key_numbers": ["示例数字：仅用于通道验证"],
                "basis": "机会邮件模板验证（示例，不是真实规则命中）",
                "risks": ["测试邮件，不构成任何研究结论"],
                "security_id": security.id if security else None,
                "link": "",
            }
        subject, body, _rendered = compose_opportunity_email(
            [item], settings=settings, now=stamp, test=True, db=db
        )
        mail_sender = sender or _default_sender(settings)
        mail_result = mail_sender(subject, body)
        ok, detail, receipt = _extract_result(mail_result)
        channel = mail_channel.configured_status(settings)
        budget = range_usage.budget_status(db, settings, now=stamp)
        try:
            _record_run(
                db,
                status="test_sent" if ok else "test_failed",
                reason=(
                    "测试邮件（明确标注【测试】，不占机会邮件去重与预算）"
                    if ok
                    else f"测试邮件发送失败：{detail or '未知错误'}"
                ),
                budget=budget,
                now=stamp,
                detail={
                    "subject": subject,
                    "receipt": receipt,
                    "to_masked": channel.get("to_masked", ""),
                },
            )
        except Exception:  # noqa: BLE001 - 留痕失败不掩盖发送结果
            db.rollback()
            logger.warning("记录测试邮件留痕失败", exc_info=True)
        return {
            "ok": ok,
            "detail": detail or ("测试邮件已提交 SMTP" if ok else "测试邮件发送失败"),
            "receipt": receipt,
            "subject": subject,
            "to_masked": channel.get("to_masked", ""),
        }
    finally:
        if owns_session:
            db.close()


def status_payload(
    db: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """设置页「机会邮件」状态：开关、调度、关注池、通道（脱敏）、预算、最近检查 / 留痕。"""
    settings = settings or get_settings()
    stamp = _aware(now)
    runs = db.scalars(
        select(OpportunityMailRun)
        .order_by(OpportunityMailRun.ran_at.desc(), OpportunityMailRun.id.desc())
        .limit(RUN_LIST_LIMIT)
    ).all()
    run_list = [_run_json(row) for row in runs]
    from stock_agent import opportunity_pipeline

    pipeline_info = opportunity_pipeline.pipeline_status(db, settings, now=stamp)
    return {
        "enabled": is_enabled(db),
        "default_enabled": False,
        "switch_key": ENABLED_KEY,
        "schedule": schedule_payload(settings, stamp),
        "watch": opportunity_watch.status(db, settings, now=stamp),
        "mail_channel": mail_channel.configured_status(settings),
        "budget": range_usage.budget_status(db, settings, now=stamp),
        "pipeline_ready": True,
        "pipeline_note": PIPELINE_NOTE,
        "pipeline": pipeline_info,
        "max_items_per_email": MAX_ITEMS_PER_EMAIL,
        "dedup_days": DEDUP_DAYS,
        "disclaimer": DISCLAIMER,
        "last_run": run_list[0] if run_list else None,
        "runs": run_list,
    }


def run_scheduled_opportunity_mail(
    settings: Settings | None = None,
) -> dict[str, Any]:
    """调度器每天 08:00 / 17:00 的入口；失败只记日志，不影响其它定时任务。"""
    settings = settings or get_settings()
    db = owner_session()
    try:
        from stock_agent import opportunity_pipeline

        return run_opportunity_check(
            db, settings, composer=opportunity_pipeline.run_opportunity_pipeline
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("每天 08:00 / 17:00 机会检查失败")
        return {"status": "failed", "sent": 0, "reason": str(exc)[:300]}
    finally:
        db.close()
