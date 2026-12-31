"""可检索标的池：全市场代码表同步、模糊搜索、存在校验。

设计要点：
- 池子在本地库（security_universe），搜索不依赖外部行情接口，输入即出结果。
- 每日同步一次；同步只标记 is_active=False，不删除历史行。
- 池子还没同步时（首次部署），退化为实时行情查询，但只接受「有真实名称」的匹配，
  避免把 6 位数字瞎编成一个不存在的标的（这是旧逻辑的老毛病）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pandas as pd
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from stock_agent.database import Security, SecurityUniverse, SessionLocal
from stock_agent.models import SecurityCandidate
from stock_agent.reit_registry import is_reit, is_reit_like
from stock_agent.reit_types import missing_reit_type_codes, reit_type
from stock_agent.sectors import classify_sector
from stock_agent.sources.market import (
    MIN_REIT_ROWS,
    _first,
    _text,
    board_suffix,
    fetch_a_share_listing,
    fetch_b_share_listing,
    fetch_etf_listing,
    fetch_hk_listing,
    fetch_reit_listing,
    resolve_security,
)

logger = logging.getLogger(__name__)

UNIVERSE_TTL = timedelta(hours=24)
_sync_lock = threading.Lock()

try:  # 拼音搜索是增强项，装不上也不影响按代码/名称搜
    from pypinyin import Style, lazy_pinyin
except Exception:  # pragma: no cover - 依赖缺失时的降级路径
    Style = None
    lazy_pinyin = None


def pinyin_initials(name: str) -> str:
    if lazy_pinyin is None or not name:
        return ""
    try:
        parts = lazy_pinyin(name, style=Style.FIRST_LETTER, errors="ignore")
    except Exception:
        return ""
    return "".join(part for part in parts if part.isalpha()).lower()[:32]


def _a_share_rows() -> list[dict[str, str]] | None:
    """返回 None 表示行情源这次拿不到数据（不能据此判定标的退市）。"""
    try:
        frame = fetch_a_share_listing()
    except Exception as exc:
        logger.warning("A 股标的池同步失败: %s", exc)
        return None
    if frame is None or frame.empty:
        return None
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in frame.iterrows():
        raw = _text(_first(row, "代码", "code", "symbol")).lower()
        if not raw:
            continue
        prefix = ""
        for candidate in ("sh", "sz", "bj"):
            if raw.startswith(candidate):
                prefix = candidate
                break
        code = raw[len(prefix) :].split(".")[0]
        if not code.isdigit():
            continue
        code = code.zfill(6)
        if len(code) != 6:
            continue
        # 新浪源可能带 sh/sz/bj 前缀，我们又会把前缀剥掉，所以号段是唯一可靠依据
        suffix = board_suffix(code)
        if suffix is None:
            continue
        name = _text(_first(row, "名称", "name"))
        if not name:
            continue
        symbol = f"{code}.{suffix}"
        if symbol in seen:
            continue
        seen.add(symbol)
        rows.append(
            {
                "market": "A",
                "code": code,
                "symbol": symbol,
                "name": name,
                "industry": _text(_first(row, "所属行业", "行业"), "未知"),
            }
        )
    return rows


def _hk_rows() -> list[dict[str, str]] | None:
    """返回 None 表示港股源这次拿不到数据（限流/断连），调用方不能据此把港股全标为退市。"""
    try:
        frame = fetch_hk_listing()
    except Exception as exc:
        logger.warning("港股标的池同步失败: %s", exc)
        return None
    if frame is None or frame.empty:
        return None
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in frame.iterrows():
        raw = _text(_first(row, "代码", "code", "symbol"))
        if not raw:
            continue
        code = raw.split(".")[0].zfill(5)
        if not code.isdigit() or len(code) != 5:
            continue
        # 人民币柜台（8xxxx）与港元柜台是同一家公司，不进港股标的池
        if code.startswith("8"):
            continue
        name = _text(_first(row, "名称", "name", "中文名称"))
        if not name:
            continue
        symbol = f"{code}.HK"
        if symbol in seen:
            continue
        seen.add(symbol)
        rows.append(
            {
                "market": "HK",
                "code": code,
                "symbol": symbol,
                "name": name,
                "industry": _text(_first(row, "行业", "所属行业"), "未知"),
            }
        )
    return rows


def _exchange_rows(frame: pd.DataFrame, industry: str) -> list[dict[str, str]]:
    """把带交易所前缀的代码表转成标的池行。

    ETF / B 股的代码表自带 sh/sz 前缀，板块以它为准。不能用 board_suffix：
    那套号段规则只认股票，深市 ETF 是 15/16/18 开头，用它会把深市 ETF 整批丢掉。
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in frame.iterrows():
        raw = _text(_first(row, "代码", "code", "symbol")).lower()
        exchange = raw[:2]
        if exchange not in ("sh", "sz", "bj"):
            continue
        code = raw[2:].split(".")[0]
        if not code.isdigit():
            continue
        code = code.zfill(6)
        name = _text(_first(row, "名称", "name", "中文名称"))
        if not name:
            continue
        symbol = f"{code}.{exchange.upper()}"
        if symbol in seen:
            continue
        seen.add(symbol)
        rows.append(
            {
                "market": "A",
                "code": code,
                "symbol": symbol,
                "name": name,
                "industry": industry,
            }
        )
    return rows


