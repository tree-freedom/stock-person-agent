"""iFinD / 知识库接入层的口径锁：密钥从哪来、额度怎么卡、会话过期怎么自愈。

这里不联网：HTTP 层用假响应替掉，测的是我们自己写的那些规则。

接缝现在只有一个：`stock_agent.mcp.client.requests.post`。两个调用方共用同一个
传输层，所以假响应也只需要一套。

注意 Settings 的字段默认值在 import 时就固化了（os.getenv 在类体里求值），
所以测试里换配置要换掉 get_settings 本身，不是改环境变量。
"""

from __future__ import annotations

import dataclasses
from json import dumps as _dumps

import pytest

from stock_agent.config import get_settings
from stock_agent.mcp import client as mcp_client
from stock_agent.sources import ifind, kb


class _FakeResponse:
    def __init__(self, payload, headers=None, status_code=200):
        self._payload = payload
        self.headers = headers or {}
        self.status_code = status_code
        self.text = _dumps(payload, ensure_ascii=False)


def _mcp(method, result, headers=None):
    """一次 JSON-RPC 响应。"""
    return _FakeResponse({"jsonrpc": "2.0", "id": 1, "method": method, "result": result}, headers)


@pytest.fixture(autouse=True)
def _clean_state(tmp_path, monkeypatch):
    """每个用例从干净状态开始：缓存清空、配额归零、配置换成临时的。"""
    token_path = tmp_path / "kb-mcp.env"
    token_path.write_text("KB_MCP_TOKEN=kb_test_token\n", encoding="utf-8")
    base = dataclasses.replace(
        get_settings(),
        kb_mcp_token_file=token_path,
        ifind_state_dir=tmp_path / "ifind",
        ifind_daily_call_limit=200,
    )
    monkeypatch.setattr(kb, "get_settings", lambda: base)
    monkeypatch.setattr(ifind, "get_settings", lambda: base)
    kb._cache.clear()
    kb.reset_session()
    ifind._client.reset()
    yield base
    kb._cache.clear()
    kb.reset_session()
    ifind._client.reset()


# ---------------- 知识库 ----------------

def test_pick_tolerates_export_and_quotes():
    raw = "# 注释\nexport KB_MCP_TOKEN=\"kb_x\"\nOTHER=1\n"
    assert kb._pick(raw, "KB_MCP_TOKEN") == "kb_x"
    assert kb._pick(raw, "MISSING") == ""


def test_vault_reads_secret_once_and_caches(monkeypatch):
    """读一次密钥：握手 + 取值各一次请求；再读不再走网络（审计不刷屏）。"""
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, headers.get("Mcp-Session-Id"), (json or {}).get("method")))
        if headers.get("Mcp-Session-Id") is None:
            return _mcp("initialize", {}, headers={"Mcp-Session-Id": "sess-1"})
        return _mcp(
            "tools/call",
            {
                "content": [
                    {
                        "type": "text",
                        "text": _dumps({"name": "ifind-auth-token", "value": "secret-value"}),
                    }
                ]
            },
        )

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    assert kb.read_secret("ifind-auth-token") == "secret-value"
    assert len(calls) == 2, "知识库不要求 initialized 通知，别多发一次"
    assert [c[2] for c in calls] == ["initialize", "tools/call"]
    assert calls[1][1] == "sess-1"

    assert kb.read_secret("ifind-auth-token") == "secret-value"
    assert len(calls) == 2, "第二次读应该命中进程缓存"
    assert kb.cached_secret("ifind-auth-token")


def test_vault_works_without_session_id(monkeypatch):
    """知识库不签发会话号是合法状态，不能因此报错。"""

    def fake_post(url, json=None, headers=None, timeout=None):
        if (json or {}).get("method") == "initialize":
            return _mcp("initialize", {})  # 故意不给 Mcp-Session-Id
        return _mcp("tools/call", {"content": [{"type": "text", "text": _dumps({"value": "v"})}]})

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    assert kb.read_secret("any") == "v"


