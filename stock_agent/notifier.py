from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import requests

from stock_agent.config import Settings
from stock_agent.feishu_integration import FeishuCredentialStore


class FeishuNotifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.webhook = settings.feishu_webhook_url
        self.secret = settings.feishu_signing_secret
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
