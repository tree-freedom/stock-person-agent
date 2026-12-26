from stock_agent.agent import _extract_json
from stock_agent.documents import is_material_title
from stock_agent.sectors import classify_sector
from stock_agent.sources import market
from stock_agent.sources.disclosures import classify_document
from stock_agent.sources.market import normalize_code


def test_market_code_normalization() -> None:
    assert normalize_code("600519.SH") == ("A", "600519")
    assert normalize_code("00700.HK") == ("HK", "00700")
    assert normalize_code("腾讯控股") == (None, "腾讯控股")


def test_numeric_code_has_offline_fallback(monkeypatch) -> None:
    def unavailable():
        raise ConnectionError("source unavailable")

    monkeypatch.setattr(market, "a_share_universe", unavailable)
    result = market.resolve_security("600519")
    assert result[0].symbol == "600519.SH"


def test_sector_templates() -> None:
    assert classify_sector("银行", "招商银行") == "bank"
    assert classify_sector("", "中国平安保险") == "insurance"
    assert classify_sector("食品饮料", "贵州茅台") == "general"


def test_document_classification_and_materiality() -> None:
    assert classify_document("2025年年度报告") == "annual_report"
    assert classify_document("INTERIM REPORT 2026") == "interim_report"
    assert is_material_title("关于股份回购的公告")
    assert not is_material_title("董事会会议通知")


def test_extract_json_from_fenced_response() -> None:
    assert _extract_json('```json\n{"ok": true}\n```') == '{"ok": true}'
