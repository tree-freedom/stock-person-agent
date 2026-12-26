from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    ark_api_key: str = os.getenv("ARK_API_KEY", "")
    ark_base_url: str = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding/v3")
    ark_model: str = os.getenv("ARK_MODEL", "ark-code-latest")
    # 流式调用下这是"两个分片之间"的容忍时间，不是整段生成的时限；
    # 推理模型写长研报单次可跑 10 分钟以上，非流式会被 600s 读超时直接掐死。
    llm_timeout_seconds: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "180"))
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "1"))
    # 交给模型的材料上限。太大时模型思考会超过网关静默上限而断流，可按标的实测调。
    research_context_chars: int = int(os.getenv("RESEARCH_CONTEXT_CHARS", "34000"))
    feishu_webhook_url: str = os.getenv("FEISHU_WEBHOOK_URL", "")
    feishu_signing_secret: str = os.getenv("FEISHU_SIGNING_SECRET", "")
    app_host: str = os.getenv("APP_HOST", "127.0.0.1")
    app_port: int = int(os.getenv("APP_PORT", "8766"))
    app_timezone: str = os.getenv("APP_TIMEZONE", "Asia/Shanghai")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./data/stock_agent.db")
    document_dir: Path = Path(os.getenv("DOCUMENT_DIR", "./data/documents"))
    feishu_credential_file: Path = Path(
        os.getenv("FEISHU_CREDENTIAL_FILE", "./data/feishu_credentials.json")
    )
    enable_scheduler: bool = _bool("ENABLE_SCHEDULER", True)
    # 常驻智能体内核：总开关、每日唤醒预算、单轮工具轮数 / 排任务上限、唤醒间隔
    enable_kernel: bool = _bool("ENABLE_KERNEL", True)
    kernel_max_wakes_per_day: int = int(os.getenv("AGENT_KERNEL_MAX_WAKES_PER_DAY", "24"))
    kernel_max_tool_rounds: int = int(os.getenv("AGENT_KERNEL_MAX_TOOL_ROUNDS", "6"))
    kernel_max_tasks_per_tick: int = int(os.getenv("AGENT_KERNEL_MAX_TASKS_PER_TICK", "3"))
    kernel_max_queued_tasks: int = int(os.getenv("AGENT_KERNEL_MAX_QUEUED_TASKS", "12"))
    kernel_idle_minutes: int = int(os.getenv("AGENT_KERNEL_IDLE_MINUTES", "30"))
    kernel_min_wake_minutes: int = int(os.getenv("AGENT_KERNEL_MIN_WAKE_MINUTES", "10"))
    kernel_max_wake_minutes: int = int(os.getenv("AGENT_KERNEL_MAX_WAKE_MINUTES", "720"))
    app_base_url: str = os.getenv("APP_BASE_URL", "http://127.0.0.1:8766")
    price_poll_minutes: int = int(os.getenv("PRICE_POLL_MINUTES", "5"))
    notification_dispatch_seconds: int = int(os.getenv("NOTIFICATION_DISPATCH_SECONDS", "30"))
    # 自选股"明显低估"的线：现价低于目标价区间中值多少个百分点才算机会。
    # 20% 是拍出来的经验值，不是推导出来的，改这里就能调整。
    undervalued_threshold_pct: float = float(os.getenv("UNDERVALUED_THRESHOLD_PCT", "20"))
    multi_role_enabled: bool = _bool("MULTI_ROLE_ENABLED", True)

    # 应用内账号与访客示例模式。
    # 站点对外公开后由应用自己登录；默认开启，避免忘了配环境变量导致裸奔。
    auth_enabled: bool = _bool("AUTH_ENABLED", True)
    auth_owner_username: str = os.getenv("AUTH_OWNER_USERNAME", "")
    auth_owner_password: str = os.getenv("AUTH_OWNER_PASSWORD", "")
    auth_owner_display_name: str = os.getenv("AUTH_OWNER_DISPLAY_NAME", "站长")
    auth_session_days: int = int(os.getenv("AUTH_SESSION_DAYS", "30"))
    guest_session_days: int = int(os.getenv("GUEST_SESSION_DAYS", "7"))
    guest_assistant_daily_limit: int = int(os.getenv("GUEST_ASSISTANT_DAILY_LIMIT", "3"))
    # 访客可清 cookie 重新领访客号，给一个全局日上限兜底，防脚本刷模型费用
    guest_assistant_global_daily_limit: int = int(
        os.getenv("GUEST_ASSISTANT_GLOBAL_DAILY_LIMIT", "80")
    )
    # 访客只读独立示例库；留空时自动落在真实 SQLite 库同目录的 *_demo.db
    demo_database_url: str = os.getenv("DEMO_DATABASE_URL", "")

    # 外部密钥库服务（MCP）：从这里读取上游数据源凭据，不把 key 落在 .env 里。
    # 不配置 KB_MCP_URL 时不启用；令牌放 KB_MCP_TOKEN 或 KB_MCP_TOKEN_FILE 指向的文件。
    kb_mcp_url: str = os.getenv("KB_MCP_URL", "")
    kb_mcp_token_file: Path = Path(os.getenv("KB_MCP_TOKEN_FILE", "/data/kb-mcp.env"))
    kb_secret_name: str = os.getenv("KB_SECRET_NAME", "ifind-auth-token")

    # iFinD（同花顺）MCP 数据服务
    ifind_mcp_base_url: str = os.getenv(
        "IFIND_MCP_BASE_URL", "https://api-mcp.51ifind.com:8643"
    )
    ifind_agent_name: str = os.getenv("IFIND_AGENT_NAME", "stock-agent")
    # 试用账号问官方也查不到额度上限，自己兜一个硬上限；超了就用旧数据，别硬试
    ifind_daily_call_limit: int = int(os.getenv("IFIND_DAILY_CALL_LIMIT", "200"))
    # 调用计数放在数据卷里，容器重启不清零
    ifind_state_dir: Path = Path(
        os.getenv("IFIND_STATE_DIR", str(document_dir.parent / "ifind"))
    )

    def resolved_demo_database_url(self) -> str:
        """访客示例库地址：显式配置优先；否则与真实 SQLite 库同目录、不同文件。"""
        if self.demo_database_url:
            return self.demo_database_url
        url = self.database_url
        if not url.startswith("sqlite"):
            raise RuntimeError("非 SQLite 真实库必须显式配置 DEMO_DATABASE_URL")
        base, sep, query = url.partition("?")
        stem = base[:-3] if base.endswith(".db") else base
        return f"{stem}_demo.db{sep}{query}"

    @staticmethod
    def _sqlite_parent(url: str) -> Path | None:
        if not url.startswith("sqlite:///"):
            return None
        raw = url.split("?", 1)[0].removeprefix("sqlite:///")
        if not raw or raw == ":memory:":
            return None
        path = Path(raw)
        return path if path.is_absolute() else path

    def ensure_directories(self) -> None:
        self.document_dir.mkdir(parents=True, exist_ok=True)
        self.feishu_credential_file.parent.mkdir(parents=True, exist_ok=True)
        self.ifind_state_dir.mkdir(parents=True, exist_ok=True)
        real_sqlite = self._sqlite_parent(self.database_url)
        if real_sqlite is not None:
            real_sqlite.parent.mkdir(parents=True, exist_ok=True)
        try:
            demo_url = self.resolved_demo_database_url()
        except RuntimeError:
            demo_url = ""
        demo_sqlite = self._sqlite_parent(demo_url)
        if demo_sqlite is not None:
            demo_sqlite.parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings
