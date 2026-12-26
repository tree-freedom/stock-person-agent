"""连接中心：通知渠道、模型服务与数据源凭据的可配置连接。

背景：原来飞书、模型（Ark）、iFinD 各自依赖专用环境变量和自己的散落判断，
面向其他人的部署没法在界面里配。这里把「外部服务连接」收成一份统一的本地配置
（默认 data/connections.json，0600），通过 /api/connections 读写。

优先级约定：连接里配了就用连接，没配再用环境变量兜底（老的 .env 部署零改动）。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from stock_agent.config import Settings, get_settings

KIND_FEISHU = "feishu"
KIND_WECOM_BOT = "wecom_bot"
KIND_WEBHOOK = "webhook"
KIND_LLM = "llm"
KIND_IFIND = "ifind"


class ConnectionConfigError(ValueError):
    """连接配置不合法：参数缺失、地址不合法等。路由层把它转成 400。"""


@dataclass(frozen=True)
class ConnectionKind:
    kind: str
    category: str  # notification | model | datasource
    label: str
    description: str
    config_fields: tuple[str, ...] = ()
    secret_fields: tuple[str, ...] = ()
    testable: bool = True
    scannable: bool = False


CONNECTION_KINDS: dict[str, ConnectionKind] = {
    KIND_FEISHU: ConnectionKind(
        kind=KIND_FEISHU,
        category="notification",
        label="飞书",
        description="扫码连接飞书应用机器人，或填写群自定义机器人 Webhook",
        secret_fields=("webhook_url", "signing_secret"),
        testable=True,
        scannable=True,
    ),
    KIND_WECOM_BOT: ConnectionKind(
        kind=KIND_WECOM_BOT,
        category="notification",
        label="企业微信群机器人",
        description="在企微群添加群机器人后，粘贴 Webhook 地址",
        secret_fields=("webhook_url",),
    ),
    KIND_WEBHOOK: ConnectionKind(
        kind=KIND_WEBHOOK,
        category="notification",
        label="通用 Webhook",
        description="向任意 HTTP 地址 POST JSON（title / body / link）",
        secret_fields=("url",),
    ),
    KIND_LLM: ConnectionKind(
        kind=KIND_LLM,
        category="model",
        label="模型服务",
        description="OpenAI 兼容接口：Base URL、API Key 与默认模型",
        config_fields=("base_url", "model"),
        secret_fields=("api_key",),
    ),
    KIND_IFIND: ConnectionKind(
        kind=KIND_IFIND,
        category="datasource",
        label="iFinD（同花顺）",
        description="行业分类等增强数据；填写 iFinD 访问令牌即可启用",
        secret_fields=("token",),
        testable=False,
    ),
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class ConnectionRecord:
    kind: str
    enabled: bool = True
    config: dict[str, str] = field(default_factory=dict)
    secret: dict[str, str] = field(default_factory=dict)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "config": dict(self.config),
            "secret": dict(self.secret),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, kind: str, raw: dict[str, Any]) -> ConnectionRecord:
        config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        secret = raw.get("secret") if isinstance(raw.get("secret"), dict) else {}
        return cls(
            kind=kind,
            enabled=bool(raw.get("enabled", True)),
            config={str(k): str(v or "") for k, v in config.items()},
            secret={str(k): str(v or "") for k, v in secret.items()},
            updated_at=str(raw.get("updated_at") or ""),
        )


_WRITE_LOCK = threading.Lock()


class ConnectionStore:
    """connections.json 的读写：原子替换 + 0600 权限（里面含密钥）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, ConnectionRecord]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        records: dict[str, ConnectionRecord] = {}
        for kind in CONNECTION_KINDS:
            item = raw.get(kind)
            if isinstance(item, dict):
                records[kind] = ConnectionRecord.from_dict(kind, item)
        return records

    def save(self, records: dict[str, ConnectionRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            kind: record.to_dict()
            for kind, record in records.items()
            if kind in CONNECTION_KINDS
        }
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)

    def get(self, kind: str) -> ConnectionRecord | None:
        return self.load().get(kind)

    def upsert(
        self,
        kind: str,
        *,
        config: dict[str, str] | None = None,
        secret: dict[str, str] | None = None,
    ) -> ConnectionRecord:
        meta = CONNECTION_KINDS[kind]
        with _WRITE_LOCK:
            records = self.load()
            record = records.get(kind) or ConnectionRecord(kind=kind)
            record.enabled = True
            for key in meta.config_fields:
                if config is not None and key in config:
                    record.config[key] = str(config.get(key) or "").strip()
            for key in meta.secret_fields:
                value = (secret or {}).get(key)
                # 空串不覆盖：界面上改其它字段时不用重输密钥
                if value is not None and str(value).strip():
                    record.secret[key] = str(value).strip()
            record.updated_at = _now_iso()
            records[kind] = record
            self.save(records)
            return record

    def remove(self, kind: str) -> bool:
        with _WRITE_LOCK:
            records = self.load()
            existed = records.pop(kind, None) is not None
            if existed:
                self.save(records)
            return existed


