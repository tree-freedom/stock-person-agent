"""机会邮件（第 3 批底座 + 第 4 批模型流水线与缓存）：通道、开关、去重、模板、每小时检查。

范围（第 3 批底座 + 第 4 批通过 composer 接入 `opportunity_pipeline.py`）：
- 复用 alert-mail 的 QQ SMTP 配置发信（mail_channel.py），不另起服务、不用 host cron；
- 设置页「机会邮件」开关持久化在 user_settings（默认关闭 = 最安全档，未开启不发信）；
- 去重：同一只股票（市场 + 代码）30 天内同一规则只发一次；主人点过「不用了」
  （todo_feedback 取消了 / 仍生效的 preference_notes）不再发；每封邮件最多 10 条；
- 每小时整点后的 :25 做一次机会检查：未开启 / 预算未配置或超限 / 无新命中时安静不动作；
  第 4 批起由调度入口注入 `opportunity_pipeline.run_opportunity_pipeline` 作为 composer
  （L2 粗看 → L3 独立核查 → 估值员 → L4 成稿，模型输入不变命中缓存），模型失败 /
  解析失败 / 预算耗尽都优雅降级并留痕；明确标注【测试】的验证邮件可单独通过
  send_test_email / 主人接口发送；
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

from stock_agent import mail_channel, range_usage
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

DISCLAIMER = (
    "以上内容仅为个人研究记录与公开信息整理，不构成投资建议；"
    "不预测涨跌、不写目标价、不推荐买卖、不自动下单。"
)

PIPELINE_NOTE = (
    "第 4 批已接入模型流水线：L2 粗看硬伤 → L3 独立核查 → 估值员 → L4 成稿发信；"
    "仅在开关开启、有候选且每日 Agent 燃料值预算允许时运行，模型输入不变时命中缓存不重复调用；"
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
    for raw in items:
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
    if test:
        subject = f"【测试】stock-person-agent 机会邮件通道验证（{day}）"
        header = (
            "【测试】本邮件仅用于验证机会邮件通道，不是真实机会提示，"
            "未经过第 4 批核查流程。\n"
        )
    else:
        subject = f"机会邮件：{len(normalized)} 条（{day}）"
        header = f"机会邮件（{day}）共 {len(normalized)} 条。\n"
    blocks = [_item_block(item, settings, day) for item in normalized]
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


def run_opportunity_check(
    db: Session | None = None,
    settings: Settings | None = None,
    *,
    composer: Callable[[Session, list[dict[str, Any]], Settings, datetime], list[dict[str, Any]]]
    | None = None,
    sender: Callable[[str, str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """每小时机会检查骨架（第 3 批可运行但不发未经核查的结论邮件）。

    顺序固定：开关（关 → 安静返回）→ 取候选（去重 / 不用了 / 每封 ≤10；
    没有新命中 → 安静返回）→ 每日 Agent 燃料值预算闸门（未配置 / 超限 → 降级留痕、
    不调模型不发信）→
    模型流水线（第 4 批通过 composer 注入；本批为空 → 只收集候选并留痕，不发信）→
    成稿发信（明确标注【测试】的验证邮件走 send_test_email 单独入口）。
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

        # 先看有没有新命中：没有就安静返回，连预算降级留痕也不写。
        selection = select_candidates(db, settings=settings, now=stamp)
        items = selection["items"]
        if not items:
            return {
                "status": "no_hits",
                "sent": 0,
                "reason": "没有新的机会命中（去重 / 不用了过滤后为空）",
                "skipped_dedup": selection["skipped_dedup"],
                "skipped_dismissed": selection["skipped_dismissed"],
            }

        # 有命中才走预算闸门：先算再调，未配置或超限立即降级并留痕（不调模型、不发信）。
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
                candidate_count=len(items),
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

        if composer is None:
            reason = "第 4 批模型流水线尚未接入：已收集候选，不发送未经核查的选股结论邮件"
            logger.info("机会检查：%s（候选 %s 条）", reason, len(items))
            _record_run(
                db,
                status="awaiting_pipeline",
                reason=reason,
                candidate_count=len(items),
                skipped_dedup=selection["skipped_dedup"],
                skipped_dismissed=selection["skipped_dismissed"],
                budget=decision.as_dict(),
                now=stamp,
                detail={
                    "eligible": selection["eligible"],
                    "remaining": selection["remaining"],
                    "scan_dates": selection["scan_dates"],
                },
            )
            return {
                "status": "awaiting_pipeline",
                "sent": 0,
                "candidates": len(items),
                "remaining": selection["remaining"],
                "reason": reason,
            }

        raw_composed = composer(db, items, settings, stamp)
        pipeline_report: dict[str, Any] = {}
        degraded: dict[str, Any] | None = None
        pipeline_reason = ""
        if isinstance(raw_composed, dict):
            report_value = raw_composed.get("report")
            pipeline_report = report_value if isinstance(report_value, dict) else {}
            degraded_value = raw_composed.get("degraded")
            degraded = degraded_value if isinstance(degraded_value, dict) else None
            pipeline_reason = str(raw_composed.get("reason") or "")
            raw_items = raw_composed.get("items") or []
        else:
            raw_items = raw_composed or []
        composed = [item for item in raw_items if isinstance(item, dict)]
        composed = composed[:MAX_ITEMS_PER_EMAIL]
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
                candidate_count=len(items),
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
        if not composed:
            if pipeline_report.get("status") == "failed":
                status = "degraded_pipeline_failed"
                reason = (
                    pipeline_reason
                    or pipeline_report.get("reason")
                    or "模型流水线失败，已降级不发信"
                )
                logger.warning("机会邮件降级：%s", reason)
            else:
                status = "no_opportunity"
                reason = pipeline_reason or "候选经核查后没有可发送条目"
            _record_run(
                db,
                status=status,
                reason=reason,
                candidate_count=len(items),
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
            if pipeline_report:
                failed_detail["pipeline"] = pipeline_report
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
        db.commit()
        sent_detail: dict[str, Any] = {
            "subject": subject,
            "receipt": receipt,
            "items": [
                {
                    "market": item.get("market"),
                    "code": item.get("code"),
                    "rule": item.get("rule"),
                }
                for item in rendered
            ],
        }
        if pipeline_report:
            sent_detail["pipeline"] = pipeline_report
        _record_run(
            db,
            status="sent",
            reason=f"已发送 {len(rendered)} 条",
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
    """设置页「机会邮件」状态：开关、通道（脱敏）、预算、最近检查 / 降级留痕。"""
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
    """调度器每小时 :25 的入口；失败只记日志，不影响其它定时任务。"""
    settings = settings or get_settings()
    db = owner_session()
    try:
        from stock_agent import opportunity_pipeline

        return run_opportunity_check(
            db, settings, composer=opportunity_pipeline.run_opportunity_pipeline
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("每小时机会检查失败")
        return {"status": "failed", "sent": 0, "reason": str(exc)[:300]}
    finally:
        db.close()
