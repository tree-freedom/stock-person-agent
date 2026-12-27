"""连接中心：通知渠道、模型服务与数据源凭据的可配置连接。

背景：原来飞书、模型（Ark）、iFinD 各自依赖专用环境变量和自己的散落判断，
面向其他人的部署没法在界面里配。这里把「外部服务连接」收成一份统一的本地配置
（默认 data/connections.json，0600），通过 /api/connections 读写。

优先级约定：连接里配了就用连接，没配再用环境变量兜底（老的 .env 部署零改动）。
模型服务支持多条档案：旧文件的单条 llm 字段读取时自动升级为 id=default 的档案，
写回时顶层旧字段同步成默认档案，保证退回旧版本代码仍能读到默认模型连接。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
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

LLM_DEFAULT_PROFILE_ID = "default"
LLM_ENV_PROFILE_ID = "env"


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


def is_local_llm_base_url(value: str) -> bool:
    """本机地址（Ollama 等）可以不带 API Key；公网地址仍要求 Key。"""
    try:
        parsed = urlparse((value or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    return (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}


@dataclass
class LlmProfile:
    """一条模型服务档案：一套 OpenAI 兼容接口的地址、Key 与默认模型。"""

    id: str
    name: str = ""
    enabled: bool = True
    config: dict[str, str] = field(default_factory=dict)
    secret: dict[str, str] = field(default_factory=dict)
    updated_at: str = ""

    @property
    def base_url(self) -> str:
        return (self.config.get("base_url") or "").strip()

    @property
    def model(self) -> str:
        return (self.config.get("model") or "").strip()

    @property
    def api_key(self) -> str:
        return (self.secret.get("api_key") or "").strip()

    def is_usable(self) -> bool:
        if not self.enabled or not self.base_url:
            return False
        return bool(self.api_key) or is_local_llm_base_url(self.base_url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "config": {
                "base_url": self.base_url,
                "model": self.model,
            },
            "secret": {"api_key": self.api_key},
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LlmProfile:
        config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        secret = raw.get("secret") if isinstance(raw.get("secret"), dict) else {}
        return cls(
            id=str(raw.get("id") or "").strip(),
            name=str(raw.get("name") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            config={
                "base_url": str(config.get("base_url") or "").strip(),
                "model": str(config.get("model") or "").strip(),
            },
            secret={"api_key": str(secret.get("api_key") or "").strip()},
            updated_at=str(raw.get("updated_at") or ""),
        )


def profile_display_name(profile: LlmProfile) -> str:
    name = (profile.name or "").strip()
    if name:
        return name
    return "默认" if profile.id == LLM_DEFAULT_PROFILE_ID else "模型服务"


@dataclass
class ConnectionRecord:
    kind: str
    enabled: bool = True
    config: dict[str, str] = field(default_factory=dict)
    secret: dict[str, str] = field(default_factory=dict)
    updated_at: str = ""
    profiles: list[LlmProfile] = field(default_factory=list)

    def primary_profile(self) -> LlmProfile | None:
        """默认档案：第一条启用的可用档案；都不可用时退到第一条启用的/第一条。"""
        if not self.profiles:
            return None
        for profile in self.profiles:
            if profile.enabled and profile.is_usable():
                return profile
        for profile in self.profiles:
            if profile.enabled:
                return profile
        return self.profiles[0]

    def sync_legacy_fields(self) -> None:
        """顶层旧字段与默认档案保持一致，方便退回旧版本代码。"""
        if self.kind != KIND_LLM:
            return
        primary = self.primary_profile()
        if primary is None:
            return
        self.enabled = primary.enabled
        self.config = dict(primary.config)
        self.secret = dict(primary.secret)
        self.updated_at = primary.updated_at or self.updated_at

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "enabled": self.enabled,
            "config": dict(self.config),
            "secret": dict(self.secret),
            "updated_at": self.updated_at,
        }
        if self.kind == KIND_LLM and self.profiles:
            primary = self.primary_profile()
            if primary is not None:
                payload["enabled"] = primary.enabled
                payload["config"] = dict(primary.config)
                payload["secret"] = dict(primary.secret)
                payload["updated_at"] = primary.updated_at or self.updated_at
            payload["profiles"] = [profile.to_dict() for profile in self.profiles]
        return payload

    @classmethod
    def from_dict(cls, kind: str, raw: dict[str, Any]) -> ConnectionRecord:
        config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        secret = raw.get("secret") if isinstance(raw.get("secret"), dict) else {}
        record = cls(
            kind=kind,
            enabled=bool(raw.get("enabled", True)),
            config={str(k): str(v or "") for k, v in config.items()},
            secret={str(k): str(v or "") for k, v in secret.items()},
            updated_at=str(raw.get("updated_at") or ""),
        )
        if kind != KIND_LLM:
            return record

        profiles: list[LlmProfile] = []
        raw_profiles = raw.get("profiles")
        seen: set[str] = set()
        if isinstance(raw_profiles, list):
            for item in raw_profiles:
                if not isinstance(item, dict):
                    continue
                profile = LlmProfile.from_dict(item)
                if not profile.id:
                    profile.id = (
                        LLM_DEFAULT_PROFILE_ID
                        if not profiles
                        else f"llm-{uuid.uuid4().hex[:8]}"
                    )
                if profile.id in seen:
                    profile.id = f"{profile.id}-{len(profiles) + 1}"
                seen.add(profile.id)
                profiles.append(profile)

        # 旧格式：只有顶层 config/secret，没有 profiles 列表
        if not profiles and (
            record.config.get("base_url")
            or record.config.get("model")
            or record.secret.get("api_key")
        ):
            profiles = [
                LlmProfile(
                    id=LLM_DEFAULT_PROFILE_ID,
                    name="默认",
                    enabled=record.enabled,
                    config={
                        "base_url": str(record.config.get("base_url") or "").strip(),
                        "model": str(record.config.get("model") or "").strip(),
                    },
                    secret={
                        "api_key": str(record.secret.get("api_key") or "").strip()
                    },
                    updated_at=record.updated_at,
                )
            ]

        record.profiles = profiles
        if profiles:
            record.sync_legacy_fields()
        return record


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
            if kind == KIND_LLM:
                profile = record.primary_profile()
                if profile is None:
                    profile = LlmProfile(id=LLM_DEFAULT_PROFILE_ID, name="默认")
                    record.profiles.append(profile)
                for key in meta.config_fields:
                    if config is not None and key in config:
                        profile.config[key] = str(config.get(key) or "").strip()
                value = (secret or {}).get("api_key")
                # 空串不覆盖：界面上改其它字段时不用重输密钥
                if value is not None and str(value).strip():
                    profile.secret["api_key"] = str(value).strip()
                profile.updated_at = _now_iso()
                record.updated_at = profile.updated_at
                record.sync_legacy_fields()
                records[kind] = record
                self.save(records)
                return record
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
    profile_id: str = ""
    profile_name: str = ""

    @property
    def configured(self) -> bool:
        if self.api_key:
            return True
        # 本机 Ollama 等本地地址允许不填 Key
        return (
            self.source == "connection"
            and bool(self.base_url)
            and is_local_llm_base_url(self.base_url)
        )


def env_llm_config(settings: Settings) -> LlmConfig:
    """环境变量里的模型配置（底层兜底）。"""
    env_key = str(getattr(settings, "ark_api_key", "") or "").strip()
    env_base = str(getattr(settings, "ark_base_url", "") or "").strip()
    env_model = str(getattr(settings, "ark_model", "") or "").strip()
    return LlmConfig(
        api_key=env_key,
        base_url=env_base,
        model=env_model,
        source="env" if env_key else "none",
    )


def llm_profiles(settings: Settings | None = None) -> list[LlmProfile]:
    settings = settings or get_settings()
    record = get_record(KIND_LLM, settings)
    return list(record.profiles) if record else []


def get_llm_profile(
    profile_id: str, settings: Settings | None = None
) -> LlmProfile | None:
    if not profile_id or profile_id == LLM_ENV_PROFILE_ID:
        return None
    for profile in llm_profiles(settings):
        if profile.id == profile_id:
            return profile
    return None


def default_llm_profile(settings: Settings | None = None) -> LlmProfile | None:
    """生效的默认档案：按存储顺序第一条启用且可用的档案。"""
    for profile in llm_profiles(settings):
        if profile.enabled and profile.is_usable():
            return profile
    return None


def profile_llm_config(profile: LlmProfile, settings: Settings) -> LlmConfig:
    env = env_llm_config(settings)
    return LlmConfig(
        api_key=profile.api_key,
        base_url=profile.base_url or env.base_url,
        model=profile.model or env.model,
        source="connection",
        profile_id=profile.id,
        profile_name=profile_display_name(profile),
    )


def llm_config(settings: Settings | None = None) -> LlmConfig:
    """当前生效的默认模型配置：连接中心的默认档案，否则回退 ARK_* 环境变量。"""
    settings = settings or get_settings()
    profile = default_llm_profile(settings)
    if profile is not None:
        return profile_llm_config(profile, settings)
    return env_llm_config(settings)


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


def _public_llm_profile(
    profile: LlmProfile, settings: Settings, active_id: str
) -> dict[str, Any]:
    config = profile_llm_config(profile, settings)
    return {
        "id": profile.id,
        "name": profile_display_name(profile),
        "enabled": profile.enabled,
        "connected": bool(profile.enabled and config.configured),
        "source": "connection",
        "is_default": bool(active_id and profile.id == active_id),
        "config": {
            "base_url": (profile.base_url or settings.ark_base_url).strip(),
            "model": (profile.model or settings.ark_model).strip(),
        },
        "secrets": {"api_key": bool(profile.api_key)},
        "updated_at": profile.updated_at,
    }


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
        env = env_llm_config(settings)
        profiles = llm_profiles(settings)
        active = default_llm_profile(settings)
        active_id = active.id if active else ""
        public_profiles = [
            _public_llm_profile(profile, settings, active_id) for profile in profiles
        ]
        env_active = active is None
        item["profiles"] = public_profiles
        item["env_profile"] = {
            "id": LLM_ENV_PROFILE_ID,
            "name": "默认（环境变量）",
            "enabled": True,
            "connected": env.configured,
            "source": "env",
            "is_default": env_active,
            "config": {"base_url": env.base_url, "model": env.model},
            "secrets": {"api_key": bool(env.api_key)},
            "updated_at": "",
        }
        item["default_profile_id"] = active.id if active else LLM_ENV_PROFILE_ID
        if llm.configured:
            env_only = llm.source == "env"
            item.update(
                connected=True,
                source=llm.source,
                config={"base_url": llm.base_url, "model": llm.model},
                secrets={"api_key": bool(llm.api_key)},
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


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _clear_models_cache() -> None:
    from stock_agent import app_settings

    app_settings.clear_models_cache()


def save_llm_profile(
    profile_id: str | None,
    payload: dict[str, Any] | None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """新增（profile_id=None）或更新一条模型档案，返回不含密钥的连接状态。"""
    settings = settings or get_settings()
    payload = payload or {}
    if profile_id == LLM_ENV_PROFILE_ID:
        raise ConnectionConfigError("环境变量兜底不是可编辑的模型档案")

    with _WRITE_LOCK:
        connection_store = store(settings)
        records = connection_store.load()
        record = records.get(KIND_LLM) or ConnectionRecord(kind=KIND_LLM)
        profiles = list(record.profiles)
        existing: LlmProfile | None = None
        if profile_id is None:
            chosen_id = (
                LLM_DEFAULT_PROFILE_ID
                if not profiles
                else f"llm-{uuid.uuid4().hex[:8]}"
            )
            while any(profile.id == chosen_id for profile in profiles):
                chosen_id = f"llm-{uuid.uuid4().hex[:8]}"
        else:
            existing = next(
                (profile for profile in profiles if profile.id == profile_id), None
            )
            if existing is None:
                raise ConnectionConfigError("模型档案不存在")
            chosen_id = existing.id

        raw_base = (
            str(payload.get("base_url") or "").strip()
            if "base_url" in payload
            else (existing.base_url if existing else "")
        )
        if not raw_base:
            raw_base = (existing.base_url if existing else "") or settings.ark_base_url
        base_url = _valid_http_url(raw_base, "Base URL")

        api_key = (
            str(payload.get("api_key") or "").strip()
            or (existing.api_key if existing else "")
        )
        if not api_key and not is_local_llm_base_url(base_url):
            raise ConnectionConfigError(
                "请填写模型服务的 API Key（本机 Ollama 等本地地址可留空）"
            )

        if "model" in payload:
            model = str(payload.get("model") or "").strip()
        else:
            model = existing.model if existing else ""

        if "name" in payload:
            name = str(payload.get("name") or "").strip()
        else:
            name = existing.name if existing else ""
        if not name:
            name = existing.name if existing and existing.name else (
                "默认" if chosen_id == LLM_DEFAULT_PROFILE_ID else "模型服务"
            )

        enabled = (
            _as_bool(payload.get("enabled"), existing.enabled if existing else True)
            if "enabled" in payload
            else (existing.enabled if existing else True)
        )

        timestamp = _now_iso()
        profile = LlmProfile(
            id=chosen_id,
            name=name,
            enabled=enabled,
            config={"base_url": base_url, "model": model},
            secret={"api_key": api_key},
            updated_at=timestamp,
        )
        if existing is None:
            profiles.append(profile)
        else:
            profiles = [profile if item.id == existing.id else item for item in profiles]
        record.profiles = profiles
        record.updated_at = timestamp
        record.sync_legacy_fields()
        records[KIND_LLM] = record
        connection_store.save(records)

    _clear_models_cache()
    return public_item(KIND_LLM, settings)


def remove_llm_profile(
    profile_id: str, settings: Settings | None = None
) -> dict[str, Any]:
    settings = settings or get_settings()
    if profile_id == LLM_ENV_PROFILE_ID:
        raise ConnectionConfigError("环境变量兜底不能删除")
    with _WRITE_LOCK:
        connection_store = store(settings)
        records = connection_store.load()
        record = records.get(KIND_LLM)
        if record is None or not any(p.id == profile_id for p in record.profiles):
            raise ConnectionConfigError("模型档案不存在")
        remaining = [profile for profile in record.profiles if profile.id != profile_id]
        if remaining:
            record.profiles = remaining
            record.updated_at = _now_iso()
            record.sync_legacy_fields()
            records[KIND_LLM] = record
        else:
            records.pop(KIND_LLM, None)
        connection_store.save(records)
    _clear_models_cache()
    return public_item(KIND_LLM, settings)


def save_connection(
    kind: str, payload: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    settings = settings or get_settings()
    meta = CONNECTION_KINDS.get(kind)
    if meta is None:
        raise ConnectionConfigError("未知的连接类型")
    payload = payload or {}
    if kind == KIND_LLM:
        # 旧接口保持兼容：更新默认档案，没有就新建第一条
        default = default_llm_profile(settings)
        return save_llm_profile(default.id if default else None, payload, settings)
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
    elif kind == KIND_IFIND:
        token = secret.get("token") or _existing_secret(current, "token")
        if not token:
            raise ConnectionConfigError("请填写 iFinD 访问令牌")

    store(settings).upsert(kind, config=config, secret=secret)
    return public_item(kind, settings)


def remove_connection(kind: str, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    if kind not in CONNECTION_KINDS:
        raise ConnectionConfigError("未知的连接类型")
    store(settings).remove(kind)
    if kind == KIND_LLM:
        _clear_models_cache()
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
