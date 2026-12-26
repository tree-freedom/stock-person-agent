from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from weakref import WeakKeyDictionary

from sqlalchemy.orm import Session

from stock_agent.config import Settings
from stock_agent.database import (
    JobRun,
    PriceTrigger,
    Security,
    SessionLocal,
    database_scope,
    utcnow,
)
from stock_agent.models import ResearchReport, SecurityCandidate
from stock_agent.notifier import FeishuNotifier
from stock_agent.repository import (
    create_trigger_event,
    find_trigger_by_source,
    find_trigger_event,
    list_active_triggers,
    list_unsent_trigger_events,
    set_trigger_status,
)
from stock_agent.sources.market import fetch_quote

logger = logging.getLogger(__name__)

class _LiveQuoteBucket:
    """某个库引擎下的提醒实时价缓存：值 + 按（库作用域, 股票集合）分的锁。"""

    __slots__ = ("values", "locks")

    def __init__(self) -> None:
        self.values: dict[str, tuple[float, dict[int, float]]] = {}
        self.locks: dict[str, threading.Lock] = {}


# 提醒列表展示用的实时价缓存：按库引擎分桶（引擎释放即回收），桶内再按
# （库作用域, 股票集合）区分，真实库与访客示例库不串，测试各自的新库也不会互相污染。
_LIVE_QUOTES_CACHE: WeakKeyDictionary[object, _LiveQuoteBucket] = WeakKeyDictionary()
_LIVE_QUOTES_GUARD = threading.Lock()
LIVE_QUOTES_TTL_SECONDS = 60


def as_candidate(security: Security) -> SecurityCandidate:
    return SecurityCandidate(
        market=security.market,
        code=security.code,
        symbol=security.symbol,
        name=security.name,
        industry=security.industry,
        sector_template=security.sector_template,
    )


def _distance_pct(price: float, target: float, direction: str) -> float:
    """现价距离触发价的百分比：负=还需下跌，正=还需上涨。"""
    return round((target / price - 1) * 100, 2)


def _fetch_live_prices(securities: list[Security]) -> dict[int, float]:
    def price_of(security: Security) -> tuple[int, float | None]:
        try:
            price, _ = fetch_quote(as_candidate(security))
        except Exception as exc:  # noqa: BLE001 - 行情源挂了就退回库里基准价，别让提醒页报错
            logger.info("提醒取价失败 %s: %s", security.symbol, exc)
            return security.id, None
        return security.id, price if price and price > 0 else None

    with ThreadPoolExecutor(max_workers=6) as pool:
        pairs = list(pool.map(price_of, securities))
    return {security_id: price for security_id, price in pairs if price is not None}


def live_trigger_quotes(
    session: Session, triggers: list[PriceTrigger], ttl: float = LIVE_QUOTES_TTL_SECONDS
) -> dict[int, tuple[float, float]]:
    """提醒列表的「现价 / 距离」：按当前行情现算，取不到价的走库里存的基准价。

    列表接口和 dashboard 会并发拉同一批提醒，所以按 60 秒缓存一次行情；
    距离口径与轮询判定一致（跌至 / 升至同一公式），保证页面数字和触发判断同源。
    """
    if not triggers:
        return {}
    securities: dict[int, Security] = {}
    for trigger in triggers:
        security = trigger.security
        if security is not None:
            securities[security.id] = security
    if not securities:
        return {}

    scope = database_scope()
    ids = ",".join(str(security_id) for security_id in sorted(securities))
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    cache_key = f"{scope}:{ids}"
    with _LIVE_QUOTES_GUARD:
        bucket = _LIVE_QUOTES_CACHE.get(engine)
        if bucket is None:
            bucket = _LiveQuoteBucket()
            _LIVE_QUOTES_CACHE[engine] = bucket
        lock = bucket.locks.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            bucket.locks[cache_key] = lock
        hit = bucket.values.get(cache_key)
        prices: dict[int, float] | None = (
            hit[1] if hit is not None and time.time() - hit[0] < ttl else None
        )

    if prices is None:
        # 取价在锁外做，不同库 / 不同股票集合互不阻塞；同一组并发请求只打一次行情
        with lock:
            with _LIVE_QUOTES_GUARD:
                hit = bucket.values.get(cache_key)
                cached = hit[1] if hit is not None and time.time() - hit[0] < ttl else None
            if cached is None:
                cached = _fetch_live_prices(list(securities.values()))
                with _LIVE_QUOTES_GUARD:
                    bucket.values[cache_key] = (time.time(), cached)
            prices = cached
    return {
        trigger.id: (
            prices[trigger.security_id],
            _distance_pct(prices[trigger.security_id], trigger.target_price, trigger.direction),
        )
        for trigger in triggers
        if trigger.security_id in prices
    }