def _etf_rows() -> list[dict[str, str]] | None:
    """场内 ETF 行。返回 None 表示源这次拿不到，调用方不能据此把 ETF 全标为退市。"""
    try:
        frame = fetch_etf_listing()
    except Exception as exc:
        logger.warning("场内 ETF 标的池同步失败: %s", exc)
        return None
    return _exchange_rows(frame, "ETF")


def _reit_rows() -> list[dict[str, str]] | None:
    """公募 REIT 行。少于下限或源失败返回 None，调用方保留旧数据。"""
    try:
        frame = fetch_reit_listing()
    except Exception as exc:
        logger.warning("公募 REIT 标的池同步失败: %s", exc)
        return None
    if frame is None or frame.empty:
        return None
    rows = _exchange_rows(frame, "REIT")
    if len(rows) < MIN_REIT_ROWS:
        logger.warning(
            "公募 REIT 标的池同步只有 %d 行（正常 ≥%d），本次判失败、保留旧数据",
            len(rows),
            MIN_REIT_ROWS,
        )
        return None
    missing = missing_reit_type_codes([row["code"] for row in rows])
    if missing:
        logger.warning(
            "REIT 类型对照表缺少 %d 只（页面显示「未分类」，请补录 stock_agent/reit_types.py）：%s",
            len(missing),
            ",".join(missing),
        )
    return rows


def _b_rows() -> list[dict[str, str]] | None:
    """B 股行。返回 None 表示源这次拿不到。"""
    try:
        frame = fetch_b_share_listing()
    except Exception as exc:
        logger.warning("B 股标的池同步失败: %s", exc)
        return None
    return _exchange_rows(frame, "B股")


# 标的池分组：停用是按组做的，不是按 market 整体做的。
# ETF / B 股算 A 股市场的成员，但数据源和股票不是一回事——股票源挂了不该把
# 一千多行 ETF 一起停用。分组靠 industry 标记区分（股票写申万行业，ETF/B 股
# 写自己的类别名），所以写入时 industry 必须按组落对。
GROUP_STOCK = "a_stock"
GROUP_ETF = "a_etf"
GROUP_B = "a_b"
GROUP_REIT = "a_reit"
GROUP_HK = "hk"


def _is_manual_reit(item: SecurityUniverse) -> bool:
    """人工补登记的 REIT：行业是 REIT 且拼音为空（手工登记不写拼音，同步行会写首字母）。"""
    return is_reit(item.industry) and not (item.pinyin or "").strip()


def _group_of(market: str, industry: str) -> str:
    if market == "HK":
        return GROUP_HK
    if is_reit_like(industry):
        return GROUP_REIT
    if industry == "ETF":
        return GROUP_ETF
    if industry == "B股":
        return GROUP_B
    return GROUP_STOCK


