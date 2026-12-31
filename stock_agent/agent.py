from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar

from openai import APIConnectionError, APIError, APITimeoutError, OpenAI
from pydantic import BaseModel, ValidationError

from stock_agent import connections
from stock_agent.config import Settings

if TYPE_CHECKING:
    from stock_agent.app_settings import ResolvedLlm
from stock_agent.models import (
    CandidateNote,
    ChangeAssessment,
    CheckpointVerdictBatch,
    CrossCheck,
    MarketSnapshot,
    MemoryUpdate,
    PlanUpdate,
    ResearchReport,
    RoleLens,
    RoleReview,
    SecurityCandidate,
    TodaySelection,
    TrainingRuleDraftBatch,
)
from stock_agent.observability import EventSink, emit_event
from stock_agent.prompts import (
    candidate_note_system_prompt,
    change_system_prompt,
    crosscheck_system_prompt,
    memory_update_system_prompt,
    plan_update_system_prompt,
    research_system_prompt,
    role_system_prompt,
    today_feed_system_prompt,
)

T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger(__name__)

# 已确认不支持 reasoning_effort 的「档案 + 地址 + 模型」；同一进程内不再重复试探
_UNSUPPORTED_EFFORT_KEYS: set[str] = set()
_EFFORT_LOCK = threading.Lock()
# 已确认不支持「stream=True + tools」的服务商；下一轮直接走非流式，免得每次多挨一次 400
_UNSUPPORTED_STREAM_TOOL_KEYS: set[str] = set()
_STREAM_TOOL_LOCK = threading.Lock()


def clear_stream_tool_support_cache() -> None:
    """清掉「服务商不支持流式工具调用」的进程内记忆。"""
    with _STREAM_TOOL_LOCK:
        _UNSUPPORTED_STREAM_TOOL_KEYS.clear()


def clear_effort_support_cache() -> None:
    """测试或切换配置后清掉「模型不支持推理等级 / 流式工具调用」的进程内记忆。"""
    with _EFFORT_LOCK:
        _UNSUPPORTED_EFFORT_KEYS.clear()
    clear_stream_tool_support_cache()


def _error_status_code(exc: APIError) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_effort_unsupported_error(exc: APIError) -> bool:
    """只认 400/422 且明确说 reasoning_effort 不支持/未知，其他错误不吞。"""
    if _error_status_code(exc) not in (400, 422):
        return False
    parts = [
        str(exc),
        str(getattr(exc, "body", "") or ""),
        str(getattr(exc, "message", "") or ""),
    ]
    text = " ".join(parts).lower()
    if "reasoning_effort" not in text and "reasoning effort" not in text:
        return False
    markers = (
        "unsupported",
        "not support",
        "does not support",
        "don't support",
        "unknown",
        "unrecognized",
        "unexpected",
        "extra",
        "not permitted",
        "not allowed",
        "invalid parameter",
        "unknown field",
        "不支持",
        "未知",
        "无法识别",
        "多余",
        "不允许",
    )
    return any(marker in text for marker in markers)


def _is_stream_tools_unsupported_error(exc: APIError) -> bool:
    """服务商拒绝「stream=True + tools」：客户端错误或明确说流式不支持工具。"""
    status = _error_status_code(exc)
    if status in (400, 404, 405, 415, 422, 501):
        return True
    parts = [
        str(exc),
        str(getattr(exc, "body", "") or ""),
        str(getattr(exc, "message", "") or ""),
    ]
    text = " ".join(parts).lower()
    if "stream" not in text:
        return False
    tool_words = ("tool", "function", "tool_choice")
    markers = (
        "not support",
        "unsupported",
        "does not support",
        "cannot",
        "invalid",
        "不支持",
        "未知",
    )
    return any(word in text for word in tool_words) and any(
        marker in text for marker in markers
    )