def _event_fingerprint(trigger: PriceTrigger, observed_price: float) -> str:
    raw = f"{trigger.id}|{trigger.direction}|{trigger.target_price}|{observed_price:.2f}"
    return hashlib.sha256(f"{raw}|{date.today().isoformat()}".encode()).hexdigest()


def _trigger_body(trigger: PriceTrigger, price: float, as_of: str) -> str:
    direction = "跌至目标价" if trigger.direction == "at_or_below" else "升至目标价"
    lines = [
        f"- 证券：{trigger.security.name}（{trigger.security.symbol}）",
        f"- 触发：现价 {price:.2f}，{direction} {trigger.target_price:.2f}",
        f"- 行情时间：{as_of or '未知'}",
    ]
    if trigger.note:
        lines.append(f"- 设价依据：{trigger.note}")
    return "\n".join(lines)


_REPORT_NOTE_RE = re.compile(
    r"^研报目标价区间\s*([0-9.]+)\s*[–\-~]\s*([0-9.]+)\s*[；;:：]\s*(.*)$", re.S
)


def describe_trigger(trigger: PriceTrigger) -> dict[str, str]:
    """把一条到价提醒翻译成人话：一句为什么提醒你 + 研报依据 / 失效条件。

    研报自动提醒的 note 是「研报目标价区间 A–B；依据；失效条件：X」的长文，
    原样铺在待办卡上没人看得懂；这里拆成一句 why 和两段可折叠的依据。
    不改库里的 note：通知正文和「我的 · 提醒」仍然用原文。
    """
    note = (trigger.note or "").strip()
    result = {"why": "", "note_basis": "", "note_invalidation": ""}
    if trigger.source == "report:auto":
        match = _REPORT_NOTE_RE.match(note)
        if match is None:
            result["why"] = "按研报目标价设的到价提醒。"
            if note:
                result["note_basis"] = note
            return result
        low, high, rest = match.groups()
        parts = re.split(r"失效条件[:：]", rest, maxsplit=1)
        basis = parts[0].strip().strip("；;，, ")
        invalidation = parts[1].strip() if len(parts) > 1 else ""
        target = f"{trigger.target_price:.2f}"
        if trigger.direction == "at_or_below" and low == target:
            why = f"研报给的目标价区间是 {low}–{high}，跌到区间下沿 {target} 就提醒你。"
        elif trigger.direction == "at_or_above" and high == target:
            why = f"研报给的目标价区间是 {low}–{high}，涨到区间上沿 {target} 就提醒你。"
        else:
            why = f"研报给的目标价区间是 {low}–{high}，提醒价设在 {target}。"
        return {"why": why, "note_basis": basis, "note_invalidation": invalidation}
    if note:
        result["why"] = f"你设提醒时写的依据是「{note}」"
    else:
        result["why"] = "你给自己设的到价提醒。"
    return result


def sync_report_trigger(
    session: Session,
    security: Security,
    report: ResearchReport,
) -> PriceTrigger | None:
    """研报给出可执行目标价时，自动挂一条触发器（每只股票最多一条自动触发器）。"""
    if report.target_price_status != "resolved":
        return None
    target = report.target_price_low
    if target is None or target <= 0:
        return None
    source = "report:auto"
    trigger = find_trigger_by_source(session, security.id, source)
    note = (
        f"研报目标价区间 {report.target_price_low:.2f}–{report.target_price_high:.2f}；"
        f"{report.target_price_basis or '依据研报估值'}；"
        f"失效条件：{report.invalidation_condition or '见研报'}"
    )
    if trigger is None:
        trigger = PriceTrigger(
            security_id=security.id,
            direction="at_or_below",
            target_price=target,
            note=note[:2000],
            source=source,
            valid_until=(
                datetime.fromisoformat(report.valid_until)
                if report.valid_until and len(report.valid_until) >= 10
                else None
            ),
        )
        session.add(trigger)
    else:
        trigger.target_price = target
        trigger.note = note[:2000]
        trigger.status = "active"
        trigger.triggered_at = None
    try:
        price, _ = fetch_quote(as_candidate(security))
        trigger.base_price = price
        trigger.distance_pct = _distance_pct(price, target, trigger.direction)
    except Exception:
        pass
    session.commit()
    session.refresh(trigger)
    return trigger