def store(settings: Settings | None = None) -> ConnectionStore:
    settings = settings or get_settings()
    return ConnectionStore(settings.connections_file)


def get_record(kind: str, settings: Settings | None = None) -> ConnectionRecord | None:
    settings = settings or get_settings()
    path = getattr(settings, "connections_file", None)
    if not path:
        return None
    return ConnectionStore(Path(path)).get(kind)


def feishu_webhook_config(settings: Settings) -> tuple[str, str]:
    """飞书群机器人 webhook 与签名密钥：连接中心优先，环境变量兜底。"""
    record = get_record(KIND_FEISHU, settings)
    if record and record.enabled and record.secret.get("webhook_url"):
        return record.secret["webhook_url"], record.secret.get("signing_secret", "")
    return settings.feishu_webhook_url, settings.feishu_signing_secret


@dataclass(frozen=True)
class LlmConfig:
    api_key: str
    base_url: str
    model: str
    source: str  # connection | env | none

    @property
    def configured(self) -> bool:
        return bool(self.api_key)


def llm_config(settings: Settings | None = None) -> LlmConfig:
    """当前生效的模型配置：连接中心配了 key 就用连接，否则回退 ARK_* 环境变量。"""
    settings = settings or get_settings()
    env_key = str(getattr(settings, "ark_api_key", "") or "")
    env_base = str(getattr(settings, "ark_base_url", "") or "")
    env_model = str(getattr(settings, "ark_model", "") or "")
    record = get_record(KIND_LLM, settings)
    if record and record.enabled and record.secret.get("api_key"):
        return LlmConfig(
            api_key=record.secret["api_key"],
            base_url=(record.config.get("base_url") or env_base).strip(),
            model=(record.config.get("model") or env_model).strip(),
            source="connection",
        )
    return LlmConfig(
        api_key=env_key,
        base_url=env_base,
        model=env_model,
        source="env" if env_key else "none",
    )


def llm_configured(settings: Settings | None = None) -> bool:
    return llm_config(settings).configured


def ifind_token(settings: Settings | None = None) -> str:
    """连接中心里直接填的 iFinD 访问令牌；没填返回空串（调用方再走密钥库）。"""
    record = get_record(KIND_IFIND, settings)
    if record and record.enabled:
        return (record.secret.get("token") or "").strip()
    return ""


def _mask(value: str) -> str:
    if len(value) <= 8:
        return value[:2] + "***"
    return f"{value[:6]}***{value[-4:]}"


def _host(url: str) -> str:
    try:
        return urlparse(url).hostname or url
    except ValueError:
        return url


