"""行业归属映射：口径、覆盖面、拉不到时的退路。

锁的是两件事：申万一级的取法不能变（变了对不上申万的标准分类），以及数据源
挂掉时必须整批放弃——只拿到一半会让"只看某行业"漏掉没映射上的票。
"""

from __future__ import annotations

import pandas as pd
import pytest

from stock_agent.sources import industry, market


def test_levels_take_sw_first_segment() -> None:
    """三段就是三级：申万一级、二级、三级。"""
    assert industry._levels("银行-银行Ⅱ-股份制银行Ⅲ") == ("银行", "银行Ⅱ", "股份制银行Ⅲ")
    assert industry._levels("食品饮料-白酒Ⅱ-白酒Ⅲ") == ("食品饮料", "白酒Ⅱ", "白酒Ⅲ")
    assert industry._levels("电力设备-电池-锂电池") == ("电力设备", "电池", "锂电池")
    assert industry._levels("") == ("", None, None)


def test_levels_keep_legacy_name_when_not_in_standard_list() -> None:
    """老分类名不在申万一级名单里，一级退回第一段，别硬套成别的行业。"""
    assert industry._levels("电气设备-电源设备-储能设备") == (
        "电气设备",
        "电源设备",
        "储能设备",
    )


def test_parse_keeps_a_shares_with_industry_only() -> None:
    payload = {
        "result": {
            "data": [
                {
                    "SECUCODE": "000001.SZ",
                    "SECURITY_CODE": "000001",
                    "BOARD_NAME_LEVEL": "银行-银行Ⅱ-股份制银行Ⅲ",
                },
                {
                    "SECUCODE": "830799.NQ",
                    "SECURITY_CODE": "830799",
                    "BOARD_NAME_LEVEL": "综合-综合",
                },
                {
                    "SECUCODE": "600519.SH",
                    "SECURITY_CODE": "600519",
                    "BOARD_NAME_LEVEL": "",
                },
            ]
        }
    }
    assert industry._parse(payload) == {"000001": ("银行", "银行Ⅱ", "股份制银行Ⅲ")}


def test_sw_level1_is_the_standard_31() -> None:
    assert len(industry.SW_LEVEL1) == 31
    for name in ("银行", "电子", "医药生物", "非银金融"):
        assert name in industry.SW_LEVEL1


def test_industry_series_prefers_mapping_over_stale_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market, "industry_map", lambda: {"600519": "食品饮料"})
    frame = pd.DataFrame({"代码": ["600519", "600036"], "所属行业": ["未知", "银行"]})
    assert market._industry_series(frame).tolist() == ["食品饮料", "银行"]


def test_industry_series_keeps_existing_when_source_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """行业映射整批不可用时保留原值，不能把整列洗成"未知"。"""
    monkeypatch.setattr(market, "industry_map", lambda: {})
    frame = pd.DataFrame({"代码": ["600036"], "所属行业": ["银行"]})
    assert market._industry_series(frame).tolist() == ["银行"]


def test_industry_map_still_returns_level1_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """筛选器的「所处行业」列只认一级：多级解析不能把它带偏。"""
    monkeypatch.setattr(
        industry,
        "_fetch",
        lambda: {"600519": ("食品饮料", "白酒Ⅱ", "白酒Ⅲ")},
    )
    try:
        assert industry.industry_map(force=True) == {"600519": "食品饮料"}
        assert industry.industry_levels(force=True) == {
            "600519": ("食品饮料", "白酒Ⅱ", "白酒Ⅲ")
        }
    finally:
        industry._cache = None
