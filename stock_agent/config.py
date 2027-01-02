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
    # 连接中心（通知渠道 / 模型服务 / iFinD）的本地配置，里含密钥，0600 保存
    connections_file: Path = Path(
        os.getenv("CONNECTIONS_FILE", str(document_dir.parent / "connections.json"))
    )
    enable_scheduler: bool = _bool("ENABLE_SCHEDULER", True)
    # 港股烟蒂股数据底座：09:00 元数据 / 17:40 财报行情快照；默认关闭，
    # 先手动 bootstrap 建库并核对，再打开开关
    enable_hk_fundamentals_sync: bool = _bool("ENABLE_HK_FUNDAMENTALS_SYNC", False)
    # 常驻智能体内核：总开关、每日唤醒预算、单轮工具轮数 / 排任务上限、唤醒间隔
    enable_kernel: bool = _bool("ENABLE_KERNEL", True)
    # B 股自动深研：B 股缺可解析的财报/重大公告源，自动排队会每天白失败；
    # 默认关闭（只拦自动排队与自动执行，A 股不受影响，手动发起研究不受影响），
    # 资料源补齐后把 ENABLE_B_SHARE_AUTO_RESEARCH 设为 true 即可恢复。
    enable_b_share_auto_research: bool = _bool("ENABLE_B_SHARE_AUTO_RESEARCH", False)
    kernel_max_wakes_per_day: int = int(os.getenv("AGENT_KERNEL_MAX_WAKES_PER_DAY", "24"))
    kernel_max_tool_rounds: int = int(os.getenv("AGENT_KERNEL_MAX_TOOL_ROUNDS", "6"))
    kernel_max_tasks_per_tick: int = int(os.getenv("AGENT_KERNEL_MAX_TASKS_PER_TICK", "3"))
    kernel_max_queued_tasks: int = int(os.getenv("AGENT_KERNEL_MAX_QUEUED_TASKS", "12"))
    kernel_idle_minutes: int = int(os.getenv("AGENT_KERNEL_IDLE_MINUTES", "30"))
    kernel_min_wake_minutes: int = int(os.getenv("AGENT_KERNEL_MIN_WAKE_MINUTES", "10"))
    kernel_max_wake_minutes: int = int(os.getenv("AGENT_KERNEL_MAX_WAKE_MINUTES", "720"))
    app_base_url: str = os.getenv("APP_BASE_URL", "http://127.0.0.1:8766")
    # 机会邮件复用服务器 alert-mail 的 QQ SMTP 配置（.env，600 权限）：
    # 容器内默认读 /data/alert-mail.env；部署时把可读的 alert-mail .env 挂到这里，
    # 或用 ALERT_MAIL_ENV_FILE 指向实际路径。只读 SMTP_* 键，不打印任何密钥。
    alert_mail_env_file: Path = Path(
        os.getenv("ALERT_MAIL_ENV_FILE", "/data/alert-mail.env")
    )
    # 机会邮件每日预算：单位是 Agent 燃料值/天，不是 token。
    # 200 档（Medium）官方活动页每月 100,000 Agent 燃料值（Small 20,000 × 5），
    # 按主人规则 ÷7 取整 14285（向下取整，7 天合计 99,995 不超月额度）；
    # 0 = 未配置 / 关闭，行为固定为「只出 L1 规则筛结果，不调模型、不发机会邮件」。
    opportunity_daily_fuel_budget: int = int(
        os.getenv("OPPORTUNITY_DAILY_FUEL_BUDGET", "14285")
    )
    # 机会邮件第 4 批模型流水线：L2 粗看用便宜快模型，L3 独立核查 / 估值员 / L4 成稿用强模型；
    # 模型名可配置（复用 connections.llm_config / ARK_* 的地址与 Key，不新增供应商）。
    # 默认值取自仓库 FALLBACK_MODELS 与线上网关实测可用的模型名，不是凭空编的 id。
    opportunity_fast_model: str = os.getenv(
        "OPPORTUNITY_FAST_MODEL", "deepseek-v4.1-flash-economy"
    )
    # 实测 deepseek-v4-pro 在这类小 JSON 任务上思考常吃满 1600-2500 token 且偶发空正文；
    # 同样在仓库可用清单里的 kimi-k3.1-pro 5 秒内稳定输出可解析 JSON，故默认强模型选它
    # （可用 OPPORTUNITY_STRONG_MODEL 改回 glm-5.4 / doubao-seed-2.1-pro 等）。
    opportunity_strong_model: str = os.getenv(
        "OPPORTUNITY_STRONG_MODEL", "kimi-k3.1-pro"
    )
    # 单次小流水线模型调用超时（秒）；失败 / 超时按降级处理并留痕，不无限等待。
    # L4 一次成稿最多 10 条实测约 79 秒（7 条约 44 秒），默认 180 秒留足余量，
    # 避免正常完整成稿被 60 秒超时误杀；可用 OPPORTUNITY_LLM_TIMEOUT_SECONDS 覆盖。
    opportunity_llm_timeout_seconds: float = float(
        os.getenv("OPPORTUNITY_LLM_TIMEOUT_SECONDS", "180")
    )
    # 小 JSON 任务默认低推理强度（实测默认档容易长篇思考吃满 max_tokens 返回空正文）；
    # 留空 = 不传 reasoning_effort，模型不支持该参数时客户端会自动去掉参数重试一次。
    opportunity_reasoning_effort: str = os.getenv("OPPORTUNITY_REASONING_EFFORT", "low")
    # 模型结果缓存：输入（层 / 模型 / prompt 版本 / 事实摘要 / 公告摘录）不变就复用，
    # 与 30 天发送去重分开；成功默认 7 天、调用失败默认 6 小时、
    # 解析 / 校验失败最长 30 分钟后失效（避免坏输出长时间挡住重试）。
    opportunity_cache_enabled: bool = _bool("OPPORTUNITY_CACHE_ENABLED", True)
    opportunity_cache_ttl_hours: int = int(os.getenv("OPPORTUNITY_CACHE_TTL_HOURS", "168"))
    opportunity_cache_failure_ttl_minutes: int = int(
        os.getenv("OPPORTUNITY_CACHE_FAILURE_TTL_MINUTES", "360")
    )
    # Agent 燃料值换算：官方公开页面没给「燃料值 ↔ token」换算，实测网关响应 usage 也
    # 只返回 token；这里用显式可配置系数估算（默认 1.0 燃料值 / 1,000 total tokens，
    # 向上取整且总量 > 0 时至少 1），非官方口径，需主人确认后可改。
    opportunity_fuel_per_1k_tokens: float = float(
        os.getenv("OPPORTUNITY_FUEL_PER_1K_TOKENS", "1.0")
    )
    # L3 独立核查的公告摘录：优先用本地 Document（有正文就带摘录）；不足时按需抓最新
    # 公告标题 / 日期 / 链接（东方财富 / 港交所公开源），失败只记 warning 不拖垮流水线。
    opportunity_live_announcements: bool = _bool("OPPORTUNITY_LIVE_ANNOUNCEMENTS", True)
    opportunity_announcement_lookback_days: int = int(
        os.getenv("OPPORTUNITY_ANNOUNCEMENT_LOOKBACK_DAYS", "120")
    )
    # 实时公告只取标题时 L3 没正文可核对；默认对最近最多 2 份重要公告 PDF 抓前几页正文
    # 当摘录（单份 ≤4MB、首 3 页），失败只记 warning 不影响流水线；可关掉只留标题。
    opportunity_live_announcement_excerpts: bool = _bool(
        "OPPORTUNITY_LIVE_ANNOUNCEMENT_EXCERPTS", True
    )
    # 股票分析员关注清单（只读 JSON）：默认放在数据卷 /data 下（与 DOCUMENT_DIR=/data/documents
    # 同级），可用 OPPORTUNITY_WATCHLIST_FILE 覆盖；文件缺失或格式错只降级为空清单，不影响发信。
    opportunity_watchlist_file: Path = Path(
        os.getenv(
            "OPPORTUNITY_WATCHLIST_FILE",
            str(
                Path(os.getenv("DOCUMENT_DIR", "./data/documents")).parent
                / "opportunity_watchlist.json"
            ),
        )
    )
    price_poll_minutes: int = int(os.getenv("PRICE_POLL_MINUTES", "5"))
    notification_dispatch_seconds: int = int(os.getenv("NOTIFICATION_DISPATCH_SECONDS", "30"))
    # 自选股"明显低估"的线：现价低于目标价区间中值多少个百分点才算机会。
    # 20% 是拍出来的经验值，不是推导出来的，改这里就能调整。
    undervalued_threshold_pct: float = float(os.getenv("UNDERVALUED_THRESHOLD_PCT", "20"))
    multi_role_enabled: bool = _bool("MULTI_ROLE_ENABLED", True)

    # 应用内账号登录：本机自用默认关闭；公网部署时设 AUTH_ENABLED=true 并配置账号密码。
    # 兼容旧变量名 AUTH_OWNER_USERNAME / AUTH_OWNER_PASSWORD。
    auth_enabled: bool = _bool("AUTH_ENABLED", False)
    auth_username: str = os.getenv("AUTH_USERNAME") or os.getenv("AUTH_OWNER_USERNAME", "")
    auth_password: str = os.getenv("AUTH_PASSWORD") or os.getenv("AUTH_OWNER_PASSWORD", "")
    auth_session_days: int = int(os.getenv("AUTH_SESSION_DAYS", "30"))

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
        self.connections_file.parent.mkdir(parents=True, exist_ok=True)
        self.ifind_state_dir.mkdir(parents=True, exist_ok=True)
        real_sqlite = self._sqlite_parent(self.database_url)
        if real_sqlite is not None:
            real_sqlite.parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings
