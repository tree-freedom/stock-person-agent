"""全市场行业归属：东财 datacenter 的 F10 公司概况，取申万一级。

为什么用 datacenter 而不是 push2：两者是东财的两套 WAF，push2 对本机 IP 限流
（rc 102），datacenter-web 不受影响。被否掉的其它源：baostock 部署机连不上它的
10030 端口；同花顺板块页翻过 5 页就 403；新浪那套行业分类只覆盖一半个股。

口径：BOARD_NAME_LEVEL 形如「银行-银行Ⅱ-股份制银行Ⅲ」，取申万一级。同一个报表里
还有证监会二级和东财三级，但"行业"在 A 股语境里默认指申万一级，筛选粒度按它做。

拉不到就整批返回空表：行业退回"未知"，跟以前一样，漏斗不因为行业挂掉。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT_NAME = "RPT_F10_BASIC_ORGINFO"
COLUMNS = "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME_LEVEL"
PAGE_SIZE = 1000
# 报表总共 25 页（2.4 万行，含新三板）。上限只是防 pages 字段离谱时的兜底。
MAX_PAGES = 200
# 串行请求之间留个间隔，别把 datacenter 打出风控
REQUEST_INTERVAL = 0.15
CACHE_TTL_SECONDS = 6 * 3600
# 拉失败只缓存 5 分钟：一次网络抖动不该让行业字段空一整天
FAILURE_TTL_SECONDS = 300
# 行业映射是整批可用才可用：只拿到一半会让"只看某行业"漏掉没映射上的票
MIN_MAPPED = 4000

# 申万一级行业（2021 标准）共 31 个。写死在这里，页面列选项就不用等网络。
SW_LEVEL1: tuple[str, ...] = (
    "农林牧渔",
    "基础化工",
    "钢铁",
    "有色金属",
    "电子",
    "家用电器",
    "食品饮料",
    "纺织服饰",
    "轻工制造",
    "医药生物",
    "公用事业",
    "交通运输",
    "房地产",
    "商贸零售",
    "社会服务",
    "综合",
    "建筑材料",
    "建筑装饰",
    "电力设备",
    "国防军工",
    "计算机",
    "传媒",
    "通信",
    "银行",
    "非银金融",
    "汽车",
    "机械设备",
    "煤炭",
    "石油石化",
    "环保",
    "美容护理",
)

# (过期时间, 映射)
_cache: tuple[float, dict[str, str]] | None = None
_lock = threading.Lock()


def _session():
    import requests

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    return session


def _get_page(session, page: int) -> dict[str, Any]:
    response = session.get(
        DATACENTER_URL,
        params={
            "reportName": REPORT_NAME,
            "columns": COLUMNS,
            "source": "HSF10",
            "client": "PC",
            # 排序固定，翻页才不会重复或漏行
            "sortColumns": "SECURITY_CODE",
            "sortTypes": "1",
            "pageNumber": str(page),
            "pageSize": str(PAGE_SIZE),
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def _levels(value: str) -> tuple[str, str | None, str | None]:
    """BOARD_NAME_LEVEL → (申万一级, 二级, 三级)。

    形如「有色金属-工业金属-铝」：三段就是三级。老分类名（电子设备、信息技术）
    不在申万一级名单里，一级退回第一段。
    """
    parts = [part.strip() for part in value.split("-") if part.strip()]
    if not parts:
        return "", None, None
    level1 = next((part for part in parts if part in SW_LEVEL1), parts[0])
    level2 = parts[1] if len(parts) > 1 else None
    level3 = parts[2] if len(parts) > 2 else None
    return level1, level2, level3


def _parse(payload: dict[str, Any]) -> dict[str, tuple[str, str | None, str | None]]:
    result = payload.get("result") or {}
    rows = result.get("data") or []
    mapping: dict[str, tuple[str, str | None, str | None]] = {}
    for row in rows:
        secucode = str(row.get("SECUCODE") or "")
        if not secucode.endswith((".SZ", ".SH", ".BJ")):
            continue
        code = str(row.get("SECURITY_CODE") or "").strip()
        levels = _levels(str(row.get("BOARD_NAME_LEVEL") or ""))
        if code and levels[0]:
            mapping[code] = levels
    return mapping


def _fetch() -> dict[str, tuple[str, str | None, str | None]]:
    session = _session()
    try:
        first = _get_page(session, 1)
    except Exception as exc:  # noqa: BLE001 - 行业是锦上添花，不能让漏斗因为它挂掉
        logger.warning("拉行业分类失败：%s", exc)
        return {}
    total_pages = int((first.get("result") or {}).get("pages") or 1)
    if total_pages > MAX_PAGES:
        logger.warning("行业分类报表有 %d 页，超出上限，整批放弃", total_pages)
        return {}
    mapping = _parse(first)
    for page in range(2, total_pages + 1):
        try:
            payload = _get_page(session, page)
        except Exception as exc:  # noqa: BLE001
            logger.warning("拉行业分类第 %d 页失败：%s", page, exc)
            return {}
        mapping.update(_parse(payload))
        time.sleep(REQUEST_INTERVAL)
    if len(mapping) < MIN_MAPPED:
        logger.warning("行业分类只拿到 %d 只，整批按「未知」处理", len(mapping))
        return {}
    logger.info("行业分类拿到 %d 只（申万三级，%d 页）", len(mapping), total_pages)
    return mapping


def industry_levels(force: bool = False) -> dict[str, tuple[str, str | None, str | None]]:
    """6 位代码 → (申万一级, 二级, 三级)。成功缓存 6 小时，失败只缓存 5 分钟。

    和 industry_map 共用同一次抓取：多级只是把同一份结果拆得更细，不多发请求。
    """
    global _cache
    now = time.time()
    with _lock:
        if not force and _cache and now < _cache[0]:
            return _cache[1]
        mapping = _fetch()
        ttl = CACHE_TTL_SECONDS if mapping else FAILURE_TTL_SECONDS
        _cache = (now + ttl, mapping)
        return mapping


def industry_map(force: bool = False) -> dict[str, str]:
    """6 位代码 → 申万一级。筛选器的「所处行业」列用的就是它。"""
    return {code: level1 for code, (level1, _l2, _l3) in industry_levels(force).items()}


def prefetch() -> None:
    """启动时后台拉一次，别让第一个请求干等二十秒。"""

    def _job() -> None:
        try:
            industry_map()
        except Exception:  # noqa: BLE001 - 预热失败不影响服务
            logger.warning("预取行业分类失败", exc_info=True)

    threading.Thread(target=_job, daemon=True).start()
