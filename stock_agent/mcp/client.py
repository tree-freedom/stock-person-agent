"""MCP 传输层：streamable-HTTP 的握手、会话、SSE、重试，只写这一份。

为什么要有这一层：`sources/kb.py` 和 `sources/ifind.py` 原本各写了一套
JSON-RPC 客户端，`_next_id` / `_parse_body` / `_post` / `_ensure_session`
四段几乎逐行重复，而 kb 那份还是弱化版（没有会话失效重连、没有 tools 缓存）。
接第三个 MCP 服务时又要抄一遍 —— 抄出来的差异最后都会变成「为什么这个服务能自愈、
那个不能」的怪问题。

约定：这一层只管协议，不管业务。业务（iFinD 的查询语句、知识库的密钥缓存）
留在各自的 sources 模块里。异常类型由调用方传入，保证 `except VaultError` 这类
既有写法不用改。
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import requests

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
DEFAULT_CLIENT_INFO = {"name": "stock-agent", "version": "1.0.0"}


class McpError(RuntimeError):
    """MCP 调用失败：网络、鉴权、协议、服务端报错，都归到这里。"""


class McpClient:
    """一个 MCP 服务（或一个服务下的多个子通道）的客户端。

    为什么有「通道」这个概念：iFinD 一个 base URL 下挂了 13 个订阅服务，
    每个子服务是独立会话；知识库只有一个 endpoint，通道就是空串。
    """

    def __init__(
        self,
        *,
        label: str,
        url_for: Callable[[str], str],
        token: Callable[[], str],
        auth_header: Callable[[str], str],
        agent_name: str | Callable[[], str] = "stock-agent",
        timeout: float = 60.0,
        client_info: dict[str, str] | None = None,
        error_cls: type[McpError] = McpError,
        gate: Callable[[], None] | None = None,
        check_tools: bool = False,
        session_optional: bool = False,
        send_initialized: bool = False,
    ) -> None:
        self._label = label
        self._url_for = url_for
        self._token = token
        self._auth_header = auth_header
        self._agent_name = agent_name
        self._timeout = timeout
        self._client_info = client_info or DEFAULT_CLIENT_INFO
        self._error_cls = error_cls
        # gate：真正发 tools/call 之前要做的事（iFinD 拿它记额度）。tools/list 不记，
        # 因为那只是握手后的自检，不该占用户的额度。
        self._gate = gate
        self._check_tools = check_tools
        self._session_optional = session_optional
        self._send_initialized = send_initialized
        self._lock = threading.Lock()
        self._sessions: dict[str, str] = {}
        self._tool_sets: dict[str, set[str]] = {}
        self._request_id = 0

    # ---------------- 组装请求 ----------------

    def _next_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    def _agent(self) -> str:
        name = self._agent_name
        return str(name() if callable(name) else name)

    def _say(self, text: str) -> str:
        """拼报错文案：西文标签后面留空格，中文不留。

        `iFinD 回了 HTTP 429` 和 `密钥库回了 HTTP 429` 读起来都顺，
        不用为每个调用方另写一套模板。
        """
        sep = " " if self._label and self._label[-1].isascii() else ""
        return f"{self._label}{sep}{text}"

    def _headers(self, session_id: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": self._auth_header(self._token()),
            "User-Agent": self._agent(),
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        return headers

    # ---------------- 传输 ----------------

    def parse_body(self, text: str) -> dict[str, Any]:
        """MCP 走 streamable HTTP：可能直接回 JSON，也可能回 SSE（data: 行里是 JSON-RPC）。"""
        raw = text.strip()
        if not raw:
            return {}
        if raw[0] in "{[":
            return json.loads(raw)
        chunks = [
            line[len("data:"):].strip()
            for line in raw.splitlines()
            if line.startswith("data:")
        ]
        for chunk in reversed(chunks):
            if chunk and chunk != "[DONE]":
                return json.loads(chunk)
        raise self._error_cls(self._say("回了看不懂的内容"))

    def post(
        self, channel: str, payload: dict[str, Any], session_id: str | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        try:
            response = requests.post(
                self._url_for(channel),
                json=payload,
                headers=self._headers(session_id),
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise self._error_cls(f"连不上{self._say('')}{exc}") from exc
        if response.status_code >= 400:
            raise self._error_cls(self._say(f"回了 HTTP {response.status_code}"))
        return self.parse_body(response.text), dict(response.headers)

    def ensure_session(self, channel: str = "") -> str:
        cached = self._sessions.get(channel)
        if cached is not None:
            return cached
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": self._client_info,
            },
        }
        _, headers = self.post(channel, payload)
        session_id = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id") or ""
        if not session_id and not self._session_optional:
            raise self._error_cls(self._say("握手没给会话号"))
        # 知识库的 MCP 不签发会话号（源码写明「无 id 是合法状态」），
        # 空串就意味着「别带这个头」。
        self._sessions[channel] = session_id
        # iFinD 要求握手后补一条 initialized 通知；知识库不要求，发多了只是多一次请求
        if self._send_initialized:
            try:
                self.post(
                    channel,
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    session_id,
                )
            except McpError:
                logger.debug("%s 的 initialized 通知没发出去，不影响调用", self._label)
        return session_id

    def reset(self, channel: str | None = None) -> None:
        """丢掉会话号。channel 传 None 表示全丢。"""
        if channel is None:
            self._sessions.clear()
            self._tool_sets.clear()
            return
        self._sessions.pop(channel, None)
        self._tool_sets.pop(channel, None)

    def _session_problem(self, error: Exception) -> bool:
        """这个错是不是「会话过期了」。

        会话号会过期，而缓存下来的会话号不会自己更新 —— 不处理的话，
        一次过期就能把后面所有调用都拖死。
        """
        text = str(error).lower()
        return "http 404" in text or "http 400" in text or "session" in text

    def _call_raw(self, channel: str, payload: dict[str, Any]) -> dict[str, Any]:
        """发一次 JSON-RPC；会话类的错就丢掉会话号、重握手、再试一次。"""
        last_error: McpError | None = None
        for attempt in range(2):
            session_id = self.ensure_session(channel)
            try:
                data, _ = self.post(channel, payload, session_id)
            except McpError as exc:
                last_error = exc
                if attempt == 0 and self._session_problem(exc):
                    self.reset(channel)
                    continue
                raise
            if data.get("error"):
                message = str((data["error"] or {}).get("message", "未知错误"))
                if attempt == 0 and self._session_problem(self._error_cls(message)):
                    self.reset(channel)
                    continue
                raise self._error_cls(self._say(f"报错：{message}"))
            return data
        raise last_error or self._error_cls(self._say("调用失败"))

    # ---------------- 对外 ----------------

    def tools(self, channel: str = "") -> set[str]:
        """某个通道有哪些工具。缓存住，别每次调用都问一遍。"""
        cached = self._tool_sets.get(channel)
        if cached is not None:
            return cached
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/list",
            "params": {},
        }
        data = self._call_raw(channel, payload)
        tools = ((data.get("result") or {}).get("tools")) or []
        names = {str(t.get("name")) for t in tools if isinstance(t, dict) and t.get("name")}
        self._tool_sets[channel] = names
        return names

    def text_of(self, result: dict[str, Any]) -> str:
        """把 content 里的文本块拼起来。"""
        parts: list[str] = []
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)

    def call(
        self, tool: str, params: dict[str, Any], channel: str = ""
    ) -> dict[str, Any]:
        """调一次工具，返回 tools/call 的 result。"""
        if self._check_tools:
            allowed = self.tools(channel)
            if allowed and tool not in allowed:
                prefix = f"{channel} " if channel else ""
                raise self._error_cls(f"{prefix}没有这个工具：{tool}")
        if self._gate is not None:
            self._gate()
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {"name": tool, "arguments": params},
        }
        data = self._call_raw(channel, payload)
        result = data.get("result") or {}
        if result.get("isError"):
            raise self._error_cls(self._say(f"返回错误：{self.text_of(result)[:200]}"))
        return result
