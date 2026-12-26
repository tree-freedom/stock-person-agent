"""测试的公共闸门：一条用例都不许连外网。

为什么要有这个：漏掉一个 mock，那条用例不会失败，只会安静地等一次连接超时。
实测踩过两次——深研里取结构化财报、监控里补下载公告正文，两条链路加起来
让全量多跑了 23 秒，而 564 条一直是全绿。慢在明处还能查，坏在暗处就是白等。

现在连出去会立刻抛错，不会再等超时。注意它保证的是「不再白等」，不是
「一定抓得到漏掉的 mock」：那段代码自己 catch 了异常的话，会走它的降级分支
（比如取不到财报就少一块），照样不报错，只是不再花时间。

要连本机的（本地起的服务）放行；真需要外网的用例，自己去掉这条保护并写明理由。
"""

from __future__ import annotations

import os
import socket

import pytest

# 现有 700+ 个接口测试默认按「本地单用户、无需登录」跑；账号/访客隔离用例
# 自己 monkeypatch auth.auth_enabled 并挂临时库，不受这里影响。
# 必须在任何 stock_agent 模块被导入之前设置：Settings 的默认值在类定义时求值。
os.environ.setdefault("AUTH_ENABLED", "0")

# 本机地址放行：本地起的服务、unix socket 的空主机名都算
LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", ""})


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch: pytest.MonkeyPatch):
    """把 socket.connect 换成只准连本机的版本。"""
    original = socket.socket.connect

    def guarded(self, address):  # type: ignore[no-untyped-def]
        host = address[0] if isinstance(address, tuple) else ""
        if isinstance(host, str) and host in LOCAL_HOSTS:
            return original(self, address)
        raise RuntimeError(
            f"测试里连了外网：{address}。把对应的外部接口替换掉，"
            f"或者明确写出为什么要连。"
        )

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(autouse=True)
def clear_live_quotes_cache():
    """统一行情缓存是模块级状态：每条用例前后都清掉，免得串价或带退避状态。"""
    from stock_agent import live_quotes

    live_quotes.clear_cache()
    yield
    live_quotes.clear_cache()
