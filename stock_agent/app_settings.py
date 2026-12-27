"""运行时设置：研究模型、推理等级、按功能选模型与运行参数。

取值顺序是 库里的值 → 环境变量 ARK_MODEL。库里没有行时完全保持旧行为，
所以这个改动对已有部署是零风险的；改完写库，下一个研究任务立刻用新模型，
不用重启容器。

模型服务可以有多条档案（connections.py），按功能选择时：
Base URL / Key 走「角色指定档案 > 默认档案 > 环境变量」，
模型名走「角色指定模型 > 研究模型下拉 > 档案默认模型 > 环境变量」。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from stock_agent import connections
from stock_agent.config import Settings, get_settings
from stock_agent.database import AppSetting

logger = logging.getLogger(__name__)

MODEL_KEY = "research_model"
EFFORT_KEY = "research_effort"
MODEL_ROLES_KEY = "model_roles"
LLM_RUNTIME_KEY = "llm_runtime"

ROLE_KEYS = ("research", "assistant", "background", "rule_draft", "evaluation")
ROLE_LABELS = {
    "research": "研究",
    "assistant": "助理",
    "background": "后台整理",
    "rule_draft": "复盘草案",
    "evaluation": "评测",
}
# 空串表示不传 reasoning_effort，交给网关默认。实测不传时思考量比 high 还多，
# 所以"默认"必须是一个独立选项，不能等同于某一档。
EFFORT_LEVELS = ("low", "medium", "high")
# 网关查不到时的兜底：宁可给一个短清单，也不要让下拉框整个空掉。
FALLBACK_MODELS = [
    "deepseek-v4-pro",
    "deepseek-v4.1-flash-economy",
    "glm-5.4",
    "kimi-k3.1-pro",
    "doubao-seed-2.1-pro",
]
_CACHE_TTL_SECONDS = 600.0
# 兼容旧代码/测试把 _cache 设为 None；真实结构是 {缓存键: (时间, 模型清单)}。
_cache: dict[str, tuple[float, list[str]]] | None = None
_lock = threading.Lock()
_test_lock = threading.Lock()
_test_last_attempt: dict[str, float] = {}

# 真实连通测试：只发一句固定短对话，不带任何业务数据
TEST_PROMPT = "只回复 OK"
TEST_MAX_TOKENS = 32
TEST_TIMEOUT_SECONDS = 15.0
TEST_COOLDOWN_SECONDS = 5.0

RUNTIME_FIELDS = ("timeout_seconds", "max_retries", "research_context_chars")


@dataclass(frozen=True)
class LlmRuntime:
    timeout_seconds: float
    max_retries: int
    research_context_chars: int


@dataclass(frozen=True)
class ResolvedLlm:
    """解析后的模型调用配置：地址/Key/模型/运行参数/推理等级。"""

    role: str
    api_key: str
    base_url: str
    model: str
    source: str
    profile_id: str
    profile_name: str
    configured: bool
    timeout_seconds: float
    max_retries: int
    research_context_chars: int
    effort: str


def _fetch_models_for(llm: connections.LlmConfig, timeout: float = 6.0) -> list[str]:
    if not llm.configured:
        raise ValueError("尚未配置模型服务")
    headers = {"Accept": "application/json"}
    if llm.api_key:
        headers["Authorization"] = f"Bearer {llm.api_key}"
    request = urllib.request.Request(
        f"{llm.base_url.rstrip('/')}/models",
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        payload = json.loads(response.read().decode("utf-8"))
    models = [str(item.get("id", "")).strip() for item in payload.get("data", [])]
    return [name for name in models if name]


def _fetch_models(settings: Settings, timeout: float = 6.0) -> list[str]:
    llm = connections.llm_config(settings)
    return _fetch_models_for(llm, timeout=timeout)


def _models_cache_key(llm: connections.LlmConfig) -> str:
    # 按档案隔离；同 id 指向不同地址（测试或手工改文件）也不会串缓存
    return f"{llm.profile_id or llm.source}:{llm.base_url.rstrip('/')}"


def available_models(
    settings: Settings | None = None,
    force: bool = False,
    profile_id: str | None = None,
) -> list[str]:
    """网关里的模型清单。查不到就返回兜底清单，设置页不能因为网关抖动而空白。"""
    global _cache
    settings = settings or get_settings()
    if profile_id is not None:
        profile = connections.get_llm_profile(profile_id, settings)
        if profile is None or not profile.enabled:
            return list(FALLBACK_MODELS)
        llm = connections.profile_llm_config(profile, settings)
    else:
        llm = connections.llm_config(settings)
    cache_key = _models_cache_key(llm)
    now = time.time()
    with _lock:
        cached = _cache.get(cache_key) if isinstance(_cache, dict) else None
        if not force and cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return list(cached[1])
    try:
        if profile_id is None:
            models = _fetch_models(settings)
        else:
            models = _fetch_models_for(llm)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        # 网关挂了不该让设置页 500，退回上次的清单或兜底清单
        logger.warning("拉取模型清单失败，使用兜底清单：%s", exc)
        models = list(cached[1]) if cached else list(FALLBACK_MODELS)
    if not models:
        models = list(FALLBACK_MODELS)
    with _lock:
        bucket = _cache if isinstance(_cache, dict) else {}
        bucket[cache_key] = (now, list(models))
        _cache = bucket
    return list(models)


def clear_models_cache() -> None:
    """模型服务连接变了，旧清单缓存立即作废。"""
    global _cache
    with _lock:
        _cache = None


def _sanitize_text(text: Any, secret: str = "", limit: int = 160) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if secret:
        cleaned = cleaned.replace(secret, "***")
    cleaned = re.sub(
        r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"',}]+",
        r"\1***",
        cleaned,
    )
    cleaned = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._-]{4,}", r"\1***", cleaned)
    cleaned = re.sub(r"sk-[A-Za-z0-9_-]{4,}", "sk-***", cleaned)
    return cleaned[:limit]


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(4096)
    except Exception:  # noqa: BLE001 - 读错误响应失败不掩盖原始状态码
        raw = b""
    text = raw.decode("utf-8", errors="replace") if raw else ""
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            message: Any = None
            if isinstance(error, dict):
                message = error.get("message") or error.get("code")
            elif isinstance(error, str):
                message = error
            else:
                message = payload.get("message") or payload.get("detail")
            if message:
                text = str(message)
        elif isinstance(payload, str):
            text = payload
    if not text:
        text = str(getattr(exc, "reason", "") or "")
    return text


def _classify_http_error(code: int, raw_detail: str, api_key: str) -> tuple[bool, str]:
    detail = _sanitize_text(raw_detail, api_key)
    lower = detail.lower()
    model_missing = (
        "model_not_found" in lower
        or "model not found" in lower
        or "no such model" in lower
        or "unknown model" in lower
        or "invalid model" in lower
        or "模型不存在" in detail
        or ("model" in lower and ("does not exist" in lower or "not exist" in lower))
    )
    if code in (401, 403):
        label = "API Key 无效或无权限"
    elif code == 404 or model_missing:
        label = "模型名或接口地址路径不对"
    elif code == 400:
        label = "模型不支持该参数或请求被拒绝"
    elif code == 429:
        label = "请求被限流或额度不足"
    elif 500 <= code < 600:
        label = "服务商暂时故障"
    else:
        label = f"模型服务返回错误（HTTP {code}）"
        detail = ""
    message = f"{label}（HTTP {code}）"
    if detail:
        message = f"{message}：{detail}"
    return False, _sanitize_text(message, api_key, limit=240)


def _classify_transport_error(exc: BaseException, api_key: str) -> tuple[bool, str]:
    reason = getattr(exc, "reason", exc)
    detail = _sanitize_text(str(reason), api_key, limit=120)
    lowered = detail.lower()
    if isinstance(reason, TimeoutError) or "timed out" in lowered or "timeout" in lowered:
        return False, "连接超时：15 秒内模型服务没有响应，请检查地址或网络"
    suffix = f"：{detail}" if detail else ""
    return False, f"连不上模型服务，请检查 Base URL 和网络{suffix}"


def _chat_completion_probe(llm: connections.LlmConfig) -> tuple[bool, str]:
    """发一条极小对话验证连通性；只判 HTTP 正常且 choices 非空。"""
    if not llm.configured:
        return False, "尚未配置模型服务"
    body = json.dumps(
        {
            "model": llm.model,
            "messages": [{"role": "user", "content": TEST_PROMPT}],
            "max_tokens": TEST_MAX_TOKENS,
            "stream": False,
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if llm.api_key:
        headers["Authorization"] = f"Bearer {llm.api_key}"
    request = urllib.request.Request(
        f"{llm.base_url.rstrip('/')}/chat/completions",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(  # noqa: S310
            request, timeout=TEST_TIMEOUT_SECONDS
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        return _classify_http_error(exc.code, _http_error_detail(exc), llm.api_key)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _classify_transport_error(exc, llm.api_key)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False, "服务返回的不是有效 JSON，请检查 Base URL 是否指向 OpenAI 兼容接口"
    if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list):
        return False, "服务返回格式不对（缺少 choices），请检查 Base URL 是否兼容"
    if not payload["choices"]:
        return False, "模型没有返回任何候选结果（choices 为空），请检查模型名"
    return True, "连接成功，模型已响应"


def test_llm_connection(
    settings: Settings | None = None,
    profile_id: str | None = None,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """点「测试」时发一条最小对话；同一档案 5 秒内拒绝重复测试。"""
    settings = settings or get_settings()
    if profile_id is not None:
        profile = connections.get_llm_profile(profile_id, settings)
        if profile is None:
            return False, "模型档案不存在"
        if not profile.enabled:
            return False, "模型档案已停用，请先启用再测试"
        llm = connections.profile_llm_config(profile, settings)
        cooldown_key = profile.id
    else:
        llm = connections.llm_config(settings)
        cooldown_key = llm.profile_id or llm.source or "none"
    if not llm.configured:
        return False, "尚未配置模型服务"
    stamp = time.monotonic() if now is None else now
    with _test_lock:
        last = _test_last_attempt.get(cooldown_key)
        if last is not None and 0 <= stamp - last < TEST_COOLDOWN_SECONDS:
            remaining = max(1, int(TEST_COOLDOWN_SECONDS - (stamp - last) + 0.999))
            return False, f"刚测过，请稍等 {remaining} 秒再试"
        _test_last_attempt[cooldown_key] = stamp
    return _chat_completion_probe(llm)


def _env_runtime(settings: Settings) -> LlmRuntime:
    return LlmRuntime(
        timeout_seconds=float(settings.llm_timeout_seconds),
        max_retries=int(settings.llm_max_retries),
        research_context_chars=int(settings.research_context_chars),
    )


def _validate_runtime_value(key: str, value: Any) -> float | int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{key} 必须是数字")
    if isinstance(value, str) and not value.strip():
        raise ValueError(f"{key} 不能为空")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是数字") from exc
    if key == "timeout_seconds":
        if not 1 <= number <= 3600:
            raise ValueError("超时秒数必须在 1 到 3600 秒之间")
        return int(number) if number.is_integer() else number
    if key == "max_retries":
        if not number.is_integer():
            raise ValueError("失败重试次数必须是整数")
        retries = int(number)
        if not 0 <= retries <= 10:
            raise ValueError("失败重试次数必须在 0 到 10 次之间")
        return retries
    if key == "research_context_chars":
        if not number.is_integer():
            raise ValueError("研究材料上限必须是整数")
        chars = int(number)
        if not 500 <= chars <= 500000:
            raise ValueError("研究材料上限必须在 500 到 500000 字符之间")
        return chars
    raise ValueError(f"未知的运行参数：{key}")


def llm_runtime(session: Session | None, settings: Settings | None = None) -> LlmRuntime:
    """运行参数：页面覆盖值 > 环境变量 > 默认值。"""
    settings = settings or get_settings()
    base = _env_runtime(settings)
    if session is None:
        return base
    row = session.get(AppSetting, LLM_RUNTIME_KEY)
    if row is None or not (row.value or "").strip():
        return base
    try:
        raw = json.loads(row.value)
    except (TypeError, ValueError):
        return base
    if not isinstance(raw, dict):
        return base
    values = {
        "timeout_seconds": base.timeout_seconds,
        "max_retries": base.max_retries,
        "research_context_chars": base.research_context_chars,
    }
    for key in RUNTIME_FIELDS:
        if key not in raw:
            continue
        try:
            values[key] = _validate_runtime_value(key, raw[key])
        except ValueError:
            continue
    return LlmRuntime(
        timeout_seconds=float(values["timeout_seconds"]),
        max_retries=int(values["max_retries"]),
        research_context_chars=int(values["research_context_chars"]),
    )


def set_llm_runtime(
    session: Session,
    payload: dict[str, Any],
    settings: Settings | None = None,
) -> LlmRuntime:
    settings = settings or get_settings()
    if not isinstance(payload, dict):
        raise ValueError("运行参数格式不对")
    unknown = [key for key in payload if key not in RUNTIME_FIELDS]
    if unknown:
        raise ValueError(f"未知的运行参数：{unknown[0]}")
    current = llm_runtime(session, settings)
    values: dict[str, float | int] = {
        "timeout_seconds": current.timeout_seconds,
        "max_retries": current.max_retries,
        "research_context_chars": current.research_context_chars,
    }
    for key in RUNTIME_FIELDS:
        if key in payload and payload[key] is not None:
            values[key] = _validate_runtime_value(key, payload[key])
    runtime = LlmRuntime(
        timeout_seconds=float(values["timeout_seconds"]),
        max_retries=int(values["max_retries"]),
        research_context_chars=int(values["research_context_chars"]),
    )
    stored = json.dumps(
        {
            "timeout_seconds": runtime.timeout_seconds,
            "max_retries": runtime.max_retries,
            "research_context_chars": runtime.research_context_chars,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    row = session.get(AppSetting, LLM_RUNTIME_KEY)
    if row is None:
        session.add(AppSetting(key=LLM_RUNTIME_KEY, value=stored))
    else:
        row.value = stored
    session.commit()
    return runtime


def model_roles(session: Session) -> dict[str, dict[str, str]]:
    """5 个功能角色到 {profile, model} 的映射；空串表示跟随研究模型。"""
    roles = {role: {"profile": "", "model": ""} for role in ROLE_KEYS}
    row = session.get(AppSetting, MODEL_ROLES_KEY)
    if row is None or not (row.value or "").strip():
        return roles
    try:
        raw = json.loads(row.value)
    except (TypeError, ValueError):
        return roles
    if not isinstance(raw, dict):
        return roles
    for role in ROLE_KEYS:
        item = raw.get(role)
        if not isinstance(item, dict):
            continue
        roles[role] = {
            "profile": str(item.get("profile") or "").strip(),
            "model": str(item.get("model") or "").strip(),
        }
    return roles


def set_model_roles(
    session: Session,
    payload: dict[str, Any],
    settings: Settings | None = None,
) -> dict[str, dict[str, str]]:
    settings = settings or get_settings()
    if not isinstance(payload, dict):
        raise ValueError("模型角色配置格式不对")
    roles = model_roles(session)
    for role, raw in payload.items():
        if role not in ROLE_KEYS:
            raise ValueError(f"未知的功能角色：{role}")
        if raw is None:
            roles[role] = {"profile": "", "model": ""}
            continue
        if not isinstance(raw, dict):
            raise ValueError("模型角色配置格式不对")
        profile_id = str(raw.get("profile") or "").strip()
        model = str(raw.get("model") or "").strip()
        if profile_id:
            if profile_id == connections.LLM_ENV_PROFILE_ID:
                raise ValueError("环境变量兜底不能单独指定，请选择一条模型档案")
            profile = connections.get_llm_profile(profile_id, settings)
            if profile is None:
                raise ValueError("模型档案不存在")
            if not profile.enabled:
                raise ValueError("模型档案已停用，请先启用")
        roles[role] = {"profile": profile_id, "model": model}
    stored = json.dumps(roles, ensure_ascii=False, separators=(",", ":"))
    row = session.get(AppSetting, MODEL_ROLES_KEY)
    if row is None:
        session.add(AppSetting(key=MODEL_ROLES_KEY, value=stored))
    else:
        row.value = stored
    session.commit()
    return roles


def role_profile_options(settings: Settings | None = None) -> list[dict[str, Any]]:
    """给前端「按功能选用模型」下拉用的档案选项（不含密钥）。"""
    settings = settings or get_settings()
    active = connections.default_llm_profile(settings)
    options: list[dict[str, Any]] = []
    for profile in connections.llm_profiles(settings):
        if not profile.enabled:
            continue
        config = connections.profile_llm_config(profile, settings)
        if not config.configured:
            continue
        options.append(
            {
                "id": profile.id,
                "name": connections.profile_display_name(profile),
                "model": config.model,
                "is_default": bool(active and active.id == profile.id),
            }
        )
    return options


def research_model(session: Session, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    row = session.get(AppSetting, MODEL_KEY)
    value = (row.value or "").strip() if row else ""
    return value or connections.llm_config(settings).model


def research_effort(session: Session, settings: Settings | None = None) -> str:
    """推理等级：库里没有或值不合法都退回空串（不传参数）。"""
    row = session.get(AppSetting, EFFORT_KEY)
    value = (row.value or "").strip().lower() if row else ""
    return value if value in EFFORT_LEVELS else ""


def set_research_effort(session: Session, effort: str) -> str:
    value = (effort or "").strip().lower()
    if value and value not in EFFORT_LEVELS:
        raise ValueError("推理等级只能是 low / medium / high，或留空用默认")
    row = session.get(AppSetting, EFFORT_KEY)
    if row is None:
        session.add(AppSetting(key=EFFORT_KEY, value=value))
    else:
        row.value = value
    session.commit()
    return value


def set_research_model(session: Session, model: str) -> str:
    name = model.strip()
    if not name:
        raise ValueError("模型名不能为空")
    row = session.get(AppSetting, MODEL_KEY)
    if row is None:
        session.add(AppSetting(key=MODEL_KEY, value=name))
    else:
        row.value = name
    session.commit()
    return name


def resolve_llm(
    session: Session | None,
    role: str,
    settings: Settings | None = None,
    *,
    model_override: str | None = None,
) -> ResolvedLlm:
    """按三层优先级解析某功能实际要用的模型服务与参数。"""
    settings = settings or get_settings()
    runtime = llm_runtime(session, settings)
    effort = research_effort(session, settings) if session is not None else ""
    roles = model_roles(session) if session is not None else {}
    role_config = (
        roles.get(role, {"profile": "", "model": ""})
        if role in ROLE_KEYS
        else {"profile": "", "model": ""}
    )
    role_profile_id = role_config.get("profile", "")
    role_model = role_config.get("model", "")

    chosen_profile: connections.LlmProfile | None = None
    if role_profile_id:
        candidate = connections.get_llm_profile(role_profile_id, settings)
        if candidate is not None and candidate.is_usable():
            chosen_profile = candidate
        else:
            # 指定档案被删/停用后整条映射失效，回退研究模型，避免把模型名发给别的服务商
            role_model = ""
    if chosen_profile is None:
        chosen_profile = connections.default_llm_profile(settings)

    stored_model = ""
    if session is not None:
        row = session.get(AppSetting, MODEL_KEY)
        stored_model = (row.value or "").strip() if row else ""

    env = connections.env_llm_config(settings)
    if chosen_profile is not None:
        config = connections.profile_llm_config(chosen_profile, settings)
        source = "connection"
        profile_id = chosen_profile.id
        profile_name = connections.profile_display_name(chosen_profile)
        profile_model = chosen_profile.model
    else:
        config = env
        source = env.source
        profile_id = ""
        profile_name = ""
        profile_model = ""

    model = (
        (model_override or "").strip()
        or role_model
        or stored_model
        or profile_model
        or env.model
        or settings.ark_model
    )
    configured = (
        config.configured
        if chosen_profile is not None
        else env.configured
    )
    return ResolvedLlm(
        role=role,
        api_key=config.api_key,
        base_url=config.base_url,
        model=model,
        source=source if configured else "none",
        profile_id=profile_id,
        profile_name=profile_name,
        configured=configured,
        timeout_seconds=runtime.timeout_seconds,
        max_retries=runtime.max_retries,
        research_context_chars=runtime.research_context_chars,
        effort=effort,
    )