def public_item(kind: str, settings: Settings) -> dict[str, Any]:
    """给界面看的连接状态：不返回任何密钥明文，只回是否已设置。"""
    meta = CONNECTION_KINDS[kind]
    record = get_record(kind, settings)
    item: dict[str, Any] = {
        "kind": kind,
        "category": meta.category,
        "label": meta.label,
        "description": meta.description,
        "testable": meta.testable,
        "scannable": meta.scannable,
        "connected": False,
        "source": "none",
        "detail": "",
        "config": {},
        "secrets": {name: False for name in meta.secret_fields},
    }
    if record:
        for name in meta.config_fields:
            item["config"][name] = record.config.get(name, "")
        for name in meta.secret_fields:
            item["secrets"][name] = bool(record.secret.get(name))

    if kind == KIND_FEISHU:
        from stock_agent.feishu_integration import FeishuCredentialStore

        credentials = FeishuCredentialStore(settings.feishu_credential_file).load()
        if credentials and credentials.open_id:
            item.update(
                connected=True,
                source="app",
                detail=f"应用机器人 {_mask(credentials.app_id)}",
            )
        else:
            url, _signing_secret = feishu_webhook_config(settings)
            if url:
                from_connection = bool(
                    record and record.enabled and record.secret.get("webhook_url")
                )
                item.update(
                    connected=True,
                    source="webhook" if from_connection else "env",
                    detail="群自定义机器人 Webhook"
                    + ("" if from_connection else "（来自环境变量）"),
                )
    elif kind == KIND_WECOM_BOT:
        url = record.secret.get("webhook_url", "") if record and record.enabled else ""
        if url:
            item.update(
                connected=True,
                source="connection",
                detail=f"Webhook {_mask(url)}",
            )
    elif kind == KIND_WEBHOOK:
        url = record.secret.get("url", "") if record and record.enabled else ""
        if url:
            item.update(connected=True, source="connection", detail=f"POST {_host(url)}")
    elif kind == KIND_LLM:
        llm = llm_config(settings)
        if llm.configured:
            env_only = llm.source == "env"
            item.update(
                connected=True,
                source=llm.source,
                config={"base_url": llm.base_url, "model": llm.model},
                detail=(
                    "来自环境变量 ARK_API_KEY"
                    if env_only
                    else f"{_host(llm.base_url)} · {llm.model}"
                ),
            )
    elif kind == KIND_IFIND:
        token = ifind_token(settings)
        if token:
            item.update(
                connected=True,
                source="connection",
                detail=f"访问令牌 {_mask(token)}",
            )
        elif settings.kb_mcp_url:
            item.update(connected=True, source="kb", detail="来自密钥库（KB MCP）")
    return item


def list_public(settings: Settings | None = None) -> list[dict[str, Any]]:
    settings = settings or get_settings()
    return [public_item(kind, settings) for kind in CONNECTION_KINDS]


