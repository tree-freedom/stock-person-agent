from __future__ import annotations

import logging
import os
import urllib.request

logger = logging.getLogger(__name__)

# 外部心跳服务（可选，Healthchecks 兼容）。流水线跑完/跑挂各打一次，超时没打就说明任务没跑。
# 配置了 STOCK_PIPELINE_HEARTBEAT_URL 才上报，没配就跳过。


def ping(ok: bool) -> None:
    """上报一次流水线执行结果。任何异常都吞掉，不影响主流程。"""
    if os.getenv("HEARTBEAT_DISABLED", "") == "1":
        return
    base = os.getenv("STOCK_PIPELINE_HEARTBEAT_URL", "").rstrip("/")
    if not base:
        return
    url = base if ok else f"{base}/fail"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001 - 心跳失败不能拖垮流水线
        logger.warning("heartbeat ping failed: %s", exc)
