"""机会邮件发信通道：复用服务器 alert-mail 的 QQ SMTP 配置，不另起服务。

配置默认从 `ALERT_MAIL_ENV_FILE`（默认 `/data/alert-mail.env`）读取，
格式与 `/home/liwangping/services/alert-mail/.env` 一致：
    SMTP_USER=xxx@qq.com
    SMTP_PASS=QQ 邮箱授权码（不是邮箱密码）
    SMTP_TO=收件人（缺省=发件邮箱自己）
    SMTP_HOST=smtp.qq.com（可选）
    SMTP_PORT=465（可选，SSL）

只读取 SMTP_* 五个键；文件不存在时退回进程环境变量 SMTP_*（自部署方便）。
不打印、不写日志、不回显任何密钥或授权码；public_status 只给脱敏后的状态。
"""

from __future__ import annotations

import logging
import os
import smtplib
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from stock_agent.config import Settings, get_settings

logger = logging.getLogger(__name__)

DEFAULT_HOST = "smtp.qq.com"
DEFAULT_PORT = 465
DEFAULT_TIMEOUT_SECONDS = 30.0
SMTP_KEYS: tuple[str, ...] = (
    "SMTP_USER",
    "SMTP_PASS",
    "SMTP_TO",
    "SMTP_HOST",
    "SMTP_PORT",
)


@dataclass(frozen=True)
class SmtpConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    user: str = ""
    password: str = field(default="", repr=False)
    to: str = ""
    source: str = "none"
    configured: bool = False
    error: str = ""

    @property
    def recipients(self) -> list[str]:
        return [item.strip() for item in self.to.split(",") if item.strip()]


@dataclass(frozen=True)
class MailResult:
    ok: bool
    detail: str = ""
    receipt: str = ""


def parse_env_file(path: Path) -> dict[str, str]:
    """读 alert-mail 格式的 KEY=VALUE 行；不展开变量、不输出内容。"""
    values: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key in SMTP_KEYS:
            values[key] = value.strip().strip('"').strip("'")
    return values


def load_smtp_config(settings: Settings | None = None) -> SmtpConfig:
    settings = settings or get_settings()
    path = Path(settings.alert_mail_env_file)
    values: dict[str, str] = {}
    source = "none"
    if path.exists() and path.is_file():
        values = parse_env_file(path)
        source = "alert-mail"
    if not values.get("SMTP_USER") and not values.get("SMTP_PASS"):
        # 文件不存在或没读到 SMTP_USER / SMTP_PASS 时，允许进程环境变量直接提供
        env_values = {key: os.environ.get(key, "") for key in SMTP_KEYS}
        if env_values.get("SMTP_USER") or env_values.get("SMTP_PASS"):
            values = env_values
            source = "env"
    user = (values.get("SMTP_USER") or "").strip()
    password = (values.get("SMTP_PASS") or "").strip()
    to = (values.get("SMTP_TO") or "").strip() or user
    host = (values.get("SMTP_HOST") or "").strip() or DEFAULT_HOST
    port_text = (values.get("SMTP_PORT") or "").strip()
    try:
        port = int(port_text) if port_text else DEFAULT_PORT
    except ValueError:
        port = DEFAULT_PORT
    configured = bool(user and password and to and host and port > 0)
    error = ""
    if not configured:
        if not path.exists():
            error = (
                f"邮件通道未配置：找不到 {settings.alert_mail_env_file}，"
                "也没有 SMTP_USER / SMTP_PASS 环境变量"
            )
        else:
            error = "邮件通道未配置：alert-mail .env 里缺少 SMTP_USER / SMTP_PASS / 收件人"
    return SmtpConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        to=to,
        source=source,
        configured=configured,
        error=error,
    )


def mask_email(address: str) -> str:
    text = (address or "").strip()
    if not text:
        return ""
    if "," in text:
        return "、".join(mask_email(part) for part in text.split(",") if part.strip())
    if "@" not in text:
        return "***"
    local, domain = text.split("@", 1)
    head = local[:1] if local else ""
    return f"{head}***@{domain}"


def _sanitize_error(exc: BaseException, config: SmtpConfig) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if config.password:
        message = message.replace(config.password, "***")
    if config.user:
        message = message.replace(config.user, mask_email(config.user))
    return " ".join(message.split())[:240]


def send_mail(
    config: SmtpConfig,
    subject: str,
    body: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    from_addr: str | None = None,
) -> MailResult:
    """通过 QQ SMTP SSL 发一封纯文本邮件；失败只回脱敏原因，不抛异常。"""
    if not config.configured:
        return MailResult(False, config.error or "邮件通道未配置")
    recipients = config.recipients
    if not recipients:
        return MailResult(False, "邮件通道未配置收件人")
    message = EmailMessage()
    message["From"] = from_addr or config.user
    message["To"] = config.to
    message["Subject"] = subject
    message["Date"] = datetime.now().astimezone()
    message.set_content(body)
    try:
        with smtplib.SMTP_SSL(config.host, config.port, timeout=timeout) as server:
            server.login(config.user, config.password)
            server.send_message(message, to_addrs=recipients)
            receipt = "已提交（未取到最终应答）"
            try:
                code, response = server.noop()
                text = (
                    response.decode(errors="replace")
                    if isinstance(response, bytes)
                    else str(response)
                )
                receipt = f"smtp={code} {text}"
            except Exception:  # noqa: BLE001 - 取不到最终应答不能当发送失败
                pass
    except Exception as exc:  # noqa: BLE001 - 发信失败交给调用方记留痕
        detail = _sanitize_error(exc, config)
        logger.warning("机会邮件发送失败（%s）：%s", config.host, detail)
        return MailResult(False, detail)
    logger.info(
        "机会邮件已提交 SMTP（%s:%s -> %s）| %s | %s",
        config.host,
        config.port,
        mask_email(config.to),
        subject,
        receipt,
    )
    return MailResult(True, "邮件已提交 SMTP", receipt)


def configured_status(settings: Settings | None = None) -> dict[str, Any]:
    """给主人设置页看的通道状态：只回脱敏信息，不含密钥 / 完整收件地址。"""
    settings = settings or get_settings()
    config = load_smtp_config(settings)
    path = Path(settings.alert_mail_env_file)
    return {
        "configured": config.configured,
        "host": config.host,
        "port": config.port,
        "to_masked": mask_email(config.to),
        "source": config.source,
        "env_file": str(path),
        "env_file_exists": path.exists(),
        "error": config.error,
    }
