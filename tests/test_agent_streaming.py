"""模型调用必须走流式：非流式时长时间无读事件会被读超时误杀（实际运行中遇到过）。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, APIError, APITimeoutError

from stock_agent.agent import ArkResearchClient, clear_effort_support_cache
from stock_agent.app_settings import ResolvedLlm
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


def _resolved(
    *,
    profile_id: str = "p1",
    base_url: str = "https://llm.example.com/v1",
    model: str = "resolved-model",
    api_key: str = "resolved-key",
    effort: str = "",
    configured: bool = True,
) -> ResolvedLlm:
    return ResolvedLlm(
        role="research",
        api_key=api_key,
        base_url=base_url,
        model=model,
        source="connection" if configured else "none",
        profile_id=profile_id,
        profile_name="测试档案",
        configured=configured,
        timeout_seconds=120.0,
        max_retries=4,
        research_context_chars=12000,
        effort=effort,
    )


@pytest.fixture(autouse=True)
def _clear_effort_cache():
    clear_effort_support_cache()
    yield
    clear_effort_support_cache()


def test_resolved_llm_drives_client_configuration() -> None:
    settings = replace(Settings(), ark_api_key="env-key", ark_model="env-model")
    llm = _resolved(
        api_key="",
        base_url="http://localhost:11434/v1",
        model="llama3.2",
        effort="high",
    )

    client = ArkResearchClient(settings, llm=llm)

    assert client.model == "llama3.2"
    assert client.effort == "high"
    assert client.base_url == "http://localhost:11434/v1"
    assert client.timeout_seconds == 120.0
    assert client.max_retries == 4
    assert client.research_context_chars == 12000
    # 本机 Ollama 允许空 Key，OpenAI SDK 用占位 Key
    assert client.client.api_key == "ollama"
    # 显式传入的模型名 / 推理等级优先
    assert ArkResearchClient(settings, model="explicit", effort="low", llm=llm).model == "explicit"
    assert ArkResearchClient(settings, model="explicit", effort="low", llm=llm).effort == "low"

    with pytest.raises(ValueError, match="尚未配置模型服务"):
        ArkResearchClient(settings, llm=_resolved(configured=False))


class _EffortUnsupported(APIError):
    def __init__(
        self, status_code: int, message: str = "reasoning_effort is not supported"
    ) -> None:
        super().__init__(
            message,
            request=httpx.Request("POST", "https://llm.example.com/v1/chat/completions"),
            body=None,
        )
        self.status_code = status_code


class _BadRequest(APIError):
    def __init__(self, message: str = "invalid api key") -> None:
        super().__init__(
            message,
            request=httpx.Request("POST", "https://llm.example.com/v1/chat/completions"),
            body=None,
        )
        self.status_code = 400


class _SequencedCompletions(_FakeCompletions):
    def __init__(self, responses: list) -> None:
        super().__init__(responses)
        self._responses = list(responses)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeStream(item)


@pytest.mark.parametrize("status_code", [400, 422])
def test_unsupported_effort_is_dropped_once_and_remembered(status_code: int) -> None:
    payload = (
        '{"role": "fundamental", "view": "护城河稳定", '
        '"key_signals": ["ROE"], "confidence": "high"}'
    )
    settings = replace(Settings(), ark_api_key="test-key")
    llm = _resolved(
        profile_id=f"p-{status_code}",
        model=f"m-effort-{status_code}",
        effort="high",
    )
    events: list[dict] = []
    completions = _SequencedCompletions(
        [
            _EffortUnsupported(status_code),
            [_chunk(payload)],
        ]
    )
    client = ArkResearchClient(settings, llm=llm, event_sink=events.append)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]

    result = client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert result.role == "fundamental"
    assert len(completions.calls) == 2
    assert completions.calls[0]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in completions.calls[1]
    assert any(
        event["event_type"] == "model_retry"
        and event["stage"] == "reasoning_effort_dropped"
        for event in events
    )

    # 同一档案 + 地址 + 模型第二次直接不带参数，不再试探
    again_events: list[dict] = []
    again = _SequencedCompletions([[_chunk(payload)]])
    second = ArkResearchClient(settings, llm=llm, event_sink=again_events.append)
    second.client = SimpleNamespace(chat=SimpleNamespace(completions=again))  # type: ignore[assignment]
    second._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert len(again.calls) == 1
    assert "reasoning_effort" not in again.calls[0]
    assert not any(event["event_type"] == "model_retry" for event in again_events)


def test_other_bad_request_with_effort_is_not_swallowed() -> None:
    settings = replace(Settings(), ark_api_key="test-key")
    llm = _resolved(profile_id="p-other", model="m-other", effort="high")
    completions = _SequencedCompletions([_BadRequest()])
    client = ArkResearchClient(settings, llm=llm)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="模型调用失败"):
        client._structured("系统", "用户", RoleLens, max_tokens=1000)

    assert len(completions.calls) == 1


def _tool_call_chunk(
    *,
    call_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
    index: int = 0,
) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=None,
        tool_calls=[
            SimpleNamespace(
                index=index,
                id=call_id,
                function=SimpleNamespace(name=name, arguments=arguments),
            )
        ],
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


_TOOL_SPEC = {
    "type": "function",
    "function": {"name": "list_triggers", "description": "查提醒", "parameters": {}},
}


def test_stream_tool_turn_accumulates_tool_call_chunks_and_reports_progress() -> None:
    chunks = [
        _tool_call_chunk(call_id="call_1", name="list_triggers", arguments=""),
        _tool_call_chunk(arguments='{"a":'),
        _tool_call_chunk(arguments="1}"),
    ]
    client, completions = _client(chunks)

    events = list(
        client.stream_tool_turn(
            [{"role": "user", "content": "查提醒"}], [_TOOL_SPEC], max_tokens=500
        )
    )

    assert [event["type"] for event in events] == ["tool_progress", "message"]
    assert events[0]["name"] == "list_triggers"
    assert events[0]["index"] == 0
    message = events[1]["message"]
    assert message.content == ""
    assert len(message.tool_calls) == 1
    tool_call = message.tool_calls[0]
    assert tool_call.id == "call_1"
    assert tool_call.function.name == "list_triggers"
    assert tool_call.function.arguments == '{"a":1}'
    call = completions.calls[0]
    assert call["stream"] is True
    assert call["stream_options"] == {"include_usage": True}
    assert call["tools"] == [_TOOL_SPEC]
    assert call["tool_choice"] == "auto"


def test_stream_tool_turn_streams_content_deltas_in_order() -> None:
    chunks = [_chunk("第一段"), _chunk("第二段")]
    client, completions = _client(chunks)

    events = list(
        client.stream_tool_turn(
            [{"role": "user", "content": "问题"}], [_TOOL_SPEC], max_tokens=500
        )
    )

    assert [event["type"] for event in events] == ["delta", "delta", "message"]
    assert [event["text"] for event in events if event["type"] == "delta"] == [
        "第一段",
        "第二段",
    ]
    assert events[-1]["message"].content == "第一段第二段"
    assert events[-1]["message"].tool_calls == []
    assert completions.calls[0]["stream"] is True


class _ToolStreamRejectingCompletions:
    """第一次带 stream+tools 返回 400，非流式带 tools 正常返回工具调用。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream") and kwargs.get("tools"):
            raise _BadRequest("streaming with tools is not supported")
        if kwargs.get("tools"):
            message = SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(
                        id="call_1",
                        function=SimpleNamespace(name="list_triggers", arguments="{}"),
                    )
                ],
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])
        return _FakeStream([])


def test_stream_tool_turn_falls_back_to_non_stream_when_provider_rejects() -> None:
    settings = replace(Settings(), ark_api_key="test-key")
    client = ArkResearchClient(settings, model="m-stream-tool-fallback")
    completions = _ToolStreamRejectingCompletions()
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
    messages = [{"role": "user", "content": "查提醒"}]

    events = list(client.stream_tool_turn(messages, [_TOOL_SPEC], max_tokens=500))

    assert [event["type"] for event in events] == ["message"]
    assert events[0]["message"].tool_calls[0].function.name == "list_triggers"
    assert len(completions.calls) == 2
    assert completions.calls[0]["stream"] is True
    assert completions.calls[0]["tools"] == [_TOOL_SPEC]
    assert "stream" not in completions.calls[1]
    assert completions.calls[1]["tools"] == [_TOOL_SPEC]

    # 记住这家不支持流式工具调用：下一次直接非流式，不再白挨一次 400
    completions.calls.clear()
    again = list(client.stream_tool_turn(messages, [_TOOL_SPEC], max_tokens=500))
    assert [event["type"] for event in again] == ["message"]
    assert len(completions.calls) == 1
    assert "stream" not in completions.calls[0]
