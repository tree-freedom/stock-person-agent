"""我的交易记录：券商流水导入、持仓、行为特征、本地画像。

这一层是「越来越懂我」的原料：买过什么、当时在什么估值位置、拿了多久、
什么情况下卖的。以前系统只看得见我否掉了哪几只，看不见我做了什么。

边界（用户定的）：
- 只记事实。模型不给买卖建议，这里也不给它写建议的地方。
- 出网边界：用户选了「原始流水全给模型」（方案 C），所以原始流水可以出网，
  聚合统计当然也出网。要收窄就把 profile_payload 的默认 scope 改成 stats。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    ACCOUNT_REAL,
    ACCOUNT_SIM,
    Analysis,
    PositionSnapshot,
    ProfileSnapshot,
    Security,
    SecurityIndustry,
    Trade,
    ValuationSample,
)

logger = logging.getLogger(__name__)

# 券商流水里的列名各家不一样：认列靠别名，认不出就报出来，不猜。
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("成交日期", "交易日期", "发生日期", "委托日期", "清算日期", "日期", "time", "date"),
    "code": ("证券代码", "股票代码", "证券编码", "代码", "stockcode", "code", "symbol"),
    "name": ("证券名称", "股票名称", "证券简称", "名称", "stockname", "name"),
    "side": (
        "业务名称",
        "委托方向",
        "买卖标志",
        "交易类别",
        "操作",
        "摘要",
        "方向",
        "业务标志",
        "side",
    ),
    "price": ("成交价格", "成交价", "委托价格", "价格", "price"),
    "shares": ("成交数量", "成交股数", "委托数量", "数量", "股数", "shares", "volume"),
    "amount": ("成交金额", "发生金额", "成交额", "金额", "amount"),
    "reason": ("备注", "原因", "说明", "note", "remark"),
    # 成交编号是唯一标识：有它，同日同价同量的两笔才不会并成一笔
    "deal_id": ("成交编号", "合同编号", "流水号", "委托编号", "dealno", "deal_id"),
}

# 非买卖：这些词出现就不是买卖，先判掉。
# 不先判掉的话，「买断式回购」会被「买」抢走，把持仓算错。
NON_TRADE_WORDS: tuple[str, ...] = (
    "回购",
    "拆借",
    "转融通",
    "冻结",
    "解冻",
    "利息归本",
    "转账",
    "转入",
    "转出",
    "撤单",
    "废单",
    "指定登记",
    "开户",
    "还款",
    "融券",
    "委托",
)

# 方向：长的先认，避免「证券买入」被「买」抢先。
SIDE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("buy", ("证券买入", "买入", "买进", "限价买入", "买", "buy")),
    ("sell", ("证券卖出", "卖出", "卖掉", "限价卖出", "卖", "sell")),
    ("subscribe", ("新股申购", "申购", "认购", "配股", "配号")),
    ("dividend", ("现金红利", "红利入账", "红利", "分红", "股息")),
    ("split", ("送股", "转增", "送转", "拆股", "股份拆分")),
    ("other", ("转托管", "银行转账", "委托")),
)

# 影响持仓的方向：只有这几类动股数。
POSITION_SIDES = {"buy", "add", "sell", "reduce", "split"}
# 只买和卖算「主动决策」；hold 是我记着没动。
ACTIVE_SIDES = {"buy", "add", "sell", "reduce"}

# 估值分位至少要半年的周频样本才敢算。
MIN_SAMPLES = 26
# 分位只看最近三年。
PERCENTILE_WINDOW_DAYS = 365 * 3

# 同花顺投资账本（caishen-mcp）的字段名跟券商导出的表头完全不一样：
# 单独认一套，不去污染通用别名。
MCP_MONEY_FIELDS: dict[str, tuple[str, ...]] = {
    "date": ("entrydate",),
    "code": ("stockcode",),
    "name": ("stockname",),
    "side": ("opname",),
    "price": ("entryprice",),
    "shares": ("entrycount",),
    "amount": ("entrymoney",),
    "reason": ("remark",),
    "account_type": ("accounttype",),
}

# 投资账本的方向只有这四种说法。
MCP_SIDE_RULES: dict[str, str] = {
    "买入": "buy",
    "卖出": "sell",
    "派息": "dividend",
    "持仓": "other",
}

# 逆回购不是股票买卖：R-001 / GC001 是回购，资金动了但持仓没动。
REPO_CODES: frozenset[str] = frozenset({"131810", "204001"})
REPO_NAMES: frozenset[str] = frozenset({"R-001", "GC001"})


class TradeImportError(ValueError):
    """流水认不出来。"""


class TradeNotFound(LookupError):
    """这笔交易不在库里。"""


class TradeNotManual(ValueError):
    """导入的流水不能改 / 删，只有手动记录可以。"""


def _normalize(text: Any) -> str:
    """表头和字段值归一：去空格、全角转半角、小写。"""
    raw = "" if text is None else str(text)
    raw = raw.replace("　", " ").replace("﻿", "")
    raw = re.sub(r"[\s\u3000]+", "", raw)
    return raw.strip().lower()


def _match_field(cell: Any) -> str:
    """一个表头单元格认成哪个字段；认不出返回空串。"""
    text = _normalize(cell)
    if not text:
        return ""
    best_field, best_len = "", 0
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            alias_text = _normalize(alias)
            if alias_text and alias_text in text and len(alias_text) > best_len:
                best_field, best_len = field, len(alias_text)
    return best_field


def _read_csv(data: bytes) -> tuple[list[list[str]], str]:
    """读 CSV：编码逐个试，分隔符嗅探。"""
    text = ""
    encoding = ""
    for candidate in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            text = data.decode(candidate)
            encoding = candidate
            break
        except UnicodeDecodeError:
            continue
    if not text:
        raise TradeImportError("文件编码认不出来，存成 UTF-8 的 CSV 再试")
    sample = text[:4096]
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
    except csv.Error:
        delimiter = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return rows, encoding


def _read_xlsx(data: bytes) -> tuple[list[list[str]], str]:
    """读 xlsx：openpyxl 是 akshare 带进来的，不在直接依赖里，缺了就说清楚。"""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 环境缺依赖时才会走
        raise TradeImportError(
            "读 .xlsx 需要 openpyxl，这个容器里没有：在 Excel 里另存为 CSV 再导入"
        ) from exc
    book = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    try:
        sheet = book.active
        rows = [
            ["" if cell is None else str(cell).strip() for cell in row]
            for row in sheet.iter_rows(values_only=True)
        ]
    finally:
        book.close()
    return rows, "xlsx"


def _read_table(data: bytes, filename: str) -> tuple[list[list[str]], str]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        return _read_xlsx(data)
    return _read_csv(data)


def _locate_header(rows: list[list[str]]) -> int:
    """券商导出前面常有「客户号/姓名」这类抬头，表头不一定是第一行。"""
    best_index, best_hits = 0, -1
    for index, row in enumerate(rows[:20]):
        hits = sum(1 for cell in row if _match_field(cell))
        if hits > best_hits:
            best_index, best_hits = index, hits
    return best_index


def _map_columns(header: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for index, cell in enumerate(header):
        field = _match_field(cell)
        if field and field not in mapping:
            mapping[field] = str(index)
    return mapping


def _num(text: Any) -> float | None:
    if text is None:
        return None
    cleaned = str(text).replace(",", "").replace("，", "")
    cleaned = cleaned.replace("￥", "").replace("¥", "").replace("元", "").strip()
    if cleaned in {"", "-", "—", "--", "None", "nan", "null"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _trade_date(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = raw.replace("年", "-").replace("月", "-").replace("日", "")
    cleaned = cleaned.replace("/", "-").replace(".", "-")
    cleaned = cleaned.split(" ")[0].split("T")[0]
    if re.fullmatch(r"\d{8}", cleaned):
        return f"{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:]}"
    matched = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", cleaned)
    if matched:
        return f"{matched.group(1)}-{int(matched.group(2)):02d}-{int(matched.group(3)):02d}"
    return ""


def _market_code(text: Any) -> tuple[str, str]:
    """把 600887 / SH600887 / 600887.SH / 00700.HK 认成 (市场, 代码)。"""
    raw = _normalize(text).upper()
    if not raw:
        return "", ""
    matched = re.match(r"^(SH|SZ|BJ)?(\d{6})$", raw)
    if matched:
        return "A", matched.group(2)
    matched = re.match(r"^(\d{6})\.(SH|SZ|BJ|HK)$", raw)
    if matched:
        return ("HK" if matched.group(2) == "HK" else "A"), matched.group(1)
    matched = re.match(r"^(SH|SZ|BJ|HK)(\d{4,6})$", raw)
    if matched:
        return ("HK" if matched.group(1) == "HK" else "A"), matched.group(2).zfill(6)[:6]
    if re.fullmatch(r"\d{4,5}", raw):
        return "HK", raw.zfill(5)
    return "", raw


def _side(text: Any) -> tuple[str, str]:
    """认方向：返回 (归类, 原文)。认不出算 other。

    单字别名（买/卖）只在整格就是它时才算，否则「买断式回购」会被当成买入。
    """
    raw = str(text or "").strip()
    normalized = _normalize(raw)
    if not normalized:
        return "other", raw
    for word in NON_TRADE_WORDS:
        if _normalize(word) in normalized:
            return "other", raw
    for side, aliases in SIDE_RULES:
        for alias in aliases:
            alias_text = _normalize(alias)
            if not alias_text:
                continue
            if len(alias_text) == 1:
                if normalized == alias_text:
                    return side, raw
                continue
            if alias_text in normalized:
                return side, raw
    return "other", raw


def _cell(row: list[str], mapping: dict[str, str], field: str) -> str:
    index = mapping.get(field)
    if index is None:
        return ""
    try:
        return str(row[int(index)]).strip()
    except (ValueError, IndexError):
        return ""


def _fingerprint(item: dict[str, Any]) -> str:
    """同一行重复导入不会变成两笔。

    有成交编号就用编号：同一天同价同量的两笔是真两笔，只看日期价格数量分不开。
    没有编号就退回这六个字段——同日同价同量的成交会被并成一笔，预览里会标出来。
    """
    deal_id = str(item.get("deal_id") or "").strip()
    if deal_id:
        # 成交编号只在一家券商、一个账户里唯一：带上市场和代码日期，
        # 免得另一份流水的同号成交被当成同一笔吞掉
        raw = "|".join(
            [
                f"deal|{deal_id}",
                str(item.get("market", "")),
                str(item.get("code", "")),
                str(item.get("trade_date", "")),
            ]
        )
    else:
        raw = "|".join(
            str(item.get(field, ""))
            for field in ("trade_date", "market", "code", "side", "price", "shares")
        )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# 单个文件上限 8MB：券商导出一般几百 KB，超了就是拿错文件了。
MAX_FILE_BYTES = 8 * 1024 * 1024
# 一份流水最多这么多行：再多就不是一份导出，是整库导出。
MAX_IMPORT_ROWS = 50000
# 预览最多回多少行给前端看；入库仍然是全量。
MAX_PREVIEW_ROWS = 200

def parse_broker_file(data: bytes, filename: str) -> dict[str, Any]:
    """解析一份券商流水，返回预览。绝不写库——先给人看。"""
    if not data:
        raise TradeImportError("文件是空的")
    if len(data) > MAX_FILE_BYTES:
        raise TradeImportError("文件超过 8MB，不像是一份交易流水")
    raw_rows, encoding = _read_table(data, filename)
    if not any(any(str(cell).strip() for cell in row) for row in raw_rows):
        raise TradeImportError("文件里没有数据行")
    # 表头位置按原文件行号报：券商导出前面常有「客户号/姓名」抬头
    header_index = _locate_header(raw_rows)
    header = raw_rows[header_index]
    mapping = _map_columns(header)
    missing = [field for field in ("date", "code", "side") if field not in mapping]

    parsed: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)
    warnings: list[str] = []
    fingerprints: dict[str, int] = {}
    for offset, raw in enumerate(raw_rows[header_index + 1 :], start=header_index + 2):
        if not any(str(cell).strip() for cell in raw):
            continue
        if len(parsed) >= MAX_IMPORT_ROWS:
            raise TradeImportError(f"超过 {MAX_IMPORT_ROWS} 行，不像是一份交易流水")
        side, raw_side = _side(_cell(raw, mapping, "side"))
        market, code = _market_code(_cell(raw, mapping, "code"))
        trade_date = _trade_date(_cell(raw, mapping, "date"))
        price = _num(_cell(raw, mapping, "price"))
        shares = _num(_cell(raw, mapping, "shares"))
        amount = _num(_cell(raw, mapping, "amount"))
        name = _cell(raw, mapping, "name")
        item = {
            "market": market,
            "code": code,
            "name": name,
            "side": side,
            "raw_side": raw_side,
            "trade_date": trade_date,
            "price": price,
            "shares": shares,
            "amount": amount if amount is not None else (
                price * shares if price is not None and shares is not None else None
            ),
            "reason": _cell(raw, mapping, "reason"),
            "deal_id": _cell(raw, mapping, "deal_id"),
        }
        if not trade_date:
            item["warning"] = "日期认不出来"
        elif not code:
            item["warning"] = "代码认不出来"
        elif side == "other":
            item["warning"] = f"不是买卖（{raw_side or '方向为空'}）"
        counts[side] += 1
        if side != "other" and trade_date and code:
            # 有成交编号就用编号去重：同一天同价同量的两笔是真两笔，不能并成一笔
            item["fingerprint"] = _fingerprint(item)
            first = fingerprints.get(item["fingerprint"])
            if first is not None:
                item["duplicate_of"] = first
                if len(warnings) < 20:
                    warnings.append(f"第 {offset} 行和第 {first} 行完全一样，会算成一笔")
            else:
                fingerprints[item["fingerprint"]] = offset
        parsed.append(item)
        if item.get("warning") and len(warnings) < 20:
            warnings.append(f"第 {offset} 行：{item['warning']}")

    return {
        "filename": filename,
        "encoding": encoding,
        "header_row": header_index + 1,
        "columns": {field: header[int(index)] for field, index in mapping.items()},
        "missing": missing,
        "total": len(parsed),
        "counts": dict(counts),
        "warnings": warnings,
        "has_deal_id": "deal_id" in mapping,
        "rows": parsed,
        "preview": parsed[:MAX_PREVIEW_ROWS],
    }


def _snapshot_trades(db: Session, parsed: list[dict[str, Any]]) -> None:
    """每笔买卖落一条判断快照：当时这票长什么样。

    快照是附加记录：写失败不影响导入本身。同一份流水导入两次也只会有一条。
    """
    from stock_agent import snapshots

    try:
        for item in parsed:
            if not item["code"] or not item["trade_date"]:
                continue
            snapshots.record_trade_judgment(
                db,
                market=item["market"] or "A",
                code=item["code"],
                name=item.get("name", ""),
                side=item["side"],
                trade_date=item["trade_date"],
                price=item.get("price"),
                reason=item.get("reason", ""),
            )
    except Exception:  # noqa: BLE001
        logger.warning("交易快照没写上", exc_info=True)


def _snapshot_positions(
    db: Session, holdings: list[dict[str, Any]], day: str
) -> None:
    """持仓快照也落一条：每天每只一条，重复同步不会多写。"""
    from stock_agent import snapshots

    try:
        for item in holdings:
            snapshots.record_snapshot(
                db,
                market=item["market"],
                code=item["code"],
                name=item["name"],
                trigger="position",
                action="hold",
                event_date=day,
                features=snapshots.panel_features(item["market"], item["code"]),
                features_source=snapshots.LIVE,
                version=snapshots.profile_version(db),
            )
    except Exception:  # noqa: BLE001
        logger.warning("持仓快照没写上", exc_info=True)


def _side_group(side: str) -> str:
    """买入/加仓是一组、卖出/减仓是一组：手动记和流水里的说法可能不一样。"""
    if side in {"buy", "add"}:
        return "buy"
    if side in {"sell", "reduce"}:
        return "sell"
    return side


def _claim_manual_trade(
    db: Session, item: dict[str, Any], source: str, fingerprint: str
) -> bool:
    """导入的流水认领手动记的那一笔。

    手动记录的 fingerprint 是空的，导入按指纹去重碰不上，同一笔会变成两条、
    画像算两遍。同市场、代码、日期、方向、价格、股数对得上就认领：补上指纹、
    来源写成 manual+<导入来源>，保留「这是我手动记的」这个事实。
    """
    side = str(item.get("side") or "")
    if side not in {"buy", "add", "sell", "reduce"}:
        return False
    price = item.get("price")
    shares = item.get("shares")
    if price is None or shares is None:
        return False
    candidates = db.scalars(
        select(Trade).where(
            Trade.account == ACCOUNT_REAL,
            Trade.source == "manual",
            Trade.market == (item.get("market") or "A"),
            Trade.code == str(item.get("code") or ""),
            Trade.trade_date == str(item.get("trade_date") or ""),
        )
    ).all()
    quantity = abs(float(shares))
    for row in candidates:
        if row.fingerprint:
            continue
        if _side_group(row.side) != _side_group(side):
            continue
        if row.price is None or abs(float(row.price) - float(price)) > 0.0005:
            continue
        if abs(abs(row.shares or 0.0) - quantity) > 1e-6:
            continue
        row.fingerprint = fingerprint
        row.source = f"manual+{source}"
        if item.get("raw_side") and not row.raw_side:
            row.raw_side = str(item["raw_side"])[:32]
        if not row.name and item.get("name"):
            row.name = str(item["name"])[:128]
        return True
    return False


def _store_trades(
    db: Session, parsed: list[dict[str, Any]], source: str
) -> dict[str, Any]:
    """把认好的行落库。同一行重复导入不会变成两笔。"""
    existing = {
        value for value in db.scalars(select(Trade.fingerprint)).all() if value
    }
    inserted = 0
    claimed = 0
    skipped = 0
    skipped_other = 0
    for item in parsed:
        if item["side"] == "other":
            skipped_other += 1
            continue
        if not item["trade_date"] or not item["code"]:
            skipped += 1
            continue
        fingerprint = item.get("fingerprint") or _fingerprint(item)
        if fingerprint in existing:
            skipped += 1
            continue
        if _claim_manual_trade(db, item, source, fingerprint):
            existing.add(fingerprint)
            claimed += 1
            continue
        existing.add(fingerprint)
        db.add(
            Trade(
                market=item["market"] or "A",
                code=item["code"],
                name=item["name"],
                side=item["side"],
                trade_date=item["trade_date"],
                price=item["price"],
                shares=item["shares"],
                amount=item["amount"],
                reason=item["reason"],
                raw_side=item["raw_side"],
                source=source,
                fingerprint=fingerprint,
            )
        )
        inserted += 1
    db.commit()
    _snapshot_trades(db, parsed)
    if inserted:
        # 每导入一次就存一份画像：以后能看出我的风格怎么变的
        save_profile_snapshot(db, model="import")
    return {
        "inserted": inserted,
        "claimed": claimed,
        "skipped": skipped,
        "skipped_other": skipped_other,
    }


def import_trades(db: Session, data: bytes, filename: str) -> dict[str, Any]:
    """把一份流水落库。重复导入同一行不会变成两笔。"""
    preview = parse_broker_file(data, filename)
    if preview["missing"]:
        raise TradeImportError(
            "少了必须的列：" + "、".join(preview["missing"]) + "。文件头几行发我，我加别名"
        )
    file_tag = hashlib.sha1(data).hexdigest()[:12]
    result = _store_trades(db, preview["rows"], f"csv:{file_tag}")
    result["total"] = preview["total"]
    result["counts"] = preview["counts"]
    return result


def _mcp_get(row: dict[str, Any], field: str) -> Any:
    """按字段名从投资账本的一行里取值（不区分大小写）。"""
    for name in MCP_MONEY_FIELDS.get(field, ()):
        if name in row:
            return row[name]
        for key in row:
            if str(key).lower() == name:
                return row[key]
    return None


def _mcp_market(account_type: Any, code: str) -> str:
    """投资账本的账户分组：1 是 A 股账户，3 是离岸（港股）账户。"""
    group = str(account_type).strip()
    if group == "3":
        return "HK"
    if group == "1":
        return "A"
    return _market_code(code)[0] or "A"


def parse_mcp_money_history(
    rows: list[dict[str, Any]], source: str = "tzzb"
) -> dict[str, Any]:
    """认投资账本的资金流水，返回预览。绝不写库——先给人看。

    流水是按成交单记的，不是交割单：没有成交编号，同一天同价同量只能靠六个字段认，
    预览里会标出来。
    """
    parsed: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)
    warnings: list[str] = []
    fingerprints: dict[str, int] = {}
    for offset, raw in enumerate(rows, start=1):
        if not isinstance(raw, dict):
            continue
        if len(parsed) >= MAX_IMPORT_ROWS:
            raise TradeImportError(f"超过 {MAX_IMPORT_ROWS} 行，不像是一份交易流水")
        op = str(_mcp_get(raw, "side") or "").strip()
        code = str(_mcp_get(raw, "code") or "").strip()
        name = str(_mcp_get(raw, "name") or "").strip()
        side = MCP_SIDE_RULES.get(op, "other")
        market = _mcp_market(_mcp_get(raw, "account_type"), code)
        trade_date = _trade_date(_mcp_get(raw, "date"))
        price = _num(_mcp_get(raw, "price"))
        shares = _num(_mcp_get(raw, "shares"))
        amount = _num(_mcp_get(raw, "amount"))
        item: dict[str, Any] = {
            "market": market,
            "code": code,
            "name": name,
            "side": side,
            "raw_side": op,
            "trade_date": trade_date,
            "price": price,
            "shares": shares,
            "amount": amount,
            "reason": str(_mcp_get(raw, "reason") or "").strip(),
            "deal_id": "",
        }
        issues: list[str] = []
        if code in REPO_CODES or name in REPO_NAMES:
            item["side"] = "other"
            issues.append("逆回购，不是股票买卖")
        if not trade_date:
            issues.append("日期认不出来")
        if not code:
            issues.append("代码认不出来")
        elif item["side"] == "other" and not issues:
            issues.append(f"不是买卖（{op or '方向为空'}）")
        if issues:
            item["warning"] = "；".join(issues)
        counts[item["side"]] += 1
        if item["side"] != "other" and trade_date and code:
            item["fingerprint"] = _fingerprint(item)
            first = fingerprints.get(item["fingerprint"])
            if first is not None:
                item["duplicate_of"] = first
                if len(warnings) < 20:
                    warnings.append(f"第 {offset} 行和第 {first} 行完全一样，会算成一笔")
            else:
                fingerprints[item["fingerprint"]] = offset
        parsed.append(item)
        if item.get("warning") and len(warnings) < 20:
            warnings.append(f"第 {offset} 行：{item['warning']}")
    return {
        "source": source,
        "total": len(parsed),
        "counts": dict(counts),
        "warnings": warnings,
        "has_deal_id": False,
        "rows": parsed,
        "preview": parsed[:MAX_PREVIEW_ROWS],
    }


def import_mcp_trades(
    db: Session, rows: list[dict[str, Any]], source: str = "tzzb"
) -> dict[str, Any]:
    """把投资账本的资金流水落库。同一行重复导入不会变成两笔。"""
    preview = parse_mcp_money_history(rows, source=source)
    result = _store_trades(db, preview["rows"], source=source)
    result["total"] = preview["total"]
    result["counts"] = preview["counts"]
    result["warnings"] = preview["warnings"]
    return result


def parse_mcp_positions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """认投资账本的持仓快照。

    快照里的代码自带市场：五位是港股，六位是 A 股。
    """
    holdings: list[dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("stockCode") or raw.get("code") or "").strip()
        name = str(raw.get("stockName") or raw.get("name") or "").strip()
        if not code:
            continue
        market, resolved = _market_code(code)
        shares = _num(raw.get("holdQuantity", raw.get("shares")))
        cost_price = _num(raw.get("costPrice", raw.get("cost_price")))
        market_value = _num(raw.get("marketValue", raw.get("market_value")))
        holdings.append(
            {
                "market": market or "A",
                "code": resolved or code,
                "name": name,
                "shares": shares,
                "cost_price": cost_price,
                "market_value": market_value,
            }
        )
    return holdings


def import_mcp_positions(
    db: Session,
    rows: list[dict[str, Any]],
    as_of: str = "",
    source: str = "tzzb",
) -> dict[str, Any]:
    """存一份持仓快照。同一天同一来源再存一次就是覆盖。"""
    holdings = parse_mcp_positions(rows)
    day = _trade_date(as_of) or date.today().isoformat()
    stale = db.scalars(
        select(PositionSnapshot).where(
            PositionSnapshot.as_of == day, PositionSnapshot.source == source
        )
    ).all()
    for row in stale:
        db.delete(row)
    for item in holdings:
        db.add(
            PositionSnapshot(
                market=item["market"],
                code=item["code"],
                name=item["name"],
                shares=item["shares"] or 0.0,
                cost_price=item["cost_price"],
                market_value=item["market_value"],
                as_of=day,
                source=source,
            )
        )
    if not holdings:
        # 空快照也要记下来：券商说「我什么都没持有」也是一种事实，
        # 不能当成「没有快照」又退回流水去推算
        db.add(
            PositionSnapshot(
                market="",
                code="",
                name="",
                shares=0.0,
                as_of=day,
                source=source,
            )
        )
    db.commit()
    _snapshot_positions(db, holdings, day)
    return {"as_of": day, "source": source, "holdings": len(holdings)}


def latest_position_snapshot(db: Session) -> dict[str, Any] | None:
    """最近一次券商持仓快照。有快照就以它为准。"""
    latest = db.scalar(select(func.max(PositionSnapshot.as_of)))
    if not latest:
        return None
    rows = db.scalars(
        select(PositionSnapshot).where(PositionSnapshot.as_of == latest)
    ).all()
    if not rows:
        return None
    return {
        "as_of": latest,
        "source": rows[0].source,
        "holdings": [
            {
                "market": row.market,
                "code": row.code,
                "name": row.name,
                "shares": row.shares,
                "cost_price": row.cost_price,
                "market_value": row.market_value,
            }
            for row in rows
            if row.code
        ],
    }


def _apply_manual_overlay(
    rows: list[Trade], shares: float, cost: float
) -> tuple[float, float, str, str, int]:
    """把快照日之后手动记的交易叠到持仓上。

    返回 (股数, 成本, 首次手动买入日, 最后一笔日期, 有效笔数)。
    成本口径和流水一致：价格×股数，手续费单独记着、不摊进成本。
    """
    first_day = ""
    last_day = ""
    applied = 0
    for row in rows:
        quantity = abs(row.shares or 0.0)
        price = row.price or 0.0
        if row.side in {"buy", "add"}:
            shares += quantity
            cost += price * quantity
        elif row.side in {"sell", "reduce"}:
            if shares > 1e-6:
                average = cost / shares
                cost = max(0.0, cost - average * quantity)
            shares -= quantity
        elif row.side == "split":
            shares += quantity
        else:
            continue
        applied += 1
        if row.trade_date:
            if not first_day and row.side in {"buy", "add"}:
                first_day = row.trade_date
            last_day = max(last_day, row.trade_date)
    return shares, cost, first_day, last_day, applied


def _positions_from_snapshot(
    db: Session, snapshot: dict[str, Any]
) -> list[dict[str, Any]]:
    """按券商快照算持仓：股数和成本是券商的，累计买入还是流水的。

    快照没提到的票有两种：账本里见过这只票但券商说没持有（那就没有），
    以及账本里根本没这只票、只有我手动记的账（那就照样算进持仓——
    手动记的是事实，不能因为有了快照就被吞掉）。

    快照日之后手动记录的交易叠在快照上（严格大于：快照当天的成交视作
    已经包含在快照里，不能同一笔算两遍）。来源以 manual 开头的手动记录都算，
    包括后来被流水认领成 manual+tzzb 的那些。
    """
    rows = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date, Trade.id)
    ).all()
    gross: dict[tuple[str, str], float] = defaultdict(float)
    first_buy: dict[tuple[str, str], str] = {}
    last_date: dict[tuple[str, str], str] = {}
    flow_shares: dict[tuple[str, str], float] = defaultdict(float)
    flow_cost: dict[tuple[str, str], float] = defaultdict(float)
    ledger_codes: set[str] = set()
    code_market: dict[str, str] = {}
    names: dict[str, str] = {}
    manual_after: list[Trade] = []
    for row in rows:
        key = (row.market, row.code)
        quantity = abs(row.shares or 0.0)
        if row.side in {"buy", "add"}:
            # 快照当天的成交视作已包含在快照里（与下面 overlay 严格大于一致），
            # 「累计买入」不能再把它算一遍，否则股数/成本没叠而投入叠了。
            if row.trade_date != snapshot["as_of"]:
                gross[key] += row.amount or (row.price or 0.0) * quantity
            flow_shares[key] += quantity
            flow_cost[key] += (row.price or 0.0) * quantity
            if not first_buy.get(key):
                first_buy[key] = row.trade_date
        elif row.side in {"sell", "reduce"}:
            if flow_shares[key] > 1e-6:
                average = flow_cost[key] / flow_shares[key]
                flow_cost[key] = max(0.0, flow_cost[key] - average * quantity)
            flow_shares[key] -= quantity
        if row.trade_date:
            last_date[key] = max(last_date.get(key, ""), row.trade_date)
        if row.name:
            names[row.code] = row.name
        if row.source.startswith("tzzb") or row.source.endswith("+tzzb"):
            ledger_codes.add(row.code)
        if (
            row.source.startswith("manual")
            and row.trade_date
            and row.trade_date > snapshot["as_of"]
            and row.side in POSITION_SIDES
        ):
            manual_after.append(row)
        if row.market == "HK" or row.code not in code_market:
            code_market[row.code] = row.market
    overlay: dict[tuple[str, str], list[Trade]] = defaultdict(list)
    for row in manual_after:
        market = "HK" if code_market.get(row.code) == "HK" else row.market
        overlay[(market, row.code)].append(row)
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in snapshot["holdings"]:
        code = item["code"]
        market = item["market"]
        # 市场不能只看代码位数：账本里这只票是港股，就是港股
        if code_market.get(code) == "HK":
            market = "HK"
        key = (market, code)
        seen.add(key)
        shares = item["shares"] or 0.0
        cost_price = item["cost_price"]
        cost = shares * cost_price if cost_price else 0.0
        note = ""
        manual_applied = 0
        overlay_rows = overlay.get(key, [])
        if overlay_rows:
            shares, cost, extra_first, extra_last, manual_applied = (
                _apply_manual_overlay(overlay_rows, shares, cost)
            )
            if extra_first and not first_buy.get(key):
                first_buy[key] = extra_first
            if extra_last:
                last_date[key] = max(last_date.get(key, ""), extra_last)
            if manual_applied:
                note = f"含手动交易 {manual_applied} 笔"
            if shares <= 1e-6:
                # 快照之后被我手动卖光了
                continue
        invested = gross.get(key, 0.0)
        invested_source = "flow" if invested else "snapshot"
        if not invested:
            invested = cost
        average_cost = round(cost / shares, 3) if manual_applied and shares > 1e-6 else None
        if average_cost is None and cost_price:
            average_cost = round(cost_price, 3)
        result.append(
            {
                "market": market,
                "code": code,
                "name": item["name"],
                "shares": round(shares, 2),
                "cost": round(cost, 2),
                "avg_cost": average_cost,
                "invested": round(invested, 2),
                "invested_source": invested_source,
                "invested_total": round(cost, 2),
                "market_value": item["market_value"],
                "first_buy_date": first_buy.get(key, ""),
                "last_date": last_date.get(key, "") or snapshot["as_of"],
                "note": note,
                "source": "snapshot",
                "as_of": snapshot["as_of"],
            }
        )
    candidates: dict[tuple[str, str], float] = dict(flow_shares)
    for key in overlay:
        candidates.setdefault(key, 0.0)
    for (market, code), shares in candidates.items():
        if (market, code) in seen:
            continue
        if code in ledger_codes:
            # 账本里见过这只票，券商说没持有：只有快照之后手动记的才认
            overlay_rows = overlay.get((market, code), [])
            if not overlay_rows:
                continue
            net, cost, extra_first, extra_last, applied = _apply_manual_overlay(
                overlay_rows, 0.0, 0.0
            )
            if net <= 1e-6:
                continue
            result.append(
                {
                    "market": market,
                    "code": code,
                    "name": next((row.name for row in reversed(overlay_rows) if row.name), "")
                    or names.get(code, ""),
                    "shares": round(net, 2),
                    "cost": round(cost, 2),
                    "avg_cost": round(cost / net, 3) if net else None,
                    "invested": round(gross.get((market, code), cost), 2),
                    "invested_source": "flow",
                    "invested_total": round(cost, 2),
                    "market_value": None,
                    "first_buy_date": extra_first or first_buy.get((market, code), ""),
                    "last_date": extra_last
                    or last_date.get((market, code), "")
                    or snapshot["as_of"],
                    "note": f"含手动交易 {applied} 笔",
                    "source": "manual",
                    "as_of": snapshot["as_of"],
                }
            )
            continue
        if shares <= 1e-6:
            continue
        cost = flow_cost[(market, code)]
        result.append(
            {
                "market": market,
                "code": code,
                "name": names.get(code, ""),
                "shares": round(shares, 2),
                "cost": round(cost, 2),
                "avg_cost": round(cost / shares, 3) if shares else None,
                "invested": round(gross.get((market, code), cost), 2),
                "invested_source": "flow",
                "invested_total": round(cost, 2),
                "market_value": None,
                "first_buy_date": first_buy.get((market, code), ""),
                "last_date": last_date.get((market, code), "") or snapshot["as_of"],
                "note": "",
                "source": "manual",
                "as_of": snapshot["as_of"],
            }
        )
    result.sort(key=lambda item: item["invested"], reverse=True)
    return result

def record_trade(
    db: Session,
    *,
    market: str,
    code: str,
    side: str,
    trade_date: str,
    price: float | None = None,
    shares: float | None = None,
    fee: float | None = None,
    reason: str = "",
    name: str = "",
    account: str = ACCOUNT_REAL,
) -> dict[str, Any]:
    """手动记一笔。手续费单独记，不计入成交金额和成本。

    account=sim 是训练场模拟记录：不写实盘画像快照；模拟规则的校验在 training.py。
    """
    if account not in (ACCOUNT_REAL, ACCOUNT_SIM):
        raise TradeImportError("账户只能是 real 或 sim")
    allowed = ("buy", "add", "sell", "reduce", "hold", "note")
    if side not in allowed:
        raise TradeImportError(f"动作只能是：{'、'.join(allowed)}")
    if not code.strip():
        raise TradeImportError("代码不能为空")
    day = _trade_date(trade_date)
    if not day:
        raise TradeImportError("日期认不出来，要 YYYY-MM-DD")
    market_code = _market_code(code)
    resolved_market = market_code[0] or market
    resolved_code = market_code[1] or code.strip()
    quantity = abs(shares) if shares is not None else None
    if fee is not None and fee < 0:
        raise TradeImportError("手续费不能是负数")
    row = Trade(
        market=resolved_market,
        code=resolved_code,
        name=name,
        side=side,
        trade_date=day,
        price=price,
        shares=quantity,
        amount=price * quantity if price is not None and quantity is not None else None,
        fee=round(fee, 2) if fee is not None else None,
        reason=reason,
        account=account,
        source="manual",
        fingerprint="",
    )
    db.add(row)
    db.commit()
    if account == ACCOUNT_REAL:
        save_profile_snapshot(db, model="manual")
    return trade_json(row)


def _manual_trade(db: Session, trade_id: int, verb: str) -> Trade:
    """取一笔手动记录：导入的流水不能改 / 删，只有手动记录的可以。"""
    row = db.get(Trade, trade_id)
    if row is None:
        raise TradeNotFound("这笔交易不存在")
    if not (row.source or "").startswith("manual"):
        raise TradeNotManual(f"导入的流水不能{verb}，只能{verb}手动记录的交易")
    return row


def update_trade(
    db: Session,
    trade_id: int,
    *,
    side: str,
    trade_date: str,
    price: float | None = None,
    shares: float | None = None,
    fee: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """改一笔手动记的交易：股票不变，只改动作 / 日期 / 价格 / 股数 / 手续费 / 理由。

    成交金额按 价格 × 股数 重算；手续费仍单独记，不进金额和成本。
    被流水认领过的（manual+tzzb / manual+csv:*）也能改，来源和指纹不动。
    """
    row = _manual_trade(db, trade_id, "改")
    allowed = ("buy", "add", "sell", "reduce", "hold", "note")
    if side not in allowed:
        raise TradeImportError(f"动作只能是：{'、'.join(allowed)}")
    day = _trade_date(trade_date)
    if not day:
        raise TradeImportError("日期认不出来，要 YYYY-MM-DD")
    quantity = abs(shares) if shares is not None else None
    if fee is not None and fee < 0:
        raise TradeImportError("手续费不能是负数")
    row.side = side
    row.trade_date = day
    row.price = price
    row.shares = quantity
    row.amount = price * quantity if price is not None and quantity is not None else None
    row.fee = round(fee, 2) if fee is not None else None
    row.reason = reason
    db.commit()
    if row.account != ACCOUNT_SIM:
        save_profile_snapshot(db, model="manual")
    return trade_json(row)


def delete_trade(db: Session, trade_id: int) -> dict[str, Any]:
    """删掉一笔手动记的交易。导入的流水不能删。

    持仓与画像是按库里的交易现算的，删完自然跟着变；被流水认领过的那笔
    删掉后，下次导入同一笔流水会重新入库（券商对账单说它确实发生过）。
    """
    row = _manual_trade(db, trade_id, "删")
    account = row.account
    db.delete(row)
    db.commit()
    if account != ACCOUNT_SIM:
        save_profile_snapshot(db, model="manual")
    return {"ok": True}


def trade_json(row: Trade) -> dict[str, Any]:
    return {
        "id": row.id,
        "market": row.market,
        "code": row.code,
        "name": row.name,
        "side": row.side,
        "trade_date": row.trade_date,
        "price": row.price,
        "shares": row.shares,
        "amount": row.amount,
        "fee": row.fee,
        "reason": row.reason,
        "source": row.source,
        "account": row.account or ACCOUNT_REAL,
        "reason_tag": row.reason_tag or "",
        "horizon": row.horizon or "",
        "invalidation": row.invalidation or "",
        "context": json.loads(row.context_json) if row.context_json else None,
    }


def list_trades(
    db: Session, *, limit: int = 200, account: str = ACCOUNT_REAL
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(Trade)
        .where(Trade.account == account)
        .order_by(Trade.trade_date.desc(), Trade.id.desc())
        .limit(limit)
    ).all()
    return [trade_json(row) for row in rows]


def positions(db: Session) -> list[dict[str, Any]]:
    """当前持仓：有券商快照就以快照为准，没有才按流水推算。

    流水只有窗口内的买卖，算不出现在的持仓——换券商调整过成本和数量、拆股送股，
    都没一条流水记着。所以持仓以券商快照为准，流水只负责讲行为。
    """
    snapshot = latest_position_snapshot(db)
    if snapshot:
        return _positions_from_snapshot(db, snapshot)
    rows = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date, Trade.id)
    ).all()
    book: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row.market, row.code)
        entry = book.setdefault(
            key,
            {
                "market": row.market,
                "code": row.code,
                "name": row.name,
                "shares": 0.0,
                "cost": 0.0,
                # invested 是累计买入额，cost 是当前还压着的成本：两个数不一样
                "invested": 0.0,
                "first_buy_date": "",
                "last_date": row.trade_date,
                "note": "",
            },
        )
        if row.name:
            entry["name"] = row.name
        if row.trade_date:
            entry["last_date"] = max(entry["last_date"], row.trade_date)
        # 有的券商把卖出数量导出成负数：一律取绝对值，方向看 side
        quantity = abs(row.shares or 0.0)
        if row.side in {"buy", "add"}:
            entry["shares"] += quantity
            entry["cost"] += (row.price or 0.0) * quantity
            entry["invested"] += row.amount or (row.price or 0.0) * quantity
            if not entry["first_buy_date"]:
                entry["first_buy_date"] = row.trade_date
        elif row.side in {"sell", "reduce"}:
            # 按移动加权扣成本：卖掉的份额按当时均价出掉
            average = entry["cost"] / entry["shares"] if entry["shares"] > 1e-6 else 0.0
            entry["cost"] = max(0.0, entry["cost"] - average * quantity)
            entry["shares"] -= quantity
        elif row.side == "split":
            # 送转：股数变多、总成本不变，每股成本自己摊薄
            entry["shares"] += quantity

    result: list[dict[str, Any]] = []
    for entry in book.values():
        if abs(entry["shares"]) < 1e-6:
            continue
        avg = round(entry["cost"] / entry["shares"], 3) if entry["shares"] else None
        entry["avg_cost"] = avg
        entry["shares"] = round(entry["shares"], 2)
        entry["invested"] = round(entry["invested"], 2)
        entry["invested_total"] = round(entry["cost"], 2)
        entry["market_value"] = None
        if entry["shares"] < 0:
            entry["note"] = "卖出数量超过买入：流水里可能有没导进来的买入"
        result.append(entry)
    result.sort(key=lambda item: item["invested"], reverse=True)
    return result


def _holding_stats(trades: list[Trade]) -> dict[str, Any]:
    """卖出按先进先出配对：持有天数和卖出时的收益。"""
    lots: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    holding_days: list[int] = []
    realized: list[float] = []
    for row in trades:
        key = (row.market, row.code)
        # 有的券商把卖出数量导出成负数：一律取绝对值
        quantity = abs(row.shares or 0.0)
        if row.side in {"buy", "add"} and quantity:
            lots[key].append({"shares": quantity, "price": row.price, "date": row.trade_date})
        elif row.side in {"sell", "reduce"} and quantity:
            remaining = quantity
            while remaining > 1e-6 and lots[key]:
                lot = lots[key][0]
                take = min(remaining, lot["shares"])
                try:
                    held = (
                        date.fromisoformat(row.trade_date) - date.fromisoformat(lot["date"])
                    ).days
                    holding_days.append(held)
                except ValueError:
                    pass
                if lot["price"] and row.price:
                    realized.append(round((row.price / lot["price"] - 1) * 100, 2))
                lot["shares"] -= take
                remaining -= take
                if lot["shares"] <= 1e-6:
                    lots[key].pop(0)
        elif row.side == "split" and quantity:
            # 送转：未卖出的批次按同一比例摊薄，否则送转后的收益率会算歪
            held = sum(lot["shares"] for lot in lots[key])
            if held > 1e-6:
                factor = (held + quantity) / held
                for lot in lots[key]:
                    lot["shares"] *= factor
                    if lot["price"]:
                        lot["price"] = lot["price"] / factor

    def _median(values: list[float]) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return float(ordered[middle])
        return round((ordered[middle - 1] + ordered[middle]) / 2, 1)

    return {
        "holding_days_median": _median(holding_days),
        "holding_days_max": max(holding_days) if holding_days else None,
        "closed_count": len(holding_days),
        "realized_avg_pct": round(sum(realized) / len(realized), 2) if realized else None,
        "realized_win_rate": (
            round(sum(1 for value in realized if value > 0) / len(realized) * 100, 1)
            if realized
            else None
        ),
    }


def _point_in_time_percentile(
    db: Session, market: str, code: str, on_date: str, field: str
) -> float | None:
    """那一天买的时候，PE/PB 在自己近三年历史里排第几百分位。

    只看最近三年：更早的样本不该影响现在的分位判断。
    """
    try:
        end = date.fromisoformat(on_date)
    except ValueError:
        return None
    start = (end - timedelta(days=PERCENTILE_WINDOW_DAYS)).isoformat()
    rows = db.execute(
        select(getattr(ValuationSample, field))
        .where(
            ValuationSample.market == market,
            ValuationSample.code == code,
            ValuationSample.date >= start,
            ValuationSample.date <= on_date,
        )
        .order_by(ValuationSample.date)
    ).all()
    values = [row[0] for row in rows if row[0] is not None and row[0] > 0]
    if len(values) < MIN_SAMPLES:
        return None
    current = values[-1]
    below = sum(1 for value in values if value <= current)
    return round(below / len(values) * 100, 1)


def valuation_percentile(
    db: Session, market: str, code: str, on_date: str, field: str = "pe"
) -> float | None:
    """公开入口：某只票在那天（含）之前的估值分位。

    样本不够时返回空——宁可不给数，也不给一个看起来很准的错数。
    """
    return _point_in_time_percentile(db, market, code, on_date, field)


def _industry_map(db: Session) -> dict[tuple[str, str], str]:
    rows = db.execute(
        select(SecurityIndustry.market, SecurityIndustry.code, SecurityIndustry.level1)
    ).all()
    return {(row[0], row[1]): (row[2] or "") for row in rows}


def _research_map(db: Session) -> dict[tuple[str, str], list[str]]:
    """每只票有哪些研报、什么时候出的：用来算「深研后几天下的手」。"""
    securities = {
        row.id: (row.market, row.code)
        for row in db.scalars(select(Security)).all()
    }
    mapping: dict[tuple[str, str], list[str]] = defaultdict(list)
    # 只算真正的研报；转判断点时建的 research_watch 占位不算「出过研报」
    query = select(Analysis.security_id, Analysis.created_at).where(
        Analysis.analysis_type == "deep_research"
    )
    for security_id, created_at in db.execute(query).all():
        key = securities.get(security_id)
        if key is None:
            continue
        mapping[key].append(created_at.date().isoformat() if created_at else "")
    return mapping


def behavior_features(db: Session) -> dict[str, Any]:
    """本地统计出的行为事实。这是画像的原料，也是唯一允许出网的东西。"""
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account == ACCOUNT_REAL)
            .order_by(Trade.trade_date, Trade.id)
        ).all()
    )
    buys = [row for row in trades if row.side in {"buy", "add"}]
    sells = [row for row in trades if row.side in {"sell", "reduce"}]
    holds = [row for row in trades if row.side == "hold"]
    book = positions(db)
    industries = _industry_map(db)
    research = _research_map(db)

    pe_percentiles: list[float] = []
    pb_percentiles: list[float] = []
    industry_counter: dict[str, int] = defaultdict(int)
    research_gap: list[int] = []
    for row in buys:
        percent = _point_in_time_percentile(db, row.market, row.code, row.trade_date, "pe")
        if percent is not None:
            pe_percentiles.append(percent)
        percent = _point_in_time_percentile(db, row.market, row.code, row.trade_date, "pb")
        if percent is not None:
            pb_percentiles.append(percent)
        industry = industries.get((row.market, row.code), "")
        if industry:
            industry_counter[industry] += 1
        for stamp in research.get((row.market, row.code), []):
            if not stamp:
                continue
            try:
                gap = (date.fromisoformat(row.trade_date) - date.fromisoformat(stamp)).days
            except ValueError:
                continue
            if 0 <= gap <= 365:
                research_gap.append(gap)

    def _median(values: list[float]) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return float(ordered[middle])
        return round((ordered[middle - 1] + ordered[middle]) / 2, 1)

    dates = [row.trade_date for row in trades if row.trade_date]
    stats = _holding_stats(trades)
    invested = sum(item["invested"] for item in book)
    return {
        "trade_count": len(trades),
        "buy_count": len(buys),
        "sell_count": len(sells),
        "hold_count": len(holds),
        "position_count": len(book),
        "first_trade_date": min(dates) if dates else "",
        "last_trade_date": max(dates) if dates else "",
        "invested_total": round(invested, 2),
        "pe_percentile_median": _median(pe_percentiles),
        "pe_percentile_covered": len(pe_percentiles),
        "pb_percentile_median": _median(pb_percentiles),
        "pe_cheap_share": (
            round(sum(1 for value in pe_percentiles if value <= 30) / len(pe_percentiles) * 100, 1)
            if pe_percentiles
            else None
        ),
        "industries": dict(sorted(industry_counter.items(), key=lambda item: -item[1])[:8]),
        "research_gap_median": _median(research_gap),
        "research_gap_count": len(research_gap),
        **stats,
    }


def real_review_facts(db: Session) -> dict[str, Any]:
    """实盘复盘事实：只统计实盘流水（FIFO 配对）+ 当前持仓，与「我的画像」同口径。

    只查本地库、不做逐笔估值分位查询，复盘页打开就能出数；模拟流水不混进来。
    """
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account == ACCOUNT_REAL)
            .order_by(Trade.trade_date, Trade.id)
        ).all()
    )
    buys = [row for row in trades if row.side in {"buy", "add"}]
    sells = [row for row in trades if row.side in {"sell", "reduce"}]
    book = positions(db)
    dates = [row.trade_date for row in trades if row.trade_date]
    stats = _holding_stats(trades)
    return {
        "trade_count": len(trades),
        "buy_count": len(buys),
        "sell_count": len(sells),
        "position_count": len(book),
        "first_trade_date": min(dates) if dates else "",
        "last_trade_date": max(dates) if dates else "",
        **stats,
    }


def profile_summary(features: dict[str, Any]) -> str:
    """本地画像：只说事实，不评价对错，不给建议。"""
    lines: list[str] = []
    if not features.get("trade_count"):
        return "还没有交易记录。先导入一份券商流水，我就能看出你的习惯。"
    lines.append(
        f"一共 {features['trade_count']} 笔记录：买 {features['buy_count']} 笔、"
        f"卖 {features['sell_count']} 笔，当前持有 {features['position_count']} 只。"
    )
    if features.get("first_trade_date"):
        lines.append(f"最早一笔在 {features['first_trade_date']}。")
    median = features.get("pe_percentile_median")
    if median is not None:
        cheap = features.get("pe_cheap_share")
        extra = f"，其中 {cheap}% 在 30% 分位以下" if cheap is not None else ""
        lines.append(f"买入时 PE 三年分位的中位数是 {median}%{extra}。")
    else:
        lines.append("估值分位还算不出来（历史样本不够），等积累些交易再统计。")
    held = features.get("holding_days_median")
    if held is not None:
        longest = features.get("holding_days_max")
        extra = f"，最长 {longest} 天" if longest else ""
        lines.append(f"卖出配对的平均持有 {held} 天{extra}。")
    realized = features.get("realized_avg_pct")
    if realized is not None:
        win = features.get("realized_win_rate")
        extra = f"，胜率 {win}%" if win is not None else ""
        lines.append(f"卖出时相对买入价平均 {realized}%{extra}。")
    industries = features.get("industries") or {}
    if industries:
        top = "、".join(f"{name}（{count} 笔）" for name, count in list(industries.items())[:3])
        lines.append(f"买得最多的行业：{top}。")
    gap = features.get("research_gap_median")
    if gap is not None and features.get("research_gap_count"):
        lines.append(f"买之前有研报记录的，中位 {gap} 天下手。")
    return "\n".join(lines)


# 出网范围。用户拍板的是「原始流水全给模型」（方案 C）。
# 想收窄就把这里改成 "stats"：只有聚合统计，没有代码、没有金额。
OUTBOUND_SCOPE = "raw"


def save_profile_snapshot(db: Session, model: str = "local") -> dict[str, Any]:
    """存一份画像快照：特征 + 一段人话。"""
    features = behavior_features(db)
    row = ProfileSnapshot(
        trade_count=features["trade_count"],
        features_json=json.dumps(features, ensure_ascii=False),
        summary=profile_summary(features),
        model=model,
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id,
        "trade_count": row.trade_count,
        "summary": row.summary,
        "model": row.model,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def latest_profile(db: Session) -> dict[str, Any] | None:
    """最近一次画像快照。"""
    row = db.scalars(
        select(ProfileSnapshot).order_by(ProfileSnapshot.id.desc()).limit(1)
    ).first()
    if row is None:
        return None
    try:
        features = json.loads(row.features_json or "{}")
    except json.JSONDecodeError:
        features = {}
    return {
        "id": row.id,
        "trade_count": row.trade_count,
        "features": features,
        "summary": row.summary,
        "model": row.model,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def profile_payload(
    db: Session, scope: str | None = None, max_trades: int = 300
) -> dict[str, Any]:
    """允许发给模型的部分。

    scope=stats：只有聚合统计，没有代码、没有金额。
    scope=raw：原始流水全给（用户选的方案 C）。

    max_trades：一次带多少笔原始流水。流水可能有几千笔，全塞进每次研报
    会把材料挤爆；带最近这些已经够模型看出习惯，更早的留在库里。
    """
    chosen = scope or OUTBOUND_SCOPE
    features = behavior_features(db)
    payload: dict[str, Any] = {"features": features, "summary": profile_summary(features)}
    if chosen == "raw":
        trades = list_trades(db, limit=max_trades)
        payload["trades"] = trades
        payload["trades_total"] = (
            db.scalar(
                select(func.count())
                .select_from(Trade)
                .where(Trade.account == ACCOUNT_REAL)
            )
            or 0
        )
        payload["positions"] = positions(db)
    else:
        # stats 口径不能夹带金额：总额、均价这些都去掉
        payload["features"] = {
            key: value
            for key, value in features.items()
            if key not in {"invested_total"}
        }
    return payload
