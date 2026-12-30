"""研究进度：把"跑到哪一步"落库，供前端轮询。

以前单只股票的研究只写一条 job_runs，运行中 detail 是空的。点完按钮页面
1.5 秒刷新一次，看到的还是"尚未建立研究档案"——几分钟里用户完全不知道
它到底跑了没有、卡在哪。这里把阶段写进 research_status，页面每 3 秒读一次。

三条规矩：

1. **进度写失败绝不能影响研究**。所有写入吞异常，只留日志。
2. **用独立短连接**，不碰研究主会话。主会话在下载/解析阶段握着长事务，
   共用 session 要么互相提交，要么把进度卡在未提交状态。
3. **阶段由后端的 run_deep_research 推进**，前端只渲染，不猜顺序。
   这样加阶段只改一处，页面自动跟着变。
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent.database import (
    JobRun,
    ResearchCancel,
    ResearchStatus,
    SessionLocal,
    bind_owner_scope,
    bind_user_scope,
)

logger = logging.getLogger(__name__)

# 顺序即进度条的分母，key 供后端 advance() 引用，label 直接给前端展示。
STAGES: tuple[tuple[str, str], ...] = (
    ("collect", "下载并解析披露文件"),
    ("market", "拉取行情与估值快照"),
    ("analyze", "模型撰写研究报告"),
    ("verify", "校验引用与证据"),
    ("review", "三角色交叉对账"),
    ("save", "存档并挂触发器"),
)
STAGE_LABELS = [label for _, label in STAGES]

# 每个阶段"多久没写过库就认为它死了"。不能用一个统一值：
# 下载解析几十份 PDF 要几分钟，模型写研报也要几分钟，两者都正常；
# 但一旦进程被杀、线程崩掉，库里那行会一直自称 running，页面就永远转圈。
# 按阶段给预算，超了就把 running 判成 stalled，让页面停下来并给出重试。
STAGE_BUDGET_SECONDS: dict[str, int] = {
    "collect": 360,
    "market": 120,
    "analyze": 600,
    "verify": 180,
    "review": 360,
    "save": 120,
}
DEFAULT_BUDGET_SECONDS = 600
# 刚提交还没进第一个阶段（stage="准备"）：这里没有活可干，一分钟不动就是死了
PREPARE_BUDGET_SECONDS = 60
STAGE_KEYS_BY_LABEL = {label: key for key, label in STAGES}

# 阶段内细粒度进展（第几份文件）的写库间隔。60 份公告逐份写会把 SQLite 打满。
NOTE_THROTTLE_SECONDS = 1.5


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 读回来是裸 UTC，必须补时区，否则前端按本地时间算，会差 8 小时。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class ResearchCancelled(RuntimeError):
    """用户在页面上点了暂停。后台任务在下一个检查点抛出它，由 run_research_job 收尾。"""


class ResearchProgress:
    """一次研究任务的进度记录器。方法都是"尽力而为"，失败不外抛。"""

    def __init__(self, security_id: int, user_id: int | None = None) -> None:
        self.security_id = security_id
        self.user_id: int | None = int(user_id) if user_id is not None else None
        self.step = 0
        self.stage = "准备"
        self.started_at = _now()
        self._last_write = 0.0

    def _session(self) -> Session:
        """独立短连接，并绑定到这条进度所属的账号。"""
        session = SessionLocal()
        if self.user_id is not None:
            bind_user_scope(session, self.user_id)
        else:
            bind_owner_scope(session)
            bound = session.info.get("user_id")
            if bound is not None:
                self.user_id = int(bound)
        return session

    def start(self) -> None:
        self.step = 0
        self.stage = "准备"
        self.started_at = _now()
        self._clear_cancel()
        self._write("running", "已提交，正在准备披露材料", force=True)

    def advance(self, key: str, detail: str = "") -> None:
        index = next((i for i, (stage_key, _) in enumerate(STAGES) if stage_key == key), None)
        if index is None:  # 阶段名写错是代码 bug，让测试立刻抓出来
            raise KeyError(f"未知研究阶段：{key}")
        self.step = index + 1
        self.stage = STAGE_LABELS[index]
        self._write("running", detail or self.stage, force=True)
        # 换阶段后的第一条细则必须立刻写出去，否则页面上会停在笼统的阶段名
        self._last_write = 0.0

    def note(self, detail: str) -> None:
        """阶段内的细粒度进展，节流写入。"""
        self._write("running", detail)

    def document_note(self, done: int, total: int, title: str) -> None:
        """collect_documents 的逐份回调：第几份 / 共几份 / 文件名。"""
        self.note(f"第 {done}/{total} 份：{title[:36]}")

    def finish(self, detail: str) -> None:
        self.step = len(STAGES)
        self._write("success", detail, force=True)

    def fail(self, error: str) -> None:
        self._write("failed", str(error)[:500] or "未知错误", force=True)

    def cancel(self, detail: str = "已暂停：用户手动停止") -> None:
        self._write("cancelled", detail, force=True)

    def _clear_cancel(self) -> None:
        try:
            with self._session() as session:
                row = session.scalar(
                    select(ResearchCancel).where(
                        ResearchCancel.security_id == self.security_id
                    )
                )
                if row is not None:
                    session.delete(row)
                    session.commit()
        except Exception:  # noqa: BLE001 - 清不掉最多是下一轮立刻又被停
            logger.warning("清理停止请求失败 security_id=%s", self.security_id, exc_info=True)

    def _cancel_requested(self) -> bool:
        try:
            with self._session() as session:
                return (
                    session.scalar(
                        select(ResearchCancel).where(
                            ResearchCancel.security_id == self.security_id
                        )
                    )
                    is not None
                )
        except Exception:  # noqa: BLE001 - 读不到就当没请求，别把研究搞挂
            logger.warning("读取停止请求失败 security_id=%s", self.security_id, exc_info=True)
            return False

    def _write(self, status: str, detail: str, force: bool = False) -> None:
        # 停止检查放在节流之前：下载阶段每份公告都会走 note，
        # 这样最多再跑一份文件就能退出，而不是等 1.5 秒写库窗口。
        # 只在 running 时生效：finish/fail/cancel 自己的收尾要写得进去。
        if status == "running" and self._cancel_requested():
            raise ResearchCancelled("已暂停：用户手动停止")
        now = time.monotonic()
        if not force and now - self._last_write < NOTE_THROTTLE_SECONDS:
            return
        self._last_write = now
        try:
            with self._session() as session:
                row = session.scalar(
                    select(ResearchStatus).where(ResearchStatus.security_id == self.security_id)
                )
                if row is None:
                    row = ResearchStatus(security_id=self.security_id)
                    session.add(row)
                row.status = status
                row.step = self.step
                row.total = len(STAGES)
                row.stage = self.stage
                row.detail = detail
                row.started_at = self.started_at
                row.updated_at = _now()
                session.commit()
        except Exception:  # noqa: BLE001 - 进度是辅助信息，写不进去也要让研究继续跑
            logger.warning("写入研究进度失败 security_id=%s", self.security_id, exc_info=True)


class NullProgress:
    """批量流水线（全市场漏斗自动深研）用的空实现：没人在盯单只页面，不必写库。"""

    step = 0
    stage = ""

    def start(self) -> None: ...

    def advance(self, key: str, detail: str = "") -> None: ...

    def note(self, detail: str) -> None: ...

    def document_note(self, done: int, total: int, title: str) -> None: ...

    def finish(self, detail: str) -> None: ...

    def fail(self, error: str) -> None: ...

    def cancel(self, detail: str = "") -> None: ...


def read_status(session: Session, security_id: int) -> dict[str, Any]:
    """给接口用的一份完整状态。没有记录时返回 idle，前端据此显示空态。"""
    row = session.scalar(select(ResearchStatus).where(ResearchStatus.security_id == security_id))
    if row is None:
        return {
            "status": "idle",
            "running": False,
            "step": 0,
            "total": len(STAGES),
            "stage": "",
            "detail": "",
            "steps": STAGE_LABELS,
            "started_at": None,
            "updated_at": None,
            "elapsed_seconds": 0,
            "silent_seconds": 0,
            "stall_after_seconds": DEFAULT_BUDGET_SECONDS,
            "stalled": False,
            "cancelling": False,
        }

    started = _aware(row.started_at) or _now()
    updated = _aware(row.updated_at) or started
    now = _now()
    elapsed = max(0, int((now - started).total_seconds()))
    silent = int((now - updated).total_seconds())
    stage_key = STAGE_KEYS_BY_LABEL.get(row.stage, "")
    fallback = PREPARE_BUDGET_SECONDS if row.step == 0 else DEFAULT_BUDGET_SECONDS
    budget = STAGE_BUDGET_SECONDS.get(stage_key, fallback)
    stalled = row.status == "running" and silent > budget
    cancelling = (
        session.scalar(
            select(ResearchCancel).where(ResearchCancel.security_id == security_id)
        )
        is not None
        and row.status in ("running", "cancelling")
    )

    return {
        "status": "cancelling" if cancelling else ("stalled" if stalled else row.status),
        # running 只在"真的还在动"时为真：前端靠它决定是否继续轮询，
        # 卡死的任务不能把浏览器拖进无限轮询。正在停止时仍算 running，
        # 页面要等到任务真的退出、状态变 cancelled 才停。
        "running": (row.status == "running" and not stalled) or cancelling,
        "step": row.step,
        "total": row.total or len(STAGES),
        "stage": row.stage,
        "detail": row.detail,
        "steps": STAGE_LABELS,
        "started_at": started.isoformat(),
        "updated_at": updated.isoformat(),
        "elapsed_seconds": elapsed,
        "silent_seconds": silent,
        "stall_after_seconds": budget,
        "stalled": stalled,
        "cancelling": cancelling,
    }


def mark_interrupted(reason: str = "服务重启，任务已中断，请重新发起") -> int:
    """启动时把残留的 running / cancelling 清掉。

    后台线程跟进程同生共死，容器一重启任务就没了，但库里的行还会一直自称
    "running"，页面便永远转圈。启动时统一改成 interrupted 是唯一可靠的时机。
    cancelling 也必须一起清：模型调用中途重启，那行会永远停在"正在停止"。
    """
    try:
        with SessionLocal() as session:
            bind_owner_scope(session)
            rows = list(
                session.scalars(
                    select(ResearchStatus).where(
                        ResearchStatus.status.in_(("running", "cancelling"))
                    )
                ).all()
            )
            for row in rows:
                row.status = "interrupted"
                row.detail = reason
                row.updated_at = _now()
            # 停止请求是上一轮的事，重启后不该继续影响状态展示
            for cancel in session.scalars(select(ResearchCancel)).all():
                session.delete(cancel)
            session.commit()
            return len(rows)
    except Exception:  # noqa: BLE001
        logger.warning("清理中断的研究进度失败", exc_info=True)
        return 0


def mark_interrupted_jobs(reason: str = "服务重启，任务已中断") -> int:
    """启动时把残留的 running 作业记录收尾。

    JobRun 记的是"最近一次运行"，进程重启后没有任何后台线程还活着。
    留着 running，任务历史页就会永远挂一条"12 小时前开始、仍在运行"的假任务。
    """
    try:
        with SessionLocal() as session:
            bind_owner_scope(session)
            rows = list(session.scalars(select(JobRun).where(JobRun.status == "running")).all())
            for row in rows:
                row.status = "failed"
                row.detail = f"{row.detail} · {reason}" if row.detail else reason
                row.finished_at = _now()
            session.commit()
            return len(rows)
    except Exception:  # noqa: BLE001
        logger.warning("清理中断的作业记录失败", exc_info=True)
        return 0