def test_vault_error_is_generic(monkeypatch):
    """越权或不存在都回同一句话，别让报错差异泄露库里有什么。"""

    def fake_post(url, json=None, headers=None, timeout=None):
        if headers.get("Mcp-Session-Id") is None:
            return _mcp("initialize", {}, headers={"Mcp-Session-Id": "sess-1"})
        return _mcp(
            "tools/call",
            {"content": [{"type": "text", "text": _dumps({"error": "没有这个密钥"})}]},
        )

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    with pytest.raises(kb.VaultError) as excinfo:
        kb.read_secret("ifind-auth-token")
    assert "没有这个密钥" in str(excinfo.value)
    assert "ifind-auth-token" not in kb._cache


def test_vault_parses_sse_response(monkeypatch):
    """MCP 可能回 SSE（data: 行），不能只认裸 JSON。"""

    class _Sse:
        status_code = 200
        headers = {}
        text = (
            'event: message\n'
            'data: {"jsonrpc":"2.0","id":2,"result":{"content":'
            '[{"type":"text","text":"{\\"value\\":\\"sse\\"}"}]}}\n\n'
        )

    def fake_post(url, json=None, headers=None, timeout=None):
        if (json or {}).get("method") == "initialize":
            return _mcp("initialize", {})
        return _Sse()

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    assert kb.read_secret("any") == "sse"


# ---------------- 额度 ----------------

def test_quota_blocks_calls_after_limit(monkeypatch, _clean_state):
    """硬上限是硬的：超过就抛，不许"再试一次看看"。"""
    monkeypatch.setattr(
        ifind,
        "get_settings",
        lambda: dataclasses.replace(_clean_state, ifind_daily_call_limit=2),
    )

    assert ifind.daily_used() == 0
    assert ifind.daily_remaining() == 2
    ifind._consume_call()
    ifind._consume_call()
    assert ifind.daily_used() == 2
    assert ifind.daily_remaining() == 0
    with pytest.raises(ifind.IfindQuotaExceeded):
        ifind._consume_call()
    assert ifind.daily_used() == 2


def test_quota_resets_next_day(_clean_state):
    path = _clean_state.ifind_state_dir / "calls.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dumps({"date": "1999-01-01", "count": 999}), encoding="utf-8")
    assert ifind.daily_used() == 0
    assert ifind.daily_remaining() == 200


# ---------------- 调用 ----------------

def _ifind_fake(monkeypatch, tools=("get_stock_summary",), payload="{}"):
    posted = []
    # 取凭据要真连知识库，这里直接给一把假的：本用例测的是调用，不是密钥
    monkeypatch.setattr(ifind, "_auth_token", lambda: "test-token")

    def fake_post(url, json=None, headers=None, timeout=None):
        method = (json or {}).get("method")
        posted.append((url, method, headers.get("Mcp-Session-Id")))
        if method == "initialize":
            return _mcp("initialize", {}, headers={"Mcp-Session-Id": "sess-9"})
        if method == "tools/list":
            return _mcp("tools/list", {"tools": [{"name": n} for n in tools]})
        if method == "notifications/initialized":
            return _mcp("notifications/initialized", {})
        return _mcp("tools/call", {"content": [{"type": "text", "text": payload}]})

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    return posted


def test_call_returns_result_and_counts(monkeypatch):
    posted = _ifind_fake(monkeypatch)
    result = ifind.call("stock", "get_stock_summary", {"query": "贵州茅台(600519)"})
    assert result["content"][0]["text"] == "{}"
    assert ifind.daily_used() == 1
    assert any(method == "tools/call" for _, method, _ in posted)
    # 子服务各走各的会话：URL 里要带对路径
    assert any("hexin-ifind-ds-stock-mcp" in url for url, _, _ in posted)


def test_tools_list_does_not_consume_quota(monkeypatch):
    """自检式的 tools/list 不该占用户的调用额度。"""
    _ifind_fake(monkeypatch)
    assert ifind.tools_of("stock") == {"get_stock_summary"}
    assert ifind.daily_used() == 0