def poll_price_triggers(settings: Settings) -> str:
    """三条流水线之一：分钟级轮询，不调用模型、不生成报告。"""
    session = SessionLocal()
    run = JobRun(job_name="price_polling")
    session.add(run)
    session.commit()
    fired = 0
    checked = 0
    details: list[str] = []
    try:
        triggers = list_active_triggers(session)
        quotes: dict[int, tuple[float, str]] = {}
        for trigger in triggers:
            security = session.get(Security, trigger.security_id)
            if security is None:
                continue
            try:
                if security.id not in quotes:
                    quotes[security.id] = fetch_quote(as_candidate(security))
                price, as_of = quotes[security.id]
                checked += 1
                trigger.last_checked_at = utcnow()
                hit = (
                    price <= trigger.target_price
                    if trigger.direction == "at_or_below"
                    else price >= trigger.target_price
                )
                if not hit:
                    continue
                fingerprint = _event_fingerprint(trigger, price)
                if find_trigger_event(session, trigger.id, fingerprint) is not None:
                    continue
                title = f"[到价] {security.name}：{price:.2f} 触发 {trigger.target_price:.2f}"
                body = _trigger_body(trigger, price, as_of)
                event = create_trigger_event(
                    session, trigger, fingerprint, price, title, body
                )
                if event is None:
                    continue
                fired += 1
                # 轮询只负责写事件；飞书推送交给独立的通知分发流水线。
                set_trigger_status(session, trigger, "triggered")
            except Exception as exc:
                symbol = security.symbol if "security" in locals() else trigger.id
                details.append(f"{symbol}: {exc}")
        run.status = "success"
        run.detail = f"检查 {checked} 条触发器，命中 {fired} 条。" + "\n".join(details[:8])
        return run.detail
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()


def dispatch_notifications(settings: Settings) -> str:
    """秒级通知流水线：只消费未发送的 TriggerEvent，不查行情也不调模型。"""
    session = SessionLocal()
    run = JobRun(job_name="notification_dispatch")
    session.add(run)
    session.commit()
    sent = 0
    details: list[str] = []
    try:
        events = list_unsent_trigger_events(session)
        notifier = FeishuNotifier(settings)
        if not events:
            run.status = "success"
            run.detail = "没有待发送事件。"
            return run.detail
        if not notifier.configured:
            run.status = "success"
            run.detail = f"飞书未配置，{len(events)} 条事件等待发送。"
            return run.detail
        for event in events:
            try:
                result = notifier.send(
                    event.title,
                    event.body,
                    f"{settings.app_base_url}/security/{event.security_id}",
                )
                if result:
                    event.sent = True
                    sent += 1
                else:
                    details.append(f"事件 {event.id}: 飞书返回未发送")
            except Exception as exc:
                details.append(f"事件 {event.id}: {exc}")
        run.status = "success" if not details else "failed"
        run.detail = f"发送 {sent}/{len(events)} 条事件。" + "\n".join(details[:8])
        return run.detail
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()


def create_manual_trigger(
    session: Session,
    security: Security,
    direction: str,
    target_price: float,
    note: str = "",
) -> PriceTrigger:
    if direction not in {"at_or_below", "at_or_above"}:
        raise ValueError("direction 只能是 at_or_below 或 at_or_above")
    if target_price <= 0:
        raise ValueError("目标价必须为正数")
    base_price = None
    try:
        base_price, _ = fetch_quote(as_candidate(security))
    except Exception:
        pass
    from stock_agent.repository import create_trigger

    return create_trigger(
        session,
        security,
        direction,
        target_price,
        note=note,
        source="manual",
        base_price=base_price,
        distance_pct=(
            _distance_pct(base_price, target_price, direction) if base_price else None
        ),
    )
