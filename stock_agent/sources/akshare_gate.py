"""akshare 调用串行闸：同一进程里同一时刻只允许一个线程进 akshare。

2026-12-24 线上踩过：交易页取新浪历史日线（akshare 里的 py_mini_racer 内嵌 V8）
和后台另一路 akshare 抓取并发，V8 平台初始化不是线程安全的，整个进程直接退出：
[FATAL:partition_address_space.cc(243)] Check failed: !IsConfigurablePoolInitialized()
容器 ExitCode 0 自动重启，在途的日K请求跟着失败。

akshare 几十个入口里哪些内部用 V8 不靠人记：所有 akshare 调用统一走这个闸，
一次只放一个线程进去。用可重入锁——闸里再调一个走闸的函数不会自己卡死。
等闸有上限：上一个调用卡住没返回时，后来者超时失败，不无限排队把线程耗光。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

# 等闸上限（秒）。正常一次 akshare 调用最慢是新浪全表翻 70 页，约 7 秒。
GATE_TIMEOUT = 120.0

_LOCK = threading.RLock()


@contextmanager
def akshare_gate(timeout: float = GATE_TIMEOUT) -> Iterator[None]:
    """拿到 akshare 全局闸；同一线程可重入，不同线程互斥。"""
    if not _LOCK.acquire(timeout=timeout):
        raise TimeoutError(f"等待 akshare 串行闸超过 {timeout:.0f} 秒：上一个 akshare 调用还没返回")
    try:
        yield
    finally:
        _LOCK.release()
