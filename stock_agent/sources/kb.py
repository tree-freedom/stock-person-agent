"""外部密钥库（KB MCP）：运行时从 MCP 服务读取上游数据源凭据。

为什么不把上游 key 直接写进代码或 .env：.env 会跟着容器环境、备份和日志到处走，
轮换还得改文件重部署。把凭据放在独立的密钥服务里统一授权、审计、轮换，应用只用
一把「只能读指定密钥」的令牌，读一次缓存在进程内存里。

连接信息用环境变量配置：KB_MCP_URL（服务地址）、KB_MCP_TOKEN 或
KB_MCP_TOKEN_FILE（令牌文件，每行 KEY=VALUE）、KB_SECRET_NAME（要读的密钥名）。

每次读取都会记进密钥审计，所以进程内缓存默认 12 小时，别做成每分钟读一次。

传输层（握手、SSE、会话）在 stock_agent.mcp.client，这里只留「密钥」这件事。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from stock_agent.config import get_settings
from stock_agent.mcp.client import McpClient, McpError

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 12 * 3600
TIMEOUT_SECONDS = 30

_cache: dict[str, tuple[float, str]] = {}


class VaultError(McpError):
    """密钥库读不到：配置缺失、网络不通、授权不够，都归到这里。"""


def _pick(raw: str, key: str) -> str:
    """从 env 风格的文件里取一个键。容忍 export 前缀和引号。"""
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if "=" not in text:
            continue
        name, _, value = text.partition("=")
        if name.strip().removeprefix("export ").strip() != key:
            continue
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in {"\"", "'"}:
            value = value[1:-1]
        return value
    return ""


def _kb_token() -> str:
    """线上那把「只能读单个密钥」的令牌。文件优先，其次环境变量。"""
    settings = get_settings()
    raw = ""
    path = settings.kb_mcp_token_file
    if path and path.exists():
        raw = path.read_text(encoding="utf-8")
    token = _pick(raw, "KB_MCP_TOKEN") or os.getenv("KB_MCP_TOKEN", "")
    if not token.strip():
        raise VaultError(f"没找到知识库令牌（文件 {path} 或环境变量 KB_MCP_TOKEN）")
    return token.strip()


_client = McpClient(
    label="密钥库",
    url_for=lambda _channel: get_settings().kb_mcp_url,
    token=lambda: _kb_token(),
    # 知识库要 Bearer 前缀；iFinD 那边是裸 token，两边不一样
    auth_header=lambda raw: f"Bearer {raw}",
    agent_name=lambda: get_settings().ifind_agent_name,
    timeout=TIMEOUT_SECONDS,
    error_cls=VaultError,
    # 知识库不签发会话号，拿不到不算错
    session_optional=True,
)


def reset_session() -> None:
    """会话失效时丢掉，下次调用重新握手。"""
    _client.reset()


def read_secret(name: str, *, ttl: float = CACHE_TTL_SECONDS) -> str:
    """从密钥库取一把密钥的明文。进程内缓存，缓存期不再走网络（少记审计）。"""
    now = time.time()
    hit = _cache.get(name)
    if hit and now - hit[0] < ttl:
        return hit[1]

    try:
        result = _client.call("kb_secret_get", {"name": name})
    except VaultError:
        reset_session()
        raise

    text = _client.text_of(result)
    if not text:
        raise VaultError(f"密钥库里没有 {name}")
    try:
        body = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VaultError(f"密钥库返回的不是 JSON：{name}") from exc
    if body.get("error"):
        raise VaultError(str(body["error"]))
    value = str(body.get("value") or "").strip()
    if not value:
        raise VaultError(f"密钥 {name} 取回来是空的")
    _cache[name] = (now, value)
    return value


def cached_secret(name: str) -> bool:
    """这把密钥是不是已经在进程缓存里（不触发读取，也不记审计）。"""
    hit = _cache.get(name)
    return bool(hit and time.time() - hit[0] < CACHE_TTL_SECONDS)


def secret_status(name: str) -> dict[str, Any]:
    """给运维看：钥匙取到了没有、取自哪里。只回状态，不回值。"""
    settings = get_settings()
    path = settings.kb_mcp_token_file
    status: dict[str, Any] = {
        "secret_name": name,
        "token_file": str(path),
        "token_file_exists": bool(path and path.exists()),
        "cached": cached_secret(name),
        "reachable": False,
        "has_value": False,
        "error": "",
    }
    try:
        value = read_secret(name)
    except VaultError as exc:
        status["error"] = str(exc)
        return status
    status["reachable"] = True
    status["has_value"] = bool(value)
    return status