def test_call_rejects_unknown_tool(monkeypatch):
    _ifind_fake(monkeypatch, tools=("get_stock_summary",))
    with pytest.raises(ifind.IfindError) as excinfo:
        ifind.call("stock", "not_a_tool", {})
    assert "没有这个工具" in str(excinfo.value)
    assert ifind.daily_used() == 0, "工具名不对不该先扣额度"


def test_session_expiry_is_retried(monkeypatch):
    """会话号过期要能自愈：丢掉会话号重试一次，而不是从此每次都失败。"""
    monkeypatch.setattr(ifind, "_auth_token", lambda: "test-token")
    state = {"handshakes": 0}

    def fake_post(url, json=None, headers=None, timeout=None):
        method = (json or {}).get("method")
        if method == "initialize":
            state["handshakes"] += 1
            return _mcp("initialize", {}, headers={"Mcp-Session-Id": f"sess-{state['handshakes']}"})
        if method == "tools/list":
            return _mcp("tools/list", {"tools": [{"name": "get_stock_summary"}]})
        if method == "notifications/initialized":
            return _mcp("notifications/initialized", {})
        # 第一把会话号是过期的，服务端不认
        if headers.get("Mcp-Session-Id") == "sess-1":
            return _FakeResponse({}, status_code=404)
        return _mcp("tools/call", {"content": [{"type": "text", "text": "{}"}]})

    monkeypatch.setattr(mcp_client.requests, "post", fake_post)
    result = ifind.call("stock", "get_stock_summary", {"query": "贵州茅台(600519)"})
    assert result["content"][0]["text"] == "{}"
    assert state["handshakes"] == 2, "应该丢掉旧会话号重握手一次"


# ---------------- 解析 ----------------

def test_normalize_amount():
    assert ifind.normalize_amount("1,325.19亿") == 132519000000.0
    assert ifind.normalize_amount("1.05万亿") == 1050000000000.0
    assert ifind.normalize_amount("8,000万") == 80000000.0
    assert ifind.normalize_amount("1234") == 1234.0
    assert ifind.normalize_amount("") is None
    assert ifind.normalize_amount("-") is None
    assert ifind.normalize_amount(None) is None
    assert ifind.normalize_amount("无") is None


def test_normalize_amount_keeps_negative_sign():
    """负数是值不是缺失：净流出不能读成"没数据"。"""
    assert ifind.normalize_amount("-1,234.5亿") == -123450000000.0
    assert ifind.normalize_amount("-1234") == -1234.0


def test_parse_md_table():
    text = (
        "查询结果：\n"
        "| 股票代码 | 股票简称 | 所属恒生行业名称 |\n"
        "| --- | --- | --- |\n"
        "| 00700.HK | 腾讯控股 | 软件服务 |\n"
        "| 00939.HK | 建设银行 | 银行 |\n"
    )
    rows = ifind.parse_md_table(text)
    assert len(rows) == 2
    assert rows[0]["股票代码"] == "00700.HK"
    assert rows[1]["所属恒生行业名称"] == "银行"


def test_parse_md_tables_splits_two_tables():
    """一段文字里两张表不能混成一张。"""
    text = "|A|B|\n|---|---|\n|1|2|\n中间一句话\n|C|D|\n|---|---|\n|3|4|"
    tables = ifind.parse_md_tables(text)
    assert len(tables) == 2
    assert tables[0][0]["A"] == "1"
    assert tables[1][0]["C"] == "3"


def test_tables_of_reads_real_payload_shape():
    """真实返回把表格藏在 data.answer 这个字符串里，得先解 JSON 再找表。"""
    payload = {
        "code": 1,
        "msg": "success",
        "subCode": None,
        "data": {
            "answer": (
                "|证券代码|证券简称|所属恒生行业名称|\n"
                "|---|---|---|\n"
                "|0700.HK|腾讯控股|资讯科技业|"
            ),
            "indicators_params": {"所属恒生行业名称": {"行业级别": "一级行业"}},
        },
    }
    result = {"content": [{"type": "text", "text": _dumps(payload, ensure_ascii=False)}]}
    rows = ifind.tables_of(result)
    assert len(rows) == 1
    assert rows[0]["证券简称"] == "腾讯控股"
    assert rows[0]["所属恒生行业名称"] == "资讯科技业"
