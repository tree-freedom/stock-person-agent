from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass

import requests

from stock_agent import auth, connections
from stock_agent.config import Settings
from stock_agent.feishu_integration import FeishuCredentialStore

logger = logging.getLogger(__name__)


class FeishuNotifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # 连接中心里配的 webhook 优先于 .env（没配就回退环境变量）
        self.webhook, self.secret = connections.feishu_webhook_config(settings)
        self.credential_store = FeishuCredentialStore(settings.feishu_credential_file)

    @property
    def configured(self) -> bool:
        credentials = self.credential_store.load()
        return bool(self.webhook or (credentials and credentials.open_id))

    def _signature(self, timestamp: str) -> str:
        string_to_sign = f"{timestamp}\n{self.secret}"
        digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        return base64.b64encode(digest).decode("utf-8")

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        if not auth.owner_or_background():
            return False
        credentials = self.credential_store.load()
        if credentials and credentials.open_id:
            return self._send_as_app(
                credentials.app_id,
                credentials.app_secret,
                credentials.open_id,
                title,
                body,
                link,
            )
        if not self.configured:
            return False
        lines = body
        if link:
            lines += f"\n\n[查看完整分析]({link})"
        payload: dict = {
            "msg_type": "post",
            "content": {
                "post": {
                    "zh_cn": {
                        "title": title,
                        "content": [[{"tag": "md", "text": lines}]],
                    }
                }
            },
        }
        if self.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = self._signature(timestamp)
        response = requests.post(self.webhook, json=payload, timeout=15)
        response.raise_for_status()
        result = response.json()
        return result.get("code", result.get("StatusCode", 0)) == 0

    def _send_as_app(
        self,
        app_id: str,
        app_secret: str,
        open_id: str,
        title: str,
        body: str,
        link: str | None,
    ) -> bool:
        token_response = requests.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=15,
        )
        token_response.raise_for_status()
        token_payload = token_response.json()
        if token_payload.get("code", 0) != 0:
            raise RuntimeError(token_payload.get("msg", "获取飞书访问令牌失败"))

        content = body
        if link:
            content += f"\n\n查看完整分析：{link}"
        message_response = requests.post(
            "https://open.feishu.cn/open-apis/im/v1/messages",
            params={"receive_id_type": "open_id"},
            headers={"Authorization": f"Bearer {token_payload['tenant_access_token']}"},
            json={
                "receive_id": open_id,
                "msg_type": "text",
                "content": json.dumps({"text": f"{title}\n\n{content}"}, ensure_ascii=False),
            },
            timeout=15,
        )
        message_response.raise_for_status()
        result = message_response.json()
        if result.get("code", 0) != 0:
            raise RuntimeError(result.get("msg", "发送飞书消息失败"))
        return True


class WecomBotNotifier:
    """企业微信群机器人（webhook）：markdown 消息。"""

    def __init__(self, webhook_url: str) -> None:
        self.webhook_url = webhook_url

    @property
    def configured(self) -> bool:
        return bool(self.webhook_url)

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        if not auth.owner_or_background() or not self.configured:
            return False
        lines = [f"**{title}**", "", body]
        if link:
            lines += ["", f"[查看详情]({link})"]
        content = "\n".join(lines)
        # 企微 markdown 内容上限 4096 字节，留点余量按字符截断
        if len(content) > 3900:
            content = content[:3900] + "…"
        response = requests.post(
            self.webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=15,
        )
        response.raise_for_status()
        result = response.json()
        return int(result.get("errcode", 0)) == 0


class WebhookNotifier:
    """通用 Webhook：向任意 HTTP 地址 POST 一段 JSON。"""

    def __init__(self, url: str) -> None:
        self.url = url

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        if not auth.owner_or_background() or not self.configured:
            return False
        response = requests.post(
            self.url,
            json={
                "source": "stock-person-agent",
                "title": title,
                "body": body,
                "link": link,
            },
            timeout=15,
        )
        response.raise_for_status()
        return True


@dataclass(frozen=True)
class Delivery:
    channel: str
    ok: bool
    error: str = ""


class NotificationHub:
    """一次通知发给所有启用的渠道：任意一个成功就算发送成功，失败互不影响。"""

    def __init__(self, channels: list[tuple[str, object]]) -> None:
        self._channels = channels

    @property
    def configured(self) -> bool:
        return bool(self._channels)

    @property
    def channel_names(self) -> list[str]:
        return [name for name, _ in self._channels]

    def deliver(self, title: str, body: str, link: str | None = None) -> list[Delivery]:
        if not auth.owner_or_background():
            return []
        results: list[Delivery] = []
        for name, channel in self._channels:
            try:
                ok = bool(channel.send(title, body, link))  # type: ignore[attr-defined]
                results.append(Delivery(name, ok, "" if ok else "渠道返回未发送"))
            except Exception as exc:  # noqa: BLE001 - 一个渠道失败不能拖垮其它渠道
                results.append(Delivery(name, False, str(exc)[:200]))
        return results

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        results = self.deliver(title, body, link)
        for item in results:
            if not item.ok:
                logger.warning("通知渠道 %s 发送失败：%s", item.channel, item.error)
        return any(item.ok for item in results)


def build_notifier(settings: Settings) -> NotificationHub:
    """按连接中心 + 环境变量组装当前启用的通知渠道。

    非主人账号的请求不组装任何外发渠道：飞书 / 企微 / Webhook 均不发送。
    """
    if not auth.owner_or_background():
        return NotificationHub([])
    channels: list[tuple[str, object]] = []
    feishu = FeishuNotifier(settings)
    if feishu.configured:
        channels.append((connections.KIND_FEISHU, feishu))
    for kind, secret_key, factory in (
        (connections.KIND_WECOM_BOT, "webhook_url", WecomBotNotifier),
        (connections.KIND_WEBHOOK, "url", WebhookNotifier),
    ):
        record = connections.get_record(kind, settings)
        if record and record.enabled:
            url = (record.secret.get(secret_key) or "").strip()
            if url:
                channels.append((kind, factory(url)))
    return NotificationHub(channels)
