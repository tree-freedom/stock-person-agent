"""研究工作台（批 2）自动收集资料：research_collect 后台任务。

范围：
- 复用系统现有抓取能力：公告（A 股东财 / 港股 HKEXnews）、结构化财报（东财 F10）、
  实时行情快照（腾讯 / 备源）、同业比较、行业归属、官方指数对照；
- 写进该研究项目的资料库 research_materials：每份带来源、抓取时间、原文链接、
  文件指纹（sha256）与证据档位（本批抓到的原文与数据都标 fact；抓不到的进
  「还没查到」，不塞进资料库）；公告引用全局 documents（document_id），同一份
  资料不重复下载、不重复入库；
- 「拿不到」的资料和本轮失败的来源都写进 research_projects.missing_note（【没核到】），
  并保留用户手写的其他内容；
- 每一份资料的进度都写进 research_collect_status；支持暂停（cancel_requested），
  暂停后不再继续抓；
- 全部按账号隔离：任务只写发起账号的项目，进度与取消都走当前账号作用域；
- 本批不调模型。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from stock_agent import research
from stock_agent.config import Settings
from stock_agent.database import (
    AuthUser,
    Document,
    JobRun,
    ResearchCollectStatus,
    ResearchMaterial,
    ResearchProject,
    Security,
    SecurityIndustry,
    SessionLocal,
    bind_owner_scope,
    bind_user_scope,
    utcnow,
)
from stock_agent.documents import collect_documents, effective_doc_type, is_material_title
from stock_agent.index_reference import snapshot as index_snapshot
from stock_agent.models import MarketSnapshot, SecurityCandidate
from stock_agent.security_profile import security_peers
from stock_agent.sources.fundamentals import fetch_financials
from stock_agent.sources.hk import hk_company_profiles
from stock_agent.sources.industry import industry_levels
from stock_agent.sources.market import (
    fetch_market_snapshot,
    fetch_market_snapshot_light,
    tencent_symbol,
)

logger = logging.getLogger(__name__)

COLLECT_WINDOW_DAYS = 365 * 4
# 下载公告时逐条进度写库的节流，避免港股上千条公告把 SQLite 打满；
# 资料入库每一份的进度走 force 写库，不节流。
NOTE_THROTTLE_SECONDS = 1.0

AUTO_MISSING_PREFIX = "- 【没核到】"
# 系统本来就没有数据源、不能假装抓到的几类资料。每轮都写进「还没查到」清单。
KNOWN_UNAVAILABLE_LINES: tuple[str, ...] = (
    "- 【没核到】券商研报原文：系统没有券商研报原文数据源，需要时请自己上传",
    "- 【没核到】新闻正文聚合：系统没有新闻正文聚合数据源",
    "- 【没核到】车流量、收费标准与财政补贴明细：系统没有这类明细数据源",
    "- 【没核到】投资者关系互动问答：系统没有互动问答数据源",
    "- 【没核到】审计底稿：系统没有审计底稿数据源",
)

STAGES: tuple[tuple[str, str], ...] = (
    ("announcements", "收集公告与定期报告"),
    ("market", "拉取行情快照"),
    ("financials", "抓取结构化财报"),
    ("peers", "抓取同业比较"),
    ("industry", "抓取行业归属"),
    ("index", "抓取官方指数对照"),
    ("missing", "整理「还没查到」清单"),
)
STAGE_LABELS = [label for _, label in STAGES]


class CollectCancelled(RuntimeError):
    """用户点了暂停：后台任务在下一个检查点抛出它，由任务入口收尾。"""


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware is not None else None


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _json_content(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def _missing_line(label: str, reason: str) -> str:
    clean = " ".join(str(reason or "").split())
    return f"{AUTO_MISSING_PREFIX}{label}：{clean[:160]}"


def merge_missing_note(existing: str, auto_lines: list[str]) -> str:
    """把本轮自动生成的「还没查到」行合进项目标注，保留用户手写的行。

    自动行以 AUTO_MISSING_PREFIX 开头，每轮整体重建（这轮抓到了，上一轮的
    失败行就自动消失）；不以这个前缀开头的行视为用户自己写的，原样保留。
    """
    manual: list[str] = []
    for raw in (existing or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.strip().startswith(AUTO_MISSING_PREFIX):
            continue
        manual.append(line)
    merged: list[str] = []
    seen: set[str] = set()
    for line in [*manual, *auto_lines]:
        text = str(line).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        merged.append(text)
    return "\n".join(merged)


PROJECT_GONE_DETAIL = "研究项目已删除，资料收集已停止"


def project_token_of(project: ResearchProject) -> str:
    """项目身份令牌：删项目后 SQLite 会复用主键，用它认出「同一 id 的新项目」。"""
    return f"{int(project.security_id)}|{_iso(project.created_at) or ''}"


def _project_identity(session: Session, project_id: int) -> str | None:
    """从库里现读项目身份（绕过会话身份缓存），读不到说明项目已删除。"""
    row = session.execute(
        select(ResearchProject.security_id, ResearchProject.created_at).where(
            ResearchProject.id == int(project_id)
        )
    ).first()
    if row is None:
        return None
    security_id, created_at = row
    return f"{int(security_id)}|{_iso(created_at) or ''}"


class CollectProgress:
    """一次资料收集任务的进度记录器。写库失败只记日志，不影响收集。"""

    def __init__(
        self,
        project_id: int,
        user_id: int | None = None,
        project_token: str | None = None,
    ) -> None:
        self.project_id = int(project_id)
        self.user_id: int | None = int(user_id) if user_id is not None else None
        # 任务发起时项目的身份令牌；项目被删后主键可能被新项目复用，不能只靠 project_id
        self.project_token: str | None = project_token
        self.step = 0
        self.stage = "准备"
        self.started_at = _now()
        self._last_write = 0.0
        self.new_count = 0
        self.skipped_count = 0
        self.missing_count = 0

    def _session(self) -> Session:
        session = SessionLocal()
        if self.user_id is not None:
            bind_user_scope(session, self.user_id)
        else:
            bind_owner_scope(session)
            bound = session.info.get("user_id")
            if bound is not None:
                self.user_id = int(bound)
        return session

    def _project_alive(self) -> bool:
        """任务绑定的项目是否还在（删项目后主键复用要能认出来）。"""
        if not self.project_token:
            return True
        try:
            with self._session() as session:
                current = _project_identity(session, self.project_id)
        except Exception:  # noqa: BLE001 - 身份核对失败按仍在处理，不能误停收集
            logger.warning(
                "核对资料收集项目身份失败 project_id=%s", self.project_id, exc_info=True
            )
            return True
        return current is not None and current == self.project_token

    def start(self) -> None:
        """接口层先落库 running：前端紧接着轮询时立刻能看到。"""
        self.step = 0
        self.stage = "准备"
        self.started_at = _now()
        self._last_write = 0.0
        self.new_count = 0
        self.skipped_count = 0
        self.missing_count = 0
        self._write(
            "running",
            "已提交，正在准备收集资料",
            force=True,
            reset_started=True,
            clear_cancel=True,
        )

    def resume(self) -> None:
        """后台线程接手接口已经写好的 running 状态，不清暂停请求。"""
        self.step = 0
        self.stage = "准备"
        self._last_write = 0.0
        self._write("running", "开始收集资料", force=True)

    def advance(self, key: str, detail: str = "") -> None:
        index = next(
            (i for i, (stage_key, _) in enumerate(STAGES) if stage_key == key),
            None,
        )
        if index is None:
            raise KeyError(f"未知收集阶段：{key}")
        self.step = index + 1
        self.stage = STAGE_LABELS[index]
        self._write("running", detail or self.stage, force=True)
        self._last_write = 0.0

    def note(self, detail: str, *, force: bool = False) -> None:
        self._write("running", detail, force=force)

    def check_cancelled(self) -> None:
        if not self._project_alive():
            raise CollectCancelled(PROJECT_GONE_DETAIL)
        if self._cancel_requested():
            raise CollectCancelled("已暂停：用户手动停止")

    def finish(
        self,
        detail: str,
        *,
        new_count: int,
        skipped_count: int,
        missing_count: int,
    ) -> None:
        self.step = len(STAGES)
        self.new_count = int(new_count)
        self.skipped_count = int(skipped_count)
        self.missing_count = int(missing_count)
        self._write("success", detail, force=True, clear_cancel=True)

    def fail(self, error: str) -> None:
        self._write("failed", str(error)[:500] or "未知错误", force=True)

    def cancel(self, detail: str = "已暂停：用户手动停止") -> None:
        # 收尾时把暂停标记清掉：否则下一次发起会被上一轮残留的标记挡住
        self._write("cancelled", detail, force=True, clear_cancel=True)

    def _cancel_requested(self) -> bool:
        try:
            with self._session() as session:
                row = session.scalar(
                    select(ResearchCollectStatus.cancel_requested).where(
                        ResearchCollectStatus.project_id == self.project_id
                    )
                )
                return bool(row)
        except Exception:  # noqa: BLE001 - 读不到就当没请求，别把收集搞挂
            logger.warning(
                "读取资料收集停止请求失败 project_id=%s", self.project_id, exc_info=True
            )
            return False

    def _write(
        self,
        status: str,
        detail: str,
        *,
        force: bool = False,
        reset_started: bool = False,
        clear_cancel: bool = False,
    ) -> None:
        # 项目被删/重建后旧任务不能再写：running 直接停，收尾状态也绝不落到复用同 id 的新项目上。
        if self.project_token and not self._project_alive():
            if status == "running":
                raise CollectCancelled(PROJECT_GONE_DETAIL)
            return
        # 停止检查放在节流之前：下载每一条公告都会走 note，最多再处理一条就能退出。
        # clear_cancel 用于新一轮启动 / 收尾：先清掉上一轮残留的暂停标记，不能被它挡住。
        if status == "running" and not clear_cancel and self._cancel_requested():
            raise CollectCancelled("已暂停：用户手动停止")
        now = time.monotonic()
        if not force and now - self._last_write < NOTE_THROTTLE_SECONDS:
            return
        self._last_write = now
        try:
            self._store_status(
                status,
                detail,
                reset_started=reset_started,
                clear_cancel=clear_cancel,
            )
        except SQLAlchemyError:
            logger.warning(
                "写入资料收集进度失败 project_id=%s", self.project_id, exc_info=True
            )

    def _store_status(
        self,
        status: str,
        detail: str,
        *,
        reset_started: bool,
        clear_cancel: bool,
    ) -> None:
        """写进度行；首次插入撞并发唯一约束时回滚重查再更新，不静默吞掉冲突。"""
        with self._session() as session:
            try:
                self._apply_status(
                    session,
                    status,
                    detail,
                    reset_started=reset_started,
                    clear_cancel=clear_cancel,
                    create=True,
                )
                session.commit()
            except IntegrityError:
                session.rollback()
                logger.info(
                    "资料收集进度行已被并发创建，改为更新 project_id=%s",
                    self.project_id,
                )
                self._apply_status(
                    session,
                    status,
                    detail,
                    reset_started=reset_started,
                    clear_cancel=clear_cancel,
                    create=False,
                )
                session.commit()

    def _apply_status(
        self,
        session: Session,
        status: str,
        detail: str,
        *,
        reset_started: bool,
        clear_cancel: bool,
        create: bool,
    ) -> None:
        row = session.scalar(
            select(ResearchCollectStatus).where(
                ResearchCollectStatus.project_id == self.project_id
            )
        )
        if row is None:
            if not create:
                logger.warning(
                    "资料收集进度行在并发收尾后仍不存在 project_id=%s",
                    self.project_id,
                )
                return
            row = ResearchCollectStatus(
                project_id=self.project_id,
                started_at=self.started_at,
            )
            session.add(row)
        row.status = status
        row.step = self.step
        row.total = len(STAGES)
        row.stage = self.stage
        row.detail = detail
        row.new_count = self.new_count
        row.skipped_count = self.skipped_count
        row.missing_count = self.missing_count
        if reset_started:
            row.started_at = self.started_at
        if clear_cancel:
            row.cancel_requested = False
        row.updated_at = _now()


def read_collect_status(session: Session, project_id: int) -> dict[str, Any]:
    """给接口用的一份完整进度；还没跑过时返回 idle。"""
    row = session.scalar(
        select(ResearchCollectStatus).where(
            ResearchCollectStatus.project_id == int(project_id)
        )
    )
    if row is None:
        return {
            "status": "idle",
            "running": False,
            "cancelling": False,
            "step": 0,
            "total": len(STAGES),
            "stage": "",
            "detail": "",
            "steps": STAGE_LABELS,
            "new_count": 0,
            "skipped_count": 0,
            "missing_count": 0,
            "started_at": None,
            "updated_at": None,
            "elapsed_seconds": 0,
        }
    started = _aware(row.started_at) or _now()
    updated = _aware(row.updated_at) or started
    cancelling = bool(row.cancel_requested) and row.status == "running"
    return {
        "status": "cancelling" if cancelling else row.status,
        "running": row.status == "running",
        "cancelling": cancelling,
        "step": row.step,
        "total": row.total or len(STAGES),
        "stage": row.stage or "",
        "detail": row.detail or "",
        "steps": STAGE_LABELS,
        "new_count": int(row.new_count or 0),
        "skipped_count": int(row.skipped_count or 0),
        "missing_count": int(row.missing_count or 0),
        "started_at": _iso(started),
        "updated_at": _iso(updated),
        "elapsed_seconds": max(0, int((_now() - started).total_seconds())),
    }


def request_collect_cancel(session: Session, project_id: int) -> bool:
    """请求暂停：只有 running 能停；重复点暂停是幂等的。"""
    row = session.scalar(
        select(ResearchCollectStatus).where(
            ResearchCollectStatus.project_id == int(project_id)
        )
    )
    if row is None or row.status != "running":
        return False
    if not row.cancel_requested:
        row.cancel_requested = True
        row.detail = "正在停止：当前步骤结束后退出"
        row.updated_at = _now()
        session.commit()
    return True


def claim_collect_start(project_id: int, user_id: int) -> bool:
    """原子占用该项目的收集任务（数据库层互斥）。

    - 已有 status == running：返回 False（接口层回 409，不起第二个任务）；
    - 否则把这一行（没有就新插一行）置为 running，并清掉上一轮残留的暂停标记；
    - 插入撞 (user_id, project_id) 唯一约束说明另一个请求抢先占用：回滚并返回 False，
      不吞异常、不覆盖对方刚写进去的 running。
    """
    pid = int(project_id)
    now = _now()
    session = SessionLocal()
    try:
        bind_user_scope(session, int(user_id))
        result = session.execute(
            update(ResearchCollectStatus)
            .where(ResearchCollectStatus.project_id == pid)
            .where(ResearchCollectStatus.status != "running")
            .values(
                status="running",
                step=0,
                total=len(STAGES),
                stage="准备",
                detail="已提交，正在准备收集资料",
                cancel_requested=False,
                new_count=0,
                skipped_count=0,
                missing_count=0,
                started_at=now,
                updated_at=now,
            )
        )
        if result.rowcount:
            session.commit()
            return True
        session.rollback()
        existing = session.scalar(
            select(ResearchCollectStatus.id).where(
                ResearchCollectStatus.project_id == pid
            )
        )
        if existing is not None:
            return False
        session.add(
            ResearchCollectStatus(
                project_id=pid,
                status="running",
                step=0,
                total=len(STAGES),
                stage="准备",
                detail="已提交，正在准备收集资料",
                cancel_requested=False,
                started_at=now,
                updated_at=now,
            )
        )
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            return False
        return True
    finally:
        session.close()


def mark_collect_interrupted(
    reason: str = "服务重启，资料收集任务已中断，请重新发起",
) -> int:
    """启动时把残留的 running 收尾：后台线程随进程一起消失，不能永远转圈。"""
    try:
        with SessionLocal() as session:
            user_ids = [
                int(uid) for (uid,) in session.execute(select(AuthUser.id)).all()
            ]
            if not user_ids:
                bind_owner_scope(session)
                return _mark_running_rows(session, reason)
            total = 0
            for uid in user_ids:
                bind_user_scope(session, uid)
                total += _mark_running_rows(session, reason)
            return total
    except Exception:  # noqa: BLE001 - 清理失败不能挡住服务启动
        logger.warning("清理中断的资料收集进度失败", exc_info=True)
        return 0


def _mark_running_rows(session: Session, reason: str) -> int:
    rows = list(
        session.scalars(
            select(ResearchCollectStatus).where(
                ResearchCollectStatus.status == "running"
            )
        ).all()
    )
    for row in rows:
        row.status = "interrupted"
        row.cancel_requested = False
        row.detail = reason
        row.updated_at = _now()
    session.commit()
    return len(rows)


# ---------------------------------------------------------------- 资料入库与去重


class _MaterialIndex:
    """项目里已有的资料：公告按 document_id / sha256 去重；易变资料按类别＋标题定位原条目更新。"""

    def __init__(self, session: Session, project_id: int) -> None:
        rows = list(
            session.scalars(
                select(ResearchMaterial).where(
                    ResearchMaterial.project_id == int(project_id)
                )
            ).all()
        )
        self.document_ids = {int(row.document_id) for row in rows if row.document_id}
        self.sha256s = {row.sha256 for row in rows if row.sha256}
        # 自动收集的易变资料（行情 / 指数 / 同业 / 行业 / 结构化财报）：没有公告引用、带入库内容；
        # 再次收集按 (category, title) 找到同一份原地更新，不按整份内容指纹另起一条。
        self.refreshable: dict[tuple[str, str], int] = {}
        for row in rows:
            if row.user_provided or row.document_id is not None or not row.content:
                continue
            key = (str(row.category or ""), str(row.title or ""))
            if key[0] and key[1]:
                self.refreshable.setdefault(key, int(row.id))

    def seen(self, *, document_id: int | None = None, sha256: str = "") -> bool:
        if document_id is not None and int(document_id) in self.document_ids:
            return True
        return bool(sha256) and sha256 in self.sha256s

    def add(self, payload: dict[str, Any], *, material_id: int | None = None) -> None:
        doc_id = payload.get("document_id")
        if doc_id is not None:
            self.document_ids.add(int(doc_id))
        fingerprint = str(payload.get("sha256") or "")
        if fingerprint:
            self.sha256s.add(fingerprint)
        if material_id is not None:
            key = (
                str(payload.get("category") or ""),
                str(payload.get("title") or ""),
            )
            if key[0] and key[1]:
                self.refreshable[key] = int(material_id)

    def find_refreshable(self, category: str, title: str) -> int | None:
        return self.refreshable.get((category, title))


def _save_material(
    session: Session,
    project_id: int,
    index: _MaterialIndex,
    payload: dict[str, Any],
    tracker: CollectProgress,
    *,
    refresh: bool = False,
) -> bool:
    """写一份资料进资料库；返回是否新增。

    - refresh=False（公告 / 定期报告）：同 document_id 或同指纹当已有，跳过不重复入库；
    - refresh=True（含价格与日期的易变资料）：按（类别＋标题）找到同一份自动收集的条目，
      原地更新来源、抓取时间、指纹与内容，不新增重复条目。
    """
    data = dict(payload)
    data["title"] = str(data.get("title") or "").strip()[:500]
    data["source"] = str(data.get("source") or "").strip()[:128]
    if refresh:
        existing_id = index.find_refreshable(
            str(data.get("category") or ""), data["title"]
        )
        if existing_id is not None:
            tracker.check_cancelled()
            research.update_material(
                session,
                existing_id,
                {
                    "category": data.get("category"),
                    "title": data["title"],
                    "source": data["source"],
                    "fetched_at": data.get("fetched_at"),
                    "url": data.get("url", ""),
                    "document_id": data.get("document_id"),
                    "file_path": data.get("file_path", ""),
                    "mime_type": data.get("mime_type", ""),
                    "size_bytes": data.get("size_bytes", 0),
                    "sha256": data.get("sha256", ""),
                    "evidence_level": data.get("evidence_level", "fact"),
                    "user_provided": bool(data.get("user_provided", False)),
                    "content": data.get("content", ""),
                },
            )
            return False
    doc_id = data.get("document_id")
    fingerprint = str(data.get("sha256") or "")
    if index.seen(document_id=doc_id, sha256=fingerprint):
        return False
    tracker.check_cancelled()
    created = research.create_material(session, project_id, **data)
    index.add(data, material_id=created.get("id") if refresh else None)
    return True


def _file_size(path: str | None) -> int:
    if not path:
        return 0
    try:
        file_path = Path(path)
        if file_path.is_file():
            return int(file_path.stat().st_size)
    except OSError:
        pass
    return 0


def _document_sha(doc: Document) -> str:
    if doc.sha256:
        return doc.sha256
    if doc.text_content:
        return _sha256_text(doc.text_content)
    return _sha256_text(f"{doc.source_url}|{doc.title}")


def _candidate(security: Security) -> SecurityCandidate:
    return SecurityCandidate(
        market=security.market,
        code=security.code,
        symbol=security.symbol,
        name=security.name,
        industry=security.industry,
        sector_template=security.sector_template,
    )


def _market_code(candidate: SecurityCandidate) -> str:
    if candidate.market == "A":
        prefix = "SH" if candidate.code[:1] in {"5", "6", "9"} else "SZ"
        return f"{prefix}{candidate.code}"
    return candidate.code


def _f10_url(candidate: SecurityCandidate) -> str:
    if candidate.market == "HK":
        return (
            "https://emweb.securities.eastmoney.com/PC_HKF10/NewFinancialAnalysis/index"
            f"?type=web&code={candidate.code}"
        )
    return (
        "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/Index"
        f"?type=web&code={_market_code(candidate)}"
    )


def _f10_company_url(candidate: SecurityCandidate) -> str:
    if candidate.market == "HK":
        return (
            "https://emweb.securities.eastmoney.com/PC_HKF10/CompanyProfile/index"
            f"?type=web&code={candidate.code}"
        )
    return (
        "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/Index"
        f"?type=web&code={_market_code(candidate)}"
    )


def _quote_page_url(candidate: SecurityCandidate) -> str:
    if candidate.market == "HK":
        return f"https://quote.eastmoney.com/hk/{candidate.code}.html"
    prefix = "sh" if candidate.code[:1] in {"5", "6", "9"} else "sz"
    return f"https://quote.eastmoney.com/{prefix}{candidate.code}.html"


def _quote_source_url(candidate: SecurityCandidate) -> str:
    try:
        symbol = tencent_symbol(candidate)
    except Exception:  # noqa: BLE001 - 拼不出腾讯代码时退回行情页
        return _quote_page_url(candidate)
    return f"https://qt.gtimg.cn/q={symbol}"


# ---------------------------------------------------------------- 各来源收集


def _collect_announcements(
    session: Session,
    settings: Settings,
    security: Security,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[int, int]:
    tracker.advance("announcements", f"收集 {security.symbol} 近四年公告与定期报告")
    since = date.today() - timedelta(days=COLLECT_WINDOW_DAYS)

    def on_progress(done: int, total: int, title: str) -> None:
        tracker.check_cancelled()
        tracker.note(f"公告第 {done}/{total} 条：{title[:36]}")

    _, warnings = collect_documents(
        session,
        settings,
        security,
        since=since,
        on_progress=on_progress,
    )
    tracker.check_cancelled()
    docs = list(
        session.scalars(
            select(Document)
            .where(Document.security_id == security.id)
            .order_by(Document.published_at.desc(), Document.id.desc())
        ).all()
    )
    # 只把「系统本来会下载原文的重大公告 + 定期报告」当资料；
    # 例行的月报表之类只有登记信息，不当成研究资料塞进资料库。
    library_docs = [
        doc
        for doc in docs
        if doc.doc_type != "announcement" or is_material_title(doc.title)
    ]
    downloaded = [doc for doc in library_docs if doc.text_content or doc.local_path]
    failed = [doc for doc in library_docs if not (doc.text_content or doc.local_path)]
    new = skipped = 0
    total = len(downloaded)
    for idx, doc in enumerate(downloaded, start=1):
        tracker.check_cancelled()
        tracker.note(f"资料入库第 {idx}/{total} 份：{doc.title[:36]}", force=True)
        periodic = effective_doc_type(doc) in (
            "annual_report",
            "interim_report",
            "quarterly_report",
        )
        local_path = doc.local_path or ""
        payload = {
            "category": "financial_report" if periodic else "announcement",
            "title": doc.title,
            "source": doc.source_name,
            "fetched_at": doc.fetched_at,
            "url": doc.source_url,
            "document_id": doc.id,
            "file_path": local_path,
            "mime_type": "application/pdf" if local_path.lower().endswith(".pdf") else "",
            "size_bytes": _file_size(local_path),
            "sha256": _document_sha(doc),
            "evidence_level": "fact",
            "user_provided": False,
            "content": "",
        }
        if _save_material(session, tracker.project_id, index, payload, tracker):
            new += 1
        else:
            skipped += 1
    if not library_docs:
        if warnings:
            missing.append(_missing_line("公告抓取", str(warnings[0])[:120]))
        else:
            missing.append(
                _missing_line(
                    "公告与定期报告", "本轮公告源没有返回可入库的公告或定期报告"
                )
            )
    elif failed:
        missing.append(
            _missing_line(
                "公告原文",
                f"{len(failed)} 份未读到原文（如：{failed[0].title[:40]}）",
            )
        )
    elif warnings:
        missing.append(_missing_line("公告抓取", str(warnings[0])[:120]))
    return new, skipped


def _collect_market(
    session: Session,
    security: Security,
    candidate: SecurityCandidate,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[MarketSnapshot | None, int, int]:
    tracker.advance("market", f"拉取 {security.symbol} 行情快照")
    snapshot: MarketSnapshot | None = None
    error = ""
    try:
        snapshot = fetch_market_snapshot(candidate)
    except Exception as exc:  # noqa: BLE001 - 主源失败退轻量源，都失败就进「还没查到」
        error = str(exc)
        try:
            snapshot = fetch_market_snapshot_light(candidate)
        except Exception as exc2:
            error = str(exc2)
    if snapshot is None:
        missing.append(_missing_line("行情快照", error[:120] or "数据源不可用"))
        return None, 0, 0
    tracker.check_cancelled()
    raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
    quote_source = str(raw.get("quote_source") or "")
    history_source = str(raw.get("history_source") or raw.get("source") or "")
    if quote_source == "tencent" or history_source in {"tencent", "tencent_quote"}:
        source = "腾讯行情"
    elif history_source:
        source = f"公开行情源（{history_source}）"
    else:
        source = "公开行情源"
    content = _json_content(snapshot.model_dump(mode="json"))
    payload = {
        "category": "market",
        # 标题保持稳定（as_of 放在内容里）：跨天 / 盘中重跑要原地更新同一条行情，不新增重复条目
        "title": f"{security.name}（{security.symbol}）行情快照",
        "source": source,
        "fetched_at": utcnow(),
        "url": _quote_source_url(candidate),
        "sha256": _sha256_text(content),
        "evidence_level": "fact",
        "user_provided": False,
        "content": content,
    }
    tracker.note("整理资料：行情快照", force=True)
    if _save_material(
        session, tracker.project_id, index, payload, tracker, refresh=True
    ):
        return snapshot, 1, 0
    return snapshot, 0, 1


def _collect_financials(
    security: Security,
    candidate: SecurityCandidate,
    snapshot: MarketSnapshot | None,
    session: Session,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[int, int]:
    tracker.advance("financials", f"抓取 {security.symbol} 结构化财报")
    last_price = snapshot.last_price if snapshot is not None else None
    total_shares = snapshot.total_shares if snapshot is not None else None
    try:
        data = fetch_financials(candidate, last_price, total_shares)
    except Exception as exc:  # noqa: BLE001 - 财报取不到就进「还没查到」
        missing.append(_missing_line("结构化财报", str(exc)[:120]))
        return 0, 0
    tracker.check_cancelled()
    if not data:
        missing.append(_missing_line("结构化财报", "数据源没有返回数据"))
        return 0, 0
    stale = bool(data.get("stale"))
    if stale:
        missing.append(
            _missing_line("结构化财报", "本次源取数失败，仅拿到缓存数据（可能不是最新）")
        )
    content = _json_content(data)
    payload = {
        "category": "financial_report",
        "title": f"{security.name}（{security.symbol}）结构化财报",
        "source": str(data.get("source") or "东方财富 F10"),
        "fetched_at": utcnow(),
        "url": _f10_url(candidate),
        "sha256": _sha256_text(content),
        "evidence_level": "unverified" if stale else "fact",
        "user_provided": False,
        "content": content,
    }
    tracker.note("整理资料：结构化财报", force=True)
    created = _save_material(
        session, tracker.project_id, index, payload, tracker, refresh=True
    )
    return (1, 0) if created else (0, 1)


def _collect_peers(
    session: Session,
    security: Security,
    candidate: SecurityCandidate,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[int, int]:
    tracker.advance("peers", f"抓取 {security.symbol} 同业比较")
    try:
        data = security_peers(session, security)
    except Exception as exc:  # noqa: BLE001 - 同业取不到就进「还没查到」
        missing.append(_missing_line("同业比较", str(exc)[:120]))
        return 0, 0
    tracker.check_cancelled()
    items = data.get("items") if isinstance(data, dict) else None
    if not items:
        reason = str((data or {}).get("warning") or "暂无同行业可比公司")
        missing.append(_missing_line("同业比较", reason[:120]))
        return 0, 0
    content = _json_content(data)
    payload = {
        "category": "industry_peer",
        "title": f"{security.name}（{security.symbol}）同业比较",
        "source": "东财行情与估值（同业比较）",
        "fetched_at": utcnow(),
        "url": _quote_page_url(candidate),
        "sha256": _sha256_text(content),
        "evidence_level": "fact",
        "user_provided": False,
        "content": content,
    }
    tracker.note("整理资料：同业比较", force=True)
    created = _save_material(
        session, tracker.project_id, index, payload, tracker, refresh=True
    )
    return (1, 0) if created else (0, 1)


def _collect_industry(
    session: Session,
    security: Security,
    candidate: SecurityCandidate,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[int, int]:
    tracker.advance("industry", f"抓取 {security.symbol} 行业归属")
    level1 = level2 = level3 = ""
    source = ""
    error = ""
    row = session.scalar(
        select(SecurityIndustry).where(
            SecurityIndustry.market == security.market,
            SecurityIndustry.code == security.code,
        )
    )
    if row is not None:
        level1 = row.level1 or ""
        level2 = row.level2 or ""
        level3 = row.level3 or ""
        source = row.source or ""
    if not level1 and row is None:
        if security.market == "A":
            try:
                levels = industry_levels().get(security.code)
            except Exception as exc:  # noqa: BLE001
                levels = None
                error = str(exc)
            if levels:
                level1 = levels[0] or ""
                level2 = levels[1] or ""
                level3 = levels[2] or ""
                source = "eastmoney"
        else:
            try:
                found = hk_company_profiles([security.code])
            except Exception as exc:  # noqa: BLE001
                found = {}
                error = str(exc)
            if found.get(security.code):
                level1 = found[security.code]
                source = "eastmoney"
    if not level1 and security.industry and security.industry != "未知":
        level1 = security.industry
        source = source or "securities"
    tracker.check_cancelled()
    if not level1:
        reason = error[:100] if error else "数据源未返回该标的的行业分类"
        missing.append(_missing_line("行业归属", reason))
        return 0, 0
    source_name = {
        "eastmoney": "东方财富 F10（申万行业/港股所属行业）",
        "ifind": "同花顺 iFinD（恒生行业）",
        "securities": "标的表已有行业",
    }.get(source, source or "公开数据源")
    content = _json_content(
        {
            "market": security.market,
            "code": security.code,
            "level1": level1,
            "level2": level2 or None,
            "level3": level3 or None,
            "source": source or "unknown",
        }
    )
    payload = {
        "category": "industry_peer",
        "title": f"{security.name}（{security.symbol}）行业归属",
        "source": source_name,
        "fetched_at": utcnow(),
        "url": _f10_company_url(candidate),
        "sha256": _sha256_text(content),
        "evidence_level": "fact",
        "user_provided": False,
        "content": content,
    }
    tracker.note("整理资料：行业归属", force=True)
    created = _save_material(
        session, tracker.project_id, index, payload, tracker, refresh=True
    )
    return (1, 0) if created else (0, 1)


def _collect_index(
    session: Session,
    security: Security,
    tracker: CollectProgress,
    index: _MaterialIndex,
    missing: list[str],
) -> tuple[int, int]:
    tracker.advance("index", "抓取官方指数对照")
    try:
        data = index_snapshot(session)
    except Exception as exc:  # noqa: BLE001 - 指数取不到就进「还没查到」
        missing.append(_missing_line("官方指数对照", str(exc)[:120]))
        return 0, 0
    tracker.check_cancelled()
    items: list[dict[str, Any]] = []
    if isinstance(data, dict):
        items = [
            item
            for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("market") == security.market
        ]
    if not items:
        missing.append(
            _missing_line("官方指数对照", f"{security.market} 市场没有返回指数数据")
        )
        return 0, 0
    new = skipped = 0
    unavailable: list[str] = []
    for item in items:
        tracker.check_cancelled()
        quote = item.get("quote") if isinstance(item.get("quote"), dict) else {}
        weights = item.get("weights") if isinstance(item.get("weights"), dict) else {}
        name = str(item.get("name") or item.get("code") or "指数")
        if (
            quote.get("status") == "unavailable"
            and weights.get("status") == "unavailable"
        ):
            unavailable.append(name)
            continue
        content = _json_content(item)
        quote_source = str(quote.get("source") or "新浪财经")
        weights_source = str(weights.get("source_name") or "")
        source = f"{quote_source} + {weights_source}" if weights_source else quote_source
        payload = {
            "category": "index",
            "title": f"官方指数对照：{name}（{item.get('code') or ''}）",
            "source": source,
            "fetched_at": utcnow(),
            "url": str(item.get("official_url") or ""),
            "sha256": _sha256_text(content),
            "evidence_level": "fact",
            "user_provided": False,
            "content": content,
        }
        tracker.note(f"整理资料：指数 {name}", force=True)
        if _save_material(
            session, tracker.project_id, index, payload, tracker, refresh=True
        ):
            new += 1
        else:
            skipped += 1
    if unavailable:
        missing.append(
            _missing_line("官方指数对照", f"{'、'.join(unavailable)} 暂不可用")
        )
    return new, skipped


def _finalize_missing(
    session: Session,
    project_id: int,
    tracker: CollectProgress,
    missing: list[str],
) -> int:
    tracker.advance("missing", "整理「还没查到」清单")
    tracker.check_cancelled()
    auto_lines: list[str] = []
    for line in [*KNOWN_UNAVAILABLE_LINES, *(missing or [])]:
        text = str(line).strip()
        if text and text not in auto_lines:
            auto_lines.append(text[:300])
    # 重新从库里读当前值再合并：生产会话 expire_on_commit=False，开头加载的对象是旧的，
    # 直接覆盖会把收集期间用户手写的备注丢掉。
    project = session.scalar(
        select(ResearchProject)
        .where(ResearchProject.id == int(project_id))
        .execution_options(populate_existing=True)
    )
    if project is not None and (
        not tracker.project_token or project_token_of(project) == tracker.project_token
    ):
        current_note = project.missing_note or ""
        project.missing_note = merge_missing_note(current_note, auto_lines)
        project.updated_at = utcnow()
        session.commit()
    return len(auto_lines)


# ---------------------------------------------------------------- 任务入口


def collect_research_materials(
    session: Session,
    settings: Settings,
    project_id: int,
    tracker: CollectProgress,
) -> dict[str, int]:
    """跑一轮资料收集：把能拿到的写进资料库，拿不到的写进「还没查到」。"""
    tracker.check_cancelled()
    project = session.scalar(
        select(ResearchProject)
        .where(ResearchProject.id == int(project_id))
        .execution_options(populate_existing=True)
    )
    if project is None:
        raise ValueError("研究项目不存在")
    security = session.get(Security, project.security_id)
    if security is None:
        raise ValueError("研究项目的标的已不存在")
    candidate = _candidate(security)
    index = _MaterialIndex(session, project.id)
    missing: list[str] = []
    tracker.note(f"开始收集 {security.name}（{security.symbol}）的可获取资料", force=True)
    new = skipped = 0
    n, s = _collect_announcements(session, settings, security, tracker, index, missing)
    new += n
    skipped += s
    snapshot, n, s = _collect_market(session, security, candidate, tracker, index, missing)
    new += n
    skipped += s
    n, s = _collect_financials(
        security, candidate, snapshot, session, tracker, index, missing
    )
    new += n
    skipped += s
    n, s = _collect_peers(session, security, candidate, tracker, index, missing)
    new += n
    skipped += s
    n, s = _collect_industry(session, security, candidate, tracker, index, missing)
    new += n
    skipped += s
    n, s = _collect_index(session, security, tracker, index, missing)
    new += n
    skipped += s
    missing_count = _finalize_missing(session, project.id, tracker, missing)
    return {"new": new, "skipped": skipped, "missing": missing_count}


def _update_project_after(
    session: Session,
    project_id: int,
    *,
    success: bool,
    collecting: bool = False,
    project_token: str | None = None,
) -> None:
    try:
        project = session.scalar(
            select(ResearchProject)
            .where(ResearchProject.id == int(project_id))
            .execution_options(populate_existing=True)
        )
        if project is None:
            return
        # 项目已删并复用同 id 时，旧任务不能改新项目的状态
        if project_token and project_token_of(project) != project_token:
            return
        if collecting:
            project.status = "collecting"
            project.updated_at = utcnow()
            session.commit()
            return
        if project.status == "collecting":
            project.status = "to_research"
        if success:
            project.last_researched_at = utcnow()
        project.updated_at = utcnow()
        session.commit()
    except Exception:  # noqa: BLE001 - 状态回写失败不盖掉任务结果
        logger.warning("回写研究项目状态失败 project_id=%s", project_id, exc_info=True)


def mark_project_collecting(
    session: Session, project_id: int, project_token: str | None = None
) -> None:
    """接口层发起收集时把项目状态标成「收集中」。"""
    _update_project_after(
        session,
        project_id,
        success=False,
        collecting=True,
        project_token=project_token,
    )


def run_research_collect_job(
    settings: Settings,
    project_id: int,
    user_id: int | None = None,
    project_token: str | None = None,
) -> None:
    session = SessionLocal()
    if user_id is not None:
        bind_user_scope(session, user_id)
    else:
        bind_owner_scope(session)
    run = JobRun(job_name=f"research_collect:{int(project_id)}")
    session.add(run)
    session.commit()
    tracker = CollectProgress(
        project_id, user_id=user_id, project_token=project_token
    )
    try:
        current_identity = _project_identity(session, project_id)
        if project_token is None:
            # 直接调用（测试 / 旧入口）时在这里记下项目身份，防中途删项目复用 id
            if current_identity is None:
                project_token = "__missing__"
                tracker.project_token = project_token
                raise CollectCancelled(PROJECT_GONE_DETAIL)
            project_token = current_identity
            tracker.project_token = project_token
        elif current_identity != project_token:
            # 接口已占用并确认过的项目在任务启动前被删 / 重建：不能再碰这个 id
            raise CollectCancelled(PROJECT_GONE_DETAIL)
        tracker.resume()
        mark_project_collecting(session, project_id, project_token=project_token)
        result = collect_research_materials(session, settings, project_id, tracker)
        detail = (
            f"收集完成：新增 {result['new']} 份资料，"
            f"跳过或更新 {result['skipped']} 份已有资料，"
            f"{result['missing']} 项还没查到"
        )
        run.status = "success"
        run.detail = detail
        tracker.finish(
            detail,
            new_count=result["new"],
            skipped_count=result["skipped"],
            missing_count=result["missing"],
        )
        _update_project_after(
            session, project_id, success=True, project_token=project_token
        )
    except CollectCancelled as exc:
        # 用户主动暂停不是失败；项目被删 / 重建导致的中止也同样收尾
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        cancel_detail = str(exc) or "已暂停：用户手动停止"
        run.status = "cancelled"
        run.detail = cancel_detail
        tracker.cancel(cancel_detail)
        _update_project_after(
            session, project_id, success=False, project_token=project_token
        )
    except Exception as exc:  # noqa: BLE001 - 失败要如实标出来
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        run.status = "failed"
        run.detail = str(exc)
        tracker.fail(str(exc))
        _update_project_after(
            session, project_id, success=False, project_token=project_token
        )
    finally:
        run.finished_at = utcnow()
        try:
            session.commit()
        except Exception:  # noqa: BLE001
            session.rollback()
        session.close()
