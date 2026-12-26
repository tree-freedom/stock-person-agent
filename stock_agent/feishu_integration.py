from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from stock_agent import connections
from stock_agent.config import Settings


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class FeishuCredentials:
    app_id: str
    app_secret: str
    open_id: str = ""
    tenant_brand: str = "feishu"
    connected_at: str = ""


class FeishuCredentialStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> FeishuCredentials | None:
        if not self.path.exists():
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            return FeishuCredentials(**payload)
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def save(self, credentials: FeishuCredentials) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(asdict(credentials), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)

    def remove(self) -> None:
        self.path.unlink(missing_ok=True)

    def public_status(self, webhook_configured: bool = False) -> dict[str, Any]:
        credentials = self.load()
        if credentials:
            return {
                "connected": True,
                "mode": "app",
                "app_id": _mask(credentials.app_id),
                "recipient_ready": bool(credentials.open_id),
                "tenant_brand": credentials.tenant_brand,
                "connected_at": credentials.connected_at,
            }
        return {
            "connected": webhook_configured,
            "mode": "webhook" if webhook_configured else "none",
            "app_id": "",
            "recipient_ready": webhook_configured,
            "tenant_brand": "feishu",
            "connected_at": None,
        }


def _mask(value: str) -> str:
    if len(value) <= 8:
        return value[:2] + "***"
    return f"{value[:6]}***{value[-4:]}"


class FeishuConnectSession:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.status = "starting"
        self.qr_url = ""
        self.expires_at: datetime | None = None
        self.error = ""
        self.app_id = ""

    def public(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "status": self.status,
            "qr_url": self.qr_url,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "error": self.error,
            "app_id": _mask(self.app_id) if self.app_id else "",
        }


class FeishuRegistrationManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = FeishuCredentialStore(settings.feishu_credential_file)
        self._sessions: dict[str, FeishuConnectSession] = {}
        self._lock = threading.Lock()

    def start(self) -> FeishuConnectSession:
        session = FeishuConnectSession(uuid.uuid4().hex)
        with self._lock:
            self._sessions[session.session_id] = session
            self._prune()
        threading.Thread(target=self._register, args=(session,), daemon=True).start()
        return session

    def get(self, session_id: str) -> FeishuConnectSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def _prune(self) -> None:
        cutoff = _now() - timedelta(hours=1)
        stale = [
            key
            for key, session in self._sessions.items()
            if session.expires_at and session.expires_at < cutoff
        ]
        for key in stale:
            self._sessions.pop(key, None)

    def _register(self, session: FeishuConnectSession) -> None:
        try:
            import lark_oapi as lark

            def on_qr_code(info: dict[str, Any]) -> None:
                session.qr_url = str(info["url"])
                session.expires_at = _now() + timedelta(seconds=int(info["expire_in"]))
                session.status = "waiting_scan"

            def on_status_change(info: dict[str, Any]) -> None:
                status = str(info.get("status", "polling"))
                if status in {"polling", "slow_down", "domain_switched"}:
                    session.status = "waiting_scan"

            result = lark.register_app(
                on_qr_code=on_qr_code,
                on_status_change=on_status_change,
                source="stock-person-agent",
                app_preset={
                    "name": "{user}的股票研究助手",
                    "desc": "跟踪 A 股与港股的公开披露、价值假设和事件催化",
                },
            )
            user_info = result.get("user_info") or {}
            credentials = FeishuCredentials(
                app_id=str(result["client_id"]),
                app_secret=str(result["client_secret"]),
                open_id=str(user_info.get("open_id", "")),
                tenant_brand=str(user_info.get("tenant_brand", "feishu")),
                connected_at=_now().isoformat(),
            )
            self.store.save(credentials)
            session.app_id = credentials.app_id
            session.status = "connected"
        except Exception as exc:
            code = getattr(exc, "code", "")
            session.status = "expired" if code == "expired_token" else "failed"
            session.error = getattr(exc, "description", "") or str(exc) or "飞书授权失败"


def integration_status(settings: Settings) -> dict[str, Any]:
    webhook_url, _signing_secret = connections.feishu_webhook_config(settings)
    return FeishuCredentialStore(settings.feishu_credential_file).public_status(
        webhook_configured=bool(webhook_url)
    )
