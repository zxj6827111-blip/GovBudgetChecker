"""复核生命周期：把"完成复核"从一次前端跳转变成可持久化的服务端事实。

问题是什么
----------
整改前，审核工作台的「完成复核」只在 ``pending == 0`` 时 ``router.push("/queue")``
——**没有任何后端写入**。刷新页面、重启服务之后，系统并不知道这份材料被复核过。
于是"复核完成"是一个只存在于那一刻的浏览器里的结论。

本模块提供唯一的状态变化入口（start / complete / invalidate / reopen / gate），
不允许把状态写入散落在多个路由里：状态机一旦有两处实现，就一定出现两个答案。

三层门禁
--------
1. **开复核门禁**：槽位有当前版本、该版本有可读的当前分析、身份与口径没有悬而未决；
2. **完成门禁**：在 (1) 的基础上，还要"版本没换""分析代际没变""问题都有人表过态"
   "检查覆盖可信且没有阻塞义务"；
3. **失效钩子**：版本指针推进、重新分析这两条路径主动让复核失效，
   而不是等下次打开页面才发现（"下次打开才发现"期间，页面会理直气壮地显示
   「已完成复核」，而它复核的已经不是当前这一版 / 这一代结果）。

双保险
------
每个读/写路径都会重新对照当前事实与会话上钉住的事实：

- ``GET`` / ``start``：发现活动会话钉的版本或代际与当前不符 → 就地失效并记审计；
- ``complete``：任何一项不符 → 409 + ``blockers``，**绝不**把结论写成完成；
- 失效钩子：在写入那一侧主动失效，让界面能立刻显示"需要重新复核"。

只有一层是不够的：懒失效保证正确性（最终一定拦得住），主动钩子保证可观测性
（用户不必等到重新打开页面才知道要重做）；两层都做，缺一层都会留下
"看起来正常但其实已经过期"的窗口。

LOCK ORDER（在 ``review_session_store`` 的全序之内）
---------------------------------------------------
    身份 advisory 锁 → material_slots → fiscal_document_versions
        → review_sessions → review_obligation_decisions（WP3-B）→ analysis_jobs

本模块严格遵守：先 ``lock_slot_row``（槽位行锁），再取活动会话行锁，
**在拿到这两把锁之后**才去读"当前分析代际"。顺序反过来（先读代际再加锁）
会留下一个窗口：重新分析在"读完代际"之后、"取会话锁"之前提交，
本次复核就把旧代际记成完成。相关的并发用例（complete 与重新分析竞争）
在真库上逐条验证。

补核决定（WP3-B）排在会话之后：它只在"槽位锁 + 会话锁"都已持有的事业内
写入，与完成判定天然同一把锁、同一个一致快照——补核与完成不可能出现
"写进去了但判定没看到"或反过来的窗口。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from src.db.transaction import in_transaction

from src.engine.check_obligations import (
    UNRESOLVED_OBLIGATION_STATUSES,
    get_obligation,
)
from src.schemas.material_detail import CoverageObligationItem
from src.services.obligation_finding_coverage import (
    cascade_root_issue_id,
    cascade_root_issue_ids,
    obligation_covered_by_finding,
)
from src.services.obligation_locations import (
    merge_locations,
    resolve_obligation_locations,
)
from src.schemas.material_slot import slot_identity_is_resolved
from src.schemas.review_lifecycle import (
    BLOCKER_ANALYSIS_BASIS_CHANGED,
    BLOCKER_ANALYSIS_NOT_COMPLETED,
    BLOCKER_ANALYSIS_UNAVAILABLE,
    BLOCKER_BLOCKING_OBLIGATIONS,
    BLOCKER_CALIBER_CONFLICT,
    BLOCKER_COVERAGE_UNAVAILABLE,
    BLOCKER_DOCUMENT_VERSION_CHANGED,
    BLOCKER_IDENTITY_UNRESOLVED,
    BLOCKER_NEEDS_REVIEW_FINDINGS,
    BLOCKER_NO_CURRENT_VERSION,
    BLOCKER_PENDING_FINDINGS,
    BLOCKER_REVIEW_ALREADY_COMPLETED,
    BLOCKER_REVIEW_NOT_STARTED,
    ERROR_COMPLETION_BLOCKED,
    ERROR_ANALYSIS_BASIS_REQUIRED,
    ERROR_ANALYSIS_BASIS_STALE,
    ERROR_OBLIGATION_DECISION_CONFLICT,
    ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
    ERROR_OBLIGATION_NOT_BLOCKING,
    ERROR_OBLIGATION_SCOPE_REQUIRED,
    ERROR_REVIEW_COMPLETED_LOCKED,
    ERROR_REVIEW_CONTEXT_MISMATCH,
    ERROR_REVIEW_CONTEXT_UNAVAILABLE,
    ERROR_REVIEW_LOCK_UNAVAILABLE,
    ERROR_REVIEW_NOT_ACTIVE,
    ERROR_REVIEW_WORKFLOW_CHANGED,
    ERROR_START_BLOCKED,
    INVALIDATION_REASON_ANALYSIS_BASIS_CHANGED,
    INVALIDATION_REASON_ANALYSIS_RESTARTED,
    INVALIDATION_REASON_DOCUMENT_VERSION_CHANGED,
    INVALIDATION_REASON_REVIEW_REOPENED,
    OBLIGATION_DECISION_NOT_APPLICABLE,
    OBLIGATION_DECISION_PENDING,
    OBLIGATION_DECISION_VERIFIED_ISSUE,
    OBLIGATION_DECISION_VERIFIED_OK,
    OBLIGATION_DECISIONS,
    RESOLVED_OBLIGATION_DECISIONS,
    REVIEW_STATUS_COMPLETED,
    RESOLVED_ISSUE_STATUSES,
    CompletionGate,
    CurrentAnalysisRef,
    ObligationDecisionData,
    ObligationDecisionRecord,
    ObligationCascadeGroup,
    ObligationCascadeItem,
    ObligationReviewBlock,
    ObligationReviewItem,
    ReviewBlocker,
    ReviewByJobData,
    ReviewContextData,
    ReviewHistoryItem,
    ReviewLifecycleData,
    ReviewMutationData,
    ReviewSessionSummary,
)
from src.services import review_context_query, review_obligation_store, review_session_store
from src.services.review_session_store import BASIS_TOKEN_SEPARATOR
from src.services.audit_log import append_audit_event
from src.services.material_detail_query_service import MaterialDetailQueryService, build_coverage
from src.services.material_slot_service import MaterialSlotService
from src.services.material_slot_status import (
    ANALYSIS_DONE,
    REVIEW_COMPLETED,
    REVIEW_IN_PROGRESS,
    REVIEW_REQUIRED,
)
from src.services.review_problem_set import (
    ReviewProblem,
    build_issue_counts,
    collect_review_problems,
)

logger = logging.getLogger(__name__)


class ReviewLifecycleError(HTTPException):
    """复核生命周期的业务错误。

    沿用仓库既有的 FastAPI ``detail`` 契约（§一百零五），但 ``detail`` 是一个
    **对象**而不是字符串：前端要按 ``error`` 分派、按 ``blockers`` 逐条渲染业务原因。
    只回一句 ``HTTP 409`` 等于把"为什么不能完成"这个唯一有价值的信息丢掉。

    状态码语义（§一百零六）：403 无权、404 不存在、409 有权限但业务状态不允许、
    422 参数、503 数据库不可用。本类只用于 409 与 403 这两类业务拒绝。
    """

    def __init__(
        self,
        status_code: int,
        error: str,
        message: str,
        *,
        blockers: Optional[List[ReviewBlocker]] = None,
        **extra: Any,
    ) -> None:
        detail: Dict[str, Any] = {"error": error, "message": message}
        if blockers:
            detail["blockers"] = [item.model_dump() for item in blockers]
        for key, value in extra.items():
            if value is not None:
                detail[key] = value
        super().__init__(status_code=status_code, detail=detail)
        self.error = error
        self.blockers = list(blockers or [])


@dataclass
class ReviewState:
    """一次门禁判定所需的全部事实。**只在同一事务、同一批锁之内构造。**"""

    slot_row: Dict[str, Any]
    slot_id: str
    analysis: review_context_query.ReviewAnalysis
    basis_token: Optional[str]
    active_session: Optional[Dict[str, Any]] = None
    completed_session: Optional[Dict[str, Any]] = None
    history: List[Dict[str, Any]] = field(default_factory=list)
    problems: List[ReviewProblem] = field(default_factory=list)
    decisions: Dict[str, str] = field(default_factory=dict)
    #: 门禁判定所用的"问题集合快照"指纹（workflow 决定 + legacy 忽略清单）。
    #: 落编辑锁时用它做 CAS：只有集合没变才允许宣告复核完成。
    problem_snapshot_token: str = ""
    source_grouping: Optional[Dict[str, Any]] = None
    grouped_decisions: List[Dict[str, Any]] = field(default_factory=list)
    coverage_available: bool = False
    coverage_blocking_total: Optional[int] = None
    #: 当前分析代际上的覆盖台账实例（obligation ledger 的逐项）。WP3-B 起，
    #: 完成门禁与人工补核都从这里取"哪些义务阻塞"——只允许这一处解析，
    #: 各处自行重算必然漂移（任务书 §十六）。
    coverage_items: List[CoverageObligationItem] = field(default_factory=list)
    #: 当前**有效会话**（进行中，否则当前代际上已完成）的人工补核决定，
    #: ``{obligation_id: 决定行}``。会话失效后旧决定留在库里供审计，
    #: 但不再出现在这里——门禁只读"这一次复核"的结论。
    obligation_decisions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: R5（2026-11-20）：同一义务下按原文位置/科目范围分别表态的决定，
    #: ``{obligation_id: {scope_key: 决定行}}``。同页两科目的两处阻塞必须
    #: 各自表态，不能共用一条 obligation_id 决定。
    scoped_decisions: Dict[str, Dict[str, Dict[str, Any]]] = field(default_factory=dict)
    #: 当前分析落库的未完成检查分组快照（含稳定 ``decision_scope``）。
    unfinished_groups: List[Dict[str, Any]] = field(default_factory=list)


# ---- 事实装载 ---------------------------------------------------------------


async def _load_state(
    conn: Any,
    slot_id: str,
    *,
    lock_slot: bool,
    lock_session: bool = False,
) -> Optional[ReviewState]:
    """装载门禁所需的全部事实。

    ``lock_slot=True`` 时先取槽位行锁（所有写路径必须为真）。锁顺序见模块顶部：
    槽位行锁是这里的第一把锁，之后才读分析代际——顺序反了就会出现
    "读完代际、再加会话锁"的窗口（重新分析在窗口里提交，本次复核把旧代际记成完成）。
    """
    if lock_slot:
        locked = await review_session_store.lock_slot_row(conn, slot_id)
        if locked is None:
            return None
    slot_row = await review_context_query.load_slot_row_for_review(conn, slot_id)
    if slot_row is None:
        return None

    analysis = await review_context_query.resolve_current_analysis(conn, slot_row)
    basis_token = (
        review_session_store.build_analysis_basis_token(
            analysis.job_uuid, analysis.analysis_revision
        )
        if analysis.job_uuid
        else None
    )

    active = await review_session_store.get_active_session(
        conn, slot_id, for_update=lock_session
    )
    completed = (
        await review_session_store.get_latest_completed_session(
            conn, slot_id, basis_token=basis_token
        )
        if basis_token
        else None
    )
    history = await review_session_store.list_history(conn, slot_id)

    state = ReviewState(
        slot_row=slot_row,
        slot_id=str(slot_row.get("slot_id") or slot_id),
        analysis=analysis,
        basis_token=basis_token,
        active_session=active,
        completed_session=completed,
        history=history,
    )
    await run_in_threadpool(_load_problem_set_and_coverage, state)
    await _load_obligation_decisions(conn, state)
    return state


@dataclass
class _CommitEffects:
    """**PostgreSQL 提交成功之后**才允许执行的外部副作用。

    为什么必须把它们与数据库写入分开
    --------------------------------
    复核涉及三种存储，它们之间**没有**也**无法有**共同的原子事务：

    ==============================  ====================================
    存储                             内容
    ==============================  ====================================
    PostgreSQL                      ``review_sessions`` / ``material_slots``
                                    / ``analysis_jobs``
    文件 ``.issue_workflow.json``     ``review_locks``（复核完成后问题不可改）
    JSONL ``admin-actions.jsonl``     审计事件
    ==============================  ====================================

    ``conn.transaction()`` 只管第一行。把文件写入放进事务体内执行，会得到两种
    说谎的状态：DB 回滚了但文件已经改了（一个孤儿编辑锁把问题永久锁住），
    或者 DB 提交失败但审计里已经写了"复核完成"。

    因此本轮的规则是：

    **事务内只做数据库事实；文件副作用一律在提交成功之后执行。**

    唯一的例外是 ``lock_writes``：编辑锁必须在事务内写，因为它的失败必须
    让整个复核失败（fail-closed，见 ``_set_workflow_lock_or_raise``）；
    代价是"锁写了、提交失败"这个反向窗口，由提交失败时的
    ``clear_review_lock_if_matches`` 精确补偿。
    """

    #: 需要在事务内落下的编辑锁（失败即中止复核）。每项记录它的
    #: (job_id, review_session_id, analysis_basis_token)，供补偿时精确比较。
    lock_writes: List[Dict[str, Any]] = field(default_factory=list)
    #: 提交成功后才清除的编辑锁（每项含 job_uuid / review_session_id /
    #: analysis_basis_token，供精确比较；不带身份就清等于可能误删别人的锁）
    lock_clears: List[Dict[str, Any]] = field(default_factory=list)
    #: 提交成功后才写的业务成功审计
    audits: List[Dict[str, Any]] = field(default_factory=list)


@asynccontextmanager
async def _mutation_scope(conn: Any, effects: _CommitEffects):
    """复核写路径的事务范围：提交成功后执行文件副作用，提交失败则精确补偿。

    用法::

        effects = _CommitEffects()
        async with _mutation_scope(conn, effects):
            ... 只写数据库；需要锁时调 _set_workflow_lock_or_raise(effects, ...) ...
        # 到这里 PostgreSQL 已提交，文件副作用（清锁 / 审计）已执行

    提交失败（或事务体抛错）时：**不执行**任何 clears/audits，并把事务内已经
    写下的编辑锁按 session + basis 精确补偿掉——否则会留下"数据库说没复核、
    文件说已复核"的孤儿锁。

    已知边界：若调用方**自己**已经开了外层事务，本层不再开启新事务（`transaction_scope`
    直接复用），此时真正的提交时点由调用方掌握，文件副作用会提前到本层退出时执行。
    生产入口（路由）都在自动提交连接上调用，不存在这个情况；
    服务层自持事务边界也正是为了让"提交时点"这件事不必依赖调用方的记性。
    """
    try:
        async with review_session_store.review_transaction(conn):
            yield effects
    except BaseException:
        await run_in_threadpool(_compensate_lock_writes, effects)
        raise
    await run_in_threadpool(_run_post_commit_effects, effects)


def _run_post_commit_effects(effects: _CommitEffects) -> None:
    """执行提交后的文件副作用。两者都**不能**反向影响已经提交的数据库结论。"""
    for identity in effects.lock_clears:
        # 清锁失败是 fail-closed 方向：锁留着，用户暂时改不了问题（可重开复核），
        # 而不会出现"数据库说复核已失效、文件却把问题解锁了"。只记运维错误。
        #
        # 按 (job, session, basis) 精确比较：并发下文件里可能已经是**另一个会话**
        # 的锁，无条件按 job 清会把别人那条安全约束一起删掉。
        _clear_workflow_lock_if_matches(
            str(identity.get("job_uuid") or ""),
            review_session_id=str(identity.get("review_session_id") or ""),
            analysis_basis_token=str(identity.get("analysis_basis_token") or ""),
        )
    for event in effects.audits:
        _append_audit_best_effort(event)


def _compensate_lock_writes(effects: _CommitEffects) -> None:
    """DB 未提交 → 把本次写下的编辑锁按 session + basis 精确清掉。

    不能无条件按 job_id 清：并发下另一个会话可能已经写下它自己的锁，
    无条件清会把后来那次复核的安全约束一起删掉。
    """
    from src.services import issue_workflow_store

    for lock in effects.lock_writes:
        try:
            cleared = issue_workflow_store.clear_review_lock_if_matches(
                str(lock.get("job_uuid") or ""),
                review_session_id=lock.get("review_session_id"),
                analysis_basis_token=lock.get("analysis_basis_token"),
            )
        except Exception:  # noqa: BLE001 - 补偿是尽力而为，失败要让运维看见
            logger.exception(
                "Failed to compensate review lock after rollback for job %s",
                str(lock.get("job_uuid") or ""),
            )
            continue
        if cleared:
            logger.warning(
                "Compensated review lock after failed commit (job %s, session %s)",
                str(lock.get("job_uuid") or ""),
                str(lock.get("review_session_id") or ""),
            )


def _issue_decision_snapshot(job_uuid: str) -> Dict[str, Any]:
    """该任务当前的问题集合快照：``{decisions, ignored_issue_ids, token}``。

    调用方（``_load_problem_set``）只用它的 ``decisions`` 与 ``token``。
    读取发生在 ``issue_workflow_store`` 的文件锁之内，因此"决定"与"忽略清单"
    是同一时刻的一致视图。读不到时返回空快照 + 空 token：
    空 token 会让落锁时的 CAS 必然冲突（fail-closed），而不是把"读不到"当成"没问题"。
    """
    from src.services import issue_workflow_store

    try:
        return issue_workflow_store.get_job_problem_snapshot(job_uuid)
    except Exception:  # noqa: BLE001 - 读不到就按空快照 + 空 token 处理（fail-closed）
        logger.warning("Failed to read problem snapshot for job %s", job_uuid, exc_info=True)
        return {"decisions": {}, "ignored_issue_ids": [], "token": ""}


_DEFAULT_ISSUE_DECISION_SNAPSHOT = _issue_decision_snapshot


def load_worklist_problem_snapshots(job_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """批量读取多份材料的复核问题快照，避免清单接口逐条加锁与重读状态文件。"""
    unique_ids = list(dict.fromkeys(str(job_id or "").strip() for job_id in job_ids if str(job_id or "").strip()))
    if not unique_ids:
        return {}
    if _issue_decision_snapshot is not _DEFAULT_ISSUE_DECISION_SNAPSHOT:
        return {job_id: _issue_decision_snapshot(job_id) for job_id in unique_ids}
    from src.services import issue_workflow_store

    try:
        return issue_workflow_store.get_jobs_problem_snapshots(unique_ids)
    except Exception:  # noqa: BLE001 - 读不到就按空快照 + 空 token 处理（fail-closed）
        logger.warning("Failed to batch read problem snapshots", exc_info=True)
        return {
            job_id: {"decisions": {}, "ignored_issue_ids": [], "token": ""}
            for job_id in unique_ids
        }


def _load_problem_set_and_coverage(state: ReviewState) -> None:
    _load_problem_set(state)
    _load_coverage(state)


def _load_problem_set(
    state: ReviewState, *, decision_snapshot: Optional[Dict[str, Any]] = None
) -> None:
    """装载复核问题集合与工作流决定。

    问题集合的计算放在服务端**唯一**一处（``review_problem_set``），
    决定来自 ``issue_workflow_store``（问题人工处理的持久化来源）。
    两者合起来就是"还有哪些问题没有人表过态"。
    """
    job_uuid = str(state.analysis.job_uuid or "")
    if not job_uuid:
        return
    result_row = state.analysis.result_row or {}
    snapshot = decision_snapshot if decision_snapshot is not None else _issue_decision_snapshot(job_uuid)
    ignored = list(snapshot.get("ignored_issue_ids") or [])
    grouping = snapshot.get("source_grouping")
    if grouping and grouping.get("analysis_revision") != result_row.get("current_fact_revision_id"):
        # 旧库可能只保留分析序号，未绑定原始报告版本时保留现有问题集合。
        grouping = None
    problems = collect_review_problems(
        job_uuid=job_uuid, source_grouping=grouping,
        ai_findings=result_row.get("ai_findings"),
        rule_findings=result_row.get("rule_findings"),
        merged_result=result_row.get("merged_result"),
        structured_ingest=state.analysis.structured_ingest,
        ignored_issue_ids=ignored,
    )
    state.problems = problems
    state.source_grouping = grouping
    state.grouped_decisions = list(snapshot.get("grouped_decisions") or []) if grouping else []
    state.decisions = dict(snapshot.get("decisions") or {})
    state.problem_snapshot_token = str(snapshot.get("token") or "")


def _ignored_issue_ids(job_uuid: str) -> List[str]:
    """任务目录里的 legacy 忽略清单（``ignored_issue_ids``）。

    必须读它，否则门禁与工作台的**可见集合**不一致：工作台会把这些条目
    过滤掉（页面看不到），门禁却仍要求有人处理，用户就会遇到
    "页面上根本没有这条问题，却永远完不成复核"的死局。

    取不到（目录不存在、格式损坏）时返回空列表：宁可多要一个人工表态，
    也不能因为读不到忽略清单就静默放行。
    """
    try:
        from api import runtime

        job_dir = runtime.UPLOAD_ROOT / str(job_uuid)
        return sorted(str(item) for item in runtime.read_ignored_issue_ids(job_dir))
    except Exception:  # noqa: BLE001 - 忽略清单不是关键路径，读不到按"没有"处理
        logger.warning("Failed to read ignored issue ids for job %s", job_uuid, exc_info=True)
        return []


def _issue_decisions(job_uuid: str) -> Dict[str, str]:
    """该任务上所有已表态的问题状态（``{issue_id: status}``）。

    只读，不做权限过滤——调用方已经完成授权（路由层先判槽位可访问）。
    """
    from src.services import issue_workflow_store

    try:
        return issue_workflow_store.get_job_issue_decisions(job_uuid)
    except Exception:  # noqa: BLE001 - 读不到决定时按"都没表态"处理（fail-closed）
        logger.warning("Failed to read issue decisions for job %s", job_uuid, exc_info=True)
        return {}


def _load_coverage(state: ReviewState) -> None:
    """装载检查覆盖（obligation ledger）。

    取不到就是"不可用"，不是"0 条阻塞"。这两者在数字上不能长得一样：
    把未知读成零正是本项目反复出现的假完成来源（§四十六）。

    ``coverage_items`` 与计数在同一次解析里落定：门禁的"哪些义务待补核"
    与补核接口的"这条义务能不能表态"必须看到同一份清单。
    """
    coverage = build_coverage(state.analysis.result_meta.get("obligation_coverage"))
    state.coverage_available = bool(coverage.available)
    state.coverage_items = list(coverage.items) if coverage.available else []
    if coverage.available and coverage.summary is not None:
        state.coverage_blocking_total = coverage.summary.blocking_total
    raw_groups = state.analysis.result_meta.get("unfinished_check_groups")
    state.unfinished_groups = [
        dict(group) for group in raw_groups or [] if isinstance(group, dict)
    ] if isinstance(raw_groups, list) else []


async def _load_obligation_decisions(conn: Any, state: ReviewState) -> None:
    """装载**当前有效会话**的人工补核决定（WP3-B）。

    有效会话 = 进行中的会话，否则当前分析代际上最近一条已完成会话。
    故意不按 (obligation_id, job_uuid) 聚合历史：上一次复核的补核结论
    不能漏进这一次——同一份材料可能有多个分析代际，决定属于"哪一次复核"
    必须毫不含糊（任务书 §十）。

    R5：带 ``scope_key`` 的决定进入 ``scoped_decisions``；旧的无范围决定
    保留在 ``obligation_decisions``，只在单处/旧分析时兜底。
    """
    effective = state.active_session or state.completed_session
    if effective is None:
        state.obligation_decisions = {}
        state.scoped_decisions = {}
        return
    rows = await review_obligation_store.list_session_decisions(
        conn, effective.get("review_session_id")
    )
    state.obligation_decisions = {}
    state.scoped_decisions = {}
    for row in rows:
        obligation_id = str(row.get("obligation_id") or "")
        if not obligation_id:
            continue
        scope_key = str(row.get("scope_key") or "")
        if scope_key:
            state.scoped_decisions.setdefault(obligation_id, {})[scope_key] = row
        else:
            state.obligation_decisions[obligation_id] = row


# ---- 门禁（纯函数，输入即事实） ---------------------------------------------


def _slot_identity_resolved(slot_row: Dict[str, Any]) -> bool:
    return bool(
        slot_identity_is_resolved(
            subject_org_id=slot_row.get("subject_org_id"),
            subject_kind=slot_row.get("subject_kind"),
            material_scope=slot_row.get("material_scope"),
            report_kind=slot_row.get("report_kind"),
            fiscal_year=slot_row.get("fiscal_year"),
            mapping_key=slot_row.get("mapping_key"),
        )
    )


def _problem_blockers(problems: List[ReviewProblem], decisions: Dict[str, str]) -> List[ReviewBlocker]:
    """按问题的人工处理状态统计阻塞项。

    三个终态（confirmed / no_issue / in_package）视为已解决；
    ``pending``（含**完全没有记录**）与 ``needs_review`` 全部阻塞。
    "数据库里没有这一行"绝不能被读成"已完成"——它只说明没有人表过态。
    """
    pending = 0
    needs_review = 0
    from src.services.review_problem_set import problem_status

    for problem in problems:
        if not problem.is_blocking_candidate:
            continue
        status = problem_status(problem, decisions)
        if status in RESOLVED_ISSUE_STATUSES:
            continue
        if status == "needs_review":
            needs_review += 1
        else:
            # ``pending`` 以及**任何**未知/未表态的取值都计入待处理：
            # 数据库里没有这一行不等于已完成，把不认识的值当成"已解决"
            # 等于让一个拼错的状态码静默放行复核。
            pending += 1

    blockers: List[ReviewBlocker] = []
    if pending:
        blockers.append(ReviewBlocker(code=BLOCKER_PENDING_FINDINGS, count=pending))
    if needs_review:
        blockers.append(ReviewBlocker(code=BLOCKER_NEEDS_REVIEW_FINDINGS, count=needs_review))
    return blockers


def _unresolved_obligations(state: ReviewState) -> List[CoverageObligationItem]:
    """引擎判定阻塞且未完成的义务（未做同源问题去重前的原始集合）。"""
    return [
        item
        for item in state.coverage_items
        if item.blocks_gate and item.status in UNRESOLVED_OBLIGATION_STATUSES
    ]


def _cascade_visible_issue_ids(state: ReviewState) -> set[str]:
    # 只有能在工作台处理的问题才能承接补核；识别诊断没有可表态的问题卡。
    return {issue_id for problem in state.problems for issue_id in
            (problem.issue_id, *(problem.member_issue_ids if problem.grouping_proof else ()))}


def _blocking_obligations(state: ReviewState) -> List[CoverageObligationItem]:
    """补核待办：未完成的阻塞义务，去掉已被同源正式问题覆盖的副本。

    为什么去重：同一根因（如 T5 款名旧称）已经作为正式问题出现在问题清单里，
    义务只是"因为名称对不上所以金额绑不上"。两条都进补核队列会让用户对
    同一件事表态两次。被覆盖的义务不再阻塞门禁；问题本身仍留在问题清单里，
    由人工按问题流程处理一次。

    与 ``check_obligations._build_summary`` 的 ``blocking`` 口径保持一致：
    ``blocks_gate`` 且状态落在未完成集合里；门禁统计从这里出数，
    保证页面上"待补核清单"与 409 的 ``count`` 说的是同一批条目。
    """
    return blocking_coverage_obligations(
        state.coverage_items,
        state.analysis.result_row,
        visible_issue_ids=_cascade_visible_issue_ids(state),
        structured_ingest=state.analysis.structured_ingest,
    )


def blocking_coverage_obligations(
    items: List[CoverageObligationItem],
    result_row: Any,
    *,
    visible_issue_ids: Iterable[str],
    structured_ingest: Any = None,
) -> List[CoverageObligationItem]:
    """门禁与列表共用的补核清单：阻塞且未完成、未被同源正式问题覆盖的义务。

    审核台把这些条目列在「必须处理」的“未能自动核对”里；列表摘要用同一函数
    计数，两处数字才能对上。
    """
    visible = set(visible_issue_ids)
    return [
        item
        for item in items
        if item.blocks_gate
        and item.status in UNRESOLVED_OBLIGATION_STATUSES
        and not obligation_covered_by_finding(item, result_row, visible_issue_ids=visible)
        and cascade_root_issue_id(
            item,
            result_row,
            visible_issue_ids=visible,
            structured_ingest=structured_ingest,
        ) is None
    ]


def cascaded_coverage_obligations(
    items: List[CoverageObligationItem],
    result_row: Any,
    *,
    visible_issue_ids: Iterable[str],
    structured_ingest: Any = None,
) -> Dict[str, List[CoverageObligationItem]]:
    """缺表/空表/表格读取异常的连带核对：根问题 issue id → 因它做不下去的阻塞义务。

    这些义务不进「必须处理」（见 ``blocking_coverage_obligations``），由审核台
    挂在根问题下面展示；根问题处理了，连带项随之了结。
    """
    visible = set(visible_issue_ids)
    grouped: Dict[str, List[CoverageObligationItem]] = {}
    for item in items:
        if not item.blocks_gate or item.status not in UNRESOLVED_OBLIGATION_STATUSES:
            continue
        if obligation_covered_by_finding(item, result_row, visible_issue_ids=visible):
            continue
        for root in cascade_root_issue_ids(
            item,
            result_row,
            visible_issue_ids=visible,
            structured_ingest=structured_ingest,
        ):
            grouped.setdefault(root, []).append(item)
    return grouped


def required_obligation_scopes(state: ReviewState) -> Dict[str, List[str]]:
    """同一义务下需要分别表态的原文位置范围（R5）。

    只取真正阻塞完成的组；没有任何分组快照的旧分析返回空，门禁沿用
    义务级决定，保持旧结果可读。
    """
    required: Dict[str, List[str]] = {}
    for group in state.unfinished_groups:
        if not isinstance(group, dict) or not group.get("blocks_completion"):
            continue
        scope = str(group.get("decision_scope") or "")
        if not scope:
            continue
        for obligation_id in group.get("blocking_obligation_ids") or []:
            required.setdefault(str(obligation_id), []).append(scope)
    return {key: sorted(set(values)) for key, values in required.items()}


def obligation_decision_resolved(
    obligation_id: str,
    decisions: Dict[str, Dict[str, Any]],
    *,
    required_scopes: Optional[Sequence[str]] = None,
    scoped_decisions: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """一条义务是否已被人工处理（含 R5 位置范围判定）。"""
    scopes = list(required_scopes or [])
    scoped = scoped_decisions or {}

    def resolved(row: Optional[Dict[str, Any]]) -> bool:
        current = str((row or {}).get("decision") or "").strip()
        return current in RESOLVED_OBLIGATION_DECISIONS

    if len(scopes) > 1:
        # 多处独立阻塞：每一处都必须有自己的表态；义务级决定不能替代。
        return all(resolved(scoped.get(scope)) for scope in scopes)
    if len(scopes) == 1:
        return resolved(scoped.get(scopes[0])) or resolved(decisions.get(obligation_id))
    return resolved(decisions.get(obligation_id))


def _unhandled_obligations(state: ReviewState) -> List[CoverageObligationItem]:
    """尚未被人工处理的阻塞义务（完成门禁 WP3-B 口径的唯一判据）。

    ``verified_ok`` / ``verified_issue`` / ``not_applicable`` 算已处理；
    ``pending``、**没有决定记录**、以及任何未知决定值全部阻塞——
    与 ``_problem_blockers`` 同一条纪律：把不认识的值当成"已解决"，
    等于让一个拼错的状态码静默放行复核。
    """
    return unhandled_coverage_obligations(
        _blocking_obligations(state),
        state.obligation_decisions,
        required_scopes=required_obligation_scopes(state),
        scoped_decisions=state.scoped_decisions,
    )


def unhandled_coverage_obligations(
    items: List[CoverageObligationItem],
    decisions: Dict[str, Dict[str, Any]],
    *,
    required_scopes: Optional[Dict[str, Sequence[str]]] = None,
    scoped_decisions: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
) -> List[CoverageObligationItem]:
    """复核门禁与主管统计复用同一未完成判据，避免客户看到虚假的零待办。"""
    scope_map = required_scopes or {}
    scoped_map = scoped_decisions or {}
    unhandled: List[CoverageObligationItem] = []
    for item in items:
        if not item.blocks_gate or item.status not in UNRESOLVED_OBLIGATION_STATUSES:
            continue
        if not obligation_decision_resolved(
            item.obligation_id,
            decisions,
            required_scopes=scope_map.get(item.obligation_id),
            scoped_decisions=scoped_map.get(item.obligation_id),
        ):
            unhandled.append(item)
    return unhandled


async def effective_scope_decisions_for_jobs(
    conn: Any, basis_tokens: Sequence[str]
) -> Dict[str, Dict[str, Dict[str, str]]]:
    """队列徽标批量读取范围决定（R5-B，2026-11-20 复审）。

    处理队列的“X 处需人工核对”按**当前分析代际的有效会话**取范围决定，
    与完成门禁同一口径：进行中的会话优先，其次同代际最近完成；旧代际
    会话的决定不参与。返回 ``{job_uuid: {obligation_id: {scope_key: decision}}}``。
    """
    tokens = [str(token or "").strip() for token in basis_tokens]
    tokens = [token.rpartition(":")[0] for token in tokens]
    tokens = [token for token in tokens if token]
    if not tokens:
        return {}
    rows = await conn.fetch(
        """
        WITH effective AS (
            SELECT DISTINCT ON (rs.analysis_basis_token)
                rs.analysis_basis_token,
                rs.id::text AS session_id
            FROM review_sessions rs
            WHERE rs.analysis_basis_token LIKE ANY($1::text[])
              AND rs.status <> 'invalidated'
            ORDER BY rs.analysis_basis_token,
                CASE rs.status WHEN 'in_progress' THEN 0 WHEN 'completed' THEN 1 ELSE 2 END,
                rs.started_at DESC NULLS LAST
        )
        SELECT e.analysis_basis_token, d.obligation_id, d.scope_key, d.decision
        FROM review_obligation_decisions d
        JOIN effective e ON e.session_id = d.review_session_id::text
        """,
        [f"{job_id}:%" for job_id in tokens],
    )
    result: Dict[str, Dict[str, Dict[str, str]]] = {}
    for row in rows:
        token = str(row.get("analysis_basis_token") or "")
        job_uuid, _, _ = token.rpartition(BASIS_TOKEN_SEPARATOR)
        if not job_uuid:
            continue
        obligation = str(row.get("obligation_id") or "")
        if not obligation:
            continue
        scope = str(row.get("scope_key") or "")
        result.setdefault(job_uuid, {}).setdefault(obligation, {})[scope] = str(
            row.get("decision") or ""
        )
    return result


def evaluate_start_gate(state: ReviewState) -> CompletionGate:
    """开复核门禁（§三十）：只要求当前分析存在且已完成。"""
    blockers: List[ReviewBlocker] = []

    if (
        state.analysis.document_version_id is None
        and state.slot_row.get("current_document_version_id") is None
    ):
        blockers.append(ReviewBlocker(code=BLOCKER_NO_CURRENT_VERSION))
    if state.analysis.job_uuid is None:
        blockers.append(ReviewBlocker(code=BLOCKER_ANALYSIS_UNAVAILABLE))
    elif not state.analysis.completed:
        blockers.append(ReviewBlocker(code=BLOCKER_ANALYSIS_NOT_COMPLETED))

    return CompletionGate(can_complete=not blockers, blockers=blockers)


def evaluate_completion_gate(state: ReviewState) -> CompletionGate:
    """完成门禁：只校验版本一致性、分析完成与系统检出问题的处理状态。"""
    blockers: List[ReviewBlocker] = []

    active = state.active_session
    current_version = state.slot_row.get("current_document_version_id")
    if active is not None:
        active_version = active.get("document_version_id")
        if current_version is None or int(active_version or 0) != int(current_version):
            blockers.append(ReviewBlocker(code=BLOCKER_DOCUMENT_VERSION_CHANGED))
        elif state.basis_token and active.get("analysis_basis_token") != state.basis_token:
            blockers.append(ReviewBlocker(code=BLOCKER_ANALYSIS_BASIS_CHANGED))
    elif state.completed_session is None:
        blockers.append(ReviewBlocker(code=BLOCKER_REVIEW_NOT_STARTED))

    if state.analysis.job_uuid is None:
        blockers.append(ReviewBlocker(code=BLOCKER_ANALYSIS_UNAVAILABLE))
    elif not state.analysis.completed:
        blockers.append(ReviewBlocker(code=BLOCKER_ANALYSIS_NOT_COMPLETED))

    blockers.extend(_problem_blockers(state.problems, state.decisions))

    # 2026-11-19：队列/复核页的“需人工核对”与完成门禁必须同口径。已被
    # 同源正式问题覆盖或由根问题连带处理的义务不阻断；其余未完成阻塞义务
    # 逐条阻断完成，避免页面写着“需人工核对”却能直接完成复核。
    unhandled_obligations = _unhandled_obligations(state)
    if unhandled_obligations:
        blockers.append(ReviewBlocker(
            code=BLOCKER_BLOCKING_OBLIGATIONS, count=len(unhandled_obligations)
        ))

    return CompletionGate(can_complete=not blockers, blockers=blockers)


# ---- 只读 -------------------------------------------------------------------


def _session_summary(row: Dict[str, Any]) -> ReviewSessionSummary:
    return ReviewSessionSummary(
        review_session_id=str(row.get("review_session_id") or ""),
        status=str(row.get("status") or ""),
        slot_id=str(row.get("slot_id") or ""),
        document_version_id=int(row.get("document_version_id") or 0),
        analysis_job_uuid=str(row.get("analysis_job_uuid") or ""),
        analysis_basis_token=str(row.get("analysis_basis_token") or ""),
        started_by=str(row.get("started_by") or ""),
        started_at=_iso(row.get("started_at")),
        completed_by=_opt_text(row.get("completed_by")),
        completed_at=_opt_iso(row.get("completed_at")),
        invalidated_at=_opt_iso(row.get("invalidated_at")),
        invalidated_reason=_opt_text(row.get("invalidated_reason")),
        review_result=dict(row.get("review_result") or {}),
    )


def _history_item(row: Dict[str, Any]) -> ReviewHistoryItem:
    return ReviewHistoryItem(
        review_session_id=str(row.get("review_session_id") or ""),
        status=str(row.get("status") or ""),
        document_version_id=int(row.get("document_version_id") or 0),
        analysis_job_uuid=str(row.get("analysis_job_uuid") or ""),
        analysis_basis_token=str(row.get("analysis_basis_token") or ""),
        started_by=str(row.get("started_by") or ""),
        started_at=_iso(row.get("started_at")),
        completed_by=_opt_text(row.get("completed_by")),
        completed_at=_opt_iso(row.get("completed_at")),
        invalidated_at=_opt_iso(row.get("invalidated_at")),
        invalidated_reason=_opt_text(row.get("invalidated_reason")),
    )


def _current_analysis_ref(state: ReviewState) -> CurrentAnalysisRef:
    return CurrentAnalysisRef(
        job_uuid=state.analysis.job_uuid,
        analysis_revision=state.analysis.analysis_revision,
        analysis_basis_token=state.basis_token,
        document_version_id=state.analysis.document_version_id,
        status=state.analysis.status,
        completed=state.analysis.completed,
        formal_issue_count=state.analysis.formal_issue_count,
    )


def _lifecycle_data(state: ReviewState) -> ReviewLifecycleData:
    return ReviewLifecycleData(
        slot_id=state.slot_id,
        current_document_version_id=(
            int(state.slot_row["current_document_version_id"])
            if state.slot_row.get("current_document_version_id") is not None
            else None
        ),
        current_analysis=_current_analysis_ref(state),
        current_session=(
            _session_summary(state.active_session) if state.active_session else None
        ),
        history=[_history_item(row) for row in state.history],
        completion_gate=evaluate_completion_gate(state),
        obligation_review=_obligation_review_block(state),
    )


def _obligation_review_block(state: ReviewState) -> "ObligationReviewBlock":
    """复核视角的补核待办清单：引擎判阻塞的义务 + 当前会话的人工决定。

    覆盖不可用时整体 ``available=False``（与 CoverageBlock 同一纪律：
    "没有覆盖记录"与"0 项待补核"在数字上不能长得一样）。
    """
    if not state.coverage_available:
        return ObligationReviewBlock(available=False, reason=BLOCKER_COVERAGE_UNAVAILABLE)
    raw_unresolved = _unresolved_obligations(state)
    blocking = _blocking_obligations(state)
    covered_total = max(0, len(raw_unresolved) - len(blocking))
    resolved_locations = {
        item.obligation_id: resolve_obligation_locations(
            item,
            structured_ingest=state.analysis.structured_ingest,
            result_row=state.analysis.result_row,
            result_meta=state.analysis.result_meta,
        )
        for item in blocking
    }
    # 同一处空白金额格的两条义务共享位置：总表表首 + 行号所在续页 +
    # 两张空表说明。只合并位置，不合并决定——每条义务仍有独立 revision。
    for left, right in (("OBL-STRUCT-EMPTY-STATEMENT", "OBL-CROSS-FISCAL-TOTAL"),):
        if left in resolved_locations and right in resolved_locations:
            merged = merge_locations(resolved_locations[left], resolved_locations[right])
            resolved_locations[left] = merged
            resolved_locations[right] = merged
    items: List[ObligationReviewItem] = []
    for item in blocking:
        row = state.obligation_decisions.get(item.obligation_id)
        # 标题/依据用**当前目录**刷新；状态与 checker 仍用账本原值，避免把
        # "现在目录里有这个 checker"误当成"那次分析跑过它"。
        definition = get_obligation(item.obligation_id)
        items.append(
            ObligationReviewItem(
                obligation_id=item.obligation_id,
                group_id=item.group_id,
                group_title=item.group_title,
                title=definition.title if definition else item.title,
                status=item.status,
                reason=item.reason,
                reason_label=item.reason_label,
                detail=item.detail,
                basis=definition.basis if definition else item.basis,
                checkers=list(item.checkers),
                locations=resolved_locations.get(item.obligation_id, []),
                decision=(str(row.get("decision") or "") or None) if row else None,
                decision_revision=(
                    int(row.get("revision") or 0) if row else None
                ),
                decided_by=(_opt_text(row.get("reviewer")) if row else None),
                decided_at=(_opt_iso(row.get("reviewed_at")) if row else None),
                note=(_opt_text(row.get("note")) if row else None),
                evidence_reference=(
                    _opt_text(row.get("evidence_reference")) if row else None
                ),
                scope_decisions={
                    scope: {
                        "decision": str(scope_row.get("decision") or "") or None,
                        "decision_revision": int(scope_row.get("revision") or 0) or None,
                        "decided_by": _opt_text(scope_row.get("reviewer")),
                        "decided_at": _opt_iso(scope_row.get("reviewed_at")),
                        "note": _opt_text(scope_row.get("note")),
                        "evidence_reference": _opt_text(scope_row.get("evidence_reference")),
                    }
                    for scope, scope_row in (
                        state.scoped_decisions.get(item.obligation_id) or {}
                    ).items()
                },
                # DH-02：结构化卡点从账本覆盖条目原样透传，不在复核层重算。
                reason_codes=list(getattr(item, "reason_codes", []) or []),
                blocked_by=[dict(value) for value in getattr(item, "blocked_by", []) or []],
                missing_operands=[dict(value) for value in getattr(item, "missing_operands", []) or []],
                candidates=[dict(value) for value in getattr(item, "candidates", []) or []],
                next_action=getattr(item, "next_action", None),
                root_cause_key=getattr(item, "root_cause_key", None),
                # DH-03a：旧兼容字段原样透传；只作提示，不参与关闭/待办/门禁。
                # 历史结果没有字段时保持 None，让旧匹配器仍可按 detail 回退。
                legacy_same_source_keys=getattr(item, "legacy_same_source_keys", None),
                legacy_coverage_terms=getattr(item, "legacy_coverage_terms", None),
            )
        )
    cascaded = cascaded_coverage_obligations(
        state.coverage_items,
        state.analysis.result_row,
        visible_issue_ids=_cascade_visible_issue_ids(state),
        structured_ingest=state.analysis.structured_ingest,
    )
    cascade_groups = []
    for root_issue_id, group in cascaded.items():
        cascade_items = []
        for item in group:
            definition = get_obligation(item.obligation_id)
            cascade_items.append(ObligationCascadeItem(
                obligation_id=item.obligation_id,
                title=definition.title if definition else item.title,
                detail=item.detail,
            ))
        cascade_groups.append(ObligationCascadeGroup(root_issue_id=root_issue_id, items=cascade_items))
    return ObligationReviewBlock(
        available=True,
        reason=None,
        pending_total=len(_unhandled_obligations(state)),
        covered_total=covered_total,
        items=items,
        cascaded=cascade_groups,
    )


def _decision_record(row: Dict[str, Any]) -> ObligationDecisionRecord:
    return ObligationDecisionRecord(
        review_session_id=str(row.get("review_session_id") or ""),
        slot_id=str(row.get("slot_id") or ""),
        obligation_id=str(row.get("obligation_id") or ""),
        decision=str(row.get("decision") or ""),
        note=_opt_text(row.get("note")),
        evidence_reference=_opt_text(row.get("evidence_reference")),
        reviewer=str(row.get("reviewer") or ""),
        reviewed_at=_iso(row.get("reviewed_at")),
        revision=int(row.get("revision") or 1),
    )


def _manual_decision_summary(state: ReviewState) -> Dict[str, int]:
    """当前有效会话上各人工作出结论的计数（完成复核快照用）。"""
    summary = {
        "verified_ok": 0,
        "verified_issue": 0,
        "not_applicable": 0,
        "pending": 0,
    }
    for row in state.obligation_decisions.values():
        key = str(row.get("decision") or "").strip()
        summary[key if key in summary else "pending"] += 1
    return summary


def review_session_matches(session: Dict[str, Any], *, slot_id: Any,
                           document_version_id: Any, job_uuid: Any,
                           analysis_revision: Any) -> bool:
    """列表与复核详情共用身份判据，防止旧版/旧代际的完成记录冒充当前结论。"""
    return (
        str(session.get("slot_id")) == str(slot_id)
        and session.get("document_version_id") == document_version_id
        and session.get("analysis_job_uuid") == job_uuid
        and session.get("analysis_basis_token") == review_session_store.build_analysis_basis_token(
            job_uuid or "", analysis_revision
        )
    )


def resolve_worklist_session_state(
    slot_row: Dict[str, Any],
    *,
    document_version_id: Any,
    job_uuid: Any,
    analysis_revision: Any,
    completed: bool,
    history: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """只读清单会话状态归并（不加载大结果，与详情页共用版本/代际判据）。"""
    matching = [
        session for session in history
        if review_session_matches(
            session,
            slot_id=slot_row.get("slot_id"),
            document_version_id=document_version_id,
            job_uuid=job_uuid,
            analysis_revision=analysis_revision,
        )
    ]
    active = next((s for s in matching if s.get("status") == "in_progress"), None)
    completed_session = next((s for s in matching if s.get("status") == "completed"), None)
    effective = active or completed_session
    status = (
        "waiting_analysis" if not completed else
        "in_progress" if active else
        "completed" if completed_session else
        "invalidated" if history else "pending"
    )
    return {
        "review_status": status,
        "reviewer": _opt_text((effective or {}).get("completed_by") or (effective or {}).get("started_by")),
        "reviewed_at": _opt_iso((effective or {}).get("completed_at") or (effective or {}).get("started_at")),
        "effective_session_id": (
            str(effective.get("review_session_id") or "")
            if effective is not None else None
        ),
        "active": active,
        "completed_session": completed_session,
        "effective": effective,
    }


def compute_worklist_signoff_only(
    *,
    completed: bool,
    review_status: str,
    analysis_status: Optional[str],
    pending_findings: Optional[int],
) -> bool:
    return bool(
        completed
        and review_status in ("pending", "invalidated")
        and str(analysis_status or "").strip().lower() == "done"
        and pending_findings == 0
    )


def _normalize_worklist_severity(raw_severity: Any, *, is_manual_review: bool = False) -> str:
    value = str(raw_severity or "").strip().lower()
    if value in {"critical", "fatal"}:
        return "critical"
    if value in {"high", "error"}:
        return "high"
    if value in {"medium", "warn", "warning"}:
        return "medium"
    if value == "manual_review" or is_manual_review:
        return "manual_review"
    if value == "low":
        return "low"
    return "low"


def _extract_worklist_pages(slot_row: Dict[str, Any], result_row: Optional[Dict[str, Any]]) -> Optional[int]:
    for source in (slot_row.get("metadata"), result_row.get("metadata") if isinstance(result_row, dict) else None, result_row):
        if not isinstance(source, dict):
            continue
        meta = source.get("meta") if isinstance(source.get("meta"), dict) else source
        raw_pages = meta.get("pages") if isinstance(meta, dict) else None
        if raw_pages is None and isinstance(source, dict):
            raw_pages = source.get("page_count")
        if isinstance(raw_pages, int) and raw_pages > 0:
            return raw_pages
        if isinstance(raw_pages, float) and raw_pages > 0:
            return int(raw_pages)
    return None


def build_worklist_review_summary(
    slot_row: Dict[str, Any],
    analysis: review_context_query.ReviewAnalysis,
    history: List[Dict[str, Any]],
    decisions: List[Dict[str, Any]],
    *,
    problem_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """只读清单复用问题/补核判据；历史会话必须同时匹配版本和分析代际。"""
    from src.services.review_problem_set import problem_status

    basis = review_session_store.build_analysis_basis_token(
        analysis.job_uuid or "", analysis.analysis_revision
    )
    session_state = resolve_worklist_session_state(
        slot_row,
        document_version_id=analysis.document_version_id,
        job_uuid=analysis.job_uuid,
        analysis_revision=analysis.analysis_revision,
        completed=analysis.completed,
        history=history,
    )
    active = session_state["active"]
    completed = session_state["completed_session"]
    effective = session_state["effective"]
    status = session_state["review_status"]
    state = ReviewState(
        slot_row=slot_row, slot_id=str(slot_row["slot_id"]), analysis=analysis,
        basis_token=basis, active_session=active, completed_session=completed,
        history=history,
        obligation_decisions={
            str(d["obligation_id"]): d for d in decisions
            if effective and str(d.get("review_session_id")) == str(effective.get("review_session_id"))
        },
    )
    if analysis.completed:
        _load_problem_set(state, decision_snapshot=problem_snapshot)
        _load_coverage(state)
    pending_findings = (
        sum(b.count or 0 for b in _problem_blockers(state.problems, state.decisions))
        if analysis.completed else None
    )
    pending_checks = len(_unhandled_obligations(state)) if state.coverage_available else None
    total_findings: Optional[int] = None
    decided_findings: Optional[int] = None
    pending_by_severity: Dict[str, int] = {}
    if analysis.completed:
        counts = build_issue_counts(state.problems, state.decisions)
        total_findings = counts["total"]
        decided_findings = counts["confirmed"] + counts["no_issue"] + counts["in_package"]
        sev_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "manual_review": 0}
        for problem in state.problems:
            if not problem.is_blocking_candidate:
                continue
            p_status = problem_status(problem, state.decisions)
            if p_status in RESOLVED_ISSUE_STATUSES:
                continue
            bucket = _normalize_worklist_severity(
                problem.severity,
                is_manual_review=(getattr(problem, "review_kind", "") == "manual_review"),
            )
            sev_counts[bucket] = sev_counts.get(bucket, 0) + 1
        pending_by_severity = {key: value for key, value in sev_counts.items() if value > 0}
    pages = _extract_worklist_pages(slot_row, analysis.result_row)
    # 技术覆盖缺口不能把内部未完成关系变成用户必须逐项处理的补核任务，
    # 但也不得在检查未完整时显示“只剩签字/检查通过”：只有 done 才可能
    # 进入 signoff_only；完成门禁另行允许复核已展示问题。
    signoff_only = compute_worklist_signoff_only(
        completed=analysis.completed,
        review_status=status,
        analysis_status=analysis.status,
        pending_findings=pending_findings,
    )
    return {
        "review_status": status,
        "signoff_only": signoff_only,
        "pending_findings": pending_findings,
        "pending_checks": pending_checks,
        "total_findings": total_findings,
        "decided_findings": decided_findings,
        "pending_by_severity": pending_by_severity,
        "pages": pages,
        "reviewer": session_state["reviewer"],
        "reviewed_at": session_state["reviewed_at"],
    }


async def load_review_by_slot(
    conn: Any, slot_id: str, *, expected_job_uuid: Optional[str] = None
) -> ReviewLifecycleData:
    """``GET /api/reviews/{slot_id}`` 的数据体。

    传 ``expected_job_uuid`` 时先校验它在**精确链路**上确实属于这个槽位，
    且正是当前分析：不匹配一律 409，绝不相信前端传来的配对关系（§二十八）。
    """
    state = await _load_state(conn, slot_id, lock_slot=False)
    if state is None:
        raise HTTPException(status_code=404, detail="material slot not found")
    if expected_job_uuid:
        _require_job_belongs_to_state(state, expected_job_uuid)
    return await run_in_threadpool(_lifecycle_data, state)


async def load_review_by_job(conn: Any, job_uuid: str) -> ReviewByJobData:
    """``GET /api/reviews?job_uuid=...``：按任务解析复核上下文。

    没有槽位链路（legacy 未关联任务）时返回 200 + ``available=false``，
    而不是 409：那不是错误状态，而是**正常但不可复核**的历史任务——
    页面照样能看旧审核内容，只是不能点「完成复核」（§七十三）。
    开/完成接口遇到同样情形会返回 409（那才是"请求了一个做不到的动作"）。
    """
    link = await review_context_query.resolve_slot_link_for_job(conn, job_uuid)
    if link is None:
        return ReviewByJobData(
            review_context=ReviewContextData(available=False, reason=ERROR_REVIEW_CONTEXT_UNAVAILABLE),
            review=None,
        )
    state = await _load_state(conn, link.slot_id, lock_slot=False)
    if state is None:
        return ReviewByJobData(
            review_context=ReviewContextData(available=False, reason=ERROR_REVIEW_CONTEXT_UNAVAILABLE),
            review=None,
        )
    context = ReviewContextData(available=True, slot_id=state.slot_id, job_uuid=link.job_uuid)
    return ReviewByJobData(review_context=context, review=await run_in_threadpool(_lifecycle_data, state))


def _require_job_belongs_to_state(state: ReviewState, job_uuid: str) -> None:
    """校验 ``job_uuid`` 属于该槽位的**当前分析**。

    两种不匹配都在这里拦下：
    - 该 job 根本不在这个槽位的链路上（攻击者同时有权看 slot-A 与 job-B，
      但 job-B 不属于 slot-A）；
    - 该 job 属于这个槽位，但不是当前分析（历史版本、或被更新的运行取代）。

    两者都必须 409，而不是"两个资源分别有权就组合成功"（§七十一）。
    """
    normalized = str(job_uuid or "").strip()
    current = str(state.analysis.job_uuid or "")
    if not normalized or normalized != current:
        raise ReviewLifecycleError(
            409,
            ERROR_REVIEW_CONTEXT_MISMATCH,
            "该任务不是这条材料当前的复核对象",
            job_uuid=normalized or None,
            current_job_uuid=current or None,
        )


# ---- 写路径 -----------------------------------------------------------------
#
# 四条写路径形状统一：
#
#     effects = _CommitEffects()
#     async with _mutation_scope(conn, effects):
#         只写数据库（槽位锁 / 会话 / 槽位状态）
#         _set_workflow_lock_or_raise(effects, ...)   # 编辑锁：事务内写，失败即中止
#         effects.lock_clears / effects.audits.append(...)  # 只登记，不在事务内执行
#     # PostgreSQL 提交成功 → 文件副作用才执行
#
# 理由见 ``_CommitEffects``：三种存储之间没有共同事务，唯一不说谎的做法是
# "文件副作用只在提交成功之后做"。


def _require_autocommit(conn: Any, *, operation: str) -> None:
    """复核 mutation 只能跑在**自动提交连接**上（自己拥有事务与提交时点）。

    为什么在代码里拒绝而不是写在文档里：``transaction_scope`` 在已有外层
    事务时会直接复用——此时复核函数返回时 PostgreSQL **还没有提交**，但
    ``_mutation_scope`` 已经把文件副作用执行了；调用方随后回滚，就重新造出
    上一轮刚修好的分裂：

        数据库：复核没完成
        文件：编辑锁已写/已清，audit 已记 success

    SAVEPOINT 不能用：RELEASE SAVEPOINT **不是** commit，复核的成败仍由
    外层事务决定。因此 public mutation 在最开始（**任何 DB 写入与文件副作用
    之前**）就 fail-fast。
    """
    if in_transaction(conn):
        raise RuntimeError(
            f"{operation} requires an autocommit connection; it owns its "
            "PostgreSQL transaction boundary (don't nest)"
        )


async def confirm_document_scope(conn: Any, job_uuid: str, *, actor: str, request: dict, actual_file_hash: str) -> dict:
    """与完成复核共用槽位→会话→任务锁；决定和重算发件箱在同一事务提交。"""
    from src.services import document_scope
    import json

    _require_autocommit(conn, operation="confirm_document_scope")
    effects = _CommitEffects()
    async with _mutation_scope(conn, effects):
        link = await review_context_query.resolve_slot_link_for_job(conn, job_uuid)
        if link is None:
            raise HTTPException(409, {"error": "review_context_unavailable", "message": "材料版本不可用"})
        state = await _load_state(conn, link.slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(404, "material slot not found")
        _require_job_belongs_to_state(state, job_uuid)
        if state.analysis.document_version_id != request["document_version_id"]:
            raise HTTPException(409, {"error": "document_version_changed", "message": "材料已换版，请刷新"})
        job = await conn.fetchrow("SELECT file_hash,status FROM analysis_jobs WHERE job_uuid=$1", job_uuid)
        if job is None or job["file_hash"] != actual_file_hash or actual_file_hash != request["file_hash"]:
            raise HTTPException(409, {"error": "source_file_changed", "message": "原件已变化，原确认依据不能复用"})
        existing = await conn.fetchrow("SELECT * FROM document_scope_decisions WHERE request_id=$1::uuid", request["request_id"])
        if existing is not None:
            row = document_scope.decision_dict(existing)
            if any(row.get(key) != value for key, value in {
                "job_uuid": job_uuid, "document_version_id": request["document_version_id"],
                "file_hash": actual_file_hash, "material_scope": request["material_scope"],
                "note": request["note"], "evidence_reference": request["evidence_reference"], "actor": actor,
            }.items()):
                raise HTTPException(409, {"error": "idempotency_key_conflict", "message": "该提交标识已用于另一项决定"})
            return row
        if state.basis_token != request["analysis_basis_token"] or not state.analysis.completed or job["status"] in {"queued", "processing", "running"}:
            raise HTTPException(409, {"error": "analysis_basis_changed", "message": "分析版本已变化或正在重算，请刷新"})
        previous = await document_scope.latest_decision(conn, job_uuid, actual_file_hash, request["document_version_id"])
        if (previous or {}).get("revision", 0) != request["expected_decision_revision"]:
            raise HTTPException(409, {"error": "scope_decision_conflict", "message": "口径已被其他人更新，请刷新"})
        evidence = document_scope.scope_evidence({"result": {"meta": state.analysis.result_meta}})
        conflicts = document_scope.source_conflicts(evidence, request["material_scope"])
        if conflicts and not request.get("acknowledge_conflicts"):
            raise HTTPException(409, {"error": "scope_evidence_conflict", "message": "选择与已有原文证据冲突，请明确核对并裁决", "conflicts": conflicts})
        # 失效会锁住已完成会话，必须先于任务行锁；拒绝时整个事务回滚。
        invalidated = await review_session_store.invalidate_sessions_for_job(conn, job_uuid, reason="document_scope_changed")
        locked_job = await conn.fetchrow("SELECT file_hash,status FROM analysis_jobs WHERE job_uuid=$1 FOR UPDATE", job_uuid)
        if locked_job["file_hash"] != actual_file_hash or locked_job["status"] in {"queued", "processing", "running"}:
            raise HTTPException(409, {"error": "analysis_basis_changed", "message": "分析已开始或原件已变化，请刷新"})
        row = await conn.fetchrow("""INSERT INTO document_scope_decisions
            (request_id,job_uuid,document_version_id,file_hash,revision,analysis_basis_token,material_scope,
             note,evidence_reference,source_evidence,actor)
            VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11) RETURNING *""",
            request["request_id"], job_uuid, request["document_version_id"], actual_file_hash,
            (previous or {}).get("revision", 0) + 1, state.basis_token, request["material_scope"],
            request["note"], request["evidence_reference"], json.dumps(evidence, ensure_ascii=False), actor)
        effects.lock_clears.extend({"job_uuid": job_uuid, "review_session_id": str(item["review_session_id"]),
                                   "analysis_basis_token": str(item.get("analysis_basis_token") or "")} for item in invalidated)
        await review_session_store.clear_analysis_result_fingerprint(conn, job_uuid)
        # 即使提交后进程立即退出，门禁也已阻断旧分析，Worker 会重试发件箱。
        await conn.execute("UPDATE analysis_jobs SET status='queued',updated_at=NOW() WHERE job_uuid=$1", job_uuid)
        return document_scope.decision_dict(row)


async def start_review(
    conn: Any,
    slot_id: str,
    *,
    actor: str,
    job_uuid: Optional[str] = None,
) -> ReviewMutationData:
    _require_autocommit(conn, operation="start_review")
    """开（或复用）复核会话。

    三个必须同时成立的性质：

    1. **先判门禁再建会话**：条件不满足时返回 409 + reason，不留下一条
       钉在不可复核事实上的活动会话；
    2. **幂等**：同一 (槽位, 版本, 代际) 已有活动会话时直接返回它。
       数据库的 partial unique index 是第二道门——两个浏览器同时点进来时，
       应用层的"先查再写"一定漏，唯一约束不会；
    3. **就地失效**：发现活动/已完成会话钉的版本或代际与当前不符时，
       先失效再建新会话。这样"重新分析之后又进来复核"不需要用户先理解失效规则。

    **整个函数体在一个事务里**（``_mutation_scope``）：槽位行锁与会话行锁
    必须活到"会话写入 + 槽位状态刷新"全部完成。裸放在 autocommit 连接上的
    ``FOR UPDATE`` 会在该条语句结束就释放，锁等于不存在——版本指针可以在
    "读到旧版本"与"写完成"之间被推进，产出"复核完成但复核的是旧版本"。

    门禁拒绝时**先提交事务再抛错**：过期事实的纠正（``_invalidate_stale_sessions``
    写下的失效）与"能不能开新复核"是两件事，前者不因后者失败而变得不成立。
    在事务内直接抛错会把纠正一起回滚掉，留下一条明明已经过期的"已完成复核"
    继续显示在界面上。
    """
    effects = _CommitEffects()
    outcome: Optional[ReviewMutationData] = None
    rejection: Optional[List[ReviewBlocker]] = None

    async with _mutation_scope(conn, effects):
        state = await _load_state(conn, slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(status_code=404, detail="material slot not found")

        if job_uuid:
            _require_job_belongs_to_state(state, job_uuid)

        await _invalidate_stale_sessions(conn, state, effects=effects, actor=actor)

        active = state.active_session
        if active is not None:
            # 复用前重新对照一次：``_invalidate_stale_sessions`` 只会清掉与当前
            # 不符的会话，能走到这里的活动会话一定与当前版本/代际一致。
            outcome = _mutation_data(state, active)
        else:
            gate = evaluate_start_gate(state)
            if not gate.can_complete:
                rejection = gate.blockers
            else:
                assert state.analysis.job_uuid and state.basis_token  # 门禁已保证
                created = await _insert_session_resilient(
                    conn, state, effects=effects, actor=actor
                )
                if created is not None:
                    await MaterialSlotService(conn).refresh_status(
                        state.slot_id,
                        analysis_state=ANALYSIS_DONE,
                        review_state=REVIEW_IN_PROGRESS,
                    )
                    effects.audits.append(
                        _audit_event(
                            actor,
                            "review.start",
                            "success",
                            state,
                            review_session_id=str(created.get("review_session_id") or ""),
                        )
                    )
                    # 新会话 ≠ 装载时那条有效会话：人工补核决定按会话重新绑定
                    # （新会话此刻一定没有任何决定）。
                    state.active_session = created
                    state.completed_session = None
                    await _load_obligation_decisions(conn, state)
                    outcome = _mutation_data(state, created)
                else:
                    # 并发下被别人先建好了：``_insert_session_resilient`` 已回读并登记审计。
                    existing = await review_session_store.get_active_session(
                        conn, state.slot_id
                    )
                    if existing is not None:
                        state.active_session = existing
                        state.completed_session = None
                        await _load_obligation_decisions(conn, state)
                        outcome = _mutation_data(state, existing)
                    else:
                        rejection = [ReviewBlocker(code=BLOCKER_REVIEW_NOT_STARTED)]

    if outcome is not None:
        return outcome
    raise ReviewLifecycleError(
        409, ERROR_START_BLOCKED, "当前无法开始复核", blockers=rejection or []
    )


async def _insert_session_resilient(
    conn: Any, state: ReviewState, *, effects: _CommitEffects, actor: str
) -> Optional[Dict[str, Any]]:
    """插入会话；并发下被别人抢先时返回 ``None``（并把复用登记进审计）。

    内层 ``conn.transaction()`` 在已有外层事务时会被 asyncpg 变成 **SAVEPOINT**：
    唯一约束冲突只回滚到该保存点，外层事务仍然可用，可以继续回读对方刚提交的
    那条会话。没有这一层的话，一次冲突就会把整个外层事务标记为失败，
    后续任何查询都报 ``current transaction is aborted``。

    注意这里是**显式** ``conn.transaction()`` 才会产生 SAVEPOINT；
    ``transaction_scope`` 自己不会创建保存点（它在已有事务时直接复用）。

    这里之所以还留着冲突分支：槽位行锁已经把并发 start 串行化了，
    理论上冲突不会发生；但"理论上不会"不能作为删掉兜底的理由——
    少一条兜底，代价是一条无人能解释的 500。
    """
    try:
        async with conn.transaction():
            return await review_session_store.insert_session(
                conn,
                slot_id=state.slot_id,
                document_version_id=state.analysis.document_version_id,
                analysis_job_uuid=state.analysis.job_uuid,
                analysis_basis_token=state.basis_token,
                started_by=actor,
            )
    except Exception as exc:  # noqa: BLE001 - 唯一约束冲突的形态由驱动决定
        existing = await review_session_store.get_active_session(conn, state.slot_id)
        if existing is None:
            raise
        logger.info("Concurrent review start detected for slot %s: %s", state.slot_id, exc)
        effects.audits.append(
            _audit_event(
                actor,
                "review.start",
                "reused",
                state,
                review_session_id=str(existing.get("review_session_id") or ""),
                concurrency="unique_violation",
            )
        )
        return None


async def complete_review(
    conn: Any, slot_id: str, *, actor: str, job_uuid: Optional[str] = None
) -> ReviewMutationData:
    _require_autocommit(conn, operation="complete_review")
    """完成复核：只有门禁全通过才写完成记录。

    **幂等**：同一个会话重复 complete 返回已经完成的同一结果，不新建第二条
    completed 会话，也不重复写审计与槽位状态（那些是业务副作用）。

    并发：两个 complete 同时到达时，两者都在槽位行锁上串行；后到者看到的
    ``status`` 已经是 ``completed``，因此走幂等分支返回同一结果——
    不会出现两条完成记录，也不会出现两次审计。

    **整个函数体在一个事务里**：槽位行锁必须从"读当前版本/代际"一直持到
    "会话写成 completed + 槽位状态刷成 completed"。这正是本函数最关键的时刻——
    若锁只活一条语句，版本指针可以在读完 V1 之后、写成 completed 之前被推进到
    V2，于是产出一条"已完成，但复核的是已经被替换掉的那一版文件"的记录。

    与数据库**不在同一事务**的两件事各有一个明确的时点：

    - **编辑锁**在事务内写，写不进去就中止（fail-closed，见
      ``_set_workflow_lock_or_raise``）；万一随后提交失败，提交失败路径会按
      (session, basis) 把它精确补偿掉；
    - **success 审计**在提交成功之后才写——写在事务体内会出现
      "审计说复核完成、数据库实际回滚了"。
    """
    effects = _CommitEffects()
    outcome: Optional[ReviewMutationData] = None

    async with _mutation_scope(conn, effects):
        state = await _load_state(conn, slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(status_code=404, detail="material slot not found")

        if job_uuid:
            _require_job_belongs_to_state(state, job_uuid)

        active = state.active_session
        if active is None and state.completed_session is not None:
            # 当前代际上已完成：幂等返回。**不**新建第二条完成记录、不新增审计。
            outcome = _mutation_data(state, state.completed_session, gate_override=True)
        else:
            if active is None and evaluate_start_gate(state).can_complete:
                await _invalidate_stale_sessions(conn, state, effects=effects, actor=actor)
                created = await _insert_session_resilient(
                    conn, state, effects=effects, actor=actor
                )
                if created is not None:
                    state.active_session = created
                    active = created
                    effects.audits.append(
                        _audit_event(
                            actor,
                            "review.start",
                            "success",
                            state,
                            review_session_id=str(created.get("review_session_id") or ""),
                        )
                    )
                else:
                    existing = await review_session_store.get_active_session(
                        conn, state.slot_id
                    )
                    if existing is not None:
                        state.active_session = existing
                        active = existing
            gate = evaluate_completion_gate(state)
            if not gate.can_complete:
                # 把"为什么不能完成"原样回给前端：409 本身不是业务原因。
                raise ReviewLifecycleError(
                    409,
                    ERROR_COMPLETION_BLOCKED,
                    "当前无法完成复核",
                    blockers=gate.blockers,
                )

            assert active is not None and state.basis_token  # 门禁已保证有活动会话

            issue_counts = build_issue_counts(state.problems, state.decisions)
            manual_decisions = _manual_decision_summary(state)
            review_result = {
                "document_version_id": active.get("document_version_id"),
                "analysis_job_uuid": active.get("analysis_job_uuid"),
                "analysis_basis_token": active.get("analysis_basis_token"),
                "issue_counts": issue_counts,
                "coverage": {
                    "applicable_total": _coverage_summary_value(state, "applicable_total"),
                    "completed_total": _coverage_summary_value(state, "completed_total"),
                    # WP3-B 起这个字段的语义是"完成时仍未人工处理的阻塞义务数"
                    # （被门禁恒压成 0）；引擎判出的阻塞总数另记在
                    # ``blocking_engine_total``，两者分开才能回答"这次是全自动
                    # 通过，还是人工补核后通过"。
                    "blocking_count": len(_unhandled_obligations(state)),
                    "blocking_engine_total": state.coverage_blocking_total,
                    "blocking_obligations_closed_by": (
                        "automatic_and_manual"
                        if any(manual_decisions.values())
                        else "automatic_only"
                    ),
                    "manual_decisions": manual_decisions,
                },
            }

            # 问题身份随本次人工复核结论冻结，不能从后来的重新分析倒推旧问题。
            from src.services.supervision_query import confirmed_snapshot
            review_result["confirmed_findings"] = confirmed_snapshot(state)
            revision = (state.analysis.result_row or {}).get("current_fact_revision_id")
            if revision:
                review_result["analysis_revision"] = revision
            review_result["review_source_grouping"] = state.source_grouping
            if state.source_grouping:
                review_result["review_grouped_decisions"] = state.grouped_decisions

            # 缺少槽位来源也要留在完成快照中，区分旧会话没有保存来源的情形。
            review_result["material_source"] = await MaterialDetailQueryService(conn).load_current_publication_source(
                state.analysis.job_uuid,
                slot_id=state.slot_id,
                document_version_id=state.analysis.document_version_id,
            )

            completed = await review_session_store.complete_session(
                conn,
                review_session_id=active.get("review_session_id"),
                completed_by=actor,
                review_result=review_result,
            )
            if completed is None:
                # 行锁之内的状态已经不满足 ``status = 'in_progress'``：
                # 说明有人先一步完成或失效了这条会话。回读真实状态，不伪造成功。
                latest = await review_session_store.get_session_by_id(
                    conn, active.get("review_session_id")
                )
                if latest is None:
                    raise HTTPException(status_code=404, detail="review session not found")
                if latest.get("status") == REVIEW_STATUS_COMPLETED:
                    outcome = _mutation_data(state, latest, gate_override=True)
                else:
                    raise ReviewLifecycleError(
                        409,
                        ERROR_COMPLETION_BLOCKED,
                        "复核会话状态已变化，请刷新后重试",
                        blockers=[ReviewBlocker(code=BLOCKER_REVIEW_NOT_STARTED)],
                    )
            else:
                await MaterialSlotService(conn).refresh_status(
                    state.slot_id,
                    analysis_state=ANALYSIS_DONE,
                    review_state=REVIEW_COMPLETED,
                )
                # 编辑锁（"复核完成后问题不可再改"）是安全约束：它没落下就不允许
                # 宣称复核完成。写失败 → 抛错 → 整个事务回滚。
                _set_workflow_lock_or_raise(effects, state, actor=actor, session=completed)
                effects.audits.append(
                    _audit_event(
                        actor,
                        "review.complete",
                        "success",
                        state,
                        review_session_id=str(completed.get("review_session_id") or ""),
                        issue_total=issue_counts.get("total"),
                    )
                )
                outcome = _mutation_data(state, completed, gate_override=True)

    assert outcome is not None  # 上面的每条分支要么赋值要么抛错
    return outcome


async def reopen_review(
    conn: Any, slot_id: str, *, actor: str, job_uuid: Optional[str] = None
) -> ReviewMutationData:
    _require_autocommit(conn, operation="reopen_review")
    """显式重开复核：旧 completed 会话转为 ``invalidated``，另起一条新会话。

    "重新复核"必须是用户的**显式动作**（§七十六）：打开页面就把 completed
    改回 reviewing 会让"这份材料已经复核过"这一事实凭空消失。

    与 ``start_review`` 一样：整个函数体在一个事务里（锁必须活到写完新会话），
    且门禁拒绝时**先提交再抛错**——"把旧复核作废"是用户显式要求的动作，
    它不因为"新的复核开不起来"而变得不成立。

    旧编辑锁的清除登记在 ``effects.lock_clears`` 里、**提交之后**才执行：
    若事务最终回滚（旧 completed 仍然有效），提前清锁会让那份"已完成"在文件层面
    失去"问题不可改"的约束，出现"数据库说已完成、文件说可以改"的分裂。
    """
    effects = _CommitEffects()
    outcome: Optional[ReviewMutationData] = None
    rejection: Optional[List[ReviewBlocker]] = None

    async with _mutation_scope(conn, effects):
        state = await _load_state(conn, slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(status_code=404, detail="material slot not found")

        if job_uuid:
            _require_job_belongs_to_state(state, job_uuid)

        previous = state.active_session or state.completed_session
        if previous is not None:
            await review_session_store.invalidate_session(
                conn,
                review_session_id=previous.get("review_session_id"),
                reason=INVALIDATION_REASON_REVIEW_REOPENED,
            )
            effects.lock_clears.append(_lock_identity(previous))
            effects.audits.append(
                _audit_event(
                    actor,
                    "review.reopen",
                    "invalidated_previous",
                    state,
                    review_session_id=str(previous.get("review_session_id") or ""),
                    reason=INVALIDATION_REASON_REVIEW_REOPENED,
                )
            )

        gate = evaluate_start_gate(state)
        if not gate.can_complete:
            rejection = gate.blockers
        else:
            assert state.analysis.job_uuid and state.basis_token
            created = await _insert_session_resilient(
                conn, state, effects=effects, actor=actor
            )
            if created is not None:
                await MaterialSlotService(conn).refresh_status(
                    state.slot_id,
                    analysis_state=ANALYSIS_DONE,
                    review_state=REVIEW_IN_PROGRESS,
                )
                effects.audits.append(
                    _audit_event(
                        actor,
                        "review.reopen",
                        "success",
                        state,
                        review_session_id=str(created.get("review_session_id") or ""),
                    )
                )
                # 旧会话刚被显式失效：有效会话换成新会话，补核决定同步重绑
                # （旧会话的决定留在库里供审计，但不再参与本次门禁）。
                state.active_session = created
                state.completed_session = None
                await _load_obligation_decisions(conn, state)
                outcome = _mutation_data(state, created)
            else:
                existing = await review_session_store.get_active_session(conn, state.slot_id)
                if existing is not None:
                    state.active_session = existing
                    state.completed_session = None
                    await _load_obligation_decisions(conn, state)
                    outcome = _mutation_data(state, existing)
                else:
                    rejection = [ReviewBlocker(code=BLOCKER_REVIEW_NOT_STARTED)]

    if outcome is not None:
        return outcome
    raise ReviewLifecycleError(
        409, ERROR_START_BLOCKED, "当前无法重新开始复核", blockers=rejection or []
    )


#: R2.2 附页 A3（轻路径）：局部确认预填进 note 的草稿标记。带此标记的段落
#: 是"单格/单列局部判断"，不是整项核对结论——not_applicable / verified_ok
#: 的依据必须来自标记之外的正文。
LOCAL_CONFIRM_DRAFT_MARKER = "〔局部确认草稿〕"

#: verified_ok 的正文须指明核对了哪些关系/哪些数：接受"数字"或关系词，
#: 拒收"核对无误"式通用表态（A3：通用预填位置不够，局部取数确认≠关系通过）。
_RELATION_MENTION_RE = re.compile(r"\d|合计|分项|关系|逐项|其中|一致|相符|等于|勾稽|加总|之和")
#: not_applicable 的正文须指向**整条义务/整份材料**的适用性结论（IR04）：
#: "第8页经营收入列空白，本人确认为无此项"这类单格局部说明不含任何整项
#: 指向词，不得作为整条义务不适用的依据。与 verified_ok 的关系词门同一
#: 纪律：结构性关键词门槛，不做任意自然语言语义判定。
_WHOLE_SCOPE_MENTION_RE = re.compile(
    r"整条|整个|全部|所有|本材料|该义务|此项检查|该项义务|整体|本年度无|未开展|未发生|不涉及")


def _strip_local_confirm_drafts(note: Optional[str]) -> str:
    """去掉 note 里的〔局部确认草稿〕…段落（草稿为单段，到换行/下一标记为止）。"""
    if not note:
        return ""
    segments = re.split(r"〔局部确认草稿〕[^\n〔〕]*", str(note))
    return "".join(segment for segment in segments if segment).strip()


def _is_pure_scope_confirm_sentence(sentence: str) -> bool:
    """判断一句话是否只是"确认全部 N 个阻断点"式的范围确认（不携带适用性依据）。"""
    compact = re.sub(r"\s+", "", str(sentence or ""))
    if "阻断点" not in compact:
        return False
    residue = re.sub(r"确认|决定|本次|覆盖|该|本|义务|全部|所有|以上|的|已|均|个|条|项|\d+", "", compact)
    residue = residue.replace("阻断点", "")
    return len(residue) <= 2


def _strip_scope_confirm_sentences(residual: str) -> str:
    """剥掉纯范围确认句，保留携带真实依据的句子。"""
    kept = [s for s in re.split(r"[。；;\n]", str(residual or ""))
            if s.strip() and not _is_pure_scope_confirm_sentence(s)]
    return "".join(kept).strip()


#: 不适用原因的**枚举标签**：UI 把原因拼在 note 前部（"本材料不涉及此项：…"）。
#: 判定整项适用性依据时先剥离标签与局部草稿——只余标签/草稿 = 没有依据。
_NOT_APPLICABLE_LABELS = ("本材料不涉及此项", "已有空表或无此项说明", "其他")


def _strip_not_applicable_labels(note: Optional[str]) -> str:
    text = str(note or "").strip()
    for label in _NOT_APPLICABLE_LABELS:
        if text.startswith(label):
            return text[len(label):].lstrip("：: ").strip()
    return text


def _obligation_evidence_error(
    decision: str, note: Optional[str], evidence_reference: Optional[str],
    *, scope_confirmed: bool = False,
) -> Optional[Dict[str, Any]]:
    """依据纪律（任务书 §十 + R2.2 附页 A3；独立复核 IR04 加固）。

    **所有关闭性决定**（verified_ok / verified_issue / not_applicable）统一协议：

    - ``scope_confirmed`` 必须为 True——"本决定覆盖该义务全部阻断点"由用户
      显式勾选并随请求提交；缺它一律 422（**取消"有系统定位即豁免"**：
      evidence_reference 只作证据位置附件，不再单独放行 verified_ok）；
    - 范围确认不能代替依据：局部确认草稿（〔局部确认草稿〕段）与不适用原因
      的**枚举标签**都不构成整项结论——剥离后必须另有余下的显式正文
      （IR04 实证A/B：仅定位、标签+草稿拼接 → 原先误放行，均已封堵）。
      系统不做任意自然语言语义判定：UI 协议保证不产生"无标记裸局部说明"
      的提交；用户显式改写并勾选范围后，其正文按本人整项结论接受。

    分决定要求：

    - ``verified_ok``：``note`` 必填且剥离草稿后须指明核对了哪些关系/哪些数；
    - ``verified_issue``：``note`` 必填（发现什么问题）；
    - ``not_applicable``：``note`` 必填，剥离标签与草稿后须另有余下正文。

    ``pending``：允许空依据（"置回待处理"不产生放行效果）。
    一律 422：请求结构合法、缺的是业务必填字段。
    """
    if decision == OBLIGATION_DECISION_PENDING:
        return None
    if not scope_confirmed:
        return {
            "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
            "message": ("请先确认“本决定覆盖该义务全部阻断点”——范围确认是所有"
                        "关闭性决定的必要协议，缺省一律不放行"),
            "decision": decision,
        }
    residual_note = _strip_not_applicable_labels(_strip_local_confirm_drafts(note))
    if decision == OBLIGATION_DECISION_VERIFIED_OK:
        if not note or not residual_note:
            return {
                "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
                "message": ("补核通过必须写明本次核对了哪些关系/哪些数"
                            "（如“合计=分项之和”或具体金额）；系统定位只作证据位置，"
                            "不构成关系核对结论"),
                "decision": decision,
            }
        if not _RELATION_MENTION_RE.search(residual_note):
            return {
                "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
                "message": ("补核说明须指明核对了哪些关系/哪些数"
                            "（写明金额、“合计=分项之和”类关系或逐项核对范围）"),
                "decision": decision,
            }
        return None
    if decision == OBLIGATION_DECISION_VERIFIED_ISSUE:
        if note:
            return None
        message = "确认存在问题必须写明发现了什么问题（补核说明）"
    elif decision == OBLIGATION_DECISION_NOT_APPLICABLE:
        whole_item_note = _strip_scope_confirm_sentences(residual_note)
        if not note:
            message = "判定不适用必须写明原因（为什么本材料不涉及该项检查）"
        elif not whole_item_note:
            return {
                "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
                "message": ("原因标签、局部确认草稿与范围确认话术都不构成整条义务"
                            "不适用的依据；请另写明整条义务对本材料不适用的依据"
                            "和覆盖范围"),
                "decision": decision,
            }
        elif not _WHOLE_SCOPE_MENTION_RE.search(whole_item_note):
            return {
                "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
                "message": ("适用性依据须指向整条义务/整份材料（写明如“本材料无该项业务、"
                            "该义务整体不适用”及覆盖范围）；单格局部说明"
                            "（某页某列空白确认为无此项）不能关闭整条义务"),
                "decision": decision,
            }
        else:
            return None
    else:
        # 未知决定值在参数校验处已被拒绝；这里是防御性兜底，永远不会到达。
        return None
    return {
        "error": ERROR_OBLIGATION_DECISION_EVIDENCE_REQUIRED,
        "message": message,
        "decision": decision,
    }


def _resolve_decision_scope(
    state: ReviewState, obligation_id: str, scope_key: Optional[str]
) -> str:
    """把请求里的范围键归一为该义务当前的合法表态范围。

    同一义务多处独立阻塞时，缺少范围或范围不在当前分组内直接 422：
    否则一处表态会被当成整个义务已处理，第二处阻塞被静默放行（R5）。
    """
    scopes = required_obligation_scopes(state).get(obligation_id, [])
    normalized = str(scope_key or "").strip()
    if not scopes:
        return ""
    if len(scopes) == 1:
        if normalized and normalized not in scopes:
            raise ReviewLifecycleError(
                422,
                ERROR_OBLIGATION_SCOPE_REQUIRED,
                "提交的表态范围不在当前分析的该义务下，请刷新后重新选择原文位置",
                scope_keys=scopes,
            )
        return normalized or scopes[0]
    if not normalized:
        raise ReviewLifecycleError(
            422,
            ERROR_OBLIGATION_SCOPE_REQUIRED,
            "该义务在当前分析中有多处原文位置，请分别选择具体位置后表态",
            scope_keys=scopes,
        )
    if normalized not in scopes:
        raise ReviewLifecycleError(
            422,
            ERROR_OBLIGATION_SCOPE_REQUIRED,
            "提交的表态范围不在当前分析的该义务下，请刷新后重新选择原文位置",
            scope_keys=scopes,
        )
    return normalized


def _prepare_obligation_decision(
    state: ReviewState, obligation_id: str
) -> Optional[HTTPException]:
    """判定这条义务当前**能不能**被人工表态；可以则返回 ``None``。

    两层判据（都不通过即拒绝，而不是"先记下来再说"）：

    - 义务必须出现在**当前分析代际的覆盖台账**里：账本里没有它，
      人工结论就没有可依附的事实（覆盖不可用时 items 为空，天然全部 404）；
    - 义务必须仍被引擎判为"阻塞且未完成"：已自动完成的义务没有东西
      需要人工表态——"给已完成义务补个通过"会让引擎台账与人工台账
      各说各话。
    """
    if obligation_id not in {item.obligation_id for item in state.coverage_items}:
        return HTTPException(status_code=404, detail="obligation not found in current review")
    if obligation_id not in {item.obligation_id for item in _blocking_obligations(state)}:
        return ReviewLifecycleError(
            409,
            ERROR_OBLIGATION_NOT_BLOCKING,
            "该检查义务当前不由引擎判定为待补核（已自动完成或不适用）",
        )
    return None


async def _write_obligation_decision(
    conn: Any,
    state: ReviewState,
    active_session: Dict[str, Any],
    *,
    obligation_id: str,
    decision: str,
    note: Optional[str],
    evidence_reference: Optional[str],
    expected_revision: Optional[int],
    actor: str,
    scope_key: str = "",
) -> tuple:
    """执行决定写入，返回 ``(行, 审计动作)``；并发/过期一律 409，不静默覆盖。

    两条并发防线各自的职责（任务书 §十五）：

    - **唯一约束** ``uq_review_obligation_decisions_scoped_scope``：两个复核人
      同时首次表态时，后到者的 INSERT 命中冲突返回 None → 409；
    - **乐观锁** ``revision``：改写已有决定必须携带读到的 revision，
      带错/不带 → 409（响应里附 ``current_revision`` 供展示层提示刷新）。
    """
    scoped_existing = (
        (state.scoped_decisions.get(obligation_id) or {}).get(scope_key)
        if scope_key else None
    )
    existing = scoped_existing if scope_key else state.obligation_decisions.get(obligation_id)
    if existing is None:
        if expected_revision is not None:
            # 带着 revision 来却查不到行：客户端拿到的是过期视图。
            raise ReviewLifecycleError(
                409,
                ERROR_OBLIGATION_DECISION_CONFLICT,
                "该义务的补核状态已变化，请刷新后重试",
            )
        row = await review_obligation_store.insert_decision(
            conn,
            review_session_id=active_session.get("review_session_id"),
            slot_id=state.slot_id,
            obligation_id=obligation_id,
            decision=decision,
            note=note,
            evidence_reference=evidence_reference,
            reviewer=actor,
            scope_key=scope_key,
        )
        if row is None:
            # 并发下别人已先写入（唯一约束兜底）。先到者的结论优先。
            raise ReviewLifecycleError(
                409,
                ERROR_OBLIGATION_DECISION_CONFLICT,
                "该义务已有其他复核人表态，请刷新后查看再决定",
            )
        return row, "obligation.reviewed"

    current_revision = int(existing.get("revision") or 0)
    if expected_revision is None or int(expected_revision) != current_revision:
        # 改写必须基于最新读数：拿旧 revision（或不带）来改，
        # 等于在不知情时覆盖别人的结论。
        raise ReviewLifecycleError(
            409,
            ERROR_OBLIGATION_DECISION_CONFLICT,
            "该义务的补核状态已变化，请刷新后重试",
            current_revision=current_revision,
        )
    row = await review_obligation_store.update_decision_if_revision_matches(
        conn,
        decision_record_id=existing.get("decision_record_id"),
        expected_revision=expected_revision,
        decision=decision,
        note=note,
        evidence_reference=evidence_reference,
        reviewer=actor,
    )
    if row is None:
        raise ReviewLifecycleError(
            409,
            ERROR_OBLIGATION_DECISION_CONFLICT,
            "该义务的补核状态已变化，请刷新后重试",
            current_revision=current_revision,
        )
    return row, "obligation.updated"


async def decide_obligation(
    conn: Any,
    slot_id: str,
    *,
    obligation_id: str,
    decision: str,
    actor: str,
    note: Optional[str] = None,
    evidence_reference: Optional[str] = None,
    expected_revision: Optional[int] = None,
    job_uuid: Optional[str] = None,
    analysis_basis_token: Optional[str] = None,
    scope_confirmed: bool = False,
    scope_key: Optional[str] = None,
) -> ObligationDecisionData:
    _require_autocommit(conn, operation="decide_obligation")
    """人工补核一条检查义务（WP3-B），写入绑定**当前活动会话**的数据库决定。

    四条红线逐条落点：

    1. **持久化**：写入 ``review_obligation_decisions``（PostgreSQL），
       不落前端 state / localStorage / 临时 JSON 文件；
    2. **绑定会话**：决定挂到服务端解析出的**当前活动复核会话**上，
       前端不传、也不许传 review_session_id——"这是哪一次复核上的结论"
       只能由服务端认定（与 ``ReviewActionRequest`` 的 job_uuid 口径一致）；
    3. **人工显式**：只有本函数能写入决定。系统任何路径都不得把
       "覆盖不可用 / 取数不足 / AI 通过"自动折算成人工结论；
    4. **并发不静默覆盖**：首次表态撞唯一约束、改写未带当前 ``revision``，
       一律 409（``obligation_decision_conflict``）。宁可让人刷新后再确认
       一次，也不能让后到者的写入悄悄冲掉先到者的结论。

    **整个函数体在一个事务里**（``_mutation_scope``，槽位行锁贯穿始终）：
    补核与完成复核被同一把槽位锁串行化——不会出现"补核写进去了，
    但完成判定看的是写入前的旧决定"，也不会反过来。
    """
    normalized_obligation = str(obligation_id or "").strip()
    normalized_decision = str(decision or "").strip()
    if not normalized_obligation:
        raise HTTPException(status_code=422, detail="obligation_id is required")
    if normalized_decision not in OBLIGATION_DECISIONS:
        # 路由层的 pydantic 校验已经会用 422 拦住；服务层再校验一次
        # 是纵深防御（其他调用方不走路由）。沿用 issue 工作流的 400 口径。
        raise HTTPException(status_code=400, detail="invalid obligation decision")
    note_text = str(note or "").strip() or None
    evidence_text = str(evidence_reference or "").strip() or None

    # 依据纪律在任何数据库写入之前判定：读都没有必要做——缺依据的请求
    # 立刻 422，不给它接触并发窗口的机会。
    evidence_error = _obligation_evidence_error(
        normalized_decision, note_text, evidence_text, scope_confirmed=bool(scope_confirmed))
    if evidence_error is not None:
        raise HTTPException(status_code=422, detail=evidence_error)

    effects = _CommitEffects()
    outcome: Optional[ObligationDecisionData] = None
    rejection: Optional[HTTPException] = None

    async with _mutation_scope(conn, effects):
        state = await _load_state(conn, slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(status_code=404, detail="material slot not found")

        if job_uuid:
            _require_job_belongs_to_state(state, job_uuid)

        # 与 start_review 同一条纪律：发现活动/已完成会话钉着过期事实，
        # 先就地失效、**提交**，再拒绝——补核写进一条已经过期的会话等于
        # 把结论挂在死记录上；而"纠正过期事实"不因为"这次补核被拒绝"
        # 就变得不成立（在事务内直接抛错会把纠正一起回滚掉）。
        await _invalidate_stale_sessions(conn, state, effects=effects, actor=actor)

        # 客户端必须携带读到的分析依据。缺失/空值不能跳过代际保护：
        # 新会话已经激活时，旧页面请求与当前请求在字段上无法区分，只有
        # basis 能证明它读的是哪一代分析。先拒收，再谈旧页面刷新（R3-01）。
        presented_basis = str(analysis_basis_token or "").strip()
        if not presented_basis:
            basis_error = ReviewLifecycleError(
                409,
                ERROR_ANALYSIS_BASIS_REQUIRED,
                "缺少分析依据：请刷新到当前分析版本后再写回复核结论",
            )
        elif presented_basis != str(state.basis_token or ""):
            basis_error = ReviewLifecycleError(
                409,
                ERROR_ANALYSIS_BASIS_STALE,
                "分析依据已更新：请刷新到当前分析版本后再写回复核结论",
            )
        else:
            basis_error = None
        active = None if basis_error is not None else state.active_session
        if basis_error is not None:
            rejection = basis_error
        elif active is None:
            if state.completed_session is not None:
                # 复核完成后补核同样锁定（与"复核完成后问题不可再改"同源）。
                # 要先改结论，先显式重新复核。
                rejection = ReviewLifecycleError(
                    409,
                    ERROR_REVIEW_COMPLETED_LOCKED,
                    "复核已完成，如需调整补核结论请先重新复核",
                )
            else:
                rejection = ReviewLifecycleError(
                    409,
                    ERROR_REVIEW_NOT_ACTIVE,
                    "请先开始复核，再处理检查义务",
                )
        else:
            rejection = _prepare_obligation_decision(state, normalized_obligation)
            effective_scope = ""
            if rejection is None:
                try:
                    effective_scope = _resolve_decision_scope(
                        state, normalized_obligation, scope_key
                    )
                except ReviewLifecycleError as exc:
                    rejection = exc
            if rejection is None:
                row, action = await _write_obligation_decision(
                    conn,
                    state,
                    active,
                    obligation_id=normalized_obligation,
                    decision=normalized_decision,
                    note=note_text,
                    evidence_reference=evidence_text,
                    expected_revision=expected_revision,
                    actor=actor,
                    scope_key=effective_scope,
                )
                # 让本函数返回的门禁反映刚写入的决定（同事务内的一致视图）。
                if effective_scope:
                    state.scoped_decisions.setdefault(
                        normalized_obligation, {}
                    )[effective_scope] = row
                else:
                    state.obligation_decisions[normalized_obligation] = row
                effects.audits.append(
                    _obligation_audit_event(
                        actor,
                        action,
                        "success",
                        state,
                        obligation_id=normalized_obligation,
                        decision=normalized_decision,
                        revision=int(row.get("revision") or 1),
                        note=note_text,
                        evidence_reference=evidence_text,
                    )
                )
                gate = evaluate_completion_gate(state)
                outcome = ObligationDecisionData(
                    slot_id=state.slot_id,
                    current_document_version_id=(
                        int(state.slot_row["current_document_version_id"])
                        if state.slot_row.get("current_document_version_id") is not None
                        else None
                    ),
                    session=_session_summary(active),
                    decision=_decision_record(row),
                    completion_gate=gate,
                    blockers=gate.blockers,
                )

    if outcome is not None:
        return outcome
    assert rejection is not None  # 上面的每条分支要么给结果，要么给拒绝
    raise rejection

async def invalidate_review(
    conn: Any, slot_id: str, *, reason: Optional[str] = None, actor: str = "system"
) -> int:
    _require_autocommit(conn, operation="invalidate_review")
    """让该槽位上"已经对不上当前事实"的会话失效，并把槽位状态交回状态机重算。

    失效的判据是两个，任一成立即失效（原因码分别记录，因为用户要做的动作不同）：

    - 会话钉的 ``document_version_id`` 已不是槽位的当前版本 → ``document_version_changed``；
    - 会话钉的 ``analysis_basis_token`` 已不是当前分析代际 → ``analysis_basis_changed``。

    这是"防御性懒失效"的公开入口：版本替换与重新分析都在写入侧主动调用了失效钩子，
    但钩子可能因为进程重启、数据库短暂不可用而没有生效；每次读/写复核时再走一遍
    本方法，正确性就不依赖"钩子一定跑过"。

    槽位状态**不由本方法直接指定**：只把 ``review_state=REVIEW_REQUIRED`` 交给
    ``refresh_status``，身份未解决 / 口径冲突 / 没有当前文件的槽位，
    状态机会给出它们各自正确的状态。

    整个函数体在一个事务里：失效写入与它在同一把槽位锁之下读到的版本/代际
    必须是一个一致快照，否则"判它过期"这件事本身就可能依据了旧事实。
    清锁与审计在提交之后执行。
    """
    effects = _CommitEffects()
    invalidated_count = 0

    async with _mutation_scope(conn, effects):
        state = await _load_state(conn, slot_id, lock_slot=True, lock_session=True)
        if state is None:
            raise HTTPException(status_code=404, detail="material slot not found")

        targeted = state.active_session or state.completed_session
        if targeted is not None and reason:
            # 调用方指定了原因码时，作用对象收窄到"当前那一条会话"：
            # 这用于"已经知道该作废哪一条"的场景。
            invalidated = await review_session_store.invalidate_session(
                conn, review_session_id=targeted.get("review_session_id"), reason=reason
            )
            if invalidated is not None:
                effects.lock_clears.append(_lock_identity(targeted))
                effects.audits.append(
                    _audit_event(
                        actor,
                        "review.invalidate",
                        "success",
                        state,
                        review_session_id=str(targeted.get("review_session_id") or ""),
                        reason=reason,
                    )
                )
                await MaterialSlotService(conn).refresh_status(
                    slot_id, review_state=REVIEW_REQUIRED
                )
                invalidated_count = 1
        else:
            invalidated_count = await _invalidate_stale_sessions(
                conn, state, effects=effects, actor=actor
            )
            if invalidated_count:
                await MaterialSlotService(conn).refresh_status(
                    slot_id, review_state=REVIEW_REQUIRED
                )

    return invalidated_count


async def _invalidate_stale_sessions(
    conn: Any, state: ReviewState, *, effects: _CommitEffects, actor: str
) -> int:
    """把"钉着过期版本/代际"的会话就地失效（懒失效层），返回失效条数。

    两种情形分开记原因：版本被替换（``document_version_changed``）与
    分析重新跑过（``analysis_basis_changed``）是两件不同的事，
    用户要做的动作也不同（重新看文件 vs 重新看分析结论）。

    失效之后会把 ``state`` 里对应的字段清空：调用方（``start_review``）随后
    要据此创建新会话，留着一条"已经被作废的旧会话"会让它误以为已有活动会话。

    清锁与审计只登记进 ``effects``，由提交成功之后统一执行——
    事务回滚时旧会话仍然有效，提前清锁会让它在文件层面失去约束。
    """
    invalidated_count = 0
    for session in (state.active_session, state.completed_session):
        if session is None:
            continue
        version_changed = (
            state.slot_row.get("current_document_version_id") is None
            or int(session.get("document_version_id") or 0)
            != int(state.slot_row.get("current_document_version_id") or 0)
        )
        if version_changed:
            reason = INVALIDATION_REASON_DOCUMENT_VERSION_CHANGED
        elif state.basis_token and session.get("analysis_basis_token") != state.basis_token:
            reason = INVALIDATION_REASON_ANALYSIS_BASIS_CHANGED
        else:
            continue
        await review_session_store.invalidate_session(
            conn,
            review_session_id=session.get("review_session_id"),
            reason=reason,
        )
        invalidated_count += 1
        effects.lock_clears.append(_lock_identity(session))
        effects.audits.append(
            _audit_event(
                actor,
                "review.invalidate",
                "success",
                state,
                review_session_id=str(session.get("review_session_id") or ""),
                reason=reason,
            )
        )
        if session is state.active_session:
            state.active_session = None
        if session is state.completed_session:
            state.completed_session = None
    if invalidated_count:
        # 有效会话的身份可能已变化（或变空）——人工补核决定绑定的是**会话**，
        # 不随失效动作自动迁移（任务书 §十）。重新按当前有效会话装载一次，
        # 错误地沿用旧会话的决定等于让上一次复核的结论漏进这一次。
        await _load_obligation_decisions(conn, state)
    return invalidated_count


# ---- 主动失效钩子（写入侧） -------------------------------------------------


async def _find_completed_review_in_tx(
    conn: Any,
    job_uuid: str,
    *,
    for_update: bool = False,
    link: Optional[review_context_query.ReviewSlotLink] = None,
    slot_current_version_id: Optional[int] = None,
) -> Dict[str, Any]:
    """在当前分析代际上核对是否存在已完成的人工复核会话或有效编辑锁。

    锁顺序严格在 ``material_slots`` 之后先查 ``review_sessions``（必要时 FOR UPDATE），
    再读 ``analysis_jobs``，避免逆序加锁。不检查 ``current_fact_revision_id``，
    以便旧版无事实版本指针（legacy）样本也能按 ``analysis_revision`` 正确识别。
    """
    from src.services import issue_workflow_store

    normalized = str(job_uuid or "").strip()
    if not normalized:
        return {
            "completed": False,
            "review_session_id": None,
            "analysis_basis_token": None,
            "has_lock": False,
        }

    suffix = " FOR UPDATE" if for_update else ""
    session_rows = await conn.fetch(
        f"""
        SELECT id::text AS review_session_id,
               slot_id::text AS slot_id,
               document_version_id,
               analysis_job_uuid,
               analysis_basis_token,
               status
        FROM review_sessions
        WHERE analysis_job_uuid = $1
        ORDER BY completed_at DESC NULLS LAST, created_at DESC, id DESC{suffix}
        """,
        normalized,
    )
    sessions = [dict(r) for r in (session_rows or [])]

    job_row = await conn.fetchrow(
        "SELECT analysis_revision FROM analysis_jobs WHERE job_uuid = $1",
        normalized,
    )
    db_rev = dict(job_row).get("analysis_revision") if job_row is not None else None
    expected_basis = (
        review_session_store.build_analysis_basis_token(normalized, db_rev)
        if db_rev is not None
        else None
    )

    if link is None:
        link = await review_context_query.resolve_slot_link_for_job(conn, normalized)
    if link is not None and slot_current_version_id is None:
        slot_row = await review_context_query.load_slot_row_for_review(conn, link.slot_id)
        if slot_row is not None and slot_row.get("current_document_version_id") is not None:
            try:
                slot_current_version_id = int(slot_row["current_document_version_id"])
            except (TypeError, ValueError):
                slot_current_version_id = None

    matched_session: Optional[Dict[str, Any]] = None
    for sess in sessions:
        if str(sess.get("status") or "").strip().lower() != "completed":
            continue
        basis_ok = (expected_basis is None) or (
            str(sess.get("analysis_basis_token") or "").strip() == expected_basis
        )
        if not basis_ok:
            continue
        if link is not None:
            version_match = sess.get("document_version_id") == link.document_version_id
            pointer_ok = (
                slot_current_version_id is None
                or int(slot_current_version_id) == int(link.document_version_id)
            )
            if str(sess.get("slot_id") or "") == str(link.slot_id) and version_match and pointer_ok:
                matched_session = sess
                break
        else:
            matched_session = sess
            break

    lock = issue_workflow_store.get_review_lock(normalized)
    valid_lock = False
    if isinstance(lock, dict):
        lock_basis = str(lock.get("analysis_basis_token") or "").strip()
        lock_rev = str(lock.get("analysis_revision") or "").strip()
        lock_session_id = str(lock.get("review_session_id") or "").strip()
        basis_matches_lock = (
            expected_basis is None
            or (lock_basis and lock_basis == expected_basis)
            or (db_rev is not None and lock_rev == str(db_rev))
        )
        session_invalidated = any(
            lock_session_id
            and str(s.get("review_session_id") or "") == lock_session_id
            and str(s.get("status") or "").strip().lower() == "invalidated"
            for s in sessions
        )
        if basis_matches_lock and not session_invalidated:
            valid_lock = True

    return {
        "completed": bool(matched_session or valid_lock),
        "review_session_id": (
            str(matched_session.get("review_session_id") or "")
            if matched_session is not None
            else (str(lock.get("review_session_id") or "") if valid_lock and isinstance(lock, dict) else None)
        ),
        "analysis_basis_token": (
            str(matched_session.get("analysis_basis_token") or "")
            if matched_session is not None
            else expected_basis
        ),
        "has_lock": bool(lock),
    }


async def is_job_review_completed(
    job_uuid: str, *, status_payload: Optional[Dict[str, Any]] = None
) -> bool:
    """检查任务在当前分析版本下是否已完成人工复核（含 PostgreSQL 持久化会话与编辑锁）。

    配置了数据库时查询失败绝不静默降级为未完成，由调用方按 fail-closed 保留原任务。
    """
    from src.db.connection import DatabaseConnection
    from src.services import issue_workflow_store

    if isinstance(status_payload, dict):
        if str(status_payload.get("review_status") or "").strip().lower() == "completed":
            return True
        rr = status_payload.get("review_report")
        if isinstance(rr, dict):
            ob = rr.get("obligation_review")
            if isinstance(ob, dict) and str(ob.get("session_status") or "").strip().lower() == "completed":
                return True

    normalized = str(job_uuid or "").strip()
    if not normalized:
        return False

    if not (os.getenv("DATABASE_URL") or "").strip():
        return bool(issue_workflow_store.get_review_lock(normalized))

    conn = await DatabaseConnection.acquire()
    try:
        async with conn.transaction(readonly=True):
            info = await _find_completed_review_in_tx(conn, normalized, for_update=False)
            return bool(info.get("completed"))
    finally:
        await DatabaseConnection.release(conn)


async def invalidate_reviews_for_analysis_restart(
    job_uuid: str,
    *,
    reason: str = INVALIDATION_REASON_ANALYSIS_RESTARTED,
    skip_if_completed: bool = False,
    dispatch_id: Optional[str] = None,
) -> Dict[str, Any]:
    """重新分析启动时：让该任务上的活动/已完成复核立刻失效。

    为什么必须在**写入侧**主动做这一件事：只靠"下次打开页面才发现"时，
    页面会理直气壮地显示「已完成复核」，而它复核的是上一代分析结果。
    主动失效让界面立刻显示"需要重新复核"。

    同时清掉"复核完成后禁止改问题"的编辑锁：锁的语义是"当前代际上的复核
    已经收口"，代际一变锁就该开——否则用户会遇到"复核已失效但问题还是改不了"。

    这里**不**递增 ``analysis_revision``：那是"结果落库"路径的职责
    （见 ``clear_analysis_result_fingerprint`` 的注释）。本钩子清指纹并失效旧复核，
    同时登记排队状态。受保护的批量重跑会一并登记已准备就绪的派发标识，提交后可由队列恢复。

    当 ``skip_if_completed=True`` 时，在槽位与会话行锁之内复核是否已有针对当前
    分析版本的 completed 会话/有效编辑锁；若已存在则直接返回而不失效、不清锁，
    消除“筛选通过后、派发前刚完成人工复核”的竞态窗口。

    跨存储纪律与前四条写路径一致：清锁在事务**提交之后**做，
    且按 (session, basis) 精确比较——无条件按 job 清会误删并发下新会话的锁。
    """
    from src.db.connection import DatabaseConnection
    from src.services import issue_workflow_store

    # 变量名带安全后缀是有意的：日志门禁要求"插进 message 的裸变量名必须是
    # 可判定安全的标量"（前缀/后缀白名单）。用 `job_uuid` / `invalidated_count`
    # 这类名字，既满足门禁，也如实表达它们只是标识符与计数，不含材料原文。
    job_uuid = str(job_uuid or "").strip()
    if not job_uuid:
        return {"job_uuid": "", "sessions_invalidated": 0, "slot_id": None}

    # 没有配库就没有复核存储，更不会有复核会话可失效。
    # 直接返回而不是去 acquire（那会在未配库时抛异常）：钩子挂在**每一次**分析
    # 启动上，而仓库的多数测试都不配库，用异常路径收场只会把日志刷满噪声，
    # 让真正的失败被淹没。
    if not (os.getenv("DATABASE_URL") or "").strip():
        if skip_if_completed:
            lock = issue_workflow_store.get_review_lock(job_uuid)
            if lock:
                return {
                    "job_uuid": job_uuid,
                    "slot_id": lock.get("slot_id"),
                    "sessions_invalidated": 0,
                    "skipped_completed": True,
                    "review_session_id": lock.get("review_session_id"),
                    "reason": "review_completed",
                }
        return {
            "job_uuid": job_uuid,
            "slot_id": None,
            "sessions_invalidated": 0,
            "reason": reason,
            "skipped": "database_not_configured",
        }

    invalidated_sessions: List[Dict[str, Any]] = []
    dispatch_pending = False
    slot_uuid: Optional[str] = None
    skipped_info: Optional[Dict[str, Any]] = None
    conn = await DatabaseConnection.acquire()
    try:
        async with conn.transaction():
            link = await review_context_query.resolve_slot_link_for_job(conn, job_uuid)
            slot_uuid = link.slot_id if link is not None else None
            slot_current_ver: Optional[int] = None
            if slot_uuid is not None:
                # 锁顺序：槽位行锁必须在会话行之前（模块顶部 LOCK ORDER）。
                locked_slot = await review_session_store.lock_slot_row(conn, slot_uuid)
                if locked_slot is not None and locked_slot.get("current_document_version_id") is not None:
                    try:
                        slot_current_ver = int(locked_slot["current_document_version_id"])
                    except (TypeError, ValueError):
                        slot_current_ver = None
            if skip_if_completed:
                completed_info = await _find_completed_review_in_tx(
                    conn,
                    job_uuid,
                    for_update=True,
                    link=link,
                    slot_current_version_id=slot_current_ver,
                )
                if completed_info.get("completed"):
                    skipped_info = completed_info
                else:
                    # 磁盘队列尚未发布时，另一个批次也可能已经取得此任务的重跑资格。
                    job_status = await conn.fetchval(
                        "SELECT status FROM analysis_jobs WHERE job_uuid = $1 FOR UPDATE",
                        job_uuid,
                    )
                    if job_status in {"queued", "processing", "running"}:
                        return {"skipped_active": True, "status": job_status}
            if skipped_info is None:
                invalidated_sessions = await review_session_store.invalidate_sessions_for_job(
                    conn, job_uuid, reason=reason
                )
                await review_session_store.clear_analysis_result_fingerprint(conn, job_uuid)
                queued_rows = await review_session_store.mark_analysis_job_queued(
                    conn, job_uuid, dispatch_id=dispatch_id
                )
                dispatch_pending = bool(dispatch_id and queued_rows)
                if slot_uuid is not None and invalidated_sessions:
                    await MaterialSlotService(conn).refresh_status(
                        slot_uuid, review_state=REVIEW_REQUIRED
                    )
    finally:
        await DatabaseConnection.release(conn)

    if skipped_info is not None:
        return {
            "job_uuid": job_uuid,
            "slot_id": slot_uuid,
            "sessions_invalidated": 0,
            "skipped_completed": True,
            "review_session_id": skipped_info.get("review_session_id"),
            "reason": "review_completed",
        }

    # 提交之后：按会话身份精确清锁（fail-closed：失败保留锁，只记运维错误）。
    for item in invalidated_sessions:
        _clear_workflow_lock_if_matches(
            job_uuid,
            review_session_id=str(item.get("review_session_id") or ""),
            analysis_basis_token=str(item.get("analysis_basis_token") or ""),
        )
    invalidated_count = len(invalidated_sessions)
    if invalidated_count:
        logger.info(
            "Review sessions invalidated for reanalysis of job %s (invalidated_count=%s)",
            job_uuid,
            invalidated_count,
        )
    return {
        "job_uuid": job_uuid,
        "slot_id": slot_uuid,
        "sessions_invalidated": invalidated_count,
        "reason": reason,
        "dispatch_pending": dispatch_pending,
    }


# ---- 工作流编辑锁（与 issue_workflow_store 同一份持久化） -------------------


def _lock_identity(session: Dict[str, Any]) -> Dict[str, Any]:
    """会话 → 清除编辑锁所需的身份三元组。

    必须带上 session 与 basis：清除只按 job_id 做时，并发下会误删**后来会话**
    留下的锁——那等于把"复核已完成、问题不可改"这条安全约束从别人身上摘掉。
    """
    return {
        "job_uuid": str(session.get("analysis_job_uuid") or ""),
        "review_session_id": str(session.get("review_session_id") or ""),
        "analysis_basis_token": str(session.get("analysis_basis_token") or ""),
    }


def _set_workflow_lock_or_raise(
    effects: _CommitEffects, state: ReviewState, *, actor: str, session: Dict[str, Any]
) -> None:
    """在**事务内**落下"问题不可再改"的编辑锁；失败即中止本次复核（fail-closed）。

    三个设计点：

    1. **锁与 issue 决定写在同一份文件、同一把文件锁下**。跨存储做不到原子事务，
       所以让锁跟着它保护的数据走：否则"复核刚完成、锁还没落下"的那一瞬间，
       一次 issue 修改会静默穿过去（§五十七）。
    2. **失败必须让复核失败**。此前这里吞掉异常，结果是
       "PostgreSQL 提交 review_session=completed，但编辑锁没落下"——
       用户仍然可以改一份"已完成复核"的问题。编辑锁是**安全约束**，
       它没落下就不允许宣称复核完成。
    3. **记下锁的身份**（job + session + basis），供提交失败时精确补偿。
       无条件按 job 清锁会在并发下误删后来会话留下的锁。
    4. **CAS**：写入之前先比对问题集合快照。若快照已变（别人把 issue 改回
       待处理，或把它加入忽略清单），**不写锁**，抛 409 review_workflow_changed。
       比较与写入在同一把 ``_state_lock`` 之下完成（``set_review_lock_if_problem_snapshot_matches``）。
    """
    from src.services import issue_workflow_store

    job_uuid = str(state.analysis.job_uuid or "")
    review_session_id = str(session.get("review_session_id") or "")
    basis_token = str(session.get("analysis_basis_token") or "")
    analysis_revision = str(
        (state.analysis.result_meta or {}).get("analysis_revision") or ""
    ).strip() or (
        str(state.analysis.analysis_revision)
        if state.analysis.analysis_revision is not None
        else None
    )
    try:
        outcome = issue_workflow_store.set_review_lock_if_problem_snapshot_matches(
            job_uuid,
            expected_token=state.problem_snapshot_token,
            slot_id=state.slot_id,
            review_session_id=review_session_id,
            analysis_basis_token=basis_token,
            completed_by=actor,
            analysis_revision=analysis_revision,
        )
    except Exception as exc:  # noqa: BLE001 - 任何写入失败都必须阻止复核成功
        logger.error(
            "Failed to persist review edit lock for job %s; aborting completion",
            job_uuid,
            exc_info=True,
        )
        raise ReviewLifecycleError(
            503,
            ERROR_REVIEW_LOCK_UNAVAILABLE,
            "无法记录复核锁定状态，本次复核未完成，请稍后重试",
        ) from exc

    if str(outcome.get("status") or "") != "written":
        # 门禁判定所用的问题集合在落锁之前变了（有人改了 issue 状态，或把它加进
        # 忽略清单）。这时**不能**让本次复核成立：它锁住的将不再是被判定的那份问题集合。
        # 放回问题集合并让外层回滚。
        raise ReviewLifecycleError(
            409,
            ERROR_REVIEW_WORKFLOW_CHANGED,
            "问题处理状态已发生变化，请刷新后重新确认",
            expected_problem_token=str(outcome.get("expected_decision_token") or ""),
            current_problem_token=str(outcome.get("current_decision_token") or ""),
        )

    effects.lock_writes.append(
        {
            "job_uuid": job_uuid,
            "review_session_id": review_session_id,
            "analysis_basis_token": basis_token,
        }
    )


def _clear_workflow_lock_if_matches(
    job_uuid: str, *, review_session_id: str, analysis_basis_token: str
) -> bool:
    """按 (job, session, basis) 精确清除编辑锁。

    **fail-closed 方向**：清锁失败时保留锁（用户暂时改不了问题，可以重开复核），
    而不会出现"数据库说复核已失效、文件却把问题解锁了"。因此失败只记运维错误，
    不抛给调用方——它发生在提交之后，抛出去也改不了已提交的数据库结论。
    """
    from src.services import issue_workflow_store

    job_uuid = str(job_uuid or "").strip()
    if not job_uuid:
        return False
    try:
        return bool(
            issue_workflow_store.clear_review_lock_if_matches(
                job_uuid,
                review_session_id=review_session_id,
                analysis_basis_token=analysis_basis_token,
            )
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "Failed to clear review edit lock for job %s; the lock stays "
            "(issues remain non-editable until the review is reopened)",
            job_uuid,
        )
        return False


# ---- 小工具 -----------------------------------------------------------------


def _mutation_data(
    state: ReviewState, session: Dict[str, Any], *, gate_override: bool = False
) -> ReviewMutationData:
    gate = evaluate_completion_gate(state)
    if gate_override:
        gate = CompletionGate(can_complete=True, blockers=[])
    return ReviewMutationData(
        slot_id=state.slot_id,
        current_document_version_id=(
            int(state.slot_row["current_document_version_id"])
            if state.slot_row.get("current_document_version_id") is not None
            else None
        ),
        session=_session_summary(session),
        completion_gate=gate,
        blockers=gate.blockers,
    )


def _coverage_summary_value(state: ReviewState, key: str) -> Optional[int]:
    coverage = build_coverage(state.analysis.result_meta.get("obligation_coverage"))
    if not coverage.available or coverage.summary is None:
        return None
    return getattr(coverage.summary, key, None)


def _audit_event(
    actor: str,
    action: str,
    result: str,
    state: ReviewState,
    *,
    review_session_id: str,
    **extra: Any,
) -> Dict[str, Any]:
    """构造一条审计事件（纯函数，不写盘）。

    ``details`` 只放安全字段（槽位、版本、任务、原因）——**不放** finding 全文、
    PDF 原文、raw_response。审计日志是"谁在什么时候做了什么"，不是第二份分析结果。

    构造与写入分开，是为了让业务成功审计能在**PostgreSQL 提交之后**才落盘：
    写在事务体内会出现"审计说复核完成、数据库实际回滚了"。
    """
    details: Dict[str, Any] = {
        "slot_id": state.slot_id,
        "document_version_id": state.analysis.document_version_id,
        "analysis_job_uuid": state.analysis.job_uuid,
        "analysis_basis_token": state.basis_token,
        "review_session_id": review_session_id,
    }
    details.update({key: value for key, value in extra.items() if value is not None})
    return {
        "action": action,
        "actor": actor,
        "result": result,
        "resource_type": "review_session",
        "resource_id": review_session_id,
        "details": details,
    }


def _obligation_audit_event(
    actor: str,
    action: str,
    result: str,
    state: ReviewState,
    *,
    obligation_id: str,
    decision: str,
    revision: int,
    note: Optional[str],
    evidence_reference: Optional[str],
) -> Dict[str, Any]:
    """构造一条人工补核审计事件（纯函数；落盘在提交之后，与复核审计同一纪律）。

    复用唯一的审计体系（``append_audit_event`` 的 JSONL），不另开第二套。
    ``note`` / ``evidence_reference`` 是复核人**自己写下**的补核依据——
    它们就是审计要回答的"凭什么这么判"；finding 全文与材料原文仍然不进审计。
    """
    session = state.active_session or state.completed_session or {}
    resource_id = f"{session.get('review_session_id') or ''}:{obligation_id}"
    return {
        "action": action,
        "actor": actor,
        "result": result,
        "resource_type": "review_obligation_decision",
        "resource_id": resource_id,
        "details": {
            "slot_id": state.slot_id,
            "document_version_id": state.analysis.document_version_id,
            "analysis_job_uuid": state.analysis.job_uuid,
            "analysis_basis_token": state.basis_token,
            "review_session_id": str(session.get("review_session_id") or ""),
            "obligation_id": obligation_id,
            "decision": decision,
            "revision": revision,
            "note": note,
            "evidence_reference": evidence_reference,
        },
    }


def _append_audit_best_effort(event: Dict[str, Any]) -> None:
    """把审计事件追加到 JSONL（尽力而为）。

    数据库**已经提交**之后才调用，因此这里失败不能反向把业务结果说成失败
    （那会变成"复核其实成功了，但用户被告知失败"）。失败只记运维错误。
    真要做到"审计与业务同生共死"需要数据库 outbox，属于另一个层面的改造，
    本轮不做（评审意见也明确不要引入完整 event bus）。
    """
    try:
        append_audit_event(**event)
    except Exception:  # noqa: BLE001 - 见上：提交后的审计失败不改业务结论
        logger.exception(
            "Failed to append review audit event %s (business result already committed)",
            str(event.get("action") or ""),
        )


def _iso(value: Any) -> str:
    if value is None:
        return ""
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


def _opt_iso(value: Any) -> Optional[str]:
    return None if value is None else _iso(value)


def _opt_text(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


__all__ = [
    "ReviewLifecycleError",
    "ReviewState",
    "evaluate_start_gate",
    "evaluate_completion_gate",
    "load_review_by_slot",
    "load_review_by_job",
    "start_review",
    "complete_review",
    "reopen_review",
    "decide_obligation",
    "invalidate_review",
    "invalidate_reviews_for_analysis_restart",
]


async def confirm_material_dimensions(conn, job_uuid: str, *, actor: str, request: dict, actual_file_hash: str) -> dict:
    """写法与金额分开校验、同一事务记录；共用槽位→会话→任务锁序。"""
    from src.services import document_scope
    import json
    _require_autocommit(conn, operation='confirm_material_dimensions')
    selections={k:v for k,v in request.items() if k in ('writing','amount') and v is not None}
    if not selections: raise HTTPException(422,'至少确认一个维度')
    effects=_CommitEffects()
    async with _mutation_scope(conn,effects):
        link=await review_context_query.resolve_slot_link_for_job(conn,job_uuid)
        if not link: raise HTTPException(409,'材料版本不可用')
        state=await _load_state(conn,link.slot_id,lock_slot=True,lock_session=True)
        if not state: raise HTTPException(404,'材料槽位不存在')
        _require_job_belongs_to_state(state,job_uuid)
        job=await conn.fetchrow('SELECT file_hash,status FROM analysis_jobs WHERE job_uuid=$1',job_uuid)
        if state.analysis.document_version_id!=request['document_version_id'] or not job or actual_file_hash!=request['file_hash'] or job['file_hash']!=actual_file_hash:
            raise HTTPException(409,'材料版本或原件已变化')
        kind=(state.analysis.result_meta.get('document_profile') or {}).get('report_kind',{}).get('value')
        resolution=state.analysis.result_meta.get('document_scope_resolution') or {}
        from src.services.material_writing import budget_enabled
        if kind!='final' and not (kind=='budget' and budget_enabled() and resolution.get('domain')=='budget'):
            raise HTTPException(422,'当前材料尚未启用经过验收的模板写法链路')
        tables={'writing':'document_writing_scope_decisions','amount':'document_scope_decisions'}
        choices={'writing':'writing_scope','amount':'material_scope'}
        for absent in set(tables)-set(selections):
            if await conn.fetchval(f'SELECT 1 FROM {tables[absent]} WHERE request_id=$1::uuid',request['request_id']):
                raise HTTPException(409,'提交维度与原请求不一致')
        result={}
        pending={}
        for dimension,selection in selections.items():
            table=tables[dimension]
            choice=choices[dimension]
            existing=await conn.fetchrow(f'SELECT * FROM {table} WHERE request_id=$1::uuid',request['request_id'])
            if existing:
                saved=document_scope.decision_dict(existing)
                expected={'job_uuid':job_uuid,'document_version_id':request['document_version_id'],'file_hash':actual_file_hash,
                          choice:selection['value'],'note':selection['note'],'evidence_reference':selection['evidence_reference'],'actor':actor,
                          'analysis_basis_token':request['analysis_basis_token']}
                if dimension=='writing':
                    expected['conflict_acknowledged']=selection.get('acknowledge_conflicts',False)
                    saved_independent=any(e.get('dimension')=='human_cover_independent' and e.get('value') is True for e in saved.get('source_evidence',[]))
                    if saved_independent!=selection.get('cover_independent',False): raise HTTPException(409,'同一请求不能改变依据独立性')
                if any(saved.get(k)!=v for k,v in expected.items()): raise HTTPException(409,'提交标识已被用于另一决定')
                result[dimension]=saved
            else: pending[dimension]=selection
        if result and pending: raise HTTPException(409,'提交维度与原请求不一致')
        if result: return result
        if state.basis_token!=request['analysis_basis_token'] or not state.analysis.completed or job['status'] in {'queued','processing','running'}:
            raise HTTPException(409,'分析已变化或正在重算')
        for dimension,selection in pending.items():
            table=tables[dimension]
            prev=await conn.fetchval(f'SELECT max(revision) FROM {table} WHERE job_uuid=$1 AND document_version_id=$2',job_uuid,request['document_version_id']) or 0
            if prev!=selection['expected_revision']: raise HTTPException(409,'该维度已被其他人更新，请刷新')
            if dimension=='writing':
                evidence=(state.analysis.result_meta.get('document_scope_resolution') or {}).get('evidence') or []
                conflicts=[e for e in evidence if selection['value']!='unknown' and e.get('scope')!=selection['value']]
            else:
                evidence=document_scope.scope_evidence({'result':{'meta':state.analysis.result_meta}})
                conflicts=document_scope.source_conflicts(evidence,selection['value'])
            if conflicts and not selection.get('acknowledge_conflicts'): raise HTTPException(409,'选择与原文存在反向证据，请明确核对')
            if dimension=='writing': evidence=[*evidence,{'dimension':'human_cover_independent','value':selection.get('cover_independent',False)}]
            selection.update(revision=prev+1,source_evidence=evidence)
        invalidated=await review_session_store.invalidate_sessions_for_job(conn,job_uuid,reason='material_dimensions_changed')
        locked=await conn.fetchrow('SELECT file_hash,status FROM analysis_jobs WHERE job_uuid=$1 FOR UPDATE',job_uuid)
        if locked['file_hash']!=actual_file_hash or locked['status'] in {'queued','processing','running'}: raise HTTPException(409,'分析已开始或原件已变化')
        for dimension,selection in pending.items():
            table=tables[dimension]
            choice=choices[dimension]
            extra=',conflict_acknowledged' if dimension=='writing' else ''
            extra_value=',$12' if dimension=='writing' else ''
            args=[request['request_id'],job_uuid,request['document_version_id'],actual_file_hash,selection['revision'],state.basis_token,
                  selection['value'],selection['note'],selection['evidence_reference'],json.dumps(selection['source_evidence'],ensure_ascii=False),actor]
            if dimension=='writing':args.append(selection.get('acknowledge_conflicts',False))
            saved=await conn.fetchrow(f'''INSERT INTO {table}(request_id,job_uuid,document_version_id,file_hash,revision,analysis_basis_token,{choice},note,evidence_reference,source_evidence,actor{extra})
                VALUES($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11{extra_value}) RETURNING *''',*args)
            result[dimension]=document_scope.decision_dict(saved)
        effects.lock_clears.extend({'job_uuid':job_uuid,'review_session_id':str(item['review_session_id']),'analysis_basis_token':str(item.get('analysis_basis_token') or '')} for item in invalidated)
        await review_session_store.clear_analysis_result_fingerprint(conn,job_uuid)
        await conn.execute("UPDATE analysis_jobs SET status='queued',updated_at=NOW() WHERE job_uuid=$1",job_uuid)
        return result
