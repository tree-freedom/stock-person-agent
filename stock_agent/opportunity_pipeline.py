"""机会邮件第 4 批：模型流水线（L2 粗看 → L3 独立核查 → 估值员 → L4 成稿）。

- 由每天 08:00 / 17:00 机会检查通过
  `run_opportunity_check(..., composer=run_opportunity_pipeline)` 注入
  （新筛出的机会与关注池「新命中 L1 规则」都走这条流水线）；
  只在开关开启、有候选且每日 Agent 燃料值预算允许时运行；
- 每层模型调用前 `range_usage.enforce_budget`（内部先 `check_budget`）先算再调，
  超限或未配置立即停手、不调后续模型、不发信，由 `opportunity_mail_runs` 与 logger 留痕；
  调用后按服务商返回的真实 usage 写 `range_usage`（各层 calls / input / output /
  total token / fuel_units）；
- 缓存：输入（层 / 模型 / prompt 版本 / 系统提示 / 事实摘要 / 公告摘录）哈希不变就命中
  持久化表 `opportunity_model_cache`（按账号隔离），不重复调模型、不重复记用量；
  输入或模型 / prompt 变化、过期后失效；成功默认 7 天、调用失败默认 6 小时、
  解析 / 校验失败默认最多 30 分钟（避免坏输出长时间挡住重试）；
  与 30 天发送去重是两回事；
- L2 输入精简（命中规则 / 类别 / 关键数字 / 基础指标），输出结构化继续或硬伤；
- L3 独立核查只给原始数字与公告摘录（不含 L1/L2 结论），任务是挑错；结论必须带可核对
  出处（公告 / 财报 / 数据来源名称 + 日期 + 链接或可核对来源），无出处不得作为核查依据；
  不合格剔除、无法核实标记 unverified 剔除；
- 估值员按与 L3 同量级预算独立给出估值判断 / 关键假设 / 依据；不编造数字或出处；
  无法估值时明确写缺数据 / 不确定，不硬给；
- L4 主编只基于前序已核实事实成稿；邮件固定字段仍由 `opportunity_mail` 模板渲染；
  按候选条数动态给 max_tokens（10 条封顶 6000，重试硬上限 8192）；finish_reason=length
  或输出疑似被截断时不把截断内容当成功，自动提高上限重试一次，仍截断则降级留痕不发信；
- 任何模型失败 / 超时 / 解析失败都优雅降级：跳过该条或整封不发，留 trace 在报告
  （写入 `opportunity_mail_runs.detail`）与 logger，不把半成品当成品发信。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import connections, opportunity_mail, range_usage
from stock_agent.config import Settings, get_settings
from stock_agent.database import Document, OpportunityModelCache, Security

logger = logging.getLogger(__name__)

PROMPT_VERSION = "opportunity-pipeline-v2"
PIPELINE_STAGES: tuple[str, ...] = ("L2", "L3", "valuation", "L4")
STAGE_LABELS: dict[str, str] = {
    "L2": "L2 粗看硬伤",
    "L3": "L3 独立核查",
    "valuation": "估值员",
    "L4": "L4 成稿发信",
}
# 方案里的量级参考（token/次）：用于调用前预算预估与报告对比，实际以服务商 usage 为准。
LAYER_TOKEN_ESTIMATES: dict[str, int] = {
    "L2": 477,
    "L3": 2432,
    "valuation": 2432,
    "L4": 2198,
}
# 单次输出上限，控制 token 消耗与成本；不是实际产出保证。
STAGE_MAX_TOKENS: dict[str, int] = {
    "L2": 1200,
    "L3": 1600,
    "valuation": 1600,
    "L4": 6000,
}
# L4 一次成稿最多 10 条（每条含依据出处 / 风险 / 估值 / 核查要点），原 2200 会被
# kimi-k3.1-pro 的 reasoning + 7 条正文顶满截断；按条数给预算并封顶 6000，
# 首次被截断时最多提高到 8192 重试一次，避免无限放大。
L4_MAX_TOKENS_BASE = 1200
L4_MAX_TOKENS_PER_ITEM = 480
L4_RETRY_MAX_TOKENS = 8192
# 解析 / 校验失败的缓存 TTL 上限：调用失败（超时 / 网络）仍按配置默认 6 小时。
INVALID_CACHE_TTL_MINUTES = 30
MAX_ANNOUNCEMENTS = 4
MAX_EXCERPT_CHARS = 240
MAX_ANNOUNCEMENT_PDF_BYTES = 4 * 1024 * 1024
MAX_ANNOUNCEMENT_EXCERPTS = 2
MAX_L2_METRICS = 12
MAX_L3_METRICS = 18
DEFAULT_FAST_MODEL = "deepseek-v4.1-flash-economy"
DEFAULT_STRONG_MODEL = "kimi-k3.1-pro"

# 原始数字白名单：不含 L1 的命中规则 / 命中预置 / 筛选结论字段。
RAW_METRIC_KEYS: tuple[str, ...] = (
    "price",
    "pe_ttm",
    "pb",
    "pb_self",
    "pe_percentile_3y",
    "pb_percentile_3y",
    "dividend_yield_pct",
    "buyback_yield_pct",
    "total_yield_pct",
    "market_cap",
    "amount",
    "listing_years",
    "mc_to_ncav",
    "adj_ncav_to_mc",
    "ncav",
    "net_cash_strict",
    "net_cash_strict_to_mc",
    "adt20",
    "stale_days",
    "market_cap_check",
)

L2_SYSTEM = (
    "你是 L2 粗看员。只做快速硬伤筛查：明显价值陷阱 / 数据矛盾 / 缺关键数据 / 停牌等判 "
    "reject，否则 continue。不要长篇思考，不给目标价、涨跌预测或买卖建议。只输出 JSON："
    '{"decision":"continue|reject","red_flags":["硬伤原因"],"summary":"一句话"}'
    "；reject 必须有非空 red_flags。"
)

L3_SYSTEM = (
    "你是独立核查员。只根据输入的原始数字与公告摘录挑错（数据矛盾 / 公告反证 / 硬伤 / "
    "缺数据），没有任何筛选结论可依赖。结论必须带可核对出处（公告 / 财报 / 数据来源名称 + "
    "日期 + url 或 publisher），无出处的问题不得使用。判定口径：用给出的公告摘录与数据来源"
    "核对后未发现硬伤或反证即可 pass（未能核对的项写进 data_gaps），发现带出处的硬伤/反证判 "
    "reject，完全缺少可核对资料才判 unverified。不要长篇思考，"
    "不给目标价、涨跌预测或买卖建议。只输出 JSON："
    '{"verdict":"pass|reject|unverified","issues":[{"issue":"...","severity":"high|medium|low",'
    '"source":{"title":"...","date":"YYYY-MM-DD","url":"","publisher":"..."}}],'
    '"sources":[{"title":"...","date":"YYYY-MM-DD","url":"","publisher":"..."}],'
    '"data_gaps":["..."],"summary":"..."}'
    "；pass 或 reject 必须至少给出一个带出处的 issues 或 sources。"
)

VALUATION_SYSTEM = (
    "你是独立估值员。只根据输入的原始数字、公告摘录与带出处的核查问题，给估值判断 / "
    "关键假设 / 依据；不得编造数字或出处，每条证据与假设都要带 source（title + date + url "
    "或 publisher）；不写目标价、不预测涨跌、不给买卖建议。数据不足或不确定时 valuable=false "
    "并在 missing_data / uncertainty 写明缺什么或不确定，不要硬给估值。不要长篇思考，只输出 "
    'JSON：{"valuable":true|false,"summary":"...","key_assumptions":[{"assumption":"...",'
    '"basis":"...","source":{"title":"...","date":"YYYY-MM-DD","url":"","publisher":"..."}}],'
    '"evidence":[{"fact":"...","source":{"title":"...","date":"YYYY-MM-DD","url":"","publisher":"..."}}],'
    '"missing_data":["..."],"uncertainty":"low|medium|high 或文字"}'
)

L4_SYSTEM = (
    "你是机会邮件主编。只基于输入里已核实的事实与出处写每只标的的邮件内容，不得新增输入里"
    "没有的数字、事实或出处，不得写目标价、涨跌预测或买卖建议。每条字段简洁完整，完整输出"
    "全部条目，不要截断；不要长篇思考，只输出一个合法 JSON 对象："
    '{"items":[{"market":"...","code":"...","basis":"依据出处（公告/财报名称+日期+链接或可核对来源）",'
    '"risks":["已知风险，含核查问题与估值不确定性"],"valuation":"估值参考（关键假设与依据；'
    '无法估值写明缺数据/不确定）","verification":"独立核查要点（带出处）"}]}'
)

# ---------------------------------------------------------------- 模型调用封装


@dataclass
class ModelCallResult:
    ok: bool
    content: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    model: str = ""
    latency_ms: int = 0
    finish_reason: str = ""


class ModelClient:
    """模型调用接口；单测用假客户端注入，生产走 OpenAI 兼容客户端。"""

    def complete(
        self, *, layer: str, model: str, system: str, user: str, max_tokens: int
    ) -> ModelCallResult:
        raise NotImplementedError


def _sanitize_error(exc: BaseException, secret: str = "") -> str:
    text = f"{type(exc).__name__}: {exc}"
    if secret:
        text = text.replace(secret, "***")
    text = re.sub(
        r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"',}]+", r"\1***", text
    )
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._-]{4,}", r"\1***", text)
    text = re.sub(r"sk-[A-Za-z0-9_-]{4,}", "sk-***", text)
    return " ".join(text.split())[:240]


def _extract_usage(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    dump = getattr(raw, "model_dump", None)
    if callable(dump):
        try:
            data = dump(mode="json")
        except Exception:  # noqa: BLE001 - usage 形状异常不掩盖主流程
            data = None
        if isinstance(data, dict):
            extra = getattr(raw, "model_extra", None)
            if isinstance(extra, dict):
                for key, value in extra.items():
                    data.setdefault(key, value)
            return data
    data: dict[str, Any] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(raw, key, None)
        if value is not None:
            data[key] = value
    return data


class OpenAIModelClient(ModelClient):
    """复用仓库 connections.llm_config（模型档案 / ARK_* 环境变量）的 OpenAI 兼容调用。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def complete(
        self, *, layer: str, model: str, system: str, user: str, max_tokens: int
    ) -> ModelCallResult:
        from openai import OpenAI

        llm = connections.llm_config(self.settings)
        if not llm.configured:
            return ModelCallResult(
                ok=False,
                error="尚未配置模型服务（在设置 → 连接里配置，或设置 ARK_API_KEY）",
                model=model,
            )
        timeout = max(5.0, float(self.settings.opportunity_llm_timeout_seconds or 180))
        client = OpenAI(
            api_key=llm.api_key or "ollama",
            base_url=llm.base_url,
            timeout=timeout,
            max_retries=0,
        )
        started = time.monotonic()
        effort = (self.settings.opportunity_reasoning_effort or "").strip().lower()
        request_kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            if effort:
                response = client.chat.completions.create(
                    **request_kwargs, reasoning_effort=effort
                )
            else:
                response = client.chat.completions.create(**request_kwargs)
        except Exception as exc:  # noqa: BLE001 - 模型失败要降级留痕，不抛给上层
            detail = _sanitize_error(exc, llm.api_key)
            lowered = detail.lower()
            effort_rejected = effort and (
                "reasoning_effort" in lowered
                or "reasoning effort" in lowered
                or "不支持" in detail
            )
            effort_unsupported = effort_rejected and (
                any(
                    word in lowered
                    for word in (
                        "support",
                        "unsupported",
                        "invalid",
                        "unknown",
                        "not allowed",
                    )
                )
                or "不支持" in detail
            )
            if effort_unsupported:
                logger.info("模型不支持 reasoning_effort，去掉该参数重试一次")
                try:
                    response = client.chat.completions.create(**request_kwargs)
                except Exception as retry_exc:  # noqa: BLE001
                    return ModelCallResult(
                        ok=False,
                        error=_sanitize_error(retry_exc, llm.api_key),
                        model=model,
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
            else:
                return ModelCallResult(
                    ok=False,
                    error=detail,
                    model=model,
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
        latency_ms = int((time.monotonic() - started) * 1000)
        content = ""
        finish_reason = ""
        try:
            choices = response.choices or []
            if choices:
                choice = choices[0]
                content = choice.message.content or ""
                finish_reason = str(getattr(choice, "finish_reason", "") or "")
        except Exception:  # noqa: BLE001 - 响应形状不对按空内容交给解析器
            content = ""
        if not isinstance(content, str):
            content = str(content)
        actual_model = str(getattr(response, "model", "") or model)
        return ModelCallResult(
            ok=True,
            content=content,
            usage=_extract_usage(getattr(response, "usage", None)),
            model=actual_model,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
        )


def model_for_layer(settings: Settings | None, layer: str) -> str:
    settings = settings or get_settings()
    if layer == "L2":
        return (settings.opportunity_fast_model or "").strip() or DEFAULT_FAST_MODEL
    return (settings.opportunity_strong_model or "").strip() or DEFAULT_STRONG_MODEL


def max_tokens_for_layer(layer: str, *, item_count: int = 1) -> int:
    """单次输出上限：L4 按候选条数动态计算并封顶，其余层用固定值。"""
    if layer == "L4":
        budget = L4_MAX_TOKENS_BASE + L4_MAX_TOKENS_PER_ITEM * max(1, int(item_count))
        return min(STAGE_MAX_TOKENS["L4"], budget)
    return STAGE_MAX_TOKENS.get(layer, 800)


# ---------------------------------------------------------------- 结构化输出解析


def _text(value: Any, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


def _string_list(value: Any, limit: int = 8, item_limit: int = 300) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for raw in value:
        text = _text(raw, item_limit)
        if text:
            items.append(text)
        if len(items) >= limit:
            break
    return items


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def extract_json_object(content: str) -> dict[str, Any]:
    """从模型输出里提取 JSON 对象：优先代码块，容忍前后说明文字与杂散花括号。"""
    text = (content or "").strip()
    if not text:
        raise ValueError("模型返回空内容")
    decoder = json.JSONDecoder()
    candidates = [match.group(1).strip() for match in _FENCED_JSON_RE.finditer(text)]
    candidates.append(text)
    last_error: ValueError | None = None
    saw_object_start = False
    for candidate in candidates:
        if not candidate:
            continue
        for index, char in enumerate(candidate):
            if char != "{":
                continue
            saw_object_start = True
            try:
                data, _ = decoder.raw_decode(candidate, index)
            except ValueError as exc:
                last_error = exc
                continue
            if isinstance(data, dict):
                return data
    if last_error is not None:
        raise ValueError(f"JSON 解析失败：{last_error}") from last_error
    if saw_object_start:
        raise ValueError("JSON 顶层必须是对象")
    raise ValueError("响应中没有 JSON 对象")


def normalize_source(raw: Any) -> dict[str, str] | None:
    """核查 / 估值出处：必须有名称 + 日期，且链接或发布方 / 数据来源至少一个。"""
    if not isinstance(raw, dict):
        return None
    title = _text(
        raw.get("title")
        or raw.get("name")
        or raw.get("document")
        or raw.get("report")
        or raw.get("source_name")
    )
    published = _text(
        raw.get("date")
        or raw.get("published_at")
        or raw.get("publish_date")
        or raw.get("time")
    )
    url = _text(raw.get("url") or raw.get("link") or raw.get("source_url"), 500)
    publisher = _text(
        raw.get("publisher")
        or raw.get("source")
        or raw.get("provider")
        or raw.get("source_name")
    )
    if not title or not published or not (url or publisher):
        return None
    return {"title": title, "date": published, "url": url, "publisher": publisher}


def parse_l2_result(content: str) -> dict[str, Any]:
    data = extract_json_object(content)
    raw_decision = data.get("decision")
    if isinstance(raw_decision, str):
        value = raw_decision.strip().lower()
        if value in {"continue", "pass", "ok", "yes", "true", "1"}:
            decision = "continue"
        elif value in {"reject", "stop", "no", "false", "0"}:
            decision = "reject"
        else:
            raise ValueError(f"未知 decision：{value}")
    elif isinstance(data.get("continue"), bool):
        decision = "continue" if data["continue"] else "reject"
    else:
        raise ValueError("缺少 decision")
    flags = _string_list(
        data.get("red_flags") if "red_flags" in data else data.get("hard_flaws"),
        limit=5,
        item_limit=160,
    )
    if decision == "reject" and not flags:
        raise ValueError("reject 必须给出硬伤原因")
    return {
        "decision": decision,
        "red_flags": flags,
        "summary": _text(data.get("summary") or data.get("reason"), 200),
    }


def parse_l3_result(content: str) -> dict[str, Any]:
    data = extract_json_object(content)
    raw_verdict = _text(data.get("verdict") or data.get("decision") or data.get("result")).lower()
    if raw_verdict in {"pass", "passed", "ok", "continue"}:
        verdict = "pass"
    elif raw_verdict in {"reject", "rejected", "fail", "failed", "no"}:
        verdict = "reject"
    elif raw_verdict in {
        "unverified",
        "uncertain",
        "unknown",
        "insufficient",
        "cannot_verify",
    }:
        verdict = "unverified"
    else:
        raise ValueError("缺少 verdict（pass / reject / unverified）")
    raw_issues = data.get("issues")
    if raw_issues is None:
        raw_issues = []
    if not isinstance(raw_issues, list):
        raise ValueError("issues 必须是数组")
    sourced: list[dict[str, Any]] = []
    unsourced = 0
    for raw in raw_issues:
        if isinstance(raw, str):
            raw = {"issue": raw}
        if not isinstance(raw, dict):
            continue
        issue = _text(
            raw.get("issue")
            or raw.get("reason")
            or raw.get("description")
            or raw.get("detail"),
            300,
        )
        if not issue:
            continue
        source = normalize_source(raw.get("source") or raw.get("citation"))
        if source is None:
            unsourced += 1
            continue
        severity = _text(raw.get("severity") or "medium").lower()
        if severity not in {"high", "medium", "low"}:
            severity = "medium"
        sourced.append({"issue": issue, "severity": severity, "source": source})
    raw_sources = data.get("sources")
    if raw_sources is None:
        raw_sources = data.get("verification_sources") or []
    if not isinstance(raw_sources, list):
        raise ValueError("sources 必须是数组")
    sources: list[dict[str, str]] = []
    unsourced_sources = 0
    for raw in raw_sources:
        source = normalize_source(raw)
        if source is None:
            unsourced_sources += 1
            continue
        sources.append(source)
    gaps = _string_list(data.get("data_gaps"), limit=6, item_limit=160)
    summary = _text(data.get("summary") or data.get("conclusion"), 300)
    downgraded = ""
    if verdict == "reject" and not sourced:
        verdict = "unverified"
        downgraded = "核查结论缺少可核对出处，降级为未核实"
    elif verdict == "pass" and not sourced and not sources:
        verdict = "unverified"
        downgraded = "核查结论缺少可核对出处，降级为未核实"
    return {
        "verdict": verdict,
        "issues": sourced[:6],
        "sources": sources[:6],
        "data_gaps": gaps,
        "summary": summary,
        "unsourced_issues": unsourced,
        "unsourced_sources": unsourced_sources,
        "downgraded_reason": downgraded,
    }


def parse_valuation_result(content: str) -> dict[str, Any]:
    data = extract_json_object(content)
    valuable = data.get("valuable")
    if isinstance(valuable, str):
        lowered = valuable.strip().lower()
        if lowered in {"true", "yes", "1"}:
            valuable = True
        elif lowered in {"false", "no", "0"}:
            valuable = False
    if not isinstance(valuable, bool):
        raise ValueError("valuable 必须是布尔值")
    summary = _text(data.get("summary") or data.get("conclusion") or data.get("judgment"), 500)
    evidence: list[dict[str, Any]] = []
    unsourced = 0
    raw_evidence = data.get("evidence")
    if raw_evidence is None:
        raw_evidence = []
    if not isinstance(raw_evidence, list):
        raise ValueError("evidence 必须是数组")
    for raw in raw_evidence:
        if not isinstance(raw, dict):
            continue
        fact = _text(
            raw.get("fact") or raw.get("evidence") or raw.get("statement") or raw.get("claim"),
            300,
        )
        if not fact:
            continue
        source = normalize_source(raw.get("source") or raw.get("citation"))
        if source is None:
            unsourced += 1
            continue
        evidence.append({"fact": fact, "source": source})
    assumptions: list[dict[str, Any]] = []
    raw_assumptions = data.get("key_assumptions")
    if raw_assumptions is None:
        raw_assumptions = data.get("assumptions") or []
    if not isinstance(raw_assumptions, list):
        raise ValueError("key_assumptions 必须是数组")
    for raw in raw_assumptions:
        if isinstance(raw, str):
            assumption = _text(raw, 300)
            basis = ""
            source = None
        elif isinstance(raw, dict):
            assumption = _text(
                raw.get("assumption") or raw.get("text") or raw.get("name"), 300
            )
            basis = _text(raw.get("basis") or raw.get("reason") or raw.get("logic"), 300)
            source = normalize_source(raw.get("source") or raw.get("citation"))
        else:
            continue
        if not assumption:
            continue
        if source is None:
            unsourced += 1
            continue
        assumptions.append({"assumption": assumption, "basis": basis, "source": source})
    missing = _string_list(data.get("missing_data"), limit=6, item_limit=200)
    raw_uncertainty = data.get("uncertainty")
    if isinstance(raw_uncertainty, str):
        uncertainty = raw_uncertainty.strip().lower()
        if uncertainty not in {"low", "medium", "high"}:
            uncertainty = _text(raw_uncertainty, 200)
    else:
        uncertainty = ""
    if valuable:
        if not summary:
            raise ValueError("valuable=true 时必须给出 summary")
        if not evidence and not assumptions:
            raise ValueError("估值结论缺少带出处的证据或关键假设")
    elif not missing and not uncertainty:
        raise ValueError("valuable=false 时必须写明 missing_data 或 uncertainty")
    return {
        "valuable": valuable,
        "summary": summary,
        "key_assumptions": assumptions[:6],
        "evidence": evidence[:6],
        "missing_data": missing,
        "uncertainty": uncertainty,
        "unsourced_dropped": unsourced,
    }


def parse_l4_result(
    content: str, allowed: dict[tuple[str, str], dict[str, Any]]
) -> dict[str, Any]:
    data = extract_json_object(content)
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("items 必须是数组")
    if not raw_items:
        raise ValueError("items 不能为空")
    if len(raw_items) > opportunity_mail.MAX_ITEMS_PER_EMAIL:
        raise ValueError("每封最多 10 条")
    merged: list[dict[str, Any]] = []
    dropped: list[str] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            dropped.append("条目不是对象")
            continue
        market = str(raw.get("market") or "").strip().upper()
        code = str(raw.get("code") or "").strip()
        key = (market, code)
        if key not in allowed:
            dropped.append(f"未知标的 {market}{code}")
            continue
        if key in seen:
            dropped.append(f"重复标的 {market}{code}")
            continue
        basis = _text(
            raw.get("basis") or raw.get("basis_text") or raw.get("sources"), 1500
        )
        raw_risks = raw.get("risks")
        if isinstance(raw_risks, str):
            risks = [raw_risks.strip()] if raw_risks.strip() else []
        elif isinstance(raw_risks, list):
            risks = [str(item).strip() for item in raw_risks if str(item).strip()]
        else:
            risks = []
        valuation = _text(raw.get("valuation"), 800)
        verification = _text(raw.get("verification"), 600)
        missing = [
            name
            for name, ok in (
                ("basis", len(basis) >= 4),
                ("risks", bool(risks)),
                ("valuation", len(valuation) >= 4),
            )
            if not ok
        ]
        if missing:
            dropped.append(f"{market}{code} 缺少字段 {'/'.join(missing)}")
            continue
        item = dict(allowed[key])
        item["basis"] = basis
        item["risks"] = [risk[:400] for risk in risks[:8]]
        item["valuation"] = valuation
        if verification:
            item["verification"] = verification
        merged.append(item)
        seen.add(key)
    if not merged:
        detail = f"：{dropped[0]}" if dropped else ""
        raise ValueError(f"没有校验通过的邮件条目{detail}")
    return {"items": merged, "dropped": dropped}


# ---------------------------------------------------------------- 输入构造


def _snapshot(item: dict[str, Any]) -> dict[str, Any]:
    snapshot = item.get("snapshot")
    return snapshot if isinstance(snapshot, dict) else {}


def _raw_numbers(item: dict[str, Any], limit: int = MAX_L3_METRICS) -> dict[str, Any]:
    snapshot = _snapshot(item)
    numbers: dict[str, Any] = {}
    for key in RAW_METRIC_KEYS:
        value = snapshot.get(key)
        if value is None or isinstance(value, bool):
            continue
        numbers[key] = value
        if len(numbers) >= limit:
            break
    return numbers


def _data_source(item: dict[str, Any]) -> str:
    day = str(item.get("scan_date") or "")
    return f"每日规则筛 L1 daily_screen_hits 公开行情 / 财报快照（扫描日 {day or '未知'}）"


def _data_sources(item: dict[str, Any]) -> list[dict[str, str]]:
    day = str(item.get("scan_date") or "")
    return [
        {
            "title": "每日规则筛 L1 daily_screen_hits 公开行情 / 财报快照",
            "date": day or "未知",
            "url": "",
            "publisher": "每日规则筛 L1",
        }
    ]


def l2_input(item: dict[str, Any]) -> dict[str, Any]:
    """L2 输入：尽量精简，命中规则 / 类别、关键数字与基础指标。"""
    key_numbers = item.get("key_numbers")
    if not isinstance(key_numbers, list) or not key_numbers:
        key_numbers = opportunity_mail.format_key_numbers(
            str(item.get("rule") or ""),
            str(item.get("market") or "A").upper(),
            _snapshot(item),
        )
    rule = str(item.get("rule") or "")
    return {
        "market": str(item.get("market") or "A").upper(),
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "rule": rule,
        "rule_label": str(
            item.get("rule_label")
            or opportunity_mail.RULE_BY_KEY.get(rule, {}).get("label")
            or rule
        ),
        "key_numbers": [str(value) for value in key_numbers][:6],
        "metrics": _raw_numbers(item, limit=MAX_L2_METRICS),
        "industry": str(item.get("industry") or ""),
        "notes": _string_list(item.get("notes"), limit=6, item_limit=80),
        "scan_date": str(item.get("scan_date") or ""),
    }


def l3_input(item: dict[str, Any], announcements: list[dict[str, Any]]) -> dict[str, Any]:
    """L3 独立核查输入：只有原始数字与公告摘录，不含 L1/L2 结论。"""
    return {
        "market": str(item.get("market") or "A").upper(),
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "industry": str(item.get("industry") or ""),
        "data_as_of": str(item.get("scan_date") or ""),
        "data_source": _data_source(item),
        "data_sources": _data_sources(item),
        "raw_numbers": _raw_numbers(item),
        "announcements": announcements,
    }


def valuation_input(
    item: dict[str, Any], announcements: list[dict[str, Any]], l3: dict[str, Any]
) -> dict[str, Any]:
    """估值员输入：原始数字 + 公告摘录 + 已带出处的核查问题（不含 L1/L2 结论）。"""
    return {
        "market": str(item.get("market") or "A").upper(),
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "industry": str(item.get("industry") or ""),
        "data_as_of": str(item.get("scan_date") or ""),
        "data_source": _data_source(item),
        "data_sources": _data_sources(item),
        "raw_numbers": _raw_numbers(item),
        "announcements": announcements,
        "verification_issues": l3.get("issues") or [],
        "verification_sources": l3.get("sources") or [],
        "data_gaps": l3.get("data_gaps") or [],
    }


def _l4_candidate_payload(item: dict[str, Any]) -> dict[str, Any]:
    rule = str(item.get("rule") or "")
    key_numbers = item.get("key_numbers")
    if not isinstance(key_numbers, list) or not key_numbers:
        key_numbers = opportunity_mail.format_key_numbers(
            rule, str(item.get("market") or "A").upper(), _snapshot(item)
        )
    base_risks = [
        str(risk)
        for risk in (item.get("risks") or [])
        if "未经独立核查" not in str(risk)
    ]
    return {
        "market": str(item.get("market") or "A").upper(),
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "rule": rule,
        "rule_label": str(
            item.get("rule_label")
            or opportunity_mail.RULE_BY_KEY.get(rule, {}).get("label")
            or rule
        ),
        "scan_date": str(item.get("scan_date") or ""),
        "industry": str(item.get("industry") or ""),
        "key_numbers": [str(value) for value in key_numbers][:6],
        "raw_numbers": _raw_numbers(item, limit=10),
        "announcements": item.get("_announcements") or [],
        "l1_basis": str(item.get("basis") or ""),
        "l1_risks": base_risks,
        "verification": item.get("_l3") or {},
        "valuation": item.get("_valuation") or {},
    }


# ---------------------------------------------------------------- 公告摘录


def _local_announcements(db: Session, item: dict[str, Any]) -> list[dict[str, Any]]:
    security_id = item.get("security_id")
    if not security_id:
        market = str(item.get("market") or "A").upper()
        code = str(item.get("code") or "")
        security_id = db.scalar(
            select(Security.id).where(Security.market == market, Security.code == code)
        )
    if not security_id:
        return []
    rows = db.scalars(
        select(Document)
        .where(Document.security_id == int(security_id))
        .order_by(Document.published_at.desc(), Document.id.desc())
        .limit(MAX_ANNOUNCEMENTS)
    ).all()
    items: list[dict[str, Any]] = []
    for row in rows:
        excerpt = " ".join(str(row.text_content or "").split())
        if len(excerpt) > MAX_EXCERPT_CHARS:
            excerpt = excerpt[:MAX_EXCERPT_CHARS] + "…"
        items.append(
            {
                "title": row.title,
                "date": row.published_at,
                "publisher": row.source_name,
                "url": row.source_url,
                "excerpt": excerpt,
            }
        )
    return items


def _fetch_pdf_excerpt(url: str) -> str:
    """抓公告 PDF 前 3 页正文当摘录：单份 ≤4MB、短超时，失败只留 warning。"""
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""
    import requests
    from pypdf import PdfReader

    with requests.get(
        url,
        timeout=(5, 10),
        stream=True,
        headers={"User-Agent": "Mozilla/5.0", "Referer": url},
    ) as response:
        response.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(64 * 1024):
            total += len(chunk)
            if total > MAX_ANNOUNCEMENT_PDF_BYTES:
                raise ValueError(
                    f"公告 PDF 超过 {MAX_ANNOUNCEMENT_PDF_BYTES // 1024 // 1024}MB 上限"
                )
            chunks.append(chunk)
    content = b"".join(chunks)
    if content[:4] != b"%PDF":
        return ""
    reader = PdfReader(io.BytesIO(content))
    parts: list[str] = []
    used = 0
    for page in list(reader.pages)[:3]:
        text = " ".join((page.extract_text() or "").split())
        if not text:
            continue
        parts.append(text)
        used += len(text)
        if used >= MAX_EXCERPT_CHARS:
            break
    return " ".join(parts)[:MAX_EXCERPT_CHARS]


def _live_announcements(
    item: dict[str, Any], settings: Settings, now: datetime
) -> list[dict[str, Any]]:
    from stock_agent.models import SecurityCandidate
    from stock_agent.sources.disclosures import list_disclosures

    market = str(item.get("market") or "A").upper()
    code = str(item.get("code") or "").strip()
    if not code:
        return []
    if market == "HK":
        symbol = f"{code}.HK"
    elif code.startswith(("6", "9")):
        symbol = f"{code}.SH"
    else:
        symbol = f"{code}.SZ"
    candidate = SecurityCandidate(
        market=market,
        code=code,
        symbol=symbol,
        name=str(item.get("name") or code),
        industry=str(item.get("industry") or ""),
        sector_template="general",
    )
    today = _aware(now).astimezone(ZoneInfo(settings.app_timezone)).date()
    lookback = max(1, int(settings.opportunity_announcement_lookback_days or 120))
    rows = list_disclosures(candidate, today - timedelta(days=lookback))
    items: list[dict[str, Any]] = []
    for row in rows[:MAX_ANNOUNCEMENTS]:
        items.append(
            {
                "title": row.title,
                "date": row.published_at,
                "publisher": row.source_name,
                "url": row.source_url,
                "excerpt": "",
            }
        )
    if settings.opportunity_live_announcement_excerpts and items:
        from stock_agent.documents import is_material_title

        material = [
            row for row in items if row.get("url") and is_material_title(str(row["title"]))
        ]
        targets = (
            material[:MAX_ANNOUNCEMENT_EXCERPTS]
            if material
            else [row for row in items if row.get("url")][:MAX_ANNOUNCEMENT_EXCERPTS]
        )
        for target in targets:
            try:
                excerpt = _fetch_pdf_excerpt(str(target["url"]))
            except Exception as exc:  # noqa: BLE001 - 单份摘录失败只留 warning
                logger.warning(
                    "公告摘录获取失败 %s：%s",
                    str(target.get("title") or "")[:40],
                    _sanitize_error(exc),
                )
                continue
            if excerpt:
                target["excerpt"] = excerpt
    return items


def _normalize_announcements(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        title = _text(row.get("title") or row.get("name"), 300)
        if not title:
            continue
        url = _text(row.get("url") or row.get("source_url") or row.get("link"), 500)
        key = url or title
        if key in seen:
            continue
        seen.add(key)
        date_text = _text(row.get("date") or row.get("published_at"), 32)
        publisher = _text(
            row.get("publisher") or row.get("source_name") or row.get("source"), 120
        )
        excerpt = _text(row.get("excerpt"), MAX_EXCERPT_CHARS)
        normalized.append(
            {
                "title": title,
                "date": date_text,
                "publisher": publisher,
                "url": url,
                "excerpt": excerpt,
            }
        )
    return normalized


def collect_announcements(
    db: Session,
    item: dict[str, Any],
    settings: Settings,
    now: datetime,
    provider: Callable[[Session, dict[str, Any], Settings, datetime], list[dict[str, Any]]]
    | None,
    report: dict[str, Any],
) -> list[dict[str, Any]]:
    market = str(item.get("market") or "A").upper()
    code = str(item.get("code") or "")
    raw: list[Any] = []
    try:
        if provider is not None:
            raw = list(provider(db, item, settings, now) or [])
        else:
            local = _normalize_announcements(_local_announcements(db, item))
            raw = list(local)
            needs_live = len(local) < MAX_ANNOUNCEMENTS or not any(
                row.get("excerpt") for row in local
            )
            if settings.opportunity_live_announcements and needs_live:
                try:
                    live = _normalize_announcements(_live_announcements(item, settings, now))
                except Exception as exc:  # noqa: BLE001 - 公告源失败只降级记 warning
                    message = f"{market}{code} 公告标题实时获取失败：{_sanitize_error(exc)}"
                    report["warnings"].append(message)
                    logger.warning(message)
                    live = []
                existing = {row.get("url") or row.get("title") for row in raw}
                remain = MAX_ANNOUNCEMENTS - len(raw)
                for row in live:
                    if (row.get("url") or row.get("title")) in existing:
                        continue
                    raw.append(row)
                    existing.add(row.get("url") or row.get("title"))
                    remain -= 1
                    if remain <= 0:
                        break
    except Exception as exc:  # noqa: BLE001 - 公告摘录失败不拦核查
        message = f"{market}{code} 公告摘录获取失败：{_sanitize_error(exc)}"
        report["warnings"].append(message)
        logger.warning(message)
        raw = []
    normalized = _normalize_announcements(raw)
    normalized.sort(key=lambda row: row.get("date") or "", reverse=True)
    return normalized[:MAX_ANNOUNCEMENTS]


# ---------------------------------------------------------------- 缓存与单层调用


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def build_cache_key(
    *,
    layer: str,
    model: str,
    prompt_version: str,
    system: str,
    user: str,
) -> str:
    payload = {
        "layer": layer,
        "model": model,
        "prompt_version": prompt_version,
        "system": system,
        "user": user,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class StageOutcome:
    ok: bool
    parsed: dict[str, Any] | None = None
    error: str = ""
    cached: bool = False
    cached_status: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    fuel_units: int = 0
    fuel_source: str = ""
    latency_ms: int = 0
    finish_reason: str = ""
    max_tokens: int = 0


class BudgetDegraded(Exception):
    """流水线内预算闸门不通过：立刻停手降级，不调后续模型。"""

    def __init__(self, decision: range_usage.BudgetDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


def _new_report(settings: Settings) -> dict[str, Any]:
    return {
        "pipeline_version": PROMPT_VERSION,
        "models": {layer: model_for_layer(settings, layer) for layer in PIPELINE_STAGES},
        "candidates": 0,
        "status": "ok",
        "reason": "",
        "stages": {
            layer: {
                "calls": 0,
                "cache_hits": 0,
                "passed": 0,
                "rejected": 0,
                "unverified": 0,
                "failed": 0,
            }
            for layer in PIPELINE_STAGES
        },
        "usage": {
            layer: {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "fuel_units": 0,
            }
            for layer in PIPELINE_STAGES
        },
        "cache": {
            "enabled": bool(settings.opportunity_cache_enabled),
            "hits": 0,
            "misses": 0,
        },
        "items": [],
        "failures": [],
        "warnings": [],
    }


def _cache_get(db: Session, cache_key: str, now: datetime) -> dict[str, Any] | None:
    row = db.scalar(
        select(OpportunityModelCache).where(OpportunityModelCache.cache_key == cache_key)
    )
    if row is None:
        return None
    expires = _aware(row.expires_at) if row.expires_at is not None else None
    if expires is None or expires <= now:
        return None
    data = {
        "status": row.status or "",
        "result_json": row.result_json or "{}",
        "error": row.error or "",
        "model": row.model or "",
        "input_tokens": int(row.input_tokens or 0),
        "output_tokens": int(row.output_tokens or 0),
        "total_tokens": int(row.total_tokens or 0),
        "fuel_units": int(row.fuel_units or 0),
    }
    row.hit_count = int(row.hit_count or 0) + 1
    row.last_hit_at = now
    db.commit()
    return data


def _cache_put(
    db: Session,
    settings: Settings,
    now: datetime,
    *,
    cache_key: str,
    layer: str,
    model: str,
    prompt_version: str,
    status: str,
    result: dict[str, Any] | None,
    error: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    fuel_units: int,
) -> None:
    if not settings.opportunity_cache_enabled:
        return
    if status == "ok":
        ttl = timedelta(hours=max(1, int(settings.opportunity_cache_ttl_hours or 168)))
    elif status == "invalid":
        ttl = timedelta(
            minutes=min(
                max(1, int(settings.opportunity_cache_failure_ttl_minutes or 360)),
                INVALID_CACHE_TTL_MINUTES,
            )
        )
    else:
        ttl = timedelta(
            minutes=max(1, int(settings.opportunity_cache_failure_ttl_minutes or 360))
        )
    expires = now + ttl
    row = db.scalar(
        select(OpportunityModelCache).where(OpportunityModelCache.cache_key == cache_key)
    )
    if row is None:
        row = OpportunityModelCache(
            cache_key=cache_key,
            layer=layer,
            model=model,
            prompt_version=prompt_version,
            hit_count=0,
            created_at=now,
        )
        db.add(row)
    row.status = status
    row.model = model
    row.prompt_version = prompt_version
    row.result_json = json.dumps(result or {}, ensure_ascii=False)
    row.error = (error or "")[:1000]
    row.input_tokens = int(input_tokens)
    row.output_tokens = int(output_tokens)
    row.total_tokens = int(total_tokens)
    row.fuel_units = int(fuel_units)
    row.expires_at = expires
    db.commit()


def _finish_reason_text(result: ModelCallResult) -> str:
    return str(getattr(result, "finish_reason", "") or "").strip().lower()


def _truncation_finish_reason(result: ModelCallResult) -> str:
    reason = _finish_reason_text(result)
    if reason in {"length", "max_tokens", "max_output_tokens"}:
        return reason
    return ""


def _run_stage(
    db: Session,
    settings: Settings,
    now: datetime,
    *,
    layer: str,
    system: str,
    user: str,
    parser: Callable[[str], dict[str, Any]],
    client: ModelClient,
    report: dict[str, Any],
    max_tokens: int | None = None,
    truncation_retry_max_tokens: int | None = None,
) -> StageOutcome:
    model = model_for_layer(settings, layer)
    initial_max_tokens = (
        max_tokens if max_tokens is not None else max_tokens_for_layer(layer)
    )
    attempt_limits = [initial_max_tokens]
    if truncation_retry_max_tokens and truncation_retry_max_tokens > initial_max_tokens:
        attempt_limits.append(truncation_retry_max_tokens)
    cache_key = build_cache_key(
        layer=layer,
        model=model,
        prompt_version=PROMPT_VERSION,
        system=system,
        user=user,
    )
    stats = report["stages"][layer]
    if settings.opportunity_cache_enabled:
        cached = _cache_get(db, cache_key, now)
        if cached is not None:
            report["cache"]["hits"] += 1
            stats["cache_hits"] += 1
            if cached["status"] == "ok":
                try:
                    parsed = json.loads(cached["result_json"] or "{}")
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    return StageOutcome(
                        ok=True,
                        parsed=parsed,
                        cached=True,
                        cached_status="ok",
                        model=cached["model"],
                        input_tokens=cached["input_tokens"],
                        output_tokens=cached["output_tokens"],
                        total_tokens=cached["total_tokens"],
                        fuel_units=cached["fuel_units"],
                    )
            else:
                return StageOutcome(
                    ok=False,
                    error=cached["error"] or f"{layer} 缓存失败结果",
                    cached=True,
                    cached_status=cached["status"],
                    model=cached["model"],
                    input_tokens=cached["input_tokens"],
                    output_tokens=cached["output_tokens"],
                    total_tokens=cached["total_tokens"],
                    fuel_units=cached["fuel_units"],
                )
    report["cache"]["misses"] += 1
    total_input = 0
    total_output = 0
    total_tokens_sum = 0
    total_fuel = 0
    total_latency = 0
    total_fuel_source = ""
    last_model = model
    last_finish_reason = ""
    last_max_tokens = initial_max_tokens
    last_error = ""
    for attempt_index, attempt_max_tokens in enumerate(attempt_limits):
        estimated_fuel = range_usage.fuel_from_tokens(LAYER_TOKEN_ESTIMATES[layer], settings)
        decision = range_usage.enforce_budget(
            db, settings, layer=layer, estimated_fuel=estimated_fuel, now=now
        )
        if not decision.allowed:
            raise BudgetDegraded(decision)
        stats["calls"] += 1
        report["usage"][layer]["calls"] += 1
        try:
            result = client.complete(
                layer=layer,
                model=model,
                system=system,
                user=user,
                max_tokens=attempt_max_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - 模型客户端异常按调用失败降级
            result = ModelCallResult(ok=False, error=_sanitize_error(exc), model=model)
        if not result.ok:
            error = result.error or f"{layer} 模型调用失败"
            if attempt_index > 0:
                error = f"{last_error}；重试调用失败：{error}"
            _cache_put(
                db,
                settings,
                now,
                cache_key=cache_key,
                layer=layer,
                model=model,
                prompt_version=PROMPT_VERSION,
                status="failed",
                result=None,
                error=error,
                input_tokens=total_input,
                output_tokens=total_output,
                total_tokens=total_tokens_sum,
                fuel_units=total_fuel,
            )
            return StageOutcome(
                ok=False,
                error=error,
                model=model,
                input_tokens=total_input,
                output_tokens=total_output,
                total_tokens=total_tokens_sum,
                fuel_units=total_fuel,
                fuel_source=total_fuel_source,
                latency_ms=total_latency + result.latency_ms,
                finish_reason=last_finish_reason,
                max_tokens=attempt_max_tokens,
            )
        input_tokens, output_tokens, all_tokens = range_usage.usage_tokens(result.usage)
        fuel_units, fuel_source = range_usage.extract_fuel_units(
            result.usage, total_tokens=all_tokens, settings=settings
        )
        range_usage.record_usage(
            db,
            layer,
            calls=1,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=all_tokens,
            fuel_units=fuel_units,
            settings=settings,
            now=now,
        )
        usage_stats = report["usage"][layer]
        usage_stats["input_tokens"] += input_tokens
        usage_stats["output_tokens"] += output_tokens
        usage_stats["total_tokens"] += all_tokens
        usage_stats["fuel_units"] += fuel_units
        total_input += input_tokens
        total_output += output_tokens
        total_tokens_sum += all_tokens
        total_fuel += fuel_units
        total_latency += result.latency_ms
        total_fuel_source = fuel_source or total_fuel_source
        last_model = result.model or model
        last_finish_reason = _finish_reason_text(result)
        last_max_tokens = attempt_max_tokens
        truncated_reason = _truncation_finish_reason(result)
        parsed: dict[str, Any] | None = None
        if truncated_reason:
            last_error = (
                f"{layer} 输出被截断（finish_reason={truncated_reason}，"
                f"max_tokens={attempt_max_tokens}，output_tokens={output_tokens}），"
                "未当作成功成稿"
            )
        else:
            try:
                parsed = parser(result.content)
            except ValueError as exc:
                # 某些网关不返回 finish_reason：输出 token 正好顶到上限且解析失败时
                # 也按疑似截断处理，允许提高上限重试；校验类失败不重试。
                looks_truncated = (
                    not last_finish_reason
                    and output_tokens > 0
                    and output_tokens >= attempt_max_tokens
                )
                if looks_truncated:
                    truncated_reason = "missing_finish_reason_output_limit"
                    last_error = (
                        f"{layer} 输出疑似被截断（output_tokens={output_tokens}/"
                        f"{attempt_max_tokens}，finish_reason 缺失）：{exc}"
                    )
                else:
                    last_error = f"{layer} 输出解析或校验失败：{exc}"
        if parsed is not None:
            _cache_put(
                db,
                settings,
                now,
                cache_key=cache_key,
                layer=layer,
                model=model,
                prompt_version=PROMPT_VERSION,
                status="ok",
                result=parsed,
                error="",
                input_tokens=total_input,
                output_tokens=total_output,
                total_tokens=total_tokens_sum,
                fuel_units=total_fuel,
            )
            return StageOutcome(
                ok=True,
                parsed=parsed,
                model=last_model,
                input_tokens=total_input,
                output_tokens=total_output,
                total_tokens=total_tokens_sum,
                fuel_units=total_fuel,
                fuel_source=total_fuel_source,
                latency_ms=total_latency,
                finish_reason=last_finish_reason,
                max_tokens=attempt_max_tokens,
            )
        if truncated_reason and attempt_index + 1 < len(attempt_limits):
            next_limit = attempt_limits[attempt_index + 1]
            message = f"{last_error}，提高 max_tokens 至 {next_limit} 重试一次"
            report["warnings"].append(_text(message, 300))
            logger.info(message)
            continue
    _cache_put(
        db,
        settings,
        now,
        cache_key=cache_key,
        layer=layer,
        model=model,
        prompt_version=PROMPT_VERSION,
        status="invalid",
        result=None,
        error=last_error,
        input_tokens=total_input,
        output_tokens=total_output,
        total_tokens=total_tokens_sum,
        fuel_units=total_fuel,
    )
    return StageOutcome(
        ok=False,
        error=last_error,
        model=last_model,
        input_tokens=total_input,
        output_tokens=total_output,
        total_tokens=total_tokens_sum,
        fuel_units=total_fuel,
        fuel_source=total_fuel_source,
        latency_ms=total_latency,
        finish_reason=last_finish_reason,
        max_tokens=last_max_tokens,
    )


# ---------------------------------------------------------------- 流水线主体


def _trace_base(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "market": str(item.get("market") or "A").upper(),
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "rule": str(item.get("rule") or ""),
        "status": "",
        "reason": "",
        "announcements": 0,
    }


def _record_failure(
    report: dict[str, Any],
    item: dict[str, Any],
    stage: str,
    reason: str,
    *,
    cached: bool = False,
) -> None:
    report["failures"].append(
        {
            "stage": stage,
            "market": str(item.get("market") or "A").upper(),
            "code": str(item.get("code") or ""),
            "reason": _text(reason, 300),
            "cached": bool(cached),
        }
    )


def _issues_text(l3: dict[str, Any]) -> str:
    parts: list[str] = []
    for issue in l3.get("issues") or []:
        source = issue.get("source") if isinstance(issue.get("source"), dict) else {}
        label = source.get("title") or source.get("publisher") or "来源"
        parts.append(f"{issue.get('issue', '')}（{label}）")
    if parts:
        return "；".join(parts)[:300]
    return _text(l3.get("summary"), 300)


def run_opportunity_pipeline(
    db: Session,
    items: list[dict[str, Any]],
    settings: Settings,
    now: datetime,
    *,
    client: ModelClient | None = None,
    announcement_provider: Callable[
        [Session, dict[str, Any], Settings, datetime], list[dict[str, Any]]
    ]
    | None = None,
) -> dict[str, Any]:
    """L2 → L3 → 估值员 → L4 流水线；返回 {"items", "report", "reason", "degraded"?}。

    作为 `run_opportunity_check(..., composer=...)` 的 composer 使用；items 为空时调用方
    已经安静返回。任何模型失败 / 解析失败只降级跳过或整封不发，并写进 report。
    """
    settings = settings or get_settings()
    stamp = _aware(now)
    model_client = client or OpenAIModelClient(settings)
    report = _new_report(settings)
    candidates = [dict(item) for item in items if isinstance(item, dict)]
    candidates = candidates[: opportunity_mail.MAX_ITEMS_PER_EMAIL]
    report["candidates"] = len(candidates)
    if not candidates:
        report["status"] = "no_opportunity"
        report["reason"] = "没有候选项"
        return {"items": [], "report": report, "reason": report["reason"]}

    passed: list[dict[str, Any]] = []
    try:
        for item in candidates:
            trace = _trace_base(item)
            report["items"].append(trace)

            l2_user = json.dumps(l2_input(item), ensure_ascii=False)
            l2 = _run_stage(
                db,
                settings,
                stamp,
                layer="L2",
                system=L2_SYSTEM,
                user=l2_user,
                parser=parse_l2_result,
                client=model_client,
                report=report,
            )
            if not l2.ok:
                trace.update(status="failed_l2", reason=_text(l2.error, 300))
                report["stages"]["L2"]["failed"] += 1
                _record_failure(report, item, "L2", l2.error, cached=l2.cached)
                continue
            assert l2.parsed is not None
            if l2.parsed["decision"] == "reject":
                trace.update(
                    status="rejected_l2",
                    reason="L2 硬伤：" + "；".join(l2.parsed.get("red_flags") or []),
                )
                trace["l2"] = {
                    "decision": "reject",
                    "red_flags": l2.parsed.get("red_flags") or [],
                    "summary": l2.parsed.get("summary") or "",
                }
                report["stages"]["L2"]["rejected"] += 1
                continue
            report["stages"]["L2"]["passed"] += 1
            trace["l2"] = {
                "decision": "continue",
                "summary": l2.parsed.get("summary") or "",
            }

            announcements = collect_announcements(
                db, item, settings, stamp, announcement_provider, report
            )
            trace["announcements"] = len(announcements)

            l3_user = json.dumps(l3_input(item, announcements), ensure_ascii=False)
            l3 = _run_stage(
                db,
                settings,
                stamp,
                layer="L3",
                system=L3_SYSTEM,
                user=l3_user,
                parser=parse_l3_result,
                client=model_client,
                report=report,
            )
            if not l3.ok:
                trace.update(status="failed_l3", reason=_text(l3.error, 300))
                report["stages"]["L3"]["failed"] += 1
                _record_failure(report, item, "L3", l3.error, cached=l3.cached)
                continue
            assert l3.parsed is not None
            verdict = l3.parsed["verdict"]
            if verdict == "reject":
                trace.update(
                    status="rejected_l3",
                    reason="L3 核查不合格：" + _issues_text(l3.parsed),
                )
                trace["l3"] = {
                    "verdict": "reject",
                    "issues": l3.parsed.get("issues") or [],
                    "summary": l3.parsed.get("summary") or "",
                }
                report["stages"]["L3"]["rejected"] += 1
                continue
            if verdict != "pass":
                reason = (
                    l3.parsed.get("downgraded_reason")
                    or l3.parsed.get("summary")
                    or "无法核实"
                )
                trace.update(status="unverified_l3", reason=_text(reason, 300))
                trace["l3"] = {
                    "verdict": "unverified",
                    "data_gaps": l3.parsed.get("data_gaps") or [],
                    "summary": l3.parsed.get("summary") or "",
                }
                report["stages"]["L3"]["unverified"] += 1
                continue
            report["stages"]["L3"]["passed"] += 1
            trace["l3"] = {
                "verdict": "pass",
                "issues": l3.parsed.get("issues") or [],
                "sources": l3.parsed.get("sources") or [],
                "summary": l3.parsed.get("summary") or "",
            }

            val_user = json.dumps(
                valuation_input(item, announcements, l3.parsed), ensure_ascii=False
            )
            val = _run_stage(
                db,
                settings,
                stamp,
                layer="valuation",
                system=VALUATION_SYSTEM,
                user=val_user,
                parser=parse_valuation_result,
                client=model_client,
                report=report,
            )
            if not val.ok:
                trace.update(status="failed_valuation", reason=_text(val.error, 300))
                report["stages"]["valuation"]["failed"] += 1
                _record_failure(report, item, "valuation", val.error, cached=val.cached)
                continue
            assert val.parsed is not None
            report["stages"]["valuation"]["passed"] += 1
            trace["valuation"] = {
                "valuable": val.parsed.get("valuable"),
                "summary": val.parsed.get("summary") or "",
                "missing_data": val.parsed.get("missing_data") or [],
                "uncertainty": val.parsed.get("uncertainty") or "",
            }
            enriched = dict(item)
            enriched["_announcements"] = announcements
            enriched["_l3"] = l3.parsed
            enriched["_valuation"] = val.parsed
            passed.append(enriched)

        if not passed:
            failures = [
                t for t in report["items"] if t["status"].startswith("failed_")
            ]
            report["status"] = (
                "failed"
                if failures and len(failures) == len(report["items"])
                else "no_opportunity"
            )
            if report["status"] == "failed":
                report["reason"] = "模型流水线失败，全部候选未通过：" + "；".join(
                    f"{t['market']}{t['code']} {t['reason']}" for t in failures[:3]
                )
            else:
                report["reason"] = "候选经核查后没有可发送条目：" + "；".join(
                    f"{t['market']}{t['code']} {t['reason'] or t['status']}"
                    for t in report["items"][:3]
                )
            return {"items": [], "report": report, "reason": report["reason"]}

        allowed = {
            (str(item.get("market") or "A").upper(), str(item.get("code") or "")): {
                key: value for key, value in item.items() if not key.startswith("_")
            }
            for item in passed
        }
        l4_user = json.dumps(
            {"items": [_l4_candidate_payload(item) for item in passed]},
            ensure_ascii=False,
        )
        l4 = _run_stage(
            db,
            settings,
            stamp,
            layer="L4",
            system=L4_SYSTEM,
            user=l4_user,
            parser=lambda content: parse_l4_result(content, allowed),
            client=model_client,
            report=report,
            max_tokens=max_tokens_for_layer("L4", item_count=len(passed)),
            truncation_retry_max_tokens=L4_RETRY_MAX_TOKENS,
        )
        if not l4.ok:
            report["status"] = "failed"
            report["reason"] = f"L4 成稿失败：{l4.error}"
            report["stages"]["L4"]["failed"] += 1
            failure: dict[str, Any] = {
                "stage": "L4",
                "reason": _text(l4.error, 300),
                "max_tokens": l4.max_tokens,
            }
            if l4.finish_reason:
                failure["finish_reason"] = l4.finish_reason
            report["failures"].append(failure)
            return {"items": [], "report": report, "reason": report["reason"]}
        assert l4.parsed is not None
        report["stages"]["L4"]["passed"] += 1
        merged = l4.parsed["items"]
        for note in l4.parsed.get("dropped") or []:
            report["warnings"].append(f"L4 成稿条目未通过校验已跳过：{note}")
        report["status"] = "ok"
        report["reason"] = f"通过核查并成稿 {len(merged)} 条"
        return {"items": merged, "report": report, "reason": report["reason"]}
    except BudgetDegraded as exc:
        decision = exc.decision
        report["status"] = "degraded_budget"
        report["reason"] = decision.reason
        report["budget"] = decision.as_dict()
        report["failures"].append(
            {"stage": "budget", "reason": _text(decision.reason, 300)}
        )
        logger.warning("机会邮件流水线降级：%s", decision.reason)
        return {
            "items": [],
            "report": report,
            "degraded": decision.as_dict(),
            "reason": decision.reason,
        }
    except Exception as exc:  # noqa: BLE001 - 流水线异常整体降级，不抛给定时任务
        logger.exception("机会邮件流水线异常")
        report["status"] = "failed"
        report["reason"] = f"模型流水线异常：{_sanitize_error(exc)}"
        return {"items": [], "report": report, "reason": report["reason"]}


# ---------------------------------------------------------------- 状态与缓存统计


def _is_expired(value: datetime | None, now: datetime) -> bool:
    if value is None:
        return True
    return _aware(value) <= now


def cache_stats(
    db: Session, settings: Settings | None = None, *, now: datetime | None = None
) -> dict[str, Any]:
    """当前账号的模型缓存统计（设置页 / 报告用）。"""
    settings = settings or get_settings()
    stamp = _aware(now)
    rows = db.scalars(select(OpportunityModelCache)).all()
    expired = sum(1 for row in rows if _is_expired(row.expires_at, stamp))
    hits = sum(int(row.hit_count or 0) for row in rows)
    last_hits = [row.last_hit_at for row in rows if row.last_hit_at is not None]
    last_hit = max((_aware(value) for value in last_hits), default=None)
    return {
        "enabled": bool(settings.opportunity_cache_enabled),
        "ttl_hours": max(1, int(settings.opportunity_cache_ttl_hours or 168)),
        "failure_ttl_minutes": max(
            1, int(settings.opportunity_cache_failure_ttl_minutes or 360)
        ),
        "entries": len(rows),
        "active": len(rows) - expired,
        "expired": expired,
        "hits": hits,
        "failed_entries": sum(1 for row in rows if (row.status or "") != "ok"),
        "last_hit_at": last_hit.isoformat() if last_hit else "",
    }


def pipeline_status(
    db: Session, settings: Settings | None = None, *, now: datetime | None = None
) -> dict[str, Any]:
    """设置页「机会邮件」卡的流水线 / 缓存 / 换算 / 今日各层用量状态。"""
    settings = settings or get_settings()
    stamp = _aware(now)
    day = range_usage.current_day(settings, stamp)
    rows = range_usage.query_usage(
        db, start_date=day, end_date=day, settings=settings, now=stamp
    )
    by_layer = {str(row.get("layer")): row for row in rows}
    usage_today: list[dict[str, Any]] = []
    for layer in PIPELINE_STAGES:
        row = by_layer.get(layer) or {}
        usage_today.append(
            {
                "layer": layer,
                "layer_label": range_usage.LAYER_LABELS.get(layer, layer),
                "calls": int(row.get("calls") or 0),
                "input_tokens": int(row.get("input_tokens") or 0),
                "output_tokens": int(row.get("output_tokens") or 0),
                "total_tokens": int(row.get("total_tokens") or 0),
                "fuel_units": int(row.get("fuel_units") or 0),
            }
        )
    return {
        "ready": True,
        "version": PROMPT_VERSION,
        "stages": [
            {
                "key": layer,
                "label": STAGE_LABELS[layer],
                "model": model_for_layer(settings, layer),
            }
            for layer in PIPELINE_STAGES
        ],
        "token_estimates": dict(LAYER_TOKEN_ESTIMATES),
        "cache": cache_stats(db, settings, now=stamp),
        "fuel_conversion": range_usage.fuel_conversion_info(settings),
        "usage_today": usage_today,
    }
