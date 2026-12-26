"""模型调用必须走流式：非流式时长时间无读事件会被读超时误杀（实际运行中遇到过）。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, APITimeoutError

from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.models import RoleLens


def _chunk(
    content: str | None, usage: dict | None = None, reasoning: str | None = None
) -> SimpleNamespace:
    delta = SimpleNamespace(content=content)
    if reasoning is not None:
        delta.reasoning_content = reasoning  # type: ignore[attr-defined]
    return SimpleNamespace(
        choices=[] if usage else [SimpleNamespace(delta=delta)],
        usage=SimpleNamespace(model_dump=lambda mode="json": usage) if usage else None,
    )


class _FakeStream:
    def __init__(self, chunks: list[SimpleNamespace]) -> None:
        self._chunks = chunks

    def __iter__(self):
        return iter(self._chunks)


class _FakeCompletions:
    def __init__(self, chunks: list[SimpleNamespace] | Exception) -> None:
        self._chunks = chunks
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self._chunks, Exception):
            raise self._chunks
        return _FakeStream(self._chunks)


def _client(
    chunks, tokens: list[list[int]] | None = None
) -> tuple[ArkResearchClient, _FakeCompletions]:
    settings = replace(Settings(), ark_api_key="test-key")
    client = ArkResearchClient(
        settings,
        on_token=((lambda c, t: tokens.append([c, t])) if tokens is not None else None),
    )
    completions = _FakeCompletions(chunks)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
    return client, completions


def test_stream_chunks_are_joined_and_progress_reported() -> None:
    payload = (
        '{"role": "fundamental", "view": "护城河稳定", '
        '"key_signals": ["ROE"], "confidence": "high"}'
    )
    pieces = [payload[:20], payload[20:45], payload[45:]]
    chunks = [_chunk(piece) for piece in pieces]
    chunks.append(_chunk(None, usage={"total_tokens": 123}))

    tokens: list[list[int]] = []
    client, completions = _client(chunks, tokens)

    result = client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert result.role == "fundamental"
    assert result.key_signals == ["ROE"]
    assert completions.calls[0]["stream"] is True
    assert completions.calls[0]["stream_options"] == {"include_usage": True}
    # 每 20 个分片报一次进度；这里只有 3 片，不该报，避免刷库
    assert tokens == []


def test_effort_is_only_sent_when_set() -> None:
    settings = replace(Settings(), ark_api_key="test-key")
    payload = (
        '{"role": "fundamental", "view": "护城河稳定", '
        '"key_signals": ["ROE"], "confidence": "high"}'
    )

    def run(effort: str) -> dict:
        client = ArkResearchClient(settings, effort=effort)
        completions = _FakeCompletions([_chunk(payload)])
        client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
        client._structured("系统", "用户", RoleLens, max_tokens=1000)
        return completions.calls[0]

    # 默认档不传参数：网关默认行为不能被我们悄悄改掉
    assert "reasoning_effort" not in run("")
    assert run("high")["reasoning_effort"] == "high"
    assert run("LOW")["reasoning_effort"] == "low"


def test_progress_is_reported_during_long_generation() -> None:
    chunks = [_chunk("x") for _ in range(45)]
    tokens: list[list[int]] = []
    client, _ = _client(chunks, tokens)

    with pytest.raises(RuntimeError):  # 内容不是合法 JSON，最终校验失败
        client._structured("系统", "用户", RoleLens, max_tokens=1000)

    # 每 20 片报一次（正文, 思考）；校验失败会重试一轮，所以第二轮会再报一遍
    assert tokens[:2] == [[20, 0], [40, 0]]


def test_timeout_becomes_readable_error() -> None:
    request = httpx.Request("POST", "https://ark.example/v1/chat/completions")
    client, completions = _client(APITimeoutError(request=request))

    with pytest.raises(RuntimeError) as excinfo:
        client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert "中断" in str(excinfo.value)
    assert "重新发起研究" in str(excinfo.value)
    # 长思考中途被网关掐断是常态，要重试满 3 次才认输
    assert len(completions.calls) == 3


class _FlakyCompletions:
    """前 N 次抛连接错误，之后正常返回——模拟网关在长思考中途断流。"""

    def __init__(self, failures: int, chunks: list[SimpleNamespace]) -> None:
        self.failures = failures
        self.chunks = chunks
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise APIConnectionError(
                request=httpx.Request("POST", "https://ark.example/v1/chat/completions")
            )
        return _FakeStream(self.chunks)


def test_connection_drop_is_retried_then_succeeds() -> None:
    payload = (
        '{"role": "fundamental", "view": "护城河稳定", '
        '"key_signals": ["ROE"], "confidence": "high"}'
    )
    settings = replace(Settings(), ark_api_key="test-key")
    client = ArkResearchClient(settings)
    completions = _FlakyCompletions(2, [_chunk(payload)])
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]

    result = client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert result.role == "fundamental"
    assert completions.calls == 3


def test_reasoning_chunks_also_report_progress() -> None:
    """推理模型先吐思考再吐正文：只按正文报进度，页面前几分钟会一直不动。"""
    chunks = [_chunk(None, reasoning="想" * 10) for _ in range(20)]
    chunks += [_chunk("x") for _ in range(20)]
    tokens: list[list[int]] = []
    client, _ = _client(chunks, tokens)

    with pytest.raises(RuntimeError):
        client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert tokens[0] == [0, 200]  # 第一段纯思考
    assert tokens[1] == [20, 200]  # 第二段开始出正文