def _valid_http_url(value: str, label: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ConnectionConfigError(f"{label}不能为空")
    if not value.startswith(("http://", "https://")):
        raise ConnectionConfigError(f"{label}必须以 http:// 或 https:// 开头")
    return value


def _existing_secret(current: ConnectionRecord | None, key: str) -> str:
    return current.secret.get(key, "") if current else ""


def save_connection(
    kind: str, payload: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    settings = settings or get_settings()
    meta = CONNECTION_KINDS.get(kind)
    if meta is None:
        raise ConnectionConfigError("未知的连接类型")
    payload = payload or {}
    config = {
        key: str(payload.get(key) or "").strip()
        for key in meta.config_fields
        if key in payload
    }
    secret = {
        key: str(payload.get(key) or "").strip()
        for key in meta.secret_fields
        if key in payload
    }
    current = get_record(kind, settings)

    if kind == KIND_FEISHU:
        url = secret.get("webhook_url") or _existing_secret(current, "webhook_url")
        if not url:
            raise ConnectionConfigError("请填写飞书 Webhook 地址（或使用扫码连接）")
        if secret.get("webhook_url"):
            secret["webhook_url"] = _valid_http_url(secret["webhook_url"], "Webhook 地址")
    elif kind == KIND_WECOM_BOT:
        url = secret.get("webhook_url") or _existing_secret(current, "webhook_url")
        if not url:
            raise ConnectionConfigError("请填写企业微信群机器人 Webhook 地址")
        secret["webhook_url"] = _valid_http_url(url, "Webhook 地址")
    elif kind == KIND_WEBHOOK:
        url = secret.get("url") or _existing_secret(current, "url")
        if not url:
            raise ConnectionConfigError("请填写 Webhook 地址")
        secret["url"] = _valid_http_url(url, "Webhook 地址")
    elif kind == KIND_LLM:
        api_key = secret.get("api_key") or _existing_secret(current, "api_key")
        if not api_key:
            raise ConnectionConfigError("请填写模型服务的 API Key")
        base_url = (
            config.get("base_url")
            or (current.config.get("base_url", "") if current else "")
            or settings.ark_base_url
        )
        config["base_url"] = _valid_http_url(base_url, "Base URL")
        if "model" not in config:
            config["model"] = current.config.get("model", "") if current else ""
    elif kind == KIND_IFIND:
        token = secret.get("token") or _existing_secret(current, "token")
        if not token:
            raise ConnectionConfigError("请填写 iFinD 访问令牌")

    store(settings).upsert(kind, config=config, secret=secret)
    if kind == KIND_LLM:
        from stock_agent import app_settings

        app_settings.clear_models_cache()
    return public_item(kind, settings)


def remove_connection(kind: str, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    if kind not in CONNECTION_KINDS:
        raise ConnectionConfigError("未知的连接类型")
    store(settings).remove(kind)
    if kind == KIND_LLM:
        from stock_agent import app_settings

        app_settings.clear_models_cache()
    return public_item(kind, settings)


def test_connection(kind: str, settings: Settings | None = None) -> dict[str, Any]:
    """发一条测试消息 / 验证模型网关；iFinD 不做真实调用，避免消耗当日额度。"""
    settings = settings or get_settings()
    if kind not in CONNECTION_KINDS:
        raise ConnectionConfigError("未知的连接类型")

    from stock_agent import app_settings, notifier

    if kind == KIND_FEISHU:
        channel = notifier.FeishuNotifier(settings)
        if not channel.configured:
            raise ConnectionConfigError("飞书尚未连接：扫码连接或填写 Webhook 地址")
        if not channel.send(
            "股票研究 Agent 测试",
            "飞书通知连接成功。后续重要公告和周报会发送到这里。",
            settings.app_base_url,
        ):
            raise ConnectionConfigError("飞书返回未发送")
        return {"ok": True, "message": "飞书测试消息已发送"}

    if kind == KIND_WECOM_BOT:
        record = get_record(kind, settings)
        url = record.secret.get("webhook_url", "") if record and record.enabled else ""
        if not url:
            raise ConnectionConfigError("企业微信群机器人尚未配置")
        if not notifier.WecomBotNotifier(url).send(
            "股票研究 Agent 测试",
            "企业微信群机器人连接成功。后续重要公告和周报会发送到这里。",
            settings.app_base_url,
        ):
            raise ConnectionConfigError("企业微信返回未发送")
        return {"ok": True, "message": "企业微信群机器人测试消息已发送"}

    if kind == KIND_WEBHOOK:
        record = get_record(kind, settings)
        url = record.secret.get("url", "") if record and record.enabled else ""
        if not url:
            raise ConnectionConfigError("通用 Webhook 尚未配置")
        if not notifier.WebhookNotifier(url).send(
            "股票研究 Agent 测试",
            "通用 Webhook 连接成功。后续重要公告和周报会发送到这里。",
            settings.app_base_url,
        ):
            raise ConnectionConfigError("Webhook 返回失败")
        return {"ok": True, "message": "测试消息已发送到 Webhook"}

    if kind == KIND_LLM:
        ok, message = app_settings.test_llm_connection(settings)
        if not ok:
            raise ConnectionConfigError(message)
        return {"ok": True, "message": message}

    # iFinD：只确认令牌已保存，不发起真实调用
    if not ifind_token(settings):
        raise ConnectionConfigError("还没填写 iFinD 访问令牌")
    return {"ok": True, "message": "iFinD 令牌已保存（未发起真实调用，避免消耗额度）"}