def _load_rows(
    label: str, loader: Callable[[], list[dict[str, str]] | None]
) -> list[dict[str, str]] | None:
    """单项数据源异常只降级该项；返回 None 表示本轮跳过、旧数据保留。"""
    try:
        return loader()
    except Exception as exc:  # noqa: BLE001 - 一组失败不能拖垮整轮同步
        logger.warning("%s标的池同步失败: %s", label, exc)
        return None


def sync_universe(session: Session | None = None) -> dict[str, int]:
    """全量刷新标的池。幂等，可重复执行。"""
    with _sync_lock:
        own_session = session is None
        db = session or SessionLocal()
        try:
            a_rows = _load_rows("A 股", _a_share_rows)
            etf_rows = _load_rows("场内 ETF", _etf_rows)
            b_rows = _load_rows("B 股", _b_rows)
            hk_rows = _load_rows("港股", _hk_rows)
            reit_rows = _load_rows("公募 REIT", _reit_rows)
            if reit_rows is not None and len(reit_rows) < MIN_REIT_ROWS:
                logger.warning(
                    "公募 REIT 标的池同步只有 %d 行（正常 ≥%d），本次判失败、保留旧数据",
                    len(reit_rows),
                    MIN_REIT_ROWS,
                )
                reit_rows = None
            rows: list[dict[str, str]] = []
            refreshed_groups: set[str] = set()
            if a_rows is not None:
                rows.extend(a_rows)
                refreshed_groups.add(GROUP_STOCK)
            if etf_rows is not None:
                rows.extend(etf_rows)
                refreshed_groups.add(GROUP_ETF)
            if b_rows is not None:
                rows.extend(b_rows)
                refreshed_groups.add(GROUP_B)
            if hk_rows is not None:
                rows.extend(hk_rows)
                refreshed_groups.add(GROUP_HK)
            if reit_rows is not None:
                rows.extend(reit_rows)
                refreshed_groups.add(GROUP_REIT)
            if not rows:
                logger.warning("标的池同步：行情源没有返回任何标的，保留原数据")
                return {"total": 0, "added": 0, "updated": 0, "deactivated": 0}

            now = datetime.now(UTC)
            existing = {item.symbol: item for item in db.scalars(select(SecurityUniverse)).all()}
            # 已建档 / 人工登记的 REIT 即使这次源里暂时没有，也不跟着停用
            held_reit_symbols = set(
                db.scalars(
                    select(Security.symbol).where(Security.industry == "REIT")
                ).all()
            )
            for item in existing.values():
                group = _group_of(item.market, item.industry)
                if group in refreshed_groups and not (
                    group == GROUP_REIT
                    and (_is_manual_reit(item) or item.symbol in held_reit_symbols)
                ):
                    item.is_active = False

            added = updated = 0
            for row in rows:
                item = existing.get(row["symbol"])
                if item is None:
                    db.add(
                        SecurityUniverse(
                            market=row["market"],
                            code=row["code"],
                            symbol=row["symbol"],
                            name=row["name"],
                            industry=row["industry"],
                            pinyin=pinyin_initials(row["name"]),
                            is_active=True,
                            updated_at=now,
                        )
                    )
                    added += 1
                else:
                    if is_reit_like(item.industry):
                        # 人工补登记的 REIT 不被行情代码表改回 ETF / 未知，也不被停用
                        if _is_manual_reit(item):
                            item.is_active = True
                            item.updated_at = now
                            continue
                        # 已同步为 REIT 的行只允许 REIT 组刷新，别的组（ETF / 股票）不能改回去
                        if not is_reit_like(row["industry"]):
                            item.is_active = True
                            item.updated_at = now
                            continue
                    item.market = row["market"]
                    item.code = row["code"]
                    item.name = row["name"]
                    item.industry = row["industry"]
                    item.pinyin = pinyin_initials(row["name"])
                    item.is_active = True
                    item.updated_at = now
                    updated += 1
            db.commit()
            new_symbols = {row["symbol"] for row in rows}
            deactivated = sum(
                1
                for symbol, item in existing.items()
                if _group_of(item.market, item.industry) in refreshed_groups
                and not (
                    _group_of(item.market, item.industry) == GROUP_REIT
                    and (_is_manual_reit(item) or symbol in held_reit_symbols)
                )
                and symbol not in new_symbols
            )
            summary = {
                "total": len(rows),
                "added": added,
                "updated": updated,
                "deactivated": deactivated,
            }
            logger.info("标的池同步完成: %s", summary)
            return summary
        finally:
            if own_session:
                db.close()


def _to_item(item: SecurityUniverse) -> dict[str, object]:
    return {
        "id": item.id,
        "market": item.market,
        "code": item.code,
        "symbol": item.symbol,
        "name": item.name,
        "industry": item.industry,
        "reit_type": reit_type(item.code) if is_reit(item.industry) else "",
    }


def _rank(item: SecurityUniverse, query: str) -> int:
    code = item.code
    lowered = query.lower()
    if code == query:
        return 0
    if query.isdigit() and code == query.zfill(5):
        return 0
    if code.startswith(query):
        return 1
    if item.name.startswith(query):
        return 2
    if item.pinyin and item.pinyin.startswith(lowered):
        return 3
    return 4


def search_universe(session: Session, query: str, limit: int = 10) -> list[dict[str, object]]:
    """按 代码 → 代码前缀 → 名称前缀 → 拼音首字母 → 名称包含 排序返回。"""
    keyword = (query or "").strip().upper()
    for suffix in (".SH", ".SZ", ".BK", ".BJ", ".HK"):
        if keyword.endswith(suffix):
            keyword = keyword[: -len(suffix)]
            break
    if not keyword:
        return []
    conditions = [
        SecurityUniverse.code.like(f"{keyword}%"),
        SecurityUniverse.name.like(f"%{keyword}%"),
        SecurityUniverse.pinyin.like(f"{keyword.lower()}%"),
    ]
    if keyword.isdigit():
        conditions.append(SecurityUniverse.code.like(f"%{keyword}%"))
    statement = (
        select(SecurityUniverse)
        .where(SecurityUniverse.is_active.is_(True), or_(*conditions))
        .limit(120)
    )
    items = list(session.scalars(statement).all())
    if not items:
        return []
    items.sort(key=lambda item: (_rank(item, keyword), 0 if item.market == "A" else 1, item.code))
    return [_to_item(item) for item in items[:limit]]


def lookup(session: Session, query: str, limit: int = 10) -> list[dict[str, object]]:
    """搜索 + 存在校验。池子为空时退化为实时行情查询，并过滤掉瞎编的候选。"""
    items = search_universe(session, query, limit=limit)
    if items:
        return items
    if universe_size(session):
        return []
    verified: list[dict[str, object]] = []
    for candidate in resolve_security(query):
        if not candidate.name or candidate.name == candidate.code:
            continue
        verified.append(
            {
                "id": None,
                "market": candidate.market,
                "code": candidate.code,
                "symbol": candidate.symbol,
                "name": candidate.name,
                "industry": candidate.industry,
            }
        )
    return verified[:limit]


def to_candidate(item: SecurityUniverse | dict[str, object]) -> SecurityCandidate:
    data = item if isinstance(item, dict) else _to_item(item)
    market = str(data["market"])
    code = str(data["code"])
    name = str(data["name"])
    industry = str(data.get("industry") or "未知")
    symbol = str(data["symbol"])
    return SecurityCandidate(
        market=market,  # type: ignore[arg-type]
        code=code,
        symbol=symbol,
        name=name,
        industry=industry,
        sector_template=classify_sector(industry, name),
    )


def universe_size(session: Session) -> int:
    return int(session.scalar(select(func.count(SecurityUniverse.id))) or 0)


def is_stale(session: Session) -> bool:
    latest = session.scalar(select(func.max(SecurityUniverse.updated_at)))
    if latest is None:
        return True
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=UTC)
    return datetime.now(UTC) - latest > UNIVERSE_TTL


def ensure_universe_async() -> None:
    """启动时调用：池子为空或过期就后台补一次，不阻塞服务启动。"""

    def _job() -> None:
        try:
            session = SessionLocal()
            try:
                if universe_size(session) and not is_stale(session):
                    return
            finally:
                session.close()
            sync_universe()
        except Exception as exc:  # pragma: no cover - 后台任务只记录
            logger.warning("标的池后台同步失败: %s", exc)

    threading.Thread(target=_job, name="universe-sync", daemon=True).start()
