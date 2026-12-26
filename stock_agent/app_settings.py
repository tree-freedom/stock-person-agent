"""运行时设置：目前只有「研究用哪个模型」。

取值顺序是 库里的值 → 环境变量 ARK_MODEL。库里没有行时完全保持旧行为，
所以这个改动对已有部署是零风险的；改完写库，下一个研究任务立刻用新模型，
不用重启容器。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

from sqlalchemy.orm import Session

from stock_agent import connections
from stock_agent.config import Settings, get_settings
from stock_agent.database import AppSetting

logger = logging.getLogger(__name__)

MODEL_KEY = "research_model"
EFFORT_KEY = "research_effort"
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
_cache: tuple[float, list[str]] | None = None
_lock = threading.Lock()


def _fetch_models(settings: Settings, timeout: float = 6.0) -> list[str]:
    llm = connections.llm_config(settings)
    if not llm.api_key:
        raise ValueError("尚未配置模型服务")
    request = urllib.request.Request(
        f"{llm.base_url.rstrip('/')}/models",
        headers={"Authorization": f"Bearer {llm.api_key}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        payload = json.loads(response.read().decode("utf-8"))
    models = [str(item.get("id", "")).strip() for item in payload.get("data", [])]
    return [name for name in models if name]


def available_models(settings: Settings | None = None, force: bool = False) -> list[str]:
    """网关里的模型清单。查不到就返回兜底清单，设置页不能因为网关抖动而空白。"""
    global _cache
    settings = settings or get_settings()
    now = time.time()
    with _lock:
        if not force and _cache and now - _cache[0] < _CACHE_TTL_SECONDS:
            return _cache[1]
    try:
        models = _fetch_models(settings)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        # 网关挂了不该让设置页 500，退回上次的清单或兜底清单
        logger.warning("拉取模型清单失败，使用兜底清单：%s", exc)
        models = _cache[1] if _cache else FALLBACK_MODELS
    if not models:
        models = FALLBACK_MODELS
    with _lock:
        _cache = (now, models)
    return models


def clear_models_cache() -> None:
    """模型服务连接变了，旧清单缓存立即作废。"""
    global _cache
    with _lock:
        _cache = None


def test_llm_connection(settings: Settings | None = None) -> tuple[bool, str]:
    """试连一次模型网关（GET /models），给「测试连接」用。"""
    settings = settings or get_settings()
    llm = connections.llm_config(settings)
    if not llm.api_key:
        return False, "尚未配置模型服务"
    try:
        models = _fetch_models(settings)
    except Exception as exc:  # noqa: BLE001 - 失败原因原样给用户看
        return False, f"连接失败：{exc}"
    if not models:
        return False, "连接成功但没有返回可用模型"
    return True, f"连接成功，网关返回 {len(models)} 个模型"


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
