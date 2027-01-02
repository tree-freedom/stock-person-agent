from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    declared_attr,
    mapped_column,
    relationship,
    sessionmaker,
    with_loader_criteria,
)
from sqlalchemy.sql import visitors

from stock_agent.config import get_settings


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class MissingUserScope(RuntimeError):
    """没有用户作用域就访问个人表：直接报错，不能退化成看全表。"""


class CrossUserWrite(RuntimeError):
    """试图把个人数据写到别的账号名下。"""


class UserOwned:
    """用户私有表混入：每张个人表都带 user_id，由统一作用域会话自动过滤与填充。"""

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return mapped_column(ForeignKey("auth_users.id"), nullable=False, index=True)


class Security(Base):
    __tablename__ = "securities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    symbol: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    industry: Mapped[str] = mapped_column(String(128), default="未知")
    sector_template: Mapped[str] = mapped_column(String(32), default="general")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    watchlist: Mapped[Watchlist | None] = relationship(back_populates="security")
    documents: Mapped[list[Document]] = relationship(back_populates="security")
    analyses: Mapped[list[Analysis]] = relationship(back_populates="security")


class SecurityUniverse(Base):
    """可检索标的池，每日从行情快照同步。

    和 Security 分开：Security 是「已纳入研究」的标的，这里只是「全市场可搜索的代码表」。
    搜索与存在校验都走这张表，避免把几千只票混进业务表。
    """

    __tablename__ = "security_universe"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    symbol: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    pinyin: Mapped[str] = mapped_column(String(64), default="", index=True)
    industry: Mapped[str] = mapped_column(String(128), default="未知")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SecurityRegistrationRequest(Base):
    """标的补登记待批准记录：助手可以提议，只有主人在页面确认后才写标的表。

    没有迁移框架：新表由 create_all 自动建，不改旧表。表不按账号隔离（全局），
    但提出人、批准 / 拒绝人、撤销人分别记账号名；提案与批准 / 拒绝 / 撤销接口只给主人。
    """

    __tablename__ = "security_registration_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), default="A", index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    symbol: Mapped[str] = mapped_column(String(24), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # 推测类型 / 板块：目前只支持 REIT
    proposed_industry: Mapped[str] = mapped_column(String(32), default="REIT")
    # 提出人：账号用户名与账号 id
    requester: Mapped[str] = mapped_column(String(64), default="")
    requester_user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # 会话消息：哪段对话、哪条用户消息触发的提议
    conversation_id: Mapped[int | None] = mapped_column(Integer, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    # pending / approved / rejected / expired / revoked
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    # 批准或拒绝人、决定时间
    decided_by: Mapped[str] = mapped_column(String(64), default="")
    decided_by_user_id: Mapped[int | None] = mapped_column(Integer)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 撤销人与撤销时间（批准记录被撤销时另记，不覆盖批准人）
    revoked_by: Mapped[str] = mapped_column(String(64), default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    security_id: Mapped[int | None] = mapped_column(Integer, index=True)


class Watchlist(UserOwned, Base):
    __tablename__ = "watchlist"
    __table_args__ = (
        UniqueConstraint("user_id", "security_id", name="uq_watchlist_user_security"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"))
    thesis_note: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    security: Mapped[Security] = relationship(back_populates="watchlist")


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    doc_type: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(500))
    published_at: Mapped[str] = mapped_column(String(32), index=True)
    source_name: Mapped[str] = mapped_column(String(64))
    source_url: Mapped[str] = mapped_column(Text, unique=True)
    local_path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    text_content: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    security: Mapped[Security] = relationship(back_populates="documents")


class Analysis(UserOwned, Base):
    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"))
    analysis_type: Mapped[str] = mapped_column(String(32), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    model: Mapped[str] = mapped_column(String(128))
    data_as_of: Mapped[str] = mapped_column(String(32))
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    security: Mapped[Security] = relationship(back_populates="analyses")


class Alert(UserOwned, Base):
    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uq_alert_user_fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    level: Mapped[str] = mapped_column(String(16), index=True)
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AlertAck(UserOwned, Base):
    """告警"已处理"标记：有行就代表用户看过了。

    为什么不给 alerts 加一个布尔列：已有库是 create_all 建出来的，没有迁移框架，
    给老表加列要手写 ALTER；单独一张小表 create_all 会自动补上。
    删掉这行等于撤销，所以用"有行/无行"表达布尔。
    """

    __tablename__ = "alert_acks"

    alert_id: Mapped[int] = mapped_column(
        ForeignKey("alerts.id", ondelete="CASCADE"), primary_key=True
    )
    handled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# 判断点提醒也存在 alerts 表里：document_id 为空，靠指纹前缀跟估值信号区分。
CHECKPOINT_ALERT_PREFIX = "checkpoint:"
# 研究复核提醒（批 5）：到期的要盯的事 / 到了下次复核日，同样存 alerts 表。
RESEARCH_ALERT_PREFIX = "research:"
RESEARCH_WATCH_ALERT_PREFIX = "research:watch:"
RESEARCH_REVIEW_ALERT_PREFIX = "research:review:"


class PriceTrigger(UserOwned, Base):
    __tablename__ = "price_triggers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    direction: Mapped[str] = mapped_column(String(16), default="at_or_below", index=True)
    target_price: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(32), default="manual")
    base_price: Mapped[float | None] = mapped_column(Float)
    distance_pct: Mapped[float | None] = mapped_column(Float)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    security: Mapped[Security] = relationship()


class TriggerEvent(UserOwned, Base):
    __tablename__ = "trigger_events"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "trigger_id", "fingerprint", name="uq_trigger_event"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trigger_id: Mapped[int] = mapped_column(ForeignKey("price_triggers.id"), index=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    observed_price: Mapped[float] = mapped_column(Float)
    target_price: Mapped[float] = mapped_column(Float)
    direction: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    trigger: Mapped[PriceTrigger] = relationship()
    security: Mapped[Security] = relationship()


class TriggerEventAck(UserOwned, Base):
    """到价事件"已处理"标记：有行就代表用户看过了。

    跟 AlertAck 同一个做法：老表不加列（没有迁移框架），新开一张小表由
    create_all 自动建出来；删掉这行等于撤销。今天页只看到还没处理过的到价事件。
    """

    __tablename__ = "trigger_event_acks"

    event_id: Mapped[int] = mapped_column(
        ForeignKey("trigger_events.id", ondelete="CASCADE"), primary_key=True
    )
    handled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Checkpoint(UserOwned, Base):
    """一条待验证的判断，是研报和监控之间的桥。

    研报里写了"什么信号证明我错了"，但那些话原本只是文本，写完就躺在库里。
    这张表把它们变成有状态、有到期日的对象：到价自动判、到期自动过期、
    来了重要公告就标成"待复核"，用户逐条勾"成立/推翻/作废"。
    """

    __tablename__ = "checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "analysis_id", "kind", "text", name="uq_checkpoint_source"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    source_scenario: Mapped[str] = mapped_column(String(16), default="")
    text: Mapped[str] = mapped_column(Text)
    detail: Mapped[str] = mapped_column(Text, default="")
    check_type: Mapped[str] = mapped_column(String(16), default="manual")
    check_op: Mapped[str] = mapped_column(String(8), default="")
    check_value: Mapped[float | None] = mapped_column(Float)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    evidence_analysis_id: Mapped[int | None] = mapped_column(Integer)
    evidence_note: Mapped[str] = mapped_column(Text, default="")
    resolve_note: Mapped[str] = mapped_column(Text, default="")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class CheckpointJudgment(UserOwned, Base):
    """一条判断项的一次 AI 核对记录：针对哪批材料、判了什么。

    为什么单独一张表：已有库是 create_all 建的、没有迁移框架，给 checkpoints
    加列要手写 ALTER；新表 create_all 就能补上，历史库不用动。

    作用是"同一批材料只问一次"：证据指纹没变就不再送模型，材料变了才重判。
    """

    __tablename__ = "checkpoint_judgments"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "checkpoint_id", "evidence_key",
            name="uq_checkpoint_judgment",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checkpoint_id: Mapped[int] = mapped_column(ForeignKey("checkpoints.id"), index=True)
    evidence_key: Mapped[str] = mapped_column(String(32), index=True)
    verdict: Mapped[str] = mapped_column(String(16), default="insufficient")
    reason: Mapped[str] = mapped_column(Text, default="")
    basis_json: Mapped[str] = mapped_column(Text, default="[]")
    judged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScanCandidate(Base):
    __tablename__ = "scan_candidates"
    __table_args__ = (
        UniqueConstraint("scan_date", "symbol", name="uq_scan_candidate_date_symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_date: Mapped[str] = mapped_column(String(10), index=True)
    market: Mapped[str] = mapped_column(String(8))
    code: Mapped[str] = mapped_column(String(16))
    symbol: Mapped[str] = mapped_column(String(24), index=True)
    name: Mapped[str] = mapped_column(String(128))
    rank: Mapped[int | None] = mapped_column(Integer)
    score: Mapped[float] = mapped_column(Float)
    reasons_json: Mapped[str] = mapped_column(Text, default="[]")
    snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="shortlisted", index=True)
    security_id: Mapped[int | None] = mapped_column(ForeignKey("securities.id"))
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JobRun(Base):
    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_name: Mapped[str] = mapped_column(String(64), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="running")
    detail: Mapped[str] = mapped_column(Text, default="")


class ActivityFeedback(UserOwned, Base):
    """智能体活动页的表态：这一轮活动是否符合预期。

    一条活动（job_runs.id）至多一条反馈，重复提交覆盖、不删行；
    新表由 create_all 自动建，不改旧表。
    """

    __tablename__ = "activity_feedback"
    __table_args__ = (
        UniqueConstraint("user_id", "run_id", name="uq_activity_feedback_user_run"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("job_runs.id"), index=True)
    verdict: Mapped[str] = mapped_column(String(8), default="fit")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AgentTask(UserOwned, Base):
    """智能体给自己安排的一件事（任务账本）。

    常驻内核每次醒来可以往这里排任务（deep_research / industry_scan），
    到点由执行器执行并把结果写回 result；新表由 create_all 自动建，不改旧表。
    """

    __tablename__ = "agent_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str] = mapped_column(String(16), default="agent")
    source: Mapped[str] = mapped_column(String(32), default="agent")
    fingerprint: Mapped[str] = mapped_column(String(128), default="")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[str] = mapped_column(Text, default="")
    run_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AgentTaskTrigger(UserOwned, Base):
    """确定性触发路由台账：一条事件一行，fingerprint 唯一防重。

    事件命中规则后由 task_router 直接建任务；这里记下事件身份（指纹）、
    来源引用和结果（created / duplicate / cooldown / invalid）。
    """

    __tablename__ = "agent_task_triggers"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "fingerprint", name="uq_agent_task_trigger_user_fingerprint"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule: Mapped[str] = mapped_column(String(32), index=True)
    event_ref: Mapped[str] = mapped_column(String(64), default="")
    fingerprint: Mapped[str] = mapped_column(String(128))
    target: Mapped[str] = mapped_column(String(64), default="")
    outcome: Mapped[str] = mapped_column(String(16), index=True, default="created")
    task_id: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResearchStatus(UserOwned, Base):
    """单只股票的当前研究进度，一只一行，新一轮直接覆盖。

    为什么不写进 job_runs.detail：那张表的 detail 是"最终结果/失败原因"，
    运行中往里写进度会把两种语义混在一起；而且给老表加列要手写 ALTER TABLE，
    这个项目没有迁移框架。新表 create_all 就能建出来，历史库不用动。

    这是状态指示器，不是审计日志——历史版本的审计还在 job_runs 和 analyses 里。
    """

    __tablename__ = "research_status"
    __table_args__ = (
        UniqueConstraint("user_id", "security_id", name="uq_research_status_user_security"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    step: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=1)
    stage: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResearchCancel(UserOwned, Base):
    """研究停止请求：有行就代表用户点了暂停。

    为什么不给 research_status 加一个布尔列：已有库是 create_all 建出来的，
    给老表加列要手写 ALTER；单独一张小表 create_all 会自动补上。任务在每个
    检查点读这行，读到就抛 ResearchCancelled 退出；新一轮 start() 先删掉它。
    """

    __tablename__ = "research_cancel"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("auth_users.id"), primary_key=True, index=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id"), primary_key=True
    )
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppSetting(Base):
    """运行时可改的配置，键值对。

    为什么不直接用环境变量：改 env 要重启容器，而"换个研究模型"这种事
    改完就该对下一个任务生效。库里读一次的成本可以忽略，也不用引入迁移框架。
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class MemoryDocument(UserOwned, Base):
    """设置页「记忆」：一份可点击编辑的文档，只留一行（id=1）。

    没有迁移框架：新表由 create_all 自动建。用户没保存过时读取按现有记忆
    拼出的初始文字，保存一次之后以这一行为准。
    """

    __tablename__ = "memory_documents"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_memory_document_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class MemoryRevision(UserOwned, Base):
    """记忆文档的历史版本：每次自动整理 / 手动编辑 / 助理记入 / 恢复都留一份。

    只增不删（手动连续输入在窗口内合并成一条），回滚只是复制旧内容成新版本，
    旧版本本身一直留着。新表由 create_all 自动建。
    """

    __tablename__ = "memory_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[str] = mapped_column(Text, default="")
    # 这次改了什么：自动整理是模型写的一句话，其他来源给默认说明
    summary: Mapped[str] = mapped_column(String(200), default="")
    # prefill=旧记忆预填 / manual=手动编辑 / auto=自动整理 / assistant=助理记入 / restore=恢复
    source: Mapped[str] = mapped_column(String(16), default="manual")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class AgentPlan(UserOwned, Base):
    """智能体按记忆维护的当前计划：每只重点标的至多一条生效计划。

    计划是观察 / 研究 / 待确认的下一步，不是订单；模型整批重写，旧计划不删，
    只把状态改成 done / dropped。新表由 create_all 自动建。
    """

    __tablename__ = "agent_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id"), index=True
    )
    title: Mapped[str] = mapped_column(String(200), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AgentBlocker(UserOwned, Base):
    """计划推进的阻碍：授权 / 操作意见 / 待补充，出现在今天页待办里。

    source=system 的授权与数据检查由系统确定性生成，指纹固定；
    source=agent 的操作意见由模型在更新计划时给出，需要用户确认，不自动下单。
    """

    __tablename__ = "agent_blockers"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uq_blocker_user_fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_plans.id"), index=True
    )
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id"), index=True
    )
    kind: Mapped[str] = mapped_column(String(24), default="info", index=True)
    source: Mapped[str] = mapped_column(String(16), default="agent")
    title: Mapped[str] = mapped_column(String(300), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    action_hint: Mapped[str] = mapped_column(String(300), default="")
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TodayItem(UserOwned, Base):
    """今日推荐信息流的一条：模型从候选池里挑出来并写「为什么推给你」。"""

    __tablename__ = "today_items"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "date", "fingerprint", name="uq_today_item_date_fp"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[str] = mapped_column(String(10), index=True)
    fingerprint: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="other", index=True)
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id"), index=True
    )
    ref_type: Mapped[str] = mapped_column(String(24), default="")
    ref_id: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300), default="")
    why: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[int] = mapped_column(Integer, default=3)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TodoFeedback(UserOwned, Base):
    """待办页面里的每次表态：知道了 / 不用了，带可选原因和一句原话。

    为什么单独一张表：today_items.status 只是当前状态（重新生成、次日都会变），
    这里留历史日志；同一件事重复表态就多一条，撤销把 active 置 False，不删行。
    新表由 create_all 自动建，历史库不用迁移。
    """

    __tablename__ = "todo_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # today_item / blocker / alert / trigger_event
    target_type: Mapped[str] = mapped_column(String(24), index=True)
    target_id: Mapped[int] = mapped_column(Integer, index=True)
    # opportunity / plan / blocker / valuation / checkpoint / trigger / notice / operation / info
    target_kind: Mapped[str] = mapped_column(String(24), default="")
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id"), index=True
    )
    market: Mapped[str] = mapped_column(String(8), default="")
    code: Mapped[str] = mapped_column(String(16), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    # handled = 知道了 / 已处理；dismissed = 不用了 / 拒绝
    action: Mapped[str] = mapped_column(String(16), default="handled", index=True)
    reason: Mapped[str] = mapped_column(String(24), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    # 从哪一页表的态：目前都是 todo
    source: Mapped[str] = mapped_column(String(24), default="todo", index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    # 带原因或原话时，关联写进 preference_notes 的那一条
    note_id: Mapped[int | None] = mapped_column(ForeignKey("preference_notes.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class DataSourceCheck(Base):
    """每次数据源体检的一行结果。只留最近 7 天，用于看延迟趋势和定位哪天开始坏。"""

    __tablename__ = "data_source_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    label: Mapped[str] = mapped_column(String(64), default="")
    group_name: Mapped[str] = mapped_column(String(32), default="")
    role: Mapped[str] = mapped_column(String(16), default="primary")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class HKFundamental(Base):
    """港股每只股票的最新核心指标（东财 datacenter 逐只取）。

    港股没有全市场财报表，只能逐只拉。两千多只第一次要几分钟，所以落库做增量：
    已经取过而且没过期的直接用，只补新上市的和过期的。
    """

    __tablename__ = "hk_fundamentals"
    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class HKSecurityMeta(Base):
    """港股代码的证券资料与公司资料（烟蒂股底座 B1）。

    与 hk_fundamentals 分开：那张表是筛选面板的指标缓存，这张表是策略归组/
    风险标记用的静态资料（类型、板块、上市日期、港股通、行业、审计师、主营、
    分组）。行业同时对齐 security_industries（market=HK，东财一级）。
    shares_issued 只是「当前快照」，东财历史指标的股本列是重复当前值，禁止拿来做
    历史摊薄计算。sector_group: financial / property_dev / construction /
    property_mgmt / other；sector_group_source: rule / manual。
    """

    __tablename__ = "hk_security_meta"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    security_type: Mapped[str] = mapped_column(String(32), default="")
    # 东财 BOARD 原值「创业板」统一成 GEM，其余保留原值
    board: Mapped[str] = mapped_column(String(16), default="")
    listing_date: Mapped[str] = mapped_column(String(10), default="")
    connect: Mapped[bool] = mapped_column(Boolean, default=False)
    industry_l1: Mapped[str] = mapped_column(String(64), default="")
    auditor: Mapped[str] = mapped_column(String(160), default="")
    main_business: Mapped[str] = mapped_column(Text, default="")
    fiscal_year_end: Mapped[str] = mapped_column(String(16), default="")
    sector_group: Mapped[str] = mapped_column(String(24), default="other")
    sector_group_source: Mapped[str] = mapped_column(String(16), default="rule")
    shares_issued: Mapped[float | None] = mapped_column(Float)
    shares_asof: Mapped[str] = mapped_column(String(10), default="")
    data_flags: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class HKBalanceSnapshot(Base):
    """港股资产负债表快照（只存最新一期 + 最近年报）。

    东财港股报表的金额：人民币报表保留 CNY，其他币种已折算为港元（见 B1c 核对）。
    这里只有 CNY 报表按 fx_rate（HKD per CNY）换算，其余乘 1.0，统一以港元列示，
    amount_currency 恒为 HKD。payload 保留原始科目金额（原币种）以便重算与对账。

    派生口径与研究文档第 4 节一致：
    - NCAV = 流动资产(004002999) − 总负债(004025999)
    - 广义流动资产 = 现金等价物 + 短期存款 + 短期投资 + 流动公允价值金融资产
      + 流动交易性金融资产 + 其他流动金融资产（不含受限现金）
    - 狭义净现金 = 现金等价物 − 债务类合计；广义净现金 = 广义流动资产 − 债务类合计
    - adj_ncav = 广义流动资产 + 0.7 × (应收 + 0.5 × 合同资产)
      + 0.5 × 存货 + 0.3 × 发展中物业 − 总负债
    """

    __tablename__ = "hk_balance_snapshots"
    __table_args__ = ({"sqlite_with_rowid": False},)

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    report_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    report_type: Mapped[str] = mapped_column(String(32), default="")
    statement_currency: Mapped[str] = mapped_column(String(8), default="")
    # exact / prior / fallback / none
    currency_source: Mapped[str] = mapped_column(String(12), default="")
    fx_rate: Mapped[float | None] = mapped_column(Float)
    fx_date: Mapped[str] = mapped_column(String(10), default="")
    amount_currency: Mapped[str] = mapped_column(String(8), default="HKD")

    total_assets: Mapped[float | None] = mapped_column(Float)
    total_liabilities: Mapped[float | None] = mapped_column(Float)
    current_assets: Mapped[float | None] = mapped_column(Float)
    current_liabilities: Mapped[float | None] = mapped_column(Float)
    cash_eq: Mapped[float | None] = mapped_column(Float)
    st_deposits: Mapped[float | None] = mapped_column(Float)
    restricted_cash: Mapped[float | None] = mapped_column(Float)
    st_investments: Mapped[float | None] = mapped_column(Float)
    fv_fin_current: Mapped[float | None] = mapped_column(Float)
    trading_fin_current: Mapped[float | None] = mapped_column(Float)
    other_fin_current: Mapped[float | None] = mapped_column(Float)
    inventory: Mapped[float | None] = mapped_column(Float)
    dev_properties: Mapped[float | None] = mapped_column(Float)
    receivables: Mapped[float | None] = mapped_column(Float)
    prepayments: Mapped[float | None] = mapped_column(Float)
    related_party_receivables: Mapped[float | None] = mapped_column(Float)
    contract_assets: Mapped[float | None] = mapped_column(Float)
    equity: Mapped[float | None] = mapped_column(Float)
    minority_interest: Mapped[float | None] = mapped_column(Float)
    total_debt_like: Mapped[float | None] = mapped_column(Float)
    has_deposits: Mapped[bool] = mapped_column(Boolean, default=False)

    ncav: Mapped[float | None] = mapped_column(Float)
    net_cash_strict: Mapped[float | None] = mapped_column(Float)
    broad_liquid: Mapped[float] = mapped_column(Float, default=0.0)
    net_cash_broad: Mapped[float | None] = mapped_column(Float)
    adj_ncav: Mapped[float | None] = mapped_column(Float)
    cash_to_ca: Mapped[float | None] = mapped_column(Float)
    broad_liquid_to_ca: Mapped[float | None] = mapped_column(Float)
    receivables_to_ca: Mapped[float | None] = mapped_column(Float)
    inventory_property_to_ca: Mapped[float | None] = mapped_column(Float)
    related_party_to_ca: Mapped[float | None] = mapped_column(Float)

    payload: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class HKMarketSnapshot(Base):
    """港股每日行情 + 市值 + 流动性 + 自算 PB 快照（烟蒂股底座 B1）。

    主键 (code, trade_date)，保留最近 60 个交易日。市值统一用东财主要指标的
    TOTAL_MARKET_CAP（market_cap_f10），并用 价格×已发行股本 做校验：
    cap_ratio 在 0.9–1.1 为 ok，否则 fail，缺价/股本/市值为 missing。
    pb_self = market_cap_f10 / equity（equity<=0 或缺失留空）；pb_f10 是东财
    PB_TTM（非人民币报表会低估，只留作对照）。mc_to_ncav 只在两者都 > 0 时算。

    adt20 是 20 日均成交额：本地快照满 20 个交易日就用本地 amount 均值；
    不满（冷启动）则单独用腾讯前复权日线 close×volume 算，不混算；
    两边都没有就留空。
    """

    __tablename__ = "hk_market_snapshots"
    __table_args__ = ({"sqlite_with_rowid": False},)

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    trade_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    price: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)
    amount: Mapped[float | None] = mapped_column(Float)
    market_cap_f10: Mapped[float | None] = mapped_column(Float)
    issued_shares: Mapped[float | None] = mapped_column(Float)
    cap_ratio: Mapped[float | None] = mapped_column(Float)
    market_cap_check: Mapped[str] = mapped_column(String(12), default="")
    pb_self: Mapped[float | None] = mapped_column(Float)
    pb_f10: Mapped[float | None] = mapped_column(Float)
    mc_to_ncav: Mapped[float | None] = mapped_column(Float)
    adt20: Mapped[float | None] = mapped_column(Float)
    adt20_days: Mapped[int] = mapped_column(Integer, default=0)
    adt20_as_of: Mapped[str] = mapped_column(String(10), default="")
    adt20_source: Mapped[str] = mapped_column(String(12), default="")
    report_date_used: Mapped[str] = mapped_column(String(10), default="")
    stale_days: Mapped[int | None] = mapped_column(Integer)
    is_fresh: Mapped[bool | None] = mapped_column(Boolean)
    quality_flags: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ScreenPreset(UserOwned, Base):
    """保存下来的一套筛选条件：条件、全部满足/任一满足、排序字段和升降序。

    单独一张表：已有库是 create_all 建出来的，新表会自动补上，不用手写迁移。
    """

    __tablename__ = "screen_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ValuationSample(Base):
    """估值历史样本：每周一个交易日的 PE / PB。

    为什么不存三年日频：三年全市场日频是四百多万行，库会涨到几百 MB，
    备份也跟着涨。周频三年约 156 个点，算百分位够用。
    港股这一列原本是「港元收盘价 ÷ 东财 EPS_TTM」自算的，2026-12 起换成
    百度股市通口径，改存 valuation_daily（日频）。这张表里的港股行属于旧口径，
    留在库里可查，已经不参与分位计算 —— 见 valuation._recompute 的按市场分流。

    无行主键 + WITHOUT ROWID：主键就是聚簇索引，行挨着存，省一大截空间。
    """

    __tablename__ = "valuation_samples"
    __table_args__ = ({"sqlite_with_rowid": False},)

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    date: Mapped[str] = mapped_column(String(10), primary_key=True)
    pe: Mapped[float | None] = mapped_column(Float)
    pb: Mapped[float | None] = mapped_column(Float)


class ValuationDaily(Base):
    """iFinD 的日频 PE / PB，只给「买过的票」用。

    为什么不并进 valuation_samples：那一张是周频，且港股的 PE/PB 是拿
    收盘价 ÷ 当期 EPS_TTM / BPS 自己算的；iFinD 是它自己的口径，同一天
    能差 10–20%（00696 在 2026-07-06：本地 pe=10.31/pb=1.01，iFinD pe=9.26/pb=0.84）。
    两套口径混在同一只票的序列里，分位数就是拼出来的数。

    要换口径可以，但得整只票整段换 —— 写入方按「先删这只票再整段插」来做，
    所以这里不需要 source 列来区分是不是混着的。

    无行主键 + WITHOUT ROWID：与 valuation_samples 同理，主键就是聚簇索引。
    """

    __tablename__ = "valuation_daily"
    __table_args__ = ({"sqlite_with_rowid": False},)

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    date: Mapped[str] = mapped_column(String(10), primary_key=True)
    pe: Mapped[float | None] = mapped_column(Float)
    pb: Mapped[float | None] = mapped_column(Float)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class ValuationPeriod(Base):
    """报告期基本面：算 ROE 趋势要的是同期对比，所以按报告期存。

    A 股只有加权 ROE（东财业绩报表）；港股有 EPS_TTM / BPS / ROE（东财 F10 多期表）。
    港股的 PE 现在直接取百度（它自己算好的单一口径），这两列只作为历史留档，
    不再参与 PE 计算。
    """

    __tablename__ = "valuation_periods"
    __table_args__ = ({"sqlite_with_rowid": False},)

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    report_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    eps_ttm: Mapped[float | None] = mapped_column(Float)
    bps: Mapped[float | None] = mapped_column(Float)
    roe: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ValuationMetric(Base):
    """算好的估值分位：PE/PB 三年分位 + ROE 三年趋势，面板直接读这张。

    只存结果不存算法：分位每天重算一遍，六千只票也就几秒，
    读的时候不用再解一遍历史样本。
    """

    __tablename__ = "valuation_metrics"
    __table_args__ = ({"sqlite_with_rowid": False},)

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    pe_now: Mapped[float | None] = mapped_column(Float)
    pb_now: Mapped[float | None] = mapped_column(Float)
    roe_now: Mapped[float | None] = mapped_column(Float)
    pe_percentile_3y: Mapped[float | None] = mapped_column(Float)
    pb_percentile_3y: Mapped[float | None] = mapped_column(Float)
    roe_trend_3y: Mapped[float | None] = mapped_column(Float)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[str] = mapped_column(String(10), default="")
    window_end: Mapped[str] = mapped_column(String(10), default="")
    as_of: Mapped[str] = mapped_column(String(10), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SecurityIndustry(Base):
    """每只股票的行业归属。

    A 股是申万、港股是东财一级，两套分类各管各的，所以 market 是主键的一部分。
    港股走东财公司资料的 BELONG_INDUSTRY（一级），一次 25 只、无限额，全市场
    113 个请求；iFinD 的恒生三级更细但 10 秒一次、200 次/天，只留给少数重点票。
    批量查回来落库，不至于每开一次赛道页面就调一次外部接口。

    level1 存 NULL 表示"查了但没有"（没有行业分类的 ETF、权证、双柜台）。
    不能拿"未知"这种字符串顶替：顶替了就分不出"没归类"和"归到未知类"。

    无行主键 + WITHOUT ROWID：主键就是聚簇索引，行挨着存。
    """

    __tablename__ = "security_industries"
    __table_args__ = ({"sqlite_with_rowid": False},)

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    level1: Mapped[str | None] = mapped_column(String(64))
    level2: Mapped[str | None] = mapped_column(String(64))
    level3: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class IndustryPlan(UserOwned, Base):
    """一条赛道计划：这个赛道的判断、关注点、状态和复盘结论。

    赛道 = 一个行业分类（A 股申万一级/二级，港股东财一级）。判断写在这里，
    后面深研、跟踪、复盘都挂在这条上，不用另开一套。

    level2 用空串而不是 NULL：唯一约束要真能生效，SQLite 里 NULL 互不相等，
    用 NULL 就能存出一堆重复的一级赛道。

    status 是研究进度，不是买卖建议：观察 / 深研中 / 已兑现 / 已否证。
    """

    __tablename__ = "industry_plans"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "market", "level1", "level2", name="uq_industry_plan"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    level1: Mapped[str] = mapped_column(String(64))
    level2: Mapped[str] = mapped_column(String(64), default="")
    thesis: Mapped[str] = mapped_column(Text, default="")
    focus: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="watch", index=True)
    review_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Claim(UserOwned, Base):
    """一条我的判断：可证伪的主张 + 支撑理由 + 失效条件 + 时间窗。

    研报是一次性产物，判断是长期资产。判断有自己的身份（范围+类型+位置），
    跨研报存在：同一身份只留一条，内容变了就更新并升版本。

    kind 是判断的类型（主张/假设/催化剂/否决），status 是研究进度
    （观察/验证中/已兑现/已否证/作废），两者都不表示买卖建议。
    """

    __tablename__ = "claims"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "scope_type", "scope_key", "kind", "slot",
            name="uq_claim_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(16), index=True)
    scope_key: Mapped[str] = mapped_column(String(160), index=True)
    security_id: Mapped[int | None] = mapped_column(ForeignKey("securities.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    slot: Mapped[str] = mapped_column(String(64), default="")
    statement: Mapped[str] = mapped_column(Text)
    basis: Mapped[str] = mapped_column(Text, default="")
    mechanism: Mapped[str] = mapped_column(String(32), default="")
    anchors: Mapped[str] = mapped_column(Text, default="")
    time_window: Mapped[str] = mapped_column(Text, default="")
    invalidations: Mapped[str] = mapped_column(Text, default="[]")
    milestones: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(16), default="watch", index=True)
    origin: Mapped[str] = mapped_column(String(16), default="model")
    source_analysis_id: Mapped[int | None] = mapped_column(ForeignKey("analyses.id"), index=True)
    # 关联的跟踪项：判断说"我信什么"，跟踪项管"什么时候核对、核对结果如何"
    checkpoint_id: Mapped[int | None] = mapped_column(Integer, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    # 判断改过什么要留痕：内容变了就升版本，旧版本存进 history，
    # 否则"我当初为什么这么判断"随更新一起没了。
    history: Mapped[str] = mapped_column(Text, default="[]")
    # created_at 不能带 onupdate：一更新就被刷成现在，判断存在多久就看不出来了
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Criterion(UserOwned, Base):
    """我的口径里的一条标签：一句人话 + 背后挂的指标和阈值。

    标签按维度组织（安全边际 / 兜底回报 / 现金流 / 估值回归），
    我看得懂"命中了什么"，也能随时改阈值或关掉一条。
    """

    __tablename__ = "criteria"
    __table_args__ = (
        UniqueConstraint("user_id", "tag_key", name="uq_criterion_tag_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tag_key: Mapped[str] = mapped_column(String(40))
    dimension: Mapped[str] = mapped_column(String(24))
    label: Mapped[str] = mapped_column(String(64))
    metric: Mapped[str] = mapped_column(String(40))
    op: Mapped[str] = mapped_column(String(8))
    value: Mapped[float] = mapped_column(Float)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SentinelCandidate(UserOwned, Base):
    """哨兵每天按我的口径排出来的候选。

    和 scan_candidates（机会池那套「低估值 + 超跌」规则）分开存：
    那套不是我的风格，混在一张表里机会池页面会显示成两套标准。
    """

    __tablename__ = "sentinel_candidates"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "scan_date", "market", "code",
            name="uq_sentinel_date_market_code"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_date: Mapped[str] = mapped_column(String(10), index=True)
    market: Mapped[str] = mapped_column(String(8))
    code: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(128), default="")
    industry: Mapped[str] = mapped_column(String(128), default="")
    rank: Mapped[int] = mapped_column(Integer, default=0)
    score: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    hits_json: Mapped[str] = mapped_column(Text, default="[]")
    snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DailyScreenHit(UserOwned, Base):
    """每天 18:15 规则筛（L1，0 模型）的命中结果。

    和「红利筛选每日自动跑」「机会邮件 L1」共用这一张表：同一天、同一规则、
    同一市场、同一只票一行，关键数值进 snapshot_json，缺失项按缺数据保留（不补 0）。
    """

    __tablename__ = "daily_screen_hits"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "scan_date", "rule", "market", "code",
            name="uq_daily_screen_date_rule_market_code",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_date: Mapped[str] = mapped_column(String(10), index=True)
    # dividend / dividend_buyback / undervalued / low_valuation / hk_cigar
    rule: Mapped[str] = mapped_column(String(32), index=True)
    market: Mapped[str] = mapped_column(String(8))
    code: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(128), default="")
    industry: Mapped[str] = mapped_column(String(128), default="")
    rank: Mapped[int] = mapped_column(Integer, default=0)
    snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    # 落表时已确定的标注（金融 / 命中预置 / 自算 PB 等）；「已在自选 / 已持仓」读取时实时算
    notes_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RangeUsage(UserOwned, Base):
    """按天按层的模型用量账本（第 3 批底座，个人表）。

    同账号同一天同一层一行，累计调用次数、token（输入 / 输出 / 合计）与
    Agent 燃料值（fuel_units）；层为 L1 / L2 / L3 / L4 / valuation，供第 4 批
    模型流水线写入与每日 Agent 燃料值预算闸门查询。新表由 create_all 自动建。
    """

    __tablename__ = "range_usage"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "usage_date", "layer", name="uq_range_usage_user_date_layer"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    usage_date: Mapped[str] = mapped_column(String(10), index=True)
    layer: Mapped[str] = mapped_column(String(16), index=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # 本次消耗的 Agent 燃料值（预算闸门单位，不是 token；官方未给公开换算前由调用方显式写）
    fuel_units: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class OpportunityModelCache(UserOwned, Base):
    """机会邮件模型流水线缓存（第 4 批）：按输入哈希复用模型结果，与 30 天去重分开。

    缓存键 = SHA-256(层 / 模型 / prompt 版本 / 系统提示 / 用户输入)；
    输入（事实摘要 + 公告摘录）或模型 / prompt 变化、过期后失效；成功默认 7 天、
    失败 / 解析失败默认 6 小时（可配）；按账号隔离，命中不重复调模型、不写用量。
    """

    __tablename__ = "opportunity_model_cache"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "cache_key", name="uq_opportunity_model_cache_user_key"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cache_key: Mapped[str] = mapped_column(String(64), index=True)
    layer: Mapped[str] = mapped_column(String(16), index=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")
    # ok / invalid（解析或校验失败）/ failed（调用失败或超时）
    status: Mapped[str] = mapped_column(String(16), default="ok")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    error: Mapped[str] = mapped_column(Text, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    fuel_units: Mapped[int] = mapped_column(Integer, default=0)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class OpportunityMailItem(UserOwned, Base):
    """机会邮件已发送条目：30 天同一只股票同一规则只发一次的去重依据。"""

    __tablename__ = "opportunity_mail_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    rule: Mapped[str] = mapped_column(String(32), index=True)
    scan_date: Mapped[str] = mapped_column(String(10), default="")
    email_subject: Mapped[str] = mapped_column(String(300), default="")
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OpportunityWatchEvent(UserOwned, Base):
    """关注股票更新事件与基线（每天 08:00/17:00 机会邮件第二板块）。

    同一账号同一标的同一事件键（如 rule:dividend / announcement / range:<hash> /
    valuation_move / price_move / pool_added / baseline）一行；event_type=baseline 的行
    存上次检查的价格 / 估值分位 / 最新公告 id 快照，用于识别「新变化」且首次建池不群发。
    已发送事件写 status=notified 与 notified_at，作为 7 天冷却 / 同股同规则 30 天去重依据；
    按 user_id 隔离，重启不丢。
    """

    __tablename__ = "opportunity_watch_events"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "market",
            "code",
            "event_key",
            name="uq_opportunity_watch_user_market_code_event",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # baseline / rule:<rule> / range:<hash> / range:default / announcement /
    # valuation_move / price_move / pool_added
    event_key: Mapped[str] = mapped_column(String(64), index=True)
    # baseline / rule_hit / watch_range / announcement / valuation_move /
    # price_move / pool_added
    event_type: Mapped[str] = mapped_column(String(24), index=True)
    # baseline / notified
    status: Mapped[str] = mapped_column(String(16), default="notified", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_subject: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class OpportunityMailRun(UserOwned, Base):
    """机会邮件（每天 08:00/17:00）检查的运行 / 降级留痕：页面状态展示与排查用。"""

    __tablename__ = "opportunity_mail_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ran_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    # disabled / degraded_budget_unconfigured / degraded_budget_exceeded /
    # awaiting_pipeline / no_opportunity / degraded_pipeline_failed /
    # sent / failed / test_sent / test_failed
    status: Mapped[str] = mapped_column(String(32), default="", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    candidate_count: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_dedup: Mapped[int] = mapped_column(Integer, default=0)
    skipped_dismissed: Mapped[int] = mapped_column(Integer, default=0)
    # 单位：Agent 燃料值（不是 token）；budget_day 为应用时区 YYYY-MM-DD
    fuel_budget: Mapped[int] = mapped_column(Integer, default=0)
    fuel_used: Mapped[int] = mapped_column(Integer, default=0)
    budget_day: Mapped[str] = mapped_column(String(10), default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CandidateBrief(UserOwned, Base):
    """推荐卡上那一句话：这只票为什么在名单里、接下来该盯哪个数字。

    为什么单开一张表：候选是扫描结果，每天重写一遍；一句话是模型产出，
    七天内复用同一句。两个东西寿命不同，混在一张表里会被扫描顺手删掉。
    一只票一行：同一只票再被推到时覆盖，不堆历史，省得模型每天重写同一只票。
    """

    __tablename__ = "candidate_briefs"
    __table_args__ = (
        UniqueConstraint("user_id", "market", "code", name="uq_brief_market_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # 卡片上那一句：不超过 60 字
    sentence: Mapped[str] = mapped_column(Text, default="")
    # 它凭什么这么说：用了我的哪条口径、哪笔买入、哪次否决
    basis: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 核心语句写库不会触发 onupdate，这里显式写（valuation_periods 踩过同一个坑）
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SentinelFeedback(UserOwned, Base):
    """我对哨兵候选的表态：深研，或者不感兴趣 + 一个理由。

    这是闭环里「学」那一环的输入：被否的票和行业在窗口期内不再推，
    同类理由攒够次数会在设置页给一条改口径的建议——只建议，不替我改。
    """

    __tablename__ = "sentinel_feedback"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "market", "code", name="uq_feedback_market_code"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    industry: Mapped[str] = mapped_column(String(128), default="")
    # dismiss = 不感兴趣，research = 我去深研了
    action: Mapped[str] = mapped_column(String(16), default="dismiss", index=True)
    reason: Mapped[str] = mapped_column(String(24), default="")
    price: Mapped[float | None] = mapped_column(Float)
    scan_date: Mapped[str] = mapped_column(String(10), default="")
    # 窗口从最近一次表态算起：同一只票再否一次，30 天重新数
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PreferenceNote(UserOwned, Base):
    """我纠正过的一次表态：说的原话、针对哪只票、当时那票长什么样。

    为什么单独一张表：sentinel_feedback 是「当前状态」（同一只票再表态就覆盖，
    拿来做 30 天屏蔽），这里是「历史日志」（每次都留一条）。两者语义不同，
    混在一张表里就分不清「这只票现在被我否着」和「我改过几次口」。

    append-only 是故意的：改一次留一条，周复盘时能看出我是怎么一步步改口的。
    停用不是删行——留着，只是不再采用。
    """

    __tablename__ = "preference_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), default="", index=True)
    code: Mapped[str] = mapped_column(String(16), default="", index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    industry: Mapped[str] = mapped_column(String(128), default="")
    # 为什么不对：和候选卡上的理由同一套（sector/small/seen/unclear）
    reason: Mapped[str] = mapped_column(String(24), default="")
    # 我自己写的那句话。只记事实和判断，不写买卖建议
    text: Mapped[str] = mapped_column(Text, default="")
    # 当时那票的特征快照：记下来才知道我否的是「一只什么样的票」
    snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    # candidate = 候选卡上说的；signal = 信号条上说的
    source: Mapped[str] = mapped_column(String(32), default="candidate", index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SentinelEcho(UserOwned, Base):
    """上一次推的票、和我否掉的票，现在怎样了。

    扫描时顺手算好落库：现价直接从全市场面板里取，不额外发请求。
    没有这一张，闭环只是系统自我感觉良好——我没法知道它给的东西后来对不对。
    """

    __tablename__ = "sentinel_echo"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "scan_date", "market", "code",
            name="uq_echo_date_market_code",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_date: Mapped[str] = mapped_column(String(10), index=True)
    market: Mapped[str] = mapped_column(String(8))
    code: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(128), default="")
    industry: Mapped[str] = mapped_column(String(128), default="")
    # pushed = 上次推的，dismissed = 我否掉的
    kind: Mapped[str] = mapped_column(String(16), default="pushed", index=True)
    entry_price: Mapped[float | None] = mapped_column(Float)
    entry_date: Mapped[str] = mapped_column(String(10), default="")
    last_price: Mapped[float | None] = mapped_column(Float)
    change_pct: Mapped[float | None] = mapped_column(Float)
    researched: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(String(24), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# 账户：real 实盘（默认），sim 训练场模拟。共用 trades 表，靠这一列分开
ACCOUNT_REAL = "real"
ACCOUNT_SIM = "sim"


class Trade(UserOwned, Base):
    """我的交易事实：什么时候、哪只、什么方向、多少、什么价、我的一个理由。

    这一张是「越来越懂我」的原料：买过什么、当时在什么估值位置、拿了多久、
    什么情况下卖的——系统第一次能看见这些，而不只是看见我否掉了哪几只。

    只记事实。模型不给我买卖建议，这里也不给它写建议的地方。
    """

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # buy/add 买与加仓；sell/reduce 卖与减仓；hold 只记着没动；
    # dividend 分红；subscribe 申购；split 送转；other 认不出来的原样留着
    side: Mapped[str] = mapped_column(String(16), index=True)
    trade_date: Mapped[str] = mapped_column(String(10), index=True)
    price: Mapped[float | None] = mapped_column(Float)
    shares: Mapped[float | None] = mapped_column(Float)
    amount: Mapped[float | None] = mapped_column(Float)
    # 手续费：单独记一笔，不计入成交金额和成本（成本仍按 价格×股数）
    fee: Mapped[float | None] = mapped_column(Float)
    # 我的一个理由：事实，不是「看好看空」
    reason: Mapped[str] = mapped_column(Text, default="")
    # 券商流水里原来的方向文字：认不出来的时候，我还能看出它本来是什么
    raw_side: Mapped[str] = mapped_column(String(32), default="")
    # manual 是我手动记的；csv:<文件指纹> 是券商流水导进来的
    source: Mapped[str] = mapped_column(String(64), default="manual")
    # 行指纹：同一行重复导入不会变成两笔
    fingerprint: Mapped[str] = mapped_column(String(64), index=True, default="")
    # 归属账户：real 实盘 / sim 训练场模拟；老数据默认 real
    account: Mapped[str] = mapped_column(String(8), default=ACCOUNT_REAL)
    # 训练场：理由标签（固定 14 选 1）/ 计划持有 / 失效条件 / 保存时的快照
    reason_tag: Mapped[str] = mapped_column(String(32), default="")
    horizon: Mapped[str] = mapped_column(String(64), default="")
    invalidation: Mapped[str] = mapped_column(Text, default="")
    context_json: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SimAccount(UserOwned, Base):
    """训练场模拟账户：每个用户只建一行。初始资金建户时定，之后不改。"""

    __tablename__ = "sim_accounts"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_sim_account_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    initial_cash: Mapped[float] = mapped_column(Float, default=1000000.0)
    buy_fee_rate: Mapped[float] = mapped_column(Float, default=0.00025)
    sell_fee_rate: Mapped[float] = mapped_column(Float, default=0.00075)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SimOrder(UserOwned, Base):
    """模拟委托单：限价挂单，当日有效；成交后才写一笔 trades（account=sim）。

    挂单不单独记冻结：冻结资金 / 冻结可卖在 training.py 里按「今天 pending 挂单」
    实时算，撤单 / 过期 / 成交后自然释放。单独一张表（create_all 自动建），
    不给 trades 加列。
    """

    __tablename__ = "sim_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 只有 sim 账户有委托；留着这一列是为了和 trades 的 account 口径一致
    account: Mapped[str] = mapped_column(String(8), default=ACCOUNT_SIM)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # buy / sell（成交写 trades 时再自动归成 buy / add / sell / reduce）
    side: Mapped[str] = mapped_column(String(16))
    # 目前只有 limit（限价）；市价按现价填限价即等价于立即成交
    order_type: Mapped[str] = mapped_column(String(16), default="limit")
    price: Mapped[float] = mapped_column(Float)
    shares: Mapped[float] = mapped_column(Float)
    # pending 挂单中 / filled 已成 / cancelled 已撤 / expired 已过期（当日有效）
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    order_date: Mapped[str] = mapped_column(String(10), index=True)
    filled_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trade_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason_tag: Mapped[str] = mapped_column(String(32), default="")
    horizon: Mapped[str] = mapped_column(String(64), default="")
    invalidation: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class TrainingRule(UserOwned, Base):
    """训练场规则草案：待确认 / 已采纳 / 不要。只有用户点采纳才生效。"""

    __tablename__ = "training_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text, default="")
    basis: Mapped[str] = mapped_column(Text, default="")
    # criterion 改已有口径阈值；preference 记一条偏好规则
    target: Mapped[str] = mapped_column(String(16), default="preference")
    criterion_id: Mapped[int | None] = mapped_column(Integer)
    suggested_value: Mapped[float | None] = mapped_column(Float)
    evidence_json: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # 规则来源：sim 模拟训练场 / real 实盘复盘；两路草案互不覆盖
    source: Mapped[str] = mapped_column(String(8), default="sim")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PositionSnapshot(UserOwned, Base):
    """券商那边的持仓快照：某一天我在哪些票上、各多少股、成本多少。

    为什么单列一张表：流水只能看到窗口内的买卖，算不出现在的持仓——
    换券商时调整过成本和数量、拆股送股，也没一条流水记着。
    持仓以券商快照为准，流水只负责讲行为。
    """

    __tablename__ = "position_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    shares: Mapped[float] = mapped_column(Float, default=0.0)
    cost_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 快照是哪一天的：as_of 越大越新
    as_of: Mapped[str] = mapped_column(String(16), index=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StyleProfile(UserOwned, Base):
    """智能体现在按什么在挑：我的画像（样本 + 负样本）。

    为什么要存下来：页面要秒开。现算一次要建两个市场的面板，
    几秒钟的事，不该压在用户点开页面的那一秒上。
    """

    __tablename__ = "style_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    samples_count: Mapped[int] = mapped_column(Integer, default=0)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProfileSnapshot(UserOwned, Base):
    """我的交易画像：本地算出的行为特征，加一段人话。

    特征是本地统计出来的事实；人话那段由模型根据这些特征写，只描述行为，
    不评价对错、不给买卖建议。金额和代码不出网（见 trades.profile_payload）。
    """

    __tablename__ = "profile_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_count: Mapped[int] = mapped_column(Integer, default=0)
    features_json: Mapped[str] = mapped_column(Text, default="{}")
    summary: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JudgmentSnapshot(UserOwned, Base):
    """判断那一刻的冻结事实：我在什么时候、对哪只票做了什么，当时它长什么样。

    为什么必须存：特征只有判断发生的那一刻才算得出来，事后补不回来。
    面板今天 26 列、明天可能多一列——存的时候不知道哪一列以后有用，所以整行都存。

    features_source 标明这些数是哪来的：live 是当时现取的，backfill_* 是事后补的。
    买入时点的值和今天的值不能混进同一个统计，所以一条快照只带一个来源。

    append-only：同一件事重复触发（同一份流水导入两次）靠 dedupe_key 去重。
    dedupe_key 允许为空：空值不参与唯一约束，不会互相撞。
    """

    __tablename__ = "judgment_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "dedupe_key", name="uq_judgment_dedupe"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    # 这件事发生的那一天（交易日 / 表态日），不是写入时间
    event_date: Mapped[str] = mapped_column(String(10), default="", index=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # candidate 推荐卡 / signal 信号条 / trade 交易录入 / position 持仓
    trigger: Mapped[str] = mapped_column(String(24), default="", index=True)
    # buy / add / sell / reduce / dismiss / research / hold
    action: Mapped[str] = mapped_column(String(16), default="", index=True)
    reason: Mapped[str] = mapped_column(String(24), default="")
    # 我自己写的那句话。只记事实，不写买卖建议
    text: Mapped[str] = mapped_column(Text, default="")
    features_json: Mapped[str] = mapped_column(Text, default="{}")
    features_source: Mapped[str] = mapped_column(String(24), default="live", index=True)
    # 当时用的画像版本（style_profiles.id）；回填的没有当时版本，就是空
    profile_version: Mapped[int | None] = mapped_column(Integer)
    dedupe_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FeatureCatalog(Base):
    """能算什么的字典：由面板实际的列自动生成，不手写。

    加一个数据源就是加一列，字典自己就长出来；港股缺的列在 coverage 上直接看得见。
    label / unit / group 尽量取筛选器已有的指标目录，目录里没有就留空——不替它编名字。
    """

    __tablename__ = "feature_catalog"
    __table_args__ = (
        UniqueConstraint("market", "key", name="uq_catalog_market_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(48), index=True)
    label: Mapped[str] = mapped_column(String(64), default="")
    unit: Mapped[str] = mapped_column(String(16), default="")
    group: Mapped[str] = mapped_column(String(32), default="")
    # panel 面板 / valuation 估值历史 / price 日线 / portfolio 持仓
    source: Mapped[str] = mapped_column(String(16), default="panel")
    market: Mapped[str] = mapped_column(String(8), default="")
    # number / text：只有 number 能进统计
    kind: Mapped[str] = mapped_column(String(8), default="number")
    # 这一列在当前市场里有多少比例的票有值
    coverage: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class FeatureEvidence(UserOwned, Base):
    """画像本体：每个维度一条证据，每次重算写一个新版本，旧版本留着。

    设计稿里这张表叫 evidence，但库里已经有同名的表（claims 的引用证据，
    claims.py 写、web.py 读），所以这里叫 feature_evidence：两张表语义不同，
    不该抢一个名字。

    每条证据只带一个来源、只在一个市场里算：买入时点的 PE/PB 和今天面板的
    整行不是一回事，A 股和港股同一列的定义也不一样。
    """

    __tablename__ = "feature_evidence"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "version", "dim", "market", "source",
            name="uq_evidence_version_dim"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, index=True)
    dim: Mapped[str] = mapped_column(String(48), index=True)
    # A / HK：两个市场的同一列定义不同，不能混在一份统计里
    market: Mapped[str] = mapped_column(String(8), default="", index=True)
    # backfill_valuation = 买入时点；today = 今天面板（只展示，不进排序）
    source: Mapped[str] = mapped_column(String(24), default="", index=True)
    # 我买的那一侧偏高还是偏低：high / low / ""
    direction: Mapped[str] = mapped_column(String(8), default="")
    my_median: Mapped[float | None] = mapped_column(Float)
    market_median: Mapped[float | None] = mapped_column(Float)
    # 区分度（AUC，0.5 = 和掷硬币一样）
    discrimination: Mapped[float | None] = mapped_column(Float)
    ci_low: Mapped[float | None] = mapped_column(Float)
    ci_high: Mapped[float | None] = mapped_column(Float)
    n_evidence: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[str] = mapped_column(String(10), default="")
    # 时间衰减的半衰期（天）：一年前的判断权重减半。0 = 不衰减
    decay_half_life: Mapped[int] = mapped_column(Integer, default=0)
    # 我自己否掉的票当反例：够多的时候才单独算一条「我买的 vs 我否掉的」。
    # 它不替代市场那份，是当否决票用——方向相反就不许进排序。
    n_negative: Mapped[int] = mapped_column(Integer, default=0)
    negative_discrimination: Mapped[float | None] = mapped_column(Float)
    negative_ci_low: Mapped[float | None] = mapped_column(Float)
    negative_ci_high: Mapped[float | None] = mapped_column(Float)
    # 证据太少、区间含 0.5、或和我的否掉方向冲突，就不进排序
    usable: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RankingReplay(UserOwned, Base):
    """灰度回放：同一个宇宙里，旧打分和新证据分各把这 7 只排到第几。

    为什么要存：留一法要跑 7 折，每折都要重新建证据、再给全市场重排一次，
    压在画像页那一秒上不合适。18:20 算完存一份，页面直接读。
    一条记录 = 一版证据的回放结果，版本跟着 evidence 走。
    """

    __tablename__ = "ranking_replay"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, index=True, default=0)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Evidence(UserOwned, Base):
    """一条可引用的证据：出处 + 内容 + 它挂在哪条判断上。

    证据挂在判断下：判断要能点开看"凭什么这么说"。sha256 是内容指纹，
    同一批材料重复回填时不会灌出重复行。
    """

    __tablename__ = "evidence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    claim_id: Mapped[int] = mapped_column(ForeignKey("claims.id"), index=True)
    security_id: Mapped[int | None] = mapped_column(ForeignKey("securities.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), index=True)
    source_type: Mapped[str] = mapped_column(String(16), default="")
    source_title: Mapped[str] = mapped_column(String(256), default="")
    source_url: Mapped[str] = mapped_column(Text, default="")
    page: Mapped[int | None] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text, default="")
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssistantConversation(UserOwned, Base):
    """AI 助理的一段对话。只读问答，只在这里记对话本身，不碰业务数据。"""

    __tablename__ = "assistant_conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(120), default="")
    # 提问时所在的个股页；后续追问沿用，切到别的个股页时跟着更新
    security_id: Mapped[int | None] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    messages: Mapped[list[AssistantMessage]] = relationship(
        back_populates="conversation",
        order_by="AssistantMessage.id",
    )


class AssistantMessage(UserOwned, Base):
    """对话里的一条消息：user 存问题原文，assistant 存回答正文和引用来源。"""

    __tablename__ = "assistant_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("assistant_conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    # 回答用到的数据来源标签，JSON 数组
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    model: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped[AssistantConversation] = relationship(back_populates="messages")


class FrameworkVersion(UserOwned, Base):
    """我的框架：把当前生效的选股口径、交易纪律、研究标准与边界编译成只读快照。

    真源仍是 criteria / training_rules / style_profiles / preference_notes；
    这里只按内容摘要（digest）变化记版本 v1 → v2 → …，重复打开不刷版本。
    """

    __tablename__ = "framework_versions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "version", name="uq_framework_version"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, index=True)
    digest: Mapped[str] = mapped_column(String(64), index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    # init = 首次生成；change = 内容变化后升版
    trigger: Mapped[str] = mapped_column(String(32), default="init")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FrameworkEvent(UserOwned, Base):
    """我的框架：关键动作事件日志（记交易、改口径、采纳规则、判定判断点……）。

    只记已经发生的事实，每条带当时编译出的框架版本号；不自动改任何口径 / 阈值 / 权重。
    """

    __tablename__ = "framework_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    security_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # 关联的业务对象：trade / sim_order / criterion / pref_note /
    # training_rule / checkpoint / security / framework_candidate
    ref_type: Mapped[str] = mapped_column(String(24), default="")
    ref_id: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(160), default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    framework_version: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FrameworkCandidate(UserOwned, Base):
    """我的框架：待确认候选（目前只来自助理回答下的「记进框架」）。

    status 目前只有 pending；不改任何口径 / 偏好 / 训练规则，采纳与忽略留给后续迭代。
    """

    __tablename__ = "framework_candidates"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "message_id", name="uq_framework_candidate_message"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # assistant = 助理回答下的「记进框架」
    source: Mapped[str] = mapped_column(String(24), default="assistant")
    kind: Mapped[str] = mapped_column(String(24), default="note")
    text: Mapped[str] = mapped_column(Text, default="")
    conversation_id: Mapped[int | None] = mapped_column(Integer, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, index=True)
    framework_version: Mapped[int] = mapped_column(Integer, default=0)
    # pending = 待确认（当前只有这一种状态）
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FrameworkSuggestionDismissal(UserOwned, Base):
    """我的框架：建议点「不要」后的冷却记录（口径建议 30 天内不再提同一条）。

    只记「不要」这个决定，不改任何口径 / 偏好 / 训练规则；冷却到期且条件还在时允许再次出现。
    """

    __tablename__ = "framework_suggestion_dismissals"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "fingerprint", name="uq_framework_dismissal_user_fingerprint"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(80))
    source: Mapped[str] = mapped_column(String(16), default="criteria")
    dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cooldown_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserSetting(UserOwned, Base):
    """每个账号自己的运行时键值（长期助理权限、个人 digest 等）。

    全局运行配置仍在 app_settings；只有按人不同的键放这里。
    """

    __tablename__ = "user_settings"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_user_setting_user_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(128), index=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ReitValuationProfile(UserOwned, Base):
    """公募 REIT「按假设算账」的假设方案：每个账号自己的输入。

    口径：
    - 逐年年份 + 逐年现金流必须整串存，不存「分流比例」——调研里的 0.82 / 0.767 /
      0.73 / 0.674 不是同一个公式算出来的，套公式会算错；
    - 每个输入的来源（手填 / 公告标题与链接 / 行情时间）存在 sources_json；
    - 更新一次 version + 1，updated_at 跟着变；
    - 新表由 ensure_schema 的 create_all 自动建，不动任何已有表。
    """

    __tablename__ = "reit_valuation_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # 旧列保持必填（留空时写 0）；真正的可选到期年存在 maturity_year_optional
    maturity_year: Mapped[int] = mapped_column(Integer)
    maturity_year_optional: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    scenarios_json: Mapped[str] = mapped_column(Text, default="[]")
    discount_rate_low: Mapped[float] = mapped_column(Float, default=7.0)
    discount_rate_high: Mapped[float] = mapped_column(Float, default=9.0)
    default_buy_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    sources_json: Mapped[str] = mapped_column(Text, default="{}")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    security: Mapped[Security] = relationship("Security")


class ReitValuationRun(UserOwned, Base):
    """公募 REIT「按假设算账」的每次计算快照。

    半年后要能回答「当时为什么算出 2.89」：输入假设、算出的结果、算法版本、
    来自助手还是页面、时间都整份留在这里，不随假设方案后续修改而变。
    新表由 ensure_schema 的 create_all 自动建，不动任何已有表。
    """

    __tablename__ = "reit_valuation_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("reit_valuation_profiles.id"), nullable=True, index=True
    )
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id"), nullable=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(24), default="", index=True)
    security_name: Mapped[str] = mapped_column(String(128), default="")
    inputs_json: Mapped[str] = mapped_column(Text, default="{}")
    results_json: Mapped[str] = mapped_column(Text, default="{}")
    algorithm_version: Mapped[str] = mapped_column(String(32), default="")
    # page = 页面试算/保存后计算；assistant = 助手工具调用
    source: Mapped[str] = mapped_column(String(16), default="page", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResearchProject(UserOwned, Base):
    """研究项目：每只候选股按账号一个研究项目（研究工作台批 1）。

    - 同一账号对同一只标的只能有一个项目：唯一约束 (user_id, security_id) +
      进入接口幂等，重复点进同一只票返回已有项目而不是新建；
    - 状态四档：collecting 收集中 / to_research 待研究 / concluded 已出结论 /
      recheck 待复核；
    - 步骤、资料、笔记、要盯的事都按 project_id 挂在项目下，删除项目时一起删；
    - 新表由 ensure_schema 的 create_all 自动建，不改任何已有表。
    """

    __tablename__ = "research_projects"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "security_id", name="uq_research_project_user_security"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), index=True)
    status: Mapped[str] = mapped_column(
        String(16), default="to_research", index=True
    )
    last_researched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 下次复核日：YYYY-MM-DD（北京时间自然日），留空表示还没定复核日
    next_review_date: Mapped[str | None] = mapped_column(
        String(10), nullable=True, index=True
    )
    # 「还没查到」的清单标注；后续导入 508001 资料包时沿用这一段
    missing_note: Mapped[str] = mapped_column(Text, default="")
    # 项目从哪来：manual 页面进入 / deep_research 点深入研究 / import 资料包导入
    created_from: Mapped[str] = mapped_column(String(24), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    security: Mapped[Security] = relationship("Security")


class ResearchStep(UserOwned, Base):
    """研究项目的步骤清单：要回答的问题、看哪份材料、去哪查、怎么算过关。

    顺序按 position 升序；done 由用户逐条勾「已搞定」。新表由 create_all 自动建。
    """

    __tablename__ = "research_steps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("research_projects.id"), index=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    question: Mapped[str] = mapped_column(Text, default="")
    material_hint: Mapped[str] = mapped_column(Text, default="")
    source_hint: Mapped[str] = mapped_column(Text, default="")
    pass_criteria: Mapped[str] = mapped_column(Text, default="")
    done: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    done_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ResearchMaterial(UserOwned, Base):
    """研究项目的资料库：公告 / 财报 / 新闻 / 行业同业 / 自己上传。

    - 公告类资料引用全局公告表 documents（document_id），不重复下载；
    - 每份资料带来源、抓取时间、原文链接、文件指纹（sha256）与证据档位：
      fact 事实 / estimate 估算 / unverified 没核到；
    - user_provided 标「用户自己提供」；上传附件时可存 file_path / mime_type /
      size_bytes，导入的 Markdown 正文存 content；
    - 新表由 create_all 自动建，不动旧表。
    """

    __tablename__ = "research_materials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("research_projects.id"), index=True
    )
    # announcement 公告 / financial_report 财报 / news 新闻 / industry_peer 行业同业 /
    # upload 自己上传
    category: Mapped[str] = mapped_column(
        String(24), default="announcement", index=True
    )
    title: Mapped[str] = mapped_column(String(500), default="")
    source: Mapped[str] = mapped_column(String(128), default="")
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    url: Mapped[str] = mapped_column(Text, default="")
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id"), nullable=True, index=True
    )
    file_path: Mapped[str] = mapped_column(Text, default="")
    mime_type: Mapped[str] = mapped_column(String(64), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    # fact 事实 / estimate 估算 / unverified 没核到
    evidence_level: Mapped[str] = mapped_column(
        String(16), default="fact", index=True
    )
    user_provided: Mapped[bool] = mapped_column(Boolean, default=False)
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ResearchNote(UserOwned, Base):
    """研究项目的笔记：自由文本，一个项目一份，只有账号主人自己看。

    改动历史以快照列表存在 history_json（便签有长度上限，在接口层拒绝超限），
    不另建历史表，保持研究工作台只有 5 张新表。新表由 create_all 自动建。
    """

    __tablename__ = "research_notes"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", name="uq_research_note_user_project"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("research_projects.id"), index=True
    )
    content: Mapped[str] = mapped_column(Text, default="")
    # JSON 数组：每次内容变化留一份快照（版本号、内容、来源、说明、时间）
    history_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ResearchWatchItem(UserOwned, Base):
    """研究项目「要盯的事」：一条内容 + 到期日；转判断点字段先留位（批 5 做）。

    新表由 create_all 自动建，不动旧表。
    """

    __tablename__ = "research_watch_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("research_projects.id"), index=True
    )
    content: Mapped[str] = mapped_column(Text, default="")
    # 到期日：YYYY-MM-DD，可为空
    due_date: Mapped[str | None] = mapped_column(
        String(10), nullable=True, index=True
    )
    # 是否已转成判断点（批 5 才做转换；本批只存字段）
    converted_to_checkpoint: Mapped[bool] = mapped_column(Boolean, default=False)
    checkpoint_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )
    converted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ResearchCollectStatus(UserOwned, Base):
    """研究项目资料收集任务的当前进度（研究工作台批 2）。

    每个账号的每个项目一行（user_id+project_id 唯一），新一轮直接覆盖；
    暂停用 cancel_requested 标记，后台任务在每个检查点读到就退出。
    新表由 create_all 自动建，不改第 1 批的 5 张表，也不需要手写迁移。
    """

    __tablename__ = "research_collect_status"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "project_id", name="uq_research_collect_status_user_project"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("research_projects.id"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="running")
    step: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OfficialIndexCache(Base):
    """官方指数对照的跨重启缓存（全局公共参考数据，不是个人表）。

    恒生资料表 PDF 有 4MB+，首次拉取要十几秒；放本表后重启还能复用上次成功值，
    刷新失败时退回缓存并带上原日期。新表由 ensure_schema 的 create_all 自动建，
    不动任何旧表，也不需要手写迁移。
    """

    __tablename__ = "official_index_cache"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, default="")
    stored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SchemaMigration(Base):
    """数据库迁移记录：脚本按名字判断是否已经跑过，保证可重跑。"""

    __tablename__ = "schema_migrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    detail: Mapped[str] = mapped_column(Text, default="")


class AuthUser(Base):
    """应用内多账号登录：主人（owner）、普通用户与测试账号；旧访客已停用。"""

    __tablename__ = "auth_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256), default="")
    # 角色：owner（唯一主人）/ user / test；旧 guest 已停用，保留记录仅为兼容旧库
    role: Mapped[str] = mapped_column(String(16), default="user", index=True)
    display_name: Mapped[str] = mapped_column(String(64), default="")
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthSession(Base):
    """登录会话：库里只存 token 的 sha256，原始 token 只在浏览器 cookie 里。"""

    __tablename__ = "auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("auth_users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def _create_engine(url: str) -> Engine:
    """建引擎；SQLite 打开 WAL 与 busy_timeout。

    没开 WAL 时后台扫描长写事务会把前台读请求挡成 database is locked；
    30 秒 busy_timeout 让并发写排队，而不是 5 秒就抛错。
    """
    is_sqlite = url.startswith("sqlite")
    target = create_engine(
        url, connect_args={"check_same_thread": False} if is_sqlite else {}
    )
    if is_sqlite:
        database = str(target.url.database or "")
        use_wal = database not in {"", ":memory:"}

        @event.listens_for(target, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout=30000")
                if use_wal:
                    cursor.execute("PRAGMA journal_mode=WAL")
            except Exception:  # noqa: BLE001 - PRAGMA 失败不该让连接建不起来
                pass
            finally:
                cursor.close()

    return target


settings = get_settings()
engine = _create_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def real_session_factory() -> sessionmaker:
    """登录账号与会话使用的 session 工厂（测试替换 database.SessionLocal 即可隔离）。"""
    return SessionLocal


def ensure_schema(bind: Engine | None = None) -> None:
    """建表，并给老库补上后来加的列。

    没有迁移框架：create_all 只建新表，不会给已有表加列。已有库的 trades
    已经有数据，所以加 fee 时先看表结构，缺了才 ALTER 一次；重复启动不报错。
    """
    target = bind if bind is not None else engine
    Base.metadata.create_all(target)
    columns = {column["name"] for column in inspect(target).get_columns("trades")}
    # 后来加的列：缺哪列补哪列，重复启动不报错
    extra_columns = (
        ("fee", "FLOAT"),
        ("account", "VARCHAR(8) NOT NULL DEFAULT 'real'"),
        ("reason_tag", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("horizon", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("invalidation", "TEXT NOT NULL DEFAULT ''"),
        ("context_json", "TEXT NOT NULL DEFAULT ''"),
    )
    missing = [(name, ddl) for name, ddl in extra_columns if name not in columns]
    if missing:
        with target.begin() as connection:
            for name, ddl in missing:
                connection.execute(text(f"ALTER TABLE trades ADD COLUMN {name} {ddl}"))
    # 训练规则加来源列：老库里的规则都是模拟训练场生成的，默认 sim
    rule_columns = {
        column["name"] for column in inspect(target).get_columns("training_rules")
    }
    if "source" not in rule_columns:
        with target.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE training_rules ADD COLUMN source VARCHAR(8) "
                    "NOT NULL DEFAULT 'sim'"
                )
            )
    # 自主任务账本加来源与事件指纹列：老库里的任务都是内核 / 模型排的，来源默认 agent
    task_columns = {
        column["name"] for column in inspect(target).get_columns("agent_tasks")
    }
    if "source" not in task_columns or "fingerprint" not in task_columns:
        with target.begin() as connection:
            if "source" not in task_columns:
                connection.execute(
                    text(
                        "ALTER TABLE agent_tasks ADD COLUMN source VARCHAR(32) "
                        "NOT NULL DEFAULT 'agent'"
                    )
                )
            if "fingerprint" not in task_columns:
                connection.execute(
                    text(
                        "ALTER TABLE agent_tasks ADD COLUMN fingerprint VARCHAR(128) "
                        "NOT NULL DEFAULT ''"
                    )
                )
    # 公募 REIT 估值方案：到期年改为可选，老库旧列 maturity_year 保持必填，
    # 另补一列可空的 maturity_year_optional 存真正的可选值；旧表已有数据不动。
    profile_columns = {
        column["name"]
        for column in inspect(target).get_columns("reit_valuation_profiles")
    }
    if "maturity_year_optional" not in profile_columns:
        with target.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE reit_valuation_profiles "
                    "ADD COLUMN maturity_year_optional INTEGER"
                )
            )


def init_db() -> None:
    ensure_schema()


# ---------------------------------------------------------------- 用户作用域会话

# 生产始终为 None：没有绑定用户的会话碰到个人表必须报错。
# 只有 tests/conftest.py 会临时设置它，让历史单账号单测的临时会话仍按主人 1 跑。
_test_default_user_id: int | None = None
_personal_table_names_cache: frozenset[str] | None = None


def personal_table_names() -> frozenset[str]:
    """所有继承 UserOwned 的表名；新增用户私有表会自动进入统一过滤。"""
    global _personal_table_names_cache
    if _personal_table_names_cache is None:
        _personal_table_names_cache = frozenset(
            mapper.local_table.name
            for mapper in Base.registry.mappers
            if issubclass(mapper.class_, UserOwned)
        )
    return _personal_table_names_cache


def _statement_tables(statement: Any) -> set[str]:
    names: set[str] = set()
    try:
        for element in visitors.iterate(statement):
            if isinstance(element, Table):
                names.add(element.name)
            elif isinstance(getattr(element, "table", None), Table):
                names.add(element.table.name)
    except Exception:  # noqa: BLE001 - 编译不出的语句交给数据库自己报错
        pass
    clause = getattr(statement, "text", None)
    if isinstance(clause, str):
        lowered = clause.lower()
        for name in personal_table_names():
            if name in lowered:
                names.add(name)
                break
    return names


def _effective_user_id(session: Session) -> int | None:
    user_id = session.info.get("user_id")
    if user_id is None and _test_default_user_id is not None:
        user_id = _test_default_user_id
        session.info["user_id"] = user_id
    return int(user_id) if user_id is not None else None


def session_user_id(session: Session) -> int | None:
    """当前会话绑定的用户 id；没有绑定时返回 None。"""
    value = session.info.get("user_id")
    if value is None and _test_default_user_id is not None:
        return int(_test_default_user_id)
    return int(value) if value is not None else None


def bind_user_scope(session: Session, user_id: int) -> Session:
    session.info["user_id"] = int(user_id)
    return session


@event.listens_for(Session, "do_orm_execute")
def _scope_orm_execute(execute_state: Any) -> None:
    """统一给个人表的查询/更新/删除注入 user_id 条件；无作用域直接报错。"""
    if not _statement_tables(execute_state.statement) & personal_table_names():
        return
    user_id = _effective_user_id(execute_state.session)
    if user_id is None:
        raise MissingUserScope(
            "没有绑定用户作用域的会话不能访问个人数据表"
        )
    if execute_state.is_select or execute_state.is_update or execute_state.is_delete:
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                UserOwned,
                lambda cls: cls.user_id == user_id,
                include_aliases=True,
            )
        )
    elif execute_state.is_insert:
        # 现有代码都走 ORM 对象，不直接用 insert()；真有 bulk insert 时要求显式带 user_id
        raise MissingUserScope("个人表请用 ORM 对象写入，由作用域会话自动填 user_id")


@event.listens_for(Session, "before_flush")
def _scope_before_flush(session: Session, _context: Any, _instances: Any) -> None:
    """新增对象自动填 user_id；禁止写别的账号名下或改 user_id。"""
    user_id = _effective_user_id(session)
    tracked = (
        list(session.new) + list(session.dirty) + list(session.deleted)
    )
    for obj in tracked:
        if not isinstance(obj, UserOwned):
            continue
        if user_id is None:
            raise MissingUserScope(
                "没有绑定用户作用域的会话不能写入个人数据表"
            )
        current = getattr(obj, "user_id", None)
        if obj in session.new:
            if current is None:
                obj.user_id = user_id
            elif int(current) != user_id:
                raise CrossUserWrite("不能把个人数据写到别的账号名下")
            continue
        history = inspect(obj).attrs.user_id.history
        if history.has_changes():
            raise CrossUserWrite("不能在写入时修改个人数据的 user_id")
        if current is None or int(current) != user_id:
            raise CrossUserWrite("不能修改或删除别的账号的个人数据")


def get_user_setting(session: Session, key: str) -> UserSetting | None:
    """按当前用户读取一条个人键值；会话必须已绑定用户作用域。"""
    return session.scalar(select(UserSetting).where(UserSetting.key == key))


def set_user_setting(session: Session, key: str, value: str) -> UserSetting:
    """按当前用户写入一条个人键值（只 flush，不 commit，由调用方决定事务）。"""
    row = get_user_setting(session, key)
    if row is None:
        row = UserSetting(key=key, value=value)
        session.add(row)
    else:
        row.value = value
        row.updated_at = utcnow()
    session.flush()
    return row


def _local_owner_id(session: Session) -> int:
    """本地未启用登录时映射到主人工作区；测试临时库没有用户行时回退 1。"""
    if _test_default_user_id is not None:
        return int(_test_default_user_id)
    try:
        row = session.scalar(
            select(AuthUser).where(AuthUser.role == "owner").order_by(AuthUser.id)
        )
        if row is None:
            row = session.scalar(select(AuthUser).order_by(AuthUser.id))
        if row is not None:
            return int(row.id)
    except Exception:  # noqa: BLE001 - 老库 / 临时库可能还没有 auth_users
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
    return 1


def local_owner_id(session: Session) -> int:
    """用给定会话的数据库解析主人 id（后台任务与当前会话绑定）。"""
    return _local_owner_id(session)


def bind_owner_scope(session: Session) -> Session:
    """把已有会话绑定到主人作用域；已有绑定时保持不变。

    兼容测试里替换 SessionLocal 的轻量替身对象（它们不是 SQLAlchemy Session，
    没有 .info，也不会触发作用域事件）。
    """
    info = getattr(session, "info", None)
    if info is None:
        return session
    if info.get("user_id") is None:
        bind_user_scope(session, _local_owner_id(session))
    return session


def owner_user_id() -> int:
    """当前部署的主人 id（生产主人固定 id=1；测试依赖临时库时回退 1）。"""
    session = SessionLocal()
    try:
        return _local_owner_id(session)
    finally:
        session.close()


def owner_session() -> Session:
    """后台任务用的主人作用域会话（批 1-3 个人后台任务只跑主人）。"""
    session = SessionLocal()
    bind_user_scope(session, owner_user_id())
    return session


@contextmanager
def owner_scoped_session() -> Iterator[Session]:
    session = owner_session()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def user_scoped_session(user_id: int) -> Iterator[Session]:
    session = SessionLocal()
    bind_user_scope(session, user_id)
    try:
        yield session
    finally:
        session.close()


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        from stock_agent import auth

        if auth.auth_enabled():
            ctx = auth.current_user()
            if ctx is not None:
                bind_user_scope(session, ctx.id)
            # 未登录的公开接口只碰全局表；若碰个人表会由 MissingUserScope 拦住
        else:
            bind_user_scope(session, _local_owner_id(session))
        yield session
    finally:
        session.close()
