"""REIT 标的标记与手工登记。

只做一件事：把用户手工填的公募 REIT 代码补成「508001.SH」这样的符号，
并在标的池 / 已建档标的里把行业标成 REIT。其余股票功能（筛选、同业对比、
PE 分位）通过这里的 reit_codes() / drop_reit_frame() 把 REIT 排除掉，
不污染原有股票口径。

为什么手工登记要写已有的 securities / security_universe：
- 这两个表本来就是全局标的字典，用户填代码和名称后要在搜索里能找到；
- 不改它们的表结构，只写行；每日标的池同步不会把手工登记的 REIT 覆盖或停用。
"""

from __future__ import annotations

import logging
import unicodedata
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from stock_agent import database
from stock_agent.database import Security, SecurityUniverse, utcnow
from stock_agent.reit_valuation import ReitValuationError
from stock_agent.sources.market import board_suffix

logger = logging.getLogger(__name__)

REIT_INDUSTRY = "REIT"
# 已存在的标的如果属于这些类别，允许被手工登记改成 REIT；
# 已经是有正经股票行业的代码不允许改，免得把股票污染成 REIT。
_CONVERTIBLE_INDUSTRIES = frozenset({"", "未知", "ETF", "B股", "REIT"})
# 写保护用：只要行业值看起来像 REIT（含大小写、空格、REITs、常见中文别名），
# 除主人手工登记（register_reit_security）外一律不写，避免别的入口把标的登记成 REIT。
_REIT_LIKE_MARKERS = ("REIT", "不动产投资信托", "房地产投资信托", "房托基金")


def is_reit(industry: str | None) -> bool:
    return (industry or "").strip().upper() == REIT_INDUSTRY


def is_reit_like(industry: str | None) -> bool:
    """行业值是不是 REIT 类（大小写、空白、REITs、常见中文别名都算）。

    注意：它只用于写入保护，不代表已经登记；是否已登记看 registered_reit_security。
    """
    text = unicodedata.normalize("NFKC", str(industry or "")).upper()
    compact = "".join(text.split()).replace("-", "").replace("_", "")
    if not compact:
        return False
    return any(marker in compact for marker in _REIT_LIKE_MARKERS)


def registered_reit_security(db: Session, security: Security | None) -> bool:
    """已登记为公募 REIT：已建档标的与标的池两张表都标着 REIT。

    手工登记 register_reit_security 同时写这两张表；只写了一张的半登记不算登记。
    """
    if security is None or not is_reit(security.industry):
        return False
    universe = db.scalar(
        select(SecurityUniverse).where(SecurityUniverse.symbol == security.symbol)
    )
    if universe is None:
        universe = db.scalar(
            select(SecurityUniverse).where(
                SecurityUniverse.market == security.market,
                SecurityUniverse.code == security.code,
            )
        )
    return universe is not None and is_reit(universe.industry)


def normalize_reit_code(raw: str) -> tuple[str, str, str]:
    """把用户填的代码补成 (market, code, symbol)，例如 508001 -> 508001.SH。"""
    text = (raw or "").strip().upper().replace(" ", "")
    if not text:
        raise ReitValuationError("标的代码不能为空")
    for prefix in ("SH", "SZ", "BJ"):
        if text.startswith(prefix) and len(text) == len(prefix) + 6:
            text = text[len(prefix) :]
            break
    if "." in text:
        text = text.split(".", 1)[0]
    if not text.isdigit() or len(text) != 6:
        raise ReitValuationError(f"标的代码必须是 6 位数字：{raw}")
    suffix = board_suffix(text)
    if suffix is None:
        raise ReitValuationError(f"不支持的标的代码号段：{raw}")
    return "A", text, f"{text}.{suffix}"


def register_reit_security(
    session: Session,
    *,
    code: str,
    name: str,
    market: str = "A",
    commit: bool = True,
) -> Security:
    """手工登记一只公募 REIT：补符号、写标的池与已建档标的、行业标 REIT。

    只允许主人批准补登记（security_registration.approve_request）时调用；
    commit=False 时只写进当前事务，由调用方把批准记录和标的写入放在同一个提交里。
    """
    clean_market = (market or "A").strip().upper()
    if clean_market != "A":
        raise ReitValuationError("目前只支持沪深公募 REIT（市场填 A）")
    parsed_market, clean_code, symbol = normalize_reit_code(code)
    clean_name = (name or "").strip()
    if not clean_name:
        raise ReitValuationError("标的名称不能为空")
    if len(clean_name) > 128:
        raise ReitValuationError("标的名称最多 128 个字符")

    universe_row = session.scalar(
        select(SecurityUniverse).where(SecurityUniverse.symbol == symbol)
    )
    if universe_row is None:
        universe_row = session.scalar(
            select(SecurityUniverse).where(
                SecurityUniverse.market == parsed_market,
                SecurityUniverse.code == clean_code,
            )
        )
    if universe_row is not None and not is_reit(universe_row.industry):
        existing = (universe_row.industry or "").strip()
        if existing not in _CONVERTIBLE_INDUSTRIES:
            raise ReitValuationError(
                f"代码 {clean_code} 在标的池里已标为「{existing}」，不能登记成 REIT"
            )

    security = session.scalar(select(Security).where(Security.symbol == symbol))
    if security is None:
        security = session.scalar(
            select(Security).where(
                Security.market == parsed_market, Security.code == clean_code
            )
        )
    if security is not None and not is_reit(security.industry):
        existing = (security.industry or "").strip()
        if existing not in _CONVERTIBLE_INDUSTRIES:
            raise ReitValuationError(
                f"代码 {clean_code} 已建档为「{existing}」，不能改成 REIT"
            )

    now = utcnow()
    if universe_row is None:
        session.add(
            SecurityUniverse(
                market=parsed_market,
                code=clean_code,
                symbol=symbol,
                name=clean_name,
                industry=REIT_INDUSTRY,
                pinyin="",
                is_active=True,
                updated_at=now,
            )
        )
    else:
        universe_row.market = parsed_market
        universe_row.code = clean_code
        universe_row.symbol = symbol
        universe_row.name = clean_name
        universe_row.industry = REIT_INDUSTRY
        universe_row.is_active = True
        universe_row.updated_at = now

    if security is None:
        security = Security(
            market=parsed_market,
            code=clean_code,
            symbol=symbol,
            name=clean_name,
            industry=REIT_INDUSTRY,
            sector_template="general",
        )
        session.add(security)
    else:
        security.market = parsed_market
        security.code = clean_code
        security.symbol = symbol
        security.name = clean_name
        security.industry = REIT_INDUSTRY
        if not security.sector_template:
            security.sector_template = "general"

    if commit:
        session.commit()
        session.refresh(security)
    else:
        session.flush()
    return security


def reit_codes(session: Session | None = None, market: str | None = None) -> set[str]:
    """当前库里已登记 REIT 的代码集合（按市场可选）。

    与 registered_reit_security 同一口径：Security 与 SecurityUniverse 两张表都标 REIT
    才算登记；表不存在时返回空集合。
    """
    own_session = session is None
    db = session
    if db is None:
        try:
            db = database.SessionLocal()
        except Exception:  # noqa: BLE001 - 取不到库就不排除，不能把页面拖垮
            return set()
    try:
        stmt = (
            select(Security.code)
            .distinct()
            .join(
                SecurityUniverse,
                and_(
                    SecurityUniverse.market == Security.market,
                    SecurityUniverse.code == Security.code,
                ),
            )
            .where(
                func.upper(func.trim(Security.industry)) == REIT_INDUSTRY,
                func.upper(func.trim(SecurityUniverse.industry)) == REIT_INDUSTRY,
            )
        )
        if market:
            stmt = stmt.where(Security.market == market)
        return {str(code) for code in db.scalars(stmt).all() if code}
    except Exception as exc:  # noqa: BLE001 - 读标记失败按没有 REIT 处理
        logger.debug("读取 REIT 标的标记失败：%s", exc)
        if own_session and db is not None and hasattr(db, "rollback"):
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return set()
    finally:
        if own_session and db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def drop_reit_frame(
    frame: Any, *, session: Session | None = None, market: str | None = None
) -> Any:
    """把 DataFrame 里标了 REIT 的标的（按代码或行业）去掉，原表不动。"""
    if frame is None or getattr(frame, "empty", True):
        return frame
    try:
        columns = getattr(frame, "columns", [])
        if "industry" in columns:
            industry = frame["industry"].fillna("").astype(str)
            frame = frame[~industry.map(is_reit)]
        codes = reit_codes(session=session, market=market)
        if "code" in frame.columns and codes:
            values = frame["code"].astype(str)
            frame = frame[~values.isin(codes)]
    except Exception as exc:  # noqa: BLE001 - 过滤失败不影响原有筛选
        logger.debug("过滤 REIT 标的失败：%s", exc)
    return frame