def _extract_json(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("模型响应中没有 JSON 对象")
    return cleaned[start : end + 1]


def _reasoning_of(delta: Any) -> str:
    """推理模型先吐思考再吐正文；思考字段名各家不一，取不到就当没有。"""
    value = getattr(delta, "reasoning_content", "") or ""
    if not value and getattr(delta, "model_extra", None):
        value = delta.model_extra.get("reasoning_content") or ""
    return value


class ArkResearchClient:
    def __init__(
        self,
        settings: Settings,
        event_sink: EventSink | None = None,
        on_token: Callable[[int, int], None] | None = None,
        # 库里设置的研究模型；不传就退回 ARK_MODEL，保持旧行为
        model: str | None = None,
        # 推理等级：空串不传参数，交给网关默认
        effort: str = "",
        # app_settings.resolve_llm 解析好的档案/运行参数；不传保持旧行为
        llm: ResolvedLlm | None = None,
    ) -> None:
        if llm is not None:
            if not llm.configured:
                raise ValueError(
                    "尚未配置模型服务（在设置 → 连接里配置，或设置 ARK_API_KEY）"
                )
            effective = connections.LlmConfig(
                api_key=llm.api_key,
                base_url=llm.base_url,
                model=llm.model,
                source=llm.source,
                profile_id=llm.profile_id,
                profile_name=llm.profile_name,
            )
            timeout_seconds = llm.timeout_seconds
            max_retries = llm.max_retries
            research_context_chars = llm.research_context_chars
            resolved_effort = llm.effort
        else:
            effective = connections.llm_config(settings)
            if not effective.configured:
                raise ValueError(
                    "尚未配置模型服务（在设置 → 连接里配置，或设置 ARK_API_KEY）"
                )
            timeout_seconds = settings.llm_timeout_seconds
            max_retries = settings.llm_max_retries
            research_context_chars = settings.research_context_chars
            resolved_effort = ""
        self.model = (model or "").strip() or effective.model
        self.effort = (effort or "").strip().lower() or resolved_effort.strip().lower()
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.research_context_chars = research_context_chars
        self.profile_id = effective.profile_id
        self.base_url = effective.base_url
        self.client = OpenAI(
            # OpenAI SDK 不喜欢空 Key；本机 Ollama 不校验 Authorization，给占位值即可
            api_key=effective.api_key or "ollama",
            base_url=effective.base_url,
            timeout=timeout_seconds,
            max_retries=max_retries,
        )
        self.event_sink = event_sink
        self.on_token = on_token

    def _effort_key(self) -> str:
        return f"{self.profile_id}|{self.base_url.rstrip('/')}|{self.model}"

    def _effort_suppressed(self) -> bool:
        if not self.effort:
            return False
        with _EFFORT_LOCK:
            return self._effort_key() in _UNSUPPORTED_EFFORT_KEYS

    def _mark_effort_unsupported(self) -> None:
        with _EFFORT_LOCK:
            _UNSUPPORTED_EFFORT_KEYS.add(self._effort_key())

    def _create_completion(self, **kwargs: Any) -> Any:
        """带 reasoning_effort 的请求；模型明确不支持时去掉参数重试一次并记住。"""
        if self._effort_suppressed():
            return self.client.chat.completions.create(**kwargs)
        try:
            if self.effort:
                return self.client.chat.completions.create(
                    **kwargs, reasoning_effort=self.effort
                )
            return self.client.chat.completions.create(**kwargs)
        except APIError as exc:
            if not self.effort or not _is_effort_unsupported_error(exc):
                raise
            self._mark_effort_unsupported()
            emit_event(
                self.event_sink,
                "model_retry",
                "reasoning_effort_dropped",
                model=self.model,
            )
            return self.client.chat.completions.create(**kwargs)

    def _stream_content(self, messages: list[dict[str, str]], max_tokens: int) -> tuple[str, dict]:
        """流式收集正文。非流式时整段生成要几十万毫秒没有读事件，读超时必然误杀。"""
        stream = self._create_completion(
            model=self.model,
            messages=messages,  # type: ignore[arg-type]
            max_tokens=max_tokens,
            stream=True,
            stream_options={"include_usage": True},
        )
        parts: list[str] = []
        usage: dict = {}
        chars = 0
        thinking = 0
        seen = 0
        for chunk in stream:
            if chunk.usage:
                usage = chunk.usage.model_dump(mode="json")
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            text = delta.content or ""
            if text:
                parts.append(text)
                chars += len(text)
            thinking += len(_reasoning_of(delta))
            seen += 1
            if self.on_token is not None and seen % 20 == 0:
                # 边生成边报进度：页面上看得到在动，也能在这里响应"暂停"。
                # 推理模型先吐思考再吐正文，只按正文报会长时间无声。
                self.on_token(chars, thinking)
        return "".join(parts), usage

    def chat_stream(
        self,
        system: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2400,
    ) -> Iterator[str]:
        """只读问答的纯文本流式输出：只 yield 正文增量，忽略推理模型的思考字段。

        与 _stream_content 不同：不攒完整结果、不做重试——用户在看实时输出，
        中途断了就把错误交给调用方，不要悄悄整段重来。
        """
        try:
            stream = self._create_completion(
                model=self.model,
                messages=[{"role": "system", "content": system}, *messages],  # type: ignore[list-item]
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
            )
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta is None:
                    continue
                text = delta.content or ""
                if text:
                    yield text
        except APIError as exc:
            raise RuntimeError(f"模型调用失败：{exc}") from exc

    STREAM_ATTEMPTS = 3

    def _stream_content_with_retry(
        self, messages: list[dict[str, str]], max_tokens: int
    ) -> tuple[str, dict]:
        """网关在长思考中途掐连接时，重试而不是让整轮研究白跑。

        实测港股长和：推理模型先吐五六万字思考，网关在静默几分钟后抛
        APITimeoutError（180s 预算）或直接 APIConnectionError（420s 预算），
        两种都发生在前一次真实输出之后——不是这份材料不能研究，是连接断了。
        一次重试通常就能过去；三次都断才认定失败。
        """
        last: Exception | None = None
        for attempt in range(1, self.STREAM_ATTEMPTS + 1):
            try:
                return self._stream_content(messages, max_tokens)
            except (APITimeoutError, APIConnectionError) as exc:
                last = exc
                emit_event(
                    self.event_sink,
                    "model_retry",
                    "stream_content",
                    attempt=attempt,
                    error=type(exc).__name__,
                )
        raise RuntimeError(
            f"模型生成中断（重试 {self.STREAM_ATTEMPTS} 次仍未成功：{type(last).__name__}），"
            "可重新发起研究"
        ) from last

    def tool_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 2400,
    ) -> Any:
        """原生工具调用的一轮：返回 assistant message（可能带 tool_calls）。

        常驻内核用：把状态与工具清单交给模型，让模型自己决定查什么 / 排什么事 /
        何时结束本轮。非流式，单轮短；失败直接抛 RuntimeError 由内核记录并退避。
        """
        try:
            response = self._create_completion(
                model=self.model,
                messages=messages,  # type: ignore[arg-type]
                tools=tools,  # type: ignore[arg-type]
                tool_choice="auto",
                max_tokens=max_tokens,
            )
        except APIError as exc:
            raise RuntimeError(f"模型调用失败：{exc}") from exc
        if not response.choices:
            raise RuntimeError("模型没有返回内容")
        return response.choices[0].message

    def _stream_tools_suppressed(self) -> bool:
        with _STREAM_TOOL_LOCK:
            return self._effort_key() in _UNSUPPORTED_STREAM_TOOL_KEYS

    def _mark_stream_tools_unsupported(self) -> None:
        with _STREAM_TOOL_LOCK:
            _UNSUPPORTED_STREAM_TOOL_KEYS.add(self._effort_key())

    def _fallback_non_stream_tool_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        exc: Exception,
    ) -> Any:
        """服务商不支持流式工具调用时退回非流式；成功一次就记住。"""
        logger.warning("服务商不支持流式工具调用，退回非流式：%s", exc)
        message = self.tool_turn(messages, tools, max_tokens)
        self._mark_stream_tools_unsupported()
        emit_event(
            self.event_sink,
            "model_retry",
            "stream_tools_unsupported",
            model=self.model,
        )
        return message

    def stream_tool_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 2400,
    ) -> Iterator[dict[str, Any]]:
        """原生工具调用的一轮流式输出，边收正文增量边下发。

        事件：{"type": "delta", "text"} 正文增量；
        {"type": "tool_progress", "name", "index"} 工具名已出现（页面先显示「正在查」）；
        {"type": "message", "message"} 本轮攒好的 assistant message（可能带 tool_calls）。

        各家对「流式 + 工具调用」支持不一：被服务商拒绝时退回非流式 tool_turn 并记住，
        原来能用的服务商不会因为改成流式而坏掉。
        """
        if self._stream_tools_suppressed():
            yield {
                "type": "message",
                "message": self.tool_turn(messages, tools, max_tokens),
            }
            return
        try:
            stream = self._create_completion(
                model=self.model,
                messages=messages,  # type: ignore[arg-type]
                tools=tools,  # type: ignore[arg-type]
                tool_choice="auto",
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
            )
        except APIError as exc:
            if _is_stream_tools_unsupported_error(exc):
                yield {
                    "type": "message",
                    "message": self._fallback_non_stream_tool_turn(
                        messages, tools, max_tokens, exc
                    ),
                }
                return
            raise RuntimeError(f"模型调用失败：{exc}") from exc

        known_names = {
            str((tool.get("function") or {}).get("name") or "")
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        }
        known_names.discard("")
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        announced: set[int] = set()
        last_index = 0
        try:
            for chunk in stream:
                if not getattr(chunk, "choices", None):
                    continue
                delta = getattr(chunk.choices[0], "delta", None)
                if delta is None:
                    continue
                for item in getattr(delta, "tool_calls", None) or []:
                    raw_index = getattr(item, "index", None)
                    try:
                        index = int(raw_index) if raw_index is not None else last_index
                    except (TypeError, ValueError):
                        index = last_index
                    last_index = index
                    slot = calls.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    call_id = str(getattr(item, "id", None) or "")
                    if call_id and not slot["id"]:
                        slot["id"] = call_id
                    function = getattr(item, "function", None)
                    name_piece = str(getattr(function, "name", None) or "")
                    if name_piece and not slot["name"].endswith(name_piece):
                        slot["name"] += name_piece
                    arg_piece = str(getattr(function, "arguments", None) or "")
                    if arg_piece:
                        slot["arguments"] += arg_piece
                    if index not in announced and (
                        slot["name"] in known_names
                        or (slot["name"] and slot["arguments"])
                    ):
                        announced.add(index)
                        yield {
                            "type": "tool_progress",
                            "name": slot["name"],
                            "index": index,
                        }
                text = getattr(delta, "content", None) or ""
                if text:
                    content_parts.append(text)
                    yield {"type": "delta", "text": text}
        except APIError as exc:
            raise RuntimeError(f"模型调用失败：{exc}") from exc

        for index in sorted(calls):
            if index not in announced and calls[index]["name"]:
                announced.add(index)
                yield {
                    "type": "tool_progress",
                    "name": calls[index]["name"],
                    "index": index,
                }
        tool_calls = [
            SimpleNamespace(
                index=index,
                id=calls[index]["id"] or f"call_{index}",
                type="function",
                function=SimpleNamespace(
                    name=calls[index]["name"],
                    arguments=calls[index]["arguments"] or "{}",
                ),
            )
            for index in sorted(calls)
            if calls[index]["name"] or calls[index]["arguments"]
        ]
        yield {
            "type": "message",
            "message": SimpleNamespace(
                content="".join(content_parts),
                tool_calls=tool_calls,
            ),
        }

    def _structured(
        self,
        system: str,
        user: str,
        output_type: type[T],
        # 32k 不够：素材变多后长研报能写到 5 万字，JSON 写到一半被截断，
        # 校验必然失败（重研长报告时遇到过：写到 49518 字处 EOF）。
        # 网关接受到 96k，这里给 64k 留出余量。
        max_tokens: int = 64_000,
    ) -> T:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                content, usage = self._stream_content_with_retry(messages, max_tokens)
            except APIError as exc:
                raise RuntimeError(f"模型调用失败：{exc}") from exc
            emit_event(
                self.event_sink,
                "model_response",
                "structured_generation",
                attempt=attempt + 1,
                model=self.model,
                content=content,
                usage=usage,
            )
            try:
                result = output_type.model_validate_json(_extract_json(content))
                emit_event(
                    self.event_sink,
                    "schema_validation",
                    "structured_generation",
                    attempt=attempt + 1,
                    status="passed",
                    output_type=output_type.__name__,
                )
                return result
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                last_error = exc
                emit_event(
                    self.event_sink,
                    "schema_validation",
                    "structured_generation",
                    attempt=attempt + 1,
                    status="failed",
                    output_type=output_type.__name__,
                    error=str(exc)[:2000],
                )
                if attempt == 0:
                    messages.extend(
                        [
                            {"role": "assistant", "content": content},
                            {
                                "role": "user",
                                "content": "上一个JSON不符合Schema。请修复并只返回完整合法JSON。"
                                f"\n校验错误：{str(exc)[:2000]}",
                            },
                        ]
                    )
        raise RuntimeError(f"模型结构化输出校验失败：{last_error}")

    def judge_checkpoints(
        self, items: list[dict[str, Any]], evidence: str
    ) -> CheckpointVerdictBatch:
        """一次核对同一只票的多条判断项：只在证据里拿得出依据时才允许下结论。"""
        system = (
            "你是投资判断的核对员。只根据给出的证据，逐条判断每个判断项是否已被证实或推翻。\n"
            "规则：\n"
            "1. 数字型判断项（确认信号里写了具体数字）：只有证据里出现能对上该确认信号的"
            "原始数字时，才可判 confirmed 或 broken，并把数字（带单位）填进 numbers。\n"
            "2. 事件型判断项（确认信号不是数字，例如失效条件）：只有证据原文明确写到"
            "该事件已经发生时，才可判 broken，并把原文里的那句话填进 quotes。\n"
            "3. kind 为 invalidation 的判断项只允许 broken 或 insufficient：它成立意味着"
            "本版逻辑被推翻；'逻辑没有失效'不是你能给的结论。\n"
            "4. 证据与判断项无关、对不上确认信号、或判断项的时间窗口还没走完，一律 insufficient。\n"
            "5. 不许推测，不许用常识补全，不许因为'看起来合理'就下结论；"
            "不许给出任何买入或卖出建议。\n"
            "6. reason 用一句中文说明为什么；每条都要带回输入里的 index。\n"
            "输出格式：只返回一个 JSON 对象，顶层键是 items，"
            "严格符合下面的 JSON Schema，不要加任何解释文字：\n"
            f"{json.dumps(CheckpointVerdictBatch.model_json_schema(), ensure_ascii=False)}"
        )
        user = json.dumps(
            {"判断项": items, "证据": evidence or "（无）"},
            ensure_ascii=False,
        )
        return self._structured(system, user, CheckpointVerdictBatch, max_tokens=8000)

    def draft_training_rules(self, payload: dict[str, Any]) -> TrainingRuleDraftBatch:
        """训练场规则草案：只看统计和去标识后的记录，只描述规律。

        不给买卖建议，不预测涨跌，不写目标价；证据不足就返回空列表。
        """
        system = (
            "你是股票投资复盘的复盘助手。数据可能是模拟交易，也可能是导入的实盘流水；"
            "实盘流水通常没有理由标签、计划持有和失效条件，缺的字段就留空，不要编造。\n"
            "你的任务：只根据给出的统计与记录，起草 0-3 条可验证的「个人规则草案」，"
            "帮用户看清自己的交易规律。\n"
            "硬约束：\n"
            "1. 只描述规律，不评价对错，不给买入或卖出建议，不预测涨跌，不写目标价，"
            "不推荐任何股票。\n"
            "2. 证据不足就返回空列表；宁缺毋滥，最多 3 条。\n"
            "3. target=criterion：建议修改用户已有的一条选股口径阈值。criterion_id 必须来自"
            "「我的口径」，suggested_value 必须是数字且与当前值不同。\n"
            "4. target=preference：记一条偏好规则（描述用户自己的习惯或约束），"
            "criterion_id 与 suggested_value 留空。\n"
            "5. 不要重复「已有规则」里已采纳或已忽略的规则。\n"
            "6. 每条都要有 basis（一句话依据，引用给出的数字）和 evidence"
            "（依据条目列表，0-5 条）。\n"
            "输出格式：只返回一个 JSON 对象，顶层键是 rules，严格符合下面的 JSON Schema，"
            "不要加任何解释文字：\n"
            f"{json.dumps(TrainingRuleDraftBatch.model_json_schema(), ensure_ascii=False)}"
        )
        user = json.dumps(payload, ensure_ascii=False)
        return self._structured(system, user, TrainingRuleDraftBatch, max_tokens=8000)

    def update_memory(self, payload: dict[str, Any]) -> MemoryUpdate:
        """把持仓、交易、自选、口径等事实合并进整篇个人记忆文档。

        只整理用户自己的事实与偏好，不给买卖建议；输出完整新版文档与一句改动说明。
        """
        schema = json.dumps(MemoryUpdate.model_json_schema(), ensure_ascii=False)
        user = json.dumps(payload, ensure_ascii=False)
        return self._structured(
            memory_update_system_prompt(schema), user, MemoryUpdate, 32_000
        )

    def update_plans(self, payload: dict[str, Any]) -> PlanUpdate:
        """按记忆与事实更新当前计划和阻碍（操作意见需用户确认，不自动下单）。"""
        schema = json.dumps(PlanUpdate.model_json_schema(), ensure_ascii=False)
        user = json.dumps(payload, ensure_ascii=False)
        return self._structured(
            plan_update_system_prompt(schema), user, PlanUpdate, 16_000
        )

    def select_today_items(self, payload: dict[str, Any]) -> TodaySelection:
        """从候选池里挑出今天值得看的推荐信息，并写「为什么推给你」。"""
        schema = json.dumps(TodaySelection.model_json_schema(), ensure_ascii=False)
        user = json.dumps(payload, ensure_ascii=False)
        return self._structured(
            today_feed_system_prompt(schema), user, TodaySelection, 8_000
        )

    def candidate_note(
        self,
        candidate: dict[str, Any],
        about_me: dict[str, Any],
    ) -> CandidateNote:
        """推荐卡上那一句话：这只票为什么在我名单里。

        只解释，不排名：排名仍是规则 + 相似度算出来的，模型说什么都改不了名单。
        """
        schema = json.dumps(CandidateNote.model_json_schema(), ensure_ascii=False)
        user = json.dumps(
            {"candidate": candidate, "about_me": about_me}, ensure_ascii=False
        )
        return self._structured(
            candidate_note_system_prompt(schema), user, CandidateNote, 2_000
        )

    def deep_research(
        self,
        security: SecurityCandidate,
        context: str,
        market: MarketSnapshot,
        previous_report: ResearchReport | None = None,
        fundamentals: dict[str, Any] | None = None,
        prior_claims: list[dict[str, Any]] | None = None,
        # 我的交易画像：让这份研究对着我的风格写，而不是通用模板
        trader_profile: dict[str, Any] | None = None,
        # 最近框架事件：只作背景，不是这家公司的证据
        recent_events: list[dict[str, Any]] | None = None,
        # 我的框架规则：只作「我的标准」背景，不是这家公司的证据
        my_rules: dict[str, Any] | None = None,
        # 研究工作台项目背景：当前账号为该标的收集的资料摘要与笔记摘录
        research_project: dict[str, Any] | None = None,
    ) -> ResearchReport:
        report_schema = ResearchReport.model_json_schema()
        # role_review 由独立的多角色流水线产生，不让主研报模型猜这个字段。
        report_schema.get("properties", {}).pop("role_review", None)
        schema = json.dumps(report_schema, ensure_ascii=False)
        previous = previous_report.model_dump(mode="json") if previous_report else None
        user_payload = {
            "security": security.model_dump(mode="json"),
            "market_snapshot": market.model_dump(mode="json"),
            "financial_statements": fundamentals,
            "previous_report": previous,
            "prior_claims": prior_claims or [],
        }
        if trader_profile:
            user_payload["my_trading_profile"] = trader_profile
        if recent_events:
            user_payload["recent_framework_events"] = recent_events
        if my_rules:
            user_payload["my_rules"] = my_rules
        if research_project:
            user_payload["research_project"] = research_project
        parts: list[str] = []
        if prior_claims:
            # 沉淀必须真的被用上：把既有判断交给模型逐条复核，
            # 而不是只摆在那里让模型自己"想起"它。
            parts.append(
                "这是对我既有判断的复核：prior_claims 是我此前沉淀下来的判断"
                "（历史观点，不是本次的事实来源）。逐条给出处理——站得住的沿用并"
                "说明为什么仍成立；站不住的明确推翻并写清是哪条新证据推翻了它；"
                "证据不足的标成待验证并写清还缺什么。沿用或推翻任何一条，都必须用"
                "本次材料重新给证据，禁止照抄历史结论，也禁止因为它已存在就不给证据。"
                "本次报告要写清我的判断这次变了什么，没变也要说明为什么没变。\n\n"
            )
        if research_project:
            parts.append(
                "research_project 是用户在当前账号的研究工作台里为这只票积累的背景："
                "materials 是他收集的资料/公告/财报摘要"
                "（带 evidence_level 档位：事实/估算/没核到），"
                "note_excerpt 是他自己写的研究笔记。它们只用来说明他已经掌握什么、关注什么，"
                "不是本次原始披露材料：笔记和「没核到」不能当作事实证据，引用资料时要写清标题；"
                "与原始披露材料冲突时以原始披露材料为准。\n\n"
            )
        if previous:
            parts.append(
                "这是一次观点更新：上一版判断见 previous_report，只把它当作待复核的"
                "历史观点，不得当作新事实；沿用或推翻上一版的任何结论，都必须用本次"
                "新材料重新给证据。one_line_view 要写清这次判断变了什么；没变也要说明"
                "为什么没变。\n\n"
            )
        else:
            parts.append(
                "请基于以下证券信息、行情快照、结构化财报数据和原始披露材料生成研究报告。\n\n"
            )
        instruction = "".join(parts)
        user = (
            instruction
            + json.dumps(user_payload, ensure_ascii=False)
            + "\n\n原始披露材料："
            + context
        )
        return self._structured(
            research_system_prompt(
                security.sector_template,
                schema,
                with_profile=bool(trader_profile),
                with_rules=bool(my_rules),
                with_research_project=bool(research_project),
            ),
            user,
            ResearchReport,
        )

    def multi_role_review(
        self,
        security: SecurityCandidate,
        context: str,
        market: MarketSnapshot,
        report: ResearchReport,
        fundamentals: dict[str, Any] | None = None,
    ) -> RoleReview:
        """三路并行独立判断，再单独做一次交叉对账；不改写原始研报。"""
        lens_schema = json.dumps(RoleLens.model_json_schema(), ensure_ascii=False)
        report_summary = {
            "one_line_view": report.one_line_view,
            "valuation_view": report.valuation_view,
            "research_priority": report.research_priority,
            "target_price_status": report.target_price_status,
            "target_price_low": report.target_price_low,
            "target_price_high": report.target_price_high,
            "target_price_basis": report.target_price_basis,
            "invalidation_condition": report.invalidation_condition,
            "scenarios": [item.model_dump(mode="json") for item in report.scenarios],
        }
        user = json.dumps(
            {
                "security": security.model_dump(mode="json"),
                "market_snapshot": market.model_dump(mode="json"),
                "financial_statements": fundamentals,
                "research_report_summary": report_summary,
                "materials_excerpt": context[:18_000],
            },
            ensure_ascii=False,
        )
        roles = ["technical", "fundamental", "risk"]
        lenses: dict[str, RoleLens] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {
                pool.submit(
                    self._structured,
                    role_system_prompt(role, lens_schema),
                    user,
                    RoleLens,
                    8_000,
                ): role
                for role in roles
            }
            for future in as_completed(futures):
                role = futures[future]
                lens = future.result()
                lens.role = role
                lenses[role] = lens

        cross_schema = json.dumps(CrossCheck.model_json_schema(), ensure_ascii=False)
        crosscheck_input = json.dumps(
            {
                "research_report_summary": report_summary,
                "role_lenses": {role: lenses[role].model_dump(mode="json") for role in roles},
            },
            ensure_ascii=False,
        )
        cross_check = self._structured(
            crosscheck_system_prompt(cross_schema), crosscheck_input, CrossCheck, 8_000
        )
        return RoleReview(
            technical=lenses["technical"],
            fundamental=lenses["fundamental"],
            risk=lenses["risk"],
            cross_check=cross_check,
        )

    def assess_change(
        self,
        security: SecurityCandidate,
        title: str,
        url: str,
        text: str,
        previous_report: ResearchReport | None,
    ) -> ChangeAssessment:
        schema = json.dumps(ChangeAssessment.model_json_schema(), ensure_ascii=False)
        user = json.dumps(
            {
                "security": security.model_dump(mode="json"),
                "new_document": {"title": title, "url": url, "text": text[:35_000]},
                "previous_report": (
                    previous_report.model_dump(mode="json") if previous_report else None
                ),
            },
            ensure_ascii=False,
        )
        return self._structured(change_system_prompt(schema), user, ChangeAssessment)
