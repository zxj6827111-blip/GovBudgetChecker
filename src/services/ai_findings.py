"""
AI检查服务
直接调用 LLM 进行合规检查，生成统一的 IssueItem 格式结果
"""
import logging
import json
import time
import asyncio
import os
import hashlib
from pathlib import Path
from typing import List, Dict, Any, Mapping, Optional
import traceback
import re

from src.schemas.issues import IssueItem, JobContext, AnalysisConfig
from src.engine.ai.extractor_client import (
    AuditIssueList, AuditOutcome, ExtractorClient, ExtractorConfig, _combine_outcomes,
)
from src.engine.ai.audit_prompts import SPECIALTIES
from src.services.check_progress import update_progress
from src.services.ai_issue_interpreter import interpret_ai_issue, normalize_ai_severity
from src.services.ai_input_builder import build_structured_context
from src.services.ai_candidate_contract import validate_ai_candidate_batch
from src.services.ai_window_builder import (
    build_text_windows,
    final_audit_plan,
    map_offset_to_page,
    uncovered_ranges,
    window_page_map,
)
from src.utils.logging_config import describe_exception, safe_log_extra
from src.utils.provenance import ENGINE_VERSION, read_finding_provenance

logger = logging.getLogger(__name__)


def _attempt_count(receipt: Mapping[str, Any]) -> int:
    attempts = receipt.get("attempts")
    return 1 if attempts is None else max(0, int(attempts))


class AIFindingsService:
    """AI检查服务"""
    
    def __init__(self, config: AnalysisConfig, runtime_config: Optional[dict] = None):
        self.config = config
        self.ai_client = ExtractorClient()  # 复用现有AI客户端
        if runtime_config:
            from src.services.ai_model_settings import create_client
            self.ai_client = ExtractorClient(ExtractorConfig(
                enabled=True, direct_only=True, audit_provider="managed", main_provider="managed",
                audit_model=runtime_config["model"], main_model=runtime_config["model"],
                timeout=runtime_config["timeout_s"], max_tokens=runtime_config["max_tokens"],
            ))
            self.ai_client._direct_ai_client = create_client(runtime_config)
        self.ai_errors = []  # 聚合AI错误信息
        self.audit_window_chars = self._read_int_env("AI_AUDIT_WINDOW_CHARS", 12000, 2000)
        self.audit_overlap_chars = self._read_int_env("AI_AUDIT_WINDOW_OVERLAP", 1200, 200)
        if self.audit_overlap_chars >= self.audit_window_chars:
            self.audit_overlap_chars = max(200, self.audit_window_chars // 4)
        self.audit_max_windows = self._read_int_env("AI_AUDIT_MAX_WINDOWS", 12, 1)
        self.audit_max_concurrency = self._read_int_env("AI_AUDIT_MAX_CONCURRENCY", 2, 1)
        self.ai_coverage: Dict[str, Any] = {}
        self.audit_diagnostics: Dict[str, Any] = {}
        self._trace_enabled = os.getenv("AI_AUDIT_TRACE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._trace_path: Optional[Any] = None
        self._windows_meta: List[Dict[str, Any]] = []
    
    async def analyze(self, context: JobContext) -> List[IssueItem]:
        """执行AI分析"""
        # 确保配置项有合理的默认值
        ai_enabled = getattr(self.config, 'ai_enabled', True)
        if not ai_enabled:
            logger.info("AI分析已禁用")
            return []
        
        start_time = time.time()
        self._progress_job_id = context.job_id
        logger.info(f"开始AI分析: job_id={context.job_id}")

        # 重置错误计数与覆盖记录
        self.ai_errors = []
        self.ai_coverage = {}
        self.audit_diagnostics = {}
        self._windows_meta = []
        self._trace_path = self._resolve_trace_path(context)

        # 防御性留痕清理（review 🟢2）：ledger 里的 content 含材料原文，
        # 正常链路由 analyze_dual 在任务结束时 pop 走；若上一任务异常路径
        # 漏 pop，残留留痕会跨任务累积且可能把旧正文计入本次 ai_execution
        # 判定——入口处丢弃残留，保证每次分析的留痕只属于本任务。
        stale_ledger = self.ai_client.pop_call_ledger()
        if stale_ledger:
            logger.warning(
                "丢弃上一任务残留的 %d 条 AI 调用留痕（异常路径未 pop）",
                len(stale_ledger),
            )

        try:
            # 合并所有页面文本用于语义审计，同时计算页码偏移量
            page_texts = context.page_texts if context.page_texts else []
            if not page_texts:
                logger.warning("文档文本为空，跳过AI语义审计")
                self.ai_errors.append(
                    {"type": "audit_no_input", "reason": "no_page_texts", "timestamp": time.time()}
                )
                self.ai_coverage = self._empty_coverage("not_run", "no_page_texts")
                return []
            
            # 计算每页的起始偏移量（用于后续页码映射）
            page_offsets = []  # [(start_offset, end_offset, page_number), ...]
            current_offset = 0
            for i, text in enumerate(page_texts):
                page_start = current_offset
                page_end = current_offset + len(text)
                page_offsets.append((page_start, page_end, i + 1))  # 页码从1开始
                current_offset = page_end + 1  # +1 for \n separator
            
            all_text = "\n".join(page_texts)
            self.page_offsets = page_offsets
            if not all_text.strip():
                logger.warning("文档文本为空，跳过AI语义审计")
                self.ai_errors.append(
                    {"type": "audit_no_input", "reason": "blank_text", "timestamp": time.time()}
                )
                self.ai_coverage = self._empty_coverage("not_run", "blank_text")
                return []
            
            from src.services.document_profile_resolver import resolve_report_kind_from_path

            self._final_audit = resolve_report_kind_from_path(context.pdf_path, page_texts) == "final"
            if self._final_audit:
                self.ai_client.config.recover_incomplete_audit = True
                self.audit_max_concurrency = self._read_int_env("AI_AUDIT_MAX_CONCURRENCY", 1, 1)
            # 生成文档哈希（全量文本，窗口哈希再叠加窗口身份）
            doc_hash = hashlib.sha1(all_text.encode('utf-8')).hexdigest()[:16]

            # 按句子/段落边界切窗；重叠窗口只用于避免边界漏检，不改变全局偏移。
            if self._final_audit:
                self.audit_window_chars = self._read_int_env("AI_AUDIT_WINDOW_CHARS", 24000, 2000)
                self.audit_overlap_chars = self._read_int_env("AI_AUDIT_WINDOW_OVERLAP", 400, 200)
                _, _, windows = final_audit_plan(page_texts, window_chars=self.audit_window_chars,
                                                 overlap_chars=self.audit_overlap_chars)
            else:
                windows = build_text_windows(
                    all_text, page_offsets, window_chars=self.audit_window_chars,
                    overlap_chars=self.audit_overlap_chars, max_windows=self.audit_max_windows,
                )
            self._windows_meta = [window.to_dict(all_text) for window in windows]
            gaps = uncovered_ranges(windows, len(all_text))
            for gap in gaps:
                gap["pages"] = self._pages_in_range(page_offsets, gap["start"], gap["end"])
            if gaps:
                logger.warning(
                    "AI审计窗口上限触发，文档部分内容未进入AI审计: gap_count=%s, total=%s",
                    len(gaps),
                    len(all_text),
                )
                self.ai_errors.append(
                    {
                        "type": "audit_window_limit_reached",
                        "uncovered_ranges": gaps,
                        "covered_chars": len(all_text) - sum(gap["chars"] for gap in gaps),
                        "total_chars": len(all_text),
                        "windows": len(windows),
                        "window_size": self.audit_window_chars,
                        "max_windows": self.audit_max_windows,
                        "specialties": list(SPECIALTIES),
                        "timestamp": time.time(),
                    }
                )

            # 输入表征增强：结构化事实 + 表格关系 + 页码 + 可引用 ID。
            self.structured_context = build_structured_context(
                page_texts,
                getattr(context, "page_tables", None),
                fact_context=getattr(context, "fact_context", None),
                check_receipts=(getattr(context, "meta", {}) or {}).get("check_receipts"),
            )

            window_results = await self._run_window_audits(
                windows=windows,
                doc_hash=doc_hash,
                total_text_len=len(all_text),
            )
            semantic_issues: List[Dict[str, Any]] = []
            for result in window_results:
                window_issues = result.get("issues") or []
                for issue in window_issues:
                    if isinstance(issue, dict):
                        issue["audit_origin"] = dict(result.get("origin") or {})
                semantic_issues.extend(window_issues)
            before_dedupe = len(semantic_issues)
            semantic_issues = self._dedupe_semantic_issues(semantic_issues, require_same_edit=self._final_audit)
            
            # 转换为IssueItem格式，传入页码偏移量
            issues = self._convert_semantic_issues_to_items(semantic_issues, context, page_offsets)
            issues = self._populate_bbox_hints(issues, context)
            noise_decisions = []
            if self._final_audit:
                from src.services.final_ai_noise import FinalNoiseReview

                reviewed, noise_decisions = FinalNoiseReview(page_texts, context.page_tables).apply(
                    [item.model_dump(mode="json") for item in issues]
                )
                issues = [IssueItem.model_validate(item) for item in reviewed]
            self.ai_coverage = self._build_coverage(
                all_text=all_text,
                page_offsets=page_offsets,
                windows=windows,
                gaps=gaps,
                window_results=window_results,
            )
            self.audit_diagnostics = self._build_diagnostics(
                window_results=window_results,
                all_text=all_text,
                before_dedupe=before_dedupe,
                after_dedupe=len(semantic_issues),
                final_candidates=len(issues),
            )
            
            if noise_decisions:
                self.audit_diagnostics["final_noise_review"] = noise_decisions

            elapsed = time.time() - start_time
            logger.info(f"AI分析完成: job_id={context.job_id}, issues={len(issues)}, elapsed={elapsed:.2f}s")
            
            return issues
            
        except Exception as e:
            # 用 logger.exception：异常栈进 StructuredFormatter 的独立 exception 字段，
            # message 保持无原文（把 traceback 拼进 message 会带出 pydantic 校验异常里的输入值）
            logger.exception(
                "AI分析失败",
                extra=safe_log_extra({"job_id": context.job_id, **describe_exception(e)}),
            )
            
            # 记录分析失败错误（不落材料原文）
            self.ai_errors.append({
                "type": "analysis_failure",
                "error_type": type(e).__name__,
                "error": self.ai_client._safe_error_text(e),
                "timestamp": time.time()
            })
            self.ai_coverage = self._empty_coverage("failed", "analysis_failure")
            
            return []

    def _resolve_trace_path(self, context: JobContext) -> Optional[Path]:
        if not self._trace_enabled:
            return None
        job_id = str(context.job_id or "").strip()
        if not job_id or "/" in job_id or "\\" in job_id:
            return None
        try:
            root = Path(os.getenv("UPLOAD_DIR", "uploads")).resolve()
            target_dir = root / job_id
            target_dir.mkdir(parents=True, exist_ok=True)
            return target_dir / "ai_audit_trace.jsonl"
        except Exception:
            return None

    @staticmethod
    def _pages_in_range(
        page_offsets: List[tuple], start: int, end: int
    ) -> List[int]:
        pages = []
        for page_start, page_end, page in page_offsets:
            if page_start < end and page_end > start:
                pages.append(int(page))
        return pages

    async def resume_failed_units(
        self, context: JobContext, previous: Mapping[str, Any], *, operator_retry: bool = False,
    ) -> Dict[str, Any]:
        """从同一材料版本补跑断点，只发出待补的专业请求。原回执不在此写回。"""
        from copy import deepcopy
        from src.services.ai_window_builder import TextWindow, pages_for_range

        path = Path(context.pdf_path)
        with path.open("rb") as handle:
            actual_hash = hashlib.file_digest(handle, "sha256").hexdigest()
        if actual_hash != previous.get("pdf_sha256"):
            raise ValueError("续跑材料指纹不同")
        old_coverage = previous["coverage"]
        retained = deepcopy(list(previous.get("ai_issues") or []))
        all_text, offsets, _ = final_audit_plan(context.page_texts)
        self.page_offsets = offsets
        self.structured_context = build_structured_context(
            context.page_texts, context.page_tables, fact_context=context.fact_context,
            check_receipts=(context.meta or {}).get("check_receipts"),
        )

        windows = {}
        for entry in old_coverage.get("windows") or []:
            begin, end = entry["start"], entry["end"]
            if not 0 <= begin < end <= len(all_text) or entry["window_id"] in windows:
                raise ValueError("续跑窗口偏移越界或重复")
            window = TextWindow(entry["window_id"], begin, end, all_text[begin:end],
                                pages_for_range(offsets, begin, end), entry.get("boundary") or "sentence")
            if window.to_dict(all_text)["text_sha1"] != entry.get("text_sha1") or window.pages != entry.get("pages"):
                raise ValueError("续跑窗口与先前原文和物理页不匹配")
            windows[window.window_id] = window

        def item_key(item):
            from src.services.final_ai_noise import literal_evidence, normalized
            from src.services.ai_issue_interpreter import saved_problem_kind

            page, quote = literal_evidence(item)
            return (saved_problem_kind(item), page, normalized(quote),
                    *(normalized(item.get(field)) for field in ("expected", "actual", "difference", "suggestion")))

        keys = {item_key(item) for item in retained}
        pending, resumed = [], []
        seen_units = set()
        for unit in old_coverage.get("failed_units") or []:
            key = (unit.get("window_id"), unit.get("specialty"))
            if key in seen_units or key[0] not in windows or key[1] not in SPECIALTIES:
                raise ValueError("续跑回执重复或未指向合法专业窗口")
            seen_units.add(key)
        planned = int(old_coverage.get("planned_calls") or 0)
        previous_succeeded = int(old_coverage.get("succeeded_calls") or 0)
        if (planned != len(windows) * len(SPECIALTIES) or not 0 <= previous_succeeded <= planned
                or len(seen_units) + previous_succeeded != planned):
            raise ValueError("续跑历史回执与已计划专业数量不一致")
        for unit in old_coverage.get("failed_units") or []:
            window = windows[unit["window_id"]]
            specialty = unit["specialty"]
            first_attempts = _attempt_count(unit)
            if first_attempts >= 2 and not operator_retry:
                pending.append(deepcopy(unit))
                continue
            outcome = await self.ai_client.audit_specialty_once(
                window.text, self._window_audit_context(window), specialty,
                attempt=first_attempts + 1,
            )
            for issue in outcome.issues:
                self._shift_issue_span(issue, window.start, len(all_text))
                self._map_evidence_pair_pages(issue, window)
            additions = self._convert_semantic_issues_to_items(
                self._dedupe_semantic_issues(outcome.issues, require_same_edit=True), context, offsets
            )
            from src.services.final_ai_noise import FinalNoiseReview

            reviewed, decisions = FinalNoiseReview(context.page_texts, context.page_tables).apply(
                [item.model_dump(mode="json") for item in additions]
            )
            added_ids = []
            for item in reviewed:
                key = item_key(item)
                if key in keys:
                    continue
                keys.add(key)
                item["id"] = "resumed-ai-" + hashlib.sha256(repr((actual_hash, key)).encode()).hexdigest()[:28]
                added_ids.append(item["id"])
                retained.append(item)
            receipt = {"window_id": window.window_id, "specialty": specialty, "pages": window.pages,
                       "first_attempt": deepcopy(unit), "resume": outcome.to_dict(),
                       "added_ids": added_ids, "noise_decisions": decisions}
            resumed.append(receipt)
            if outcome.status not in {"ok", "empty"}:
                pending.append({
                    **unit, "status": outcome.status, "attempts": first_attempts + 1,
                    "retry_count": first_attempts, "error_type": outcome.error_type,
                    "http_status": outcome.http_status, "retryable": outcome.retryable,
                    "rejection_reasons": dict(outcome.rejection_reasons),
                })
        # 成功的专业由原成功回执和此次补跑共同决定。旧失败明细仅保留在尝试历史里。
        coverage = deepcopy(old_coverage)
        pending_keys = {(unit["window_id"], unit["specialty"]) for unit in pending}
        effective_windows = {
            specialty: [window for wid, window in windows.items() if (wid, specialty) not in pending_keys]
            for specialty in SPECIALTIES
        }
        valid_empty = sum(row["resume"]["status"] == "empty" for row in resumed)
        valid_findings = sum(row["resume"]["status"] == "ok" for row in resumed)
        succeeded = previous_succeeded + valid_empty + valid_findings
        gaps = uncovered_ranges(list(windows.values()), len(all_text))
        complete = bool(planned and succeeded == planned and not pending and not gaps)
        retry_calls = sum(_attempt_count(row["first_attempt"]) > 0 for row in resumed)
        total_attempts = int(coverage.get("attempts_total", planned)) + len(resumed)
        statuses = [unit["status"] for unit in pending]
        budget = coverage.get("call_budget") or {}
        explicit_attempts = int(budget.get("operator_resume_attempts") or 0) + (len(resumed) if operator_retry else 0)
        coverage.update(
            status="complete" if complete else "partial",
            reason="all_planned_calls_valid" if complete else "window_or_call_incomplete",
            succeeded_calls=succeeded,
            effective_completed_calls=succeeded,
            failed_units=pending,
            failed_calls=sum(status in {"error", "invalid", "truncated"} for status in statuses),
            partial_calls=statuses.count("partial"),
            invalid_calls=statuses.count("invalid"),
            truncated_calls=statuses.count("truncated"),
            unknown_calls=sum(status not in {"error", "invalid", "truncated", "partial"} for status in statuses),
            valid_empty_calls=int(coverage.get("valid_empty_calls") or 0) + valid_empty,
            valid_finding_calls=int(coverage.get("valid_finding_calls") or 0) + valid_findings,
            retried_calls=int(coverage.get("retried_calls") or 0) + retry_calls,
            retry_attempts=int(coverage.get("retry_attempts") or 0) + retry_calls,
            attempts_total=total_attempts,
            uncovered_ranges=[
                {**gap, "pages": pages_for_range(offsets, gap["start"], gap["end"]), "reason": "window_limit"}
                for gap in gaps
            ],
            call_budget={**budget, "attempts_total": total_attempts, "operator_resume_attempts": explicit_attempts},
            specialty_coverage=self._specialty_page_coverage(all_text, offsets, len(windows), effective_windows),
        )
        return {"pdf_sha256": actual_hash, "original_ai_count": len(previous.get("ai_issues") or []),
                "ai_issues": retained, "resumed_units": [*(previous.get("resumed_units") or []), *resumed],
                "coverage": coverage}

    @staticmethod
    def _specialty_page_coverage(all_text, page_offsets, planned_windows, effective_windows):
        coverage = {}
        for specialty, windows in effective_windows.items():
            missing = uncovered_ranges(windows, len(all_text))
            full_pages = [page for begin, end, page in page_offsets if end > begin and
                          not any(begin < gap["end"] and end > gap["start"] for gap in missing)]
            coverage[specialty] = {
                "effective_windows": len(windows), "planned_windows": planned_windows,
                "required_physical_pages": len(page_offsets), "fully_covered_physical_pages": full_pages,
                "unreadable_or_blank_pages": [page for begin, end, page in page_offsets if begin == end],
                "uncovered_ranges": missing,
            }
        return coverage

    def _empty_coverage(self, status: str, reason: str) -> Dict[str, Any]:
        return {
            "version": 1,
            "status": status,
            "reason": reason,
            "capabilities": self._capabilities(),
            "planned_calls": 0,
            "completed_calls": 0,
            "completed_calls_includes_failed": True,
            "finished_calls": 0,
            "succeeded_calls": 0,
            "effective_completed_calls": 0,
            "failed_calls": 0,
            "valid_empty_calls": 0,
            "partial_calls": 0,
            "invalid_calls": 0,
            "truncated_calls": 0,
            "unknown_calls": 0,
            "retried_calls": 0,
            "retry_attempts": 0,
            "attempts_total": 0,
            "failed_units": [],
            "windows": [],
            "uncovered_ranges": [],
            "coverage_note": "已检查范围不等于保证无遗漏。",
        }

    @staticmethod
    def _capabilities() -> Dict[str, str]:
        return {
            "text_semantics": "implemented",
            "narrative_consistency": "implemented",
            "deterministic_numeric": "rule_owned",
            "structure_full_document": "rule_owned",
            "visual_layout": "not_covered_text_only",
        }

    def _build_coverage(
        self,
        *,
        all_text: str,
        page_offsets: List[tuple],
        windows: List[Any],
        gaps: List[dict],
        window_results: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        calls: List[Dict[str, Any]] = []
        legacy_windows = 0
        for result in window_results:
            outcome = result.get("outcome")
            if isinstance(outcome, dict):
                calls.extend(outcome.get("calls") or [])
            elif result.get("issues") is not None:
                legacy_windows += 1
                calls.append(
                    {
                        "specialty": "legacy_mock",
                        "status": "unknown",
                        "provider": None,
                        "model": None,
                        "prompt_version": None,
                        "contract_mode": "legacy_mock",
                    }
                )
        statuses = [str(call.get("status") or "unknown") for call in calls]
        succeeded_statuses = {"ok", "empty"}
        failed_statuses = {"error", "invalid", "truncated"}
        succeeded = sum(status in succeeded_statuses for status in statuses)
        failed = sum(status in failed_statuses for status in statuses)
        partial = sum(status == "partial" for status in statuses)
        invalid = sum(status == "invalid" for status in statuses)
        truncated = sum(status == "truncated" for status in statuses)
        empty = sum(status == "empty" for status in statuses)
        ok = sum(status == "ok" for status in statuses)
        unknown = sum(status not in succeeded_statuses | failed_statuses | {"partial"} for status in statuses)
        accepted_candidates = sum(int(call.get("accepted_count") or 0) for call in calls)
        rejected_candidates = sum(int(call.get("rejected_count") or 0) for call in calls)
        planned = len(windows) * len(SPECIALTIES)
        if legacy_windows:
            planned = legacy_windows
        finished = len(calls)
        attempts_total = sum(_attempt_count(call) for call in calls)
        retried_calls = sum(
            1 for call in calls
            if int(call.get("retry_count") or 0) > 0
            or _attempt_count(call) > 1
        )
        retry_attempts = sum(max(0, _attempt_count(call) - 1) for call in calls)
        failed_units: List[Dict[str, Any]] = []
        for result in window_results:
            window = result.get("window")
            outcome = result.get("outcome")
            if not isinstance(outcome, dict):
                continue
            pages = list(getattr(window, "pages", None) or [])
            window_id = getattr(window, "window_id", None)
            for call in outcome.get("calls") or []:
                call_status = str(call.get("status") or "unknown")
                if call_status in succeeded_statuses:
                    continue
                failed_units.append(
                    {
                        "specialty": call.get("specialty"),
                        "window_id": window_id,
                        "pages": pages,
                        "status": call_status,
                        "error_type": call.get("error_type"),
                        "http_status": call.get("http_status"),
                        "retryable": call.get("retryable"),
                        "attempts": _attempt_count(call),
                        "retry_count": int(call.get("retry_count") or 0),
                        "accepted_count": call.get("accepted_count"),
                        "rejected_count": call.get("rejected_count"),
                        "rejection_reasons": call.get("rejection_reasons"),
                    }
                )
        covered_pages = sorted(
            {page for window in windows for page in window.pages}
        )
        total_pages = len(page_offsets)
        effective_windows = {
            specialty: [result["window"] for result in window_results
                        if any(call.get("specialty") == specialty and call.get("status") in succeeded_statuses
                               for call in (result.get("outcome") or {}).get("calls") or [])]
            for specialty in SPECIALTIES
        }
        specialty_coverage = self._specialty_page_coverage(all_text, page_offsets, len(windows), effective_windows)
        if not windows:
            status = "not_run"
            reason = "no_windows"
        elif calls and all(status == "error" for status in statuses):
            status = "failed"
            reason = "all_calls_failed"
        elif gaps or failed or partial or unknown or (planned and succeeded < planned):
            status = "partial"
            reason = "window_or_call_incomplete"
        elif calls and succeeded == planned:
            status = "complete"
            reason = "all_planned_calls_valid"
        elif legacy_windows:
            status = "unknown"
            reason = "legacy_call_without_outcome"
        else:
            status = "partial"
            reason = "no_successful_calls"
        unit_retries = max(0, int(getattr(self.ai_client.config, "specialty_retries", 0) or 0))
        return {
            "version": 1,
            "status": status,
            "reason": reason,
            "capabilities": self._capabilities(),
            "specialties": list(SPECIALTIES),
            "document_chars": len(all_text),
            "pages_total": total_pages,
            "pages_covered": covered_pages,
            "planned_calls": planned,
            # 兼容旧字段：completed_calls 表示“已结束的检查单元”，包含失败。
            # 页面必须用 succeeded_calls 表示有效完成，不能把失败算成完成。
            "completed_calls": finished,
            "completed_calls_includes_failed": True,
            "finished_calls": finished,
            "succeeded_calls": succeeded,
            "effective_completed_calls": succeeded,
            "failed_calls": failed,
            "valid_empty_calls": empty,
            "valid_finding_calls": ok,
            "partial_calls": partial,
            "invalid_calls": invalid,
            "truncated_calls": truncated,
            "unknown_calls": unknown,
            "retried_calls": retried_calls,
            "retry_attempts": retry_attempts,
            "attempts_total": attempts_total,
            "call_budget": {
                "unit_retries": unit_retries,
                "max_attempts_per_unit": 1 + unit_retries,
                "max_total_attempts": planned * (1 + unit_retries),
                "attempts_total": attempts_total,
            },
            "failed_units": failed_units,
            "specialty_coverage": specialty_coverage,
            "accepted_candidates": accepted_candidates,
            "rejected_candidates": rejected_candidates,
            "windows": list(self._windows_meta),
            "uncovered_ranges": [
                {
                    **gap,
                    "pages": gap.get("pages")
                    or self._pages_in_range(page_offsets, gap["start"], gap["end"]),
                    "reason": "window_limit",
                }
                for gap in gaps
            ],
            "coverage_note": (
                "有效完成只统计 ok/empty；失败、非法、截断和未覆盖不计入完成。"
                "已检查范围不等于保证无遗漏；结构/视觉能力边界见 capabilities。"
            ),
        }

    def _build_diagnostics(
        self,
        *,
        window_results: List[Dict[str, Any]],
        all_text: str,
        before_dedupe: int,
        after_dedupe: int,
        final_candidates: int,
    ) -> Dict[str, Any]:
        calls: List[Dict[str, Any]] = []
        prompt_versions: List[str] = []
        provider_models: List[str] = []
        rejection_reasons: Dict[str, int] = {}
        model_output = 0
        validation_accepted = 0
        rejected = 0
        attempts_total = 0
        retried_units = 0
        retry_attempts = 0
        for result in window_results:
            outcome = result.get("outcome")
            if not isinstance(outcome, dict):
                continue
            for call in outcome.get("calls") or []:
                calls.append(dict(call))
                call_attempts = _attempt_count(call)
                attempts_total += call_attempts
                if call_attempts > 1:
                    retried_units += 1
                    retry_attempts += call_attempts - 1
            for version in outcome.get("prompt_versions") or []:
                if version and version not in prompt_versions:
                    prompt_versions.append(version)
            provider = outcome.get("provider")
            model = outcome.get("model")
            if provider or model:
                marker = f"{provider or 'unknown'}/{model or 'unknown'}"
                if marker not in provider_models:
                    provider_models.append(marker)
            model_output += int(outcome.get("raw_count") or 0)
            validation_accepted += int(outcome.get("accepted_count") or 0)
            rejected += int(outcome.get("rejected_count") or 0)
            for key, value in (outcome.get("rejection_reasons") or {}).items():
                rejection_reasons[key] = rejection_reasons.get(key, 0) + int(value or 0)
        return {
            "version": 1,
            "document_chars": len(all_text),
            "prompt_versions": prompt_versions,
            "provider_models": provider_models,
            "calls": calls,
            "stages": {
                "model_output": model_output,
                "validation_accepted": validation_accepted,
                "validation_rejected": rejected,
                "normalized": before_dedupe,
                "after_dedupe": after_dedupe,
                "final_candidates": final_candidates,
            },
            "rejection_reasons": rejection_reasons,
            "attempts_total": attempts_total,
            "retried_units": retried_units,
            "retry_attempts": retry_attempts,
            "stage_notes": {
                "deterministic_numeric": "规则/程序复算，AI 数值仅为模型判断",
                "structure_full_document": "缺表缺章由完整文档结构与确定性规则负责",
                "visual_layout": "纯文本 AI 不宣称完成颜色/横排等视觉检查",
            },
            "trace": {
                "enabled": bool(self._trace_enabled),
                "retained": bool(self._trace_path),
                "scope": "window_text+prompt+raw_response" if self._trace_path else "none",
                "location": self._trace_path.name if self._trace_path else None,
                "excluded_from_public_api": True,
            },
        }

    def _write_trace(self, record: Dict[str, Any]) -> None:
        if not self._trace_path:
            return
        try:
            payload = json.dumps(record, ensure_ascii=False)
            # 材料全文与原始响应只留在任务目录，不进入普通日志或公开 API。
            fd = os.open(self._trace_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(payload + "\n")
        except Exception as exc:
            logger.warning("AI audit trace write failed: %s", type(exc).__name__)

    
    def _convert_semantic_issues_to_items(self, semantic_issues: List[Dict[str, Any]], context: JobContext, page_offsets: List[tuple] = None) -> List[IssueItem]:
        """将语义问题转换为IssueItem格式"""
        issues = []
        page_ranges = page_offsets or []
        known_page_count = (
            len(page_offsets)
            if page_offsets is not None
            else len(context.page_texts or [])
        )
        
        for idx, issue in enumerate(semantic_issues):
            try:
                confidence = issue.get("confidence")
                try:
                    if confidence is not None and float(confidence) < 0.75:
                        continue
                except Exception:
                    pass

                # 只有明确的页码或能映射到原始页文本的 span 才携带页码。
                # 缺少 span 时不把默认偏移 0 误当第一页；span 映射优先于模型自报页码。
                page_number: Optional[int] = None
                span_start: Optional[int] = None
                full_text = "\n".join(context.page_texts or [])
                anchor = str(issue.get("quote") or issue.get("original") or "")
                span = issue.get("span")
                if isinstance(span, (list, tuple)) and len(span) == 2:
                    try:
                        candidate_start = int(span[0])
                        # [0, 0] 是提取器的未命中占位符，不能映射成第 1 页。
                        candidate_end = int(span[1])
                        actual_span = full_text[candidate_start:candidate_end]
                        if (0 <= candidate_start < candidate_end <= len(full_text)
                                and anchor.strip()
                                and re.sub(r"\s+", "", actual_span) == re.sub(r"\s+", "", anchor)):
                            span_start = candidate_start
                    except (TypeError, ValueError):
                        pass
                if span_start is not None:
                    page_number = map_offset_to_page(page_ranges, span_start)
                if page_number is None:
                    try:
                        raw_page = int(str(issue.get("page")).strip())
                        if 0 < raw_page and (
                            known_page_count == 0 or raw_page <= known_page_count
                        ):
                            page_number = raw_page
                    except (TypeError, ValueError):
                        pass

                item = self._build_ai_issue_item(
                    raw_issue=issue,
                    context=context,
                    idx=idx,
                    page_number=page_number,
                )
                issues.append(item)
                
            except Exception as e:
                # 只记可定位信息（序号 / 规则号 / 字段名）+ 错误指纹。
                # 绝不能把 issue 整体拼进 message：它带着 evidence_text 等 PDF 原文，
                # 而 message 字段不经过 redact_log_fields 脱敏。
                logger.warning(
                    "转换语义问题失败",
                    extra=safe_log_extra(
                        {
                            "issue_index": idx,
                            "issue_rule_id": str(issue.get("rule_id") or "")
                            if isinstance(issue, dict)
                            else "",
                            "issue_field_names": sorted(str(key) for key in issue)
                            if isinstance(issue, dict)
                            else [],
                            **describe_exception(e),
                        }
                    ),
                )
                continue
        
        return issues

    def _build_ai_issue_item(
        self,
        *,
        raw_issue: Dict[str, Any],
        context: JobContext,
        idx: int,
        page_number: Optional[int],
    ) -> IssueItem:
        fallback_rule_id = f"AI-SEM-{idx:03d}"
        interpreted = interpret_ai_issue(
            raw_issue,
            page_number=page_number,
            fallback_rule_id=fallback_rule_id,
        )

        evidence_text = str(
            interpreted["quote"] or interpreted["context"] or interpreted["original"] or ""
        )
        evidence_item: Dict[str, Any] = {
            "type": "text_content",
            "text": evidence_text,
            "text_snippet": evidence_text,
            "original": interpreted["original"],
            "context": interpreted["context"],
            "quote": interpreted["quote"],
        }
        if page_number is not None:
            evidence_item["page"] = page_number
        evidence = [evidence_item]

        raw_bbox = raw_issue.get("bbox")
        location_level = str(raw_issue.get("location_level") or "unresolved")
        verification_status = str(raw_issue.get("verification_status") or "unverified")
        if (
            isinstance(raw_bbox, list)
            and len(raw_bbox) == 4
            and location_level in {"exact_cell", "exact_span"}
            and verification_status == "verified"
        ):
            evidence[0]["bbox"] = raw_bbox
            evidence[0]["location_level"] = location_level
            evidence[0]["verification_status"] = verification_status

        # 版本留痕（P2-02）：AI finding 记录实际使用的模型与提示词版本。
        # 这里不填 rule_version——本条问题是语义审计提示词产出的，
        # 并非本地规则集里某条规则命中的结果，硬填规则版本会造成误导性归因。
        provenance = read_finding_provenance(raw_issue)

        # AC-11/RC-11：候选声明的身份必须过白名单——fact/evidence ID 不在
        # 当前事实上下文里的（模型幻觉 ID）一律剔除并留计数，不透传给合并器；
        # 模型声称的 expected/actual 金额只是"模型声称"，不是系统计算结果，
        # 打上 provenance 标记供界面与导出区分。
        candidate_relation_id = str(raw_issue.get("check_relation_id") or "").strip() or None
        raw_fact_ids = raw_issue.get("fact_ids", [])
        raw_evidence_ids = raw_issue.get("evidence_ids", [])
        fact_context = getattr(context, "fact_context", None)
        filtered_metrics = dict(interpreted["metrics"])
        if isinstance(raw_issue.get("page"), int) and raw_issue["page"] > 0:
            filtered_metrics["ai_reported_page"] = raw_issue["page"]
        fact_context_data = (
            fact_context if isinstance(fact_context, Mapping) else {}
        )
        raw_facts = fact_context_data.get("facts")
        raw_facts = raw_facts if isinstance(raw_facts, list) else []
        known_fact_ids: set[str] = set()
        known_evidence_ids: set[str] = set()
        known_relation_ids: set[str] = set()
        evidence_ids_by_fact: Dict[str, set[str]] = {}
        for fact in raw_facts:
            if not isinstance(fact, Mapping):
                continue
            fact_uid = str(fact.get("fact_uid") or "").strip()
            if fact_uid:
                known_fact_ids.add(fact_uid)
                evidence_ids_by_fact.setdefault(fact_uid, set())
            evidence_ids = fact.get("evidence_ids")
            if isinstance(evidence_ids, list):
                normalized_evidence = {
                    str(item).strip() for item in evidence_ids if str(item).strip()
                }
                known_evidence_ids.update(normalized_evidence)
                if fact_uid:
                    evidence_ids_by_fact[fact_uid].update(normalized_evidence)
            extra_dims = fact.get("extra_dims") if isinstance(fact.get("extra_dims"), Mapping) else {}
            refs = extra_dims.get("evidence_refs")
            if isinstance(refs, list):
                ref_ids = {
                    str(ref.get("evidence_id") or "").strip()
                    for ref in refs
                    if isinstance(ref, Mapping) and str(ref.get("evidence_id") or "").strip()
                }
                known_evidence_ids.update(ref_ids)
                if fact_uid:
                    evidence_ids_by_fact[fact_uid].update(ref_ids)
        for source in (fact_context_data, getattr(context, "meta", {})):
            source = source if isinstance(source, Mapping) else {}
            receipts = source.get("check_receipts") or source.get("required_checks")
            if not isinstance(receipts, list):
                continue
            for item in receipts:
                if isinstance(item, Mapping):
                    relation = str(item.get("check_relation_id") or "").strip()
                    if not relation and item.get("rule_id") and item.get("sub_check_id"):
                        relation = f"{item['rule_id']}:{item['sub_check_id']}"
                    if relation:
                        known_relation_ids.add(relation)
                elif isinstance(item, str) and item.strip():
                    known_relation_ids.add(item.strip())

        candidate_id = str(raw_issue.get("candidate_id") or f"{context.job_id}:semantic:{idx}").strip()
        raw_relation_id = raw_issue.get("check_relation_id") or raw_issue.get("relation_id")
        raw_fact_candidates = raw_issue.get("fact_candidates", [])
        identity_claimed = bool(
            raw_fact_ids
            or raw_evidence_ids
            or raw_relation_id
            or raw_fact_candidates
        )
        contract_candidate: Dict[str, Any] = {
            "candidate_id": candidate_id,
            "fact_ids": raw_fact_ids,
            "evidence_ids": raw_evidence_ids,
            "fact_candidates": raw_fact_candidates,
            "semantic_uncertainties": raw_issue.get("semantic_uncertainties", []),
        }
        if raw_relation_id:
            contract_candidate["check_relation_id"] = raw_relation_id
        contract = validate_ai_candidate_batch(
            {"candidates": [contract_candidate]},
            allowed_fact_ids=known_fact_ids,
            allowed_evidence_ids=known_evidence_ids,
            allowed_relation_ids=known_relation_ids,
        )
        accepted_candidates = contract.get("accepted") or []
        contract_accepted = bool(accepted_candidates)
        validated = accepted_candidates[0] if contract_accepted else {}
        candidate_relation_id = None
        candidate_fact_ids: List[str] = []
        candidate_evidence_ids: List[str] = []
        rejection_reasons: List[str] = []
        merge_notes: List[str] = []

        def _safe_candidate_ids(value: Any, allowed: set[str]) -> List[str]:
            if not isinstance(value, list):
                return []
            return list(dict.fromkeys(
                str(item).strip() for item in value
                if str(item).strip() and str(item).strip() in allowed
            ))

        if contract_accepted:
            candidate_fact_ids = list(validated.get("fact_ids") or [])
            candidate_evidence_ids = list(validated.get("evidence_ids") or [])
            candidate_relation_id = validated.get("check_relation_id")
            if candidate_relation_id and candidate_fact_ids:
                submitted_evidence = set(candidate_evidence_ids)
                unanchored_facts = [
                    fact_id for fact_id in candidate_fact_ids
                    if not (submitted_evidence & evidence_ids_by_fact.get(fact_id, set()))
                ]
                if not candidate_evidence_ids or unanchored_facts:
                    contract_accepted = False
                    rejection_reasons.append("fact_evidence_mismatch")
            if contract_accepted and candidate_relation_id and candidate_fact_ids:
                linked_evidence = set().union(
                    *(evidence_ids_by_fact.get(fact_id, set()) for fact_id in candidate_fact_ids)
                )
                for fact_candidate in validated.get("fact_candidates") or []:
                    candidate_fact_evidence = set(fact_candidate.get("evidence_ids") or [])
                    if (
                        not candidate_fact_evidence
                        or not candidate_fact_evidence.issubset(linked_evidence)
                        or not (candidate_fact_evidence & submitted_evidence)
                    ):
                        contract_accepted = False
                        rejection_reasons.append("candidate_value_evidence_mismatch")
                        break

        filter_note: Dict[str, int] = {}
        if not identity_claimed:
            # 纯文字候选没有声明任何事实/证据身份：这不是关联失败，也不是可合并结果。
            contract_state = "no_identity_claimed"
            merge_notes.append("no_fact_evidence_or_relation_claimed")
            candidate_fact_ids = []
            candidate_evidence_ids = []
            candidate_relation_id = None
        elif contract_accepted:
            contract_state = "accepted"
            if not candidate_relation_id or not candidate_fact_ids:
                merge_notes.append("missing_check_relation_or_fact_ids")
        else:
            candidate_fact_ids = _safe_candidate_ids(raw_fact_ids, known_fact_ids)
            candidate_evidence_ids = _safe_candidate_ids(raw_evidence_ids, known_evidence_ids)
            if isinstance(raw_fact_ids, list):
                filter_note["unknown_fact_ids"] = len(raw_fact_ids) - len(candidate_fact_ids)
            elif raw_fact_ids not in (None, []):
                filter_note["invalid_fact_ids_field"] = 1
            if isinstance(raw_evidence_ids, list):
                filter_note["unknown_evidence_ids"] = len(raw_evidence_ids) - len(candidate_evidence_ids)
            elif raw_evidence_ids not in (None, []):
                filter_note["invalid_evidence_ids_field"] = 1
            candidate_relation_id = (
                raw_relation_id if raw_relation_id in known_relation_ids else None
            )
            if raw_relation_id and candidate_relation_id is None:
                filter_note["unknown_relation_ids"] = 1
            rejected = (contract.get("rejected") or [{}])[0]
            if rejected.get("error") != "unknown_source_reference":
                filter_note["contract_rejections"] = 1
            if not rejection_reasons:
                raw_error = rejected.get("error")
                rejection_reasons.append(
                    raw_error if isinstance(raw_error, str) else "candidate_schema_invalid"
                )
            if raw_fact_candidates:
                filter_note["rejected_fact_candidates"] = (
                    len(raw_fact_candidates) if isinstance(raw_fact_candidates, list) else 1
                )
            contract_state = "rejected"
        if filter_note:
            filtered_metrics["ai_candidate_ids_filtered"] = filter_note
        filtered_metrics["ai_candidate_id"] = candidate_id
        filtered_metrics["ai_candidate_contract"] = (
            "accepted"
            if contract_state == "accepted"
            else "no_identity_claimed"
            if contract_state == "no_identity_claimed"
            else "identity_claims_removed"
        )
        filtered_metrics["ai_candidate_contract_state"] = contract_state
        filtered_metrics["ai_merge_eligible"] = bool(
            contract_accepted and candidate_relation_id and candidate_fact_ids
        )
        if rejection_reasons:
            filtered_metrics["ai_candidate_rejection_reasons"] = list(
                dict.fromkeys(rejection_reasons)
            )
        if merge_notes:
            filtered_metrics["ai_candidate_merge_notes"] = list(dict.fromkeys(merge_notes))
        uncertainties = validated.get("semantic_uncertainties") if contract_accepted else None
        uncertainties = uncertainties or raw_issue.get("semantic_uncertainties")
        if uncertainties:
            filtered_metrics["ai_semantic_uncertainties"] = uncertainties
        if contract_accepted and validated.get("fact_candidates"):
            filtered_metrics["ai_fact_candidates"] = validated["fact_candidates"]
        if raw_issue.get("validation"):
            filtered_metrics["ai_audit_validation"] = raw_issue.get("validation")
        if raw_issue.get("audit_specialty"):
            filtered_metrics["ai_audit_specialty"] = raw_issue.get("audit_specialty")
        if raw_issue.get("audit_origins"):
            filtered_metrics["ai_audit_origins"] = raw_issue.get("audit_origins")
        if raw_issue.get("merged_count"):
            filtered_metrics["ai_merged_count"] = raw_issue.get("merged_count")
        if raw_issue.get("evidence_pairs"):
            filtered_metrics["evidence_pairs"] = raw_issue.get("evidence_pairs")
        if raw_issue.get("evidence_pairs_rejected"):
            filtered_metrics["evidence_pairs_rejected"] = raw_issue.get("evidence_pairs_rejected")

        expected = str(interpreted.get("expected") or "").strip()
        actual = str(interpreted.get("actual") or "").strip()
        difference = str(interpreted.get("difference") or "").strip()
        check = str(interpreted.get("check") or "").strip()
        table_or_section = str(interpreted.get("table_or_section") or "").strip()
        amounts_provenance = None
        calculation_basis = None
        if any((expected, actual, difference)):
            amounts_provenance = "model_claimed_not_verified"
            calculation_basis = {
                "source": "model_claim",
                "verified": False,
                "basis": "模型输出，未经程序复算",
                "unit": None,
                "precision": None,
                "rule_version": None,
            }
            filtered_metrics["amounts_provenance"] = amounts_provenance
            filtered_metrics["difference"] = difference
            filtered_metrics["calculation_basis"] = calculation_basis
        location = dict(interpreted["location"])
        if raw_issue.get("evidence_pairs"):
            location["evidence_pairs"] = raw_issue.get("evidence_pairs")
        if raw_issue.get("evidence_pairs_rejected"):
            location["evidence_pairs_rejected"] = raw_issue.get("evidence_pairs_rejected")

        return IssueItem(
            id=f"ai_semantic_{context.job_id}_{idx}_{int(time.time())}",
            source="ai",
            rule_id=str(interpreted["rule_id"]),
            severity=str(interpreted["severity"]),
            severity_label=str(interpreted.get("severity_label") or ""),
            title=str(interpreted["title"]),
            message=str(interpreted["message"]),
            evidence=evidence,
            location=location,
            metrics=dict(filtered_metrics),
            page_number=page_number,
            bbox=(
                raw_bbox
                if isinstance(raw_bbox, list)
                and len(raw_bbox) == 4
                and location_level in {"exact_cell", "exact_span"}
                and verification_status == "verified"
                else None
            ),
            location_level=location_level,
            verification_status=verification_status,
            suggestion=str(interpreted["suggestion"]),
            expected=expected or None,
            actual=actual or None,
            difference=difference or None,
            check=check or None,
            table_or_section=table_or_section or None,
            amounts_provenance=amounts_provenance,
            calculation_basis=calculation_basis,
            tags=list(
                dict.fromkeys(
                    [
                        *interpreted["tags"],
                        "AI检测",
                        "语义审计",
                        "全量审查",
                    ]
                )
            ),
            created_at=time.time(),
            check_relation_id=candidate_relation_id,
            fact_ids=candidate_fact_ids,
            evidence_ids=candidate_evidence_ids,
            model_version=provenance["model_version"],
            prompt_version=provenance["prompt_version"],
            engine_version=ENGINE_VERSION,
        )

    def _populate_bbox_hints(self, issues: List[IssueItem], context: JobContext) -> List[IssueItem]:
        if not issues or not getattr(context, "pdf_path", None):
            return issues

        from src.utils.issue_bbox import PDFBBoxLocator

        locator = PDFBBoxLocator(str(context.pdf_path))
        try:
            resolved: List[IssueItem] = []
            for issue in issues:
                try:
                    resolved.append(locator.locate(issue))
                except Exception as exc:
                    logger.warning("AI issue bbox locate failed: %s", exc)
                    resolved.append(issue)
            return resolved
        finally:
            locator.close()

    async def _run_window_audits(
        self,
        windows: List[Any],
        doc_hash: str,
        total_text_len: int,
    ) -> List[Dict[str, Any]]:
        if not windows:
            return []

        semaphore = asyncio.Semaphore(self.audit_max_concurrency)
        completed = 0
        failed = 0
        job_id = getattr(self, "_progress_job_id", None)
        if job_id:
            update_progress(
                job_id,
                "ai",
                state="running",
                total=len(windows),
                completed=0,
                current_step="正在检查文本",
                unit="段文本",
            )

        final_audit = getattr(self, "_final_audit", False)
        reached_deadline = False

        def deadline_outcome(outcomes, attempts):
            combined = _combine_outcomes(list(outcomes.values()))
            combined.status = "partial"
            calls = {call["specialty"]: call for call in combined.calls if call.get("specialty")}
            for specialty in SPECIALTIES:
                current = calls.get(specialty) or {}
                observed = int(current.get("attempts") or 0)
                count = attempts.get(specialty, 0)
                if not current or observed < count:
                    calls[specialty] = {
                        **current, "specialty": specialty, "status": "partial", "error_type": "audit_deadline",
                        "attempts": count, "retry_count": max(0, count - 1),
                    }
            combined.calls = [calls[specialty] for specialty in SPECIALTIES]
            combined.attempts = sum(int(call.get("attempts") or 0) for call in combined.calls)
            return combined

        async def audit_one(window: Any) -> Dict[str, Any]:
            nonlocal completed, failed
            window_hash = hashlib.sha1(
                f"{doc_hash}:{window.window_id}:{window.start}".encode("utf-8")
            ).hexdigest()[:12]
            origin = {
                "window_id": window.window_id,
                "start": window.start,
                "end": window.end,
                "pages": list(window.pages),
                "boundary": window.boundary,
                "hard_split": bool(window.hard_split),
            }
            specialty_outcomes: Dict[str, AuditOutcome] = {}
            attempts: Dict[str, int] = {}

            def remember(outcome: AuditOutcome) -> None:
                if outcome.specialty:
                    specialty_outcomes[outcome.specialty] = outcome

            observers = {"on_outcome": remember, "on_attempt": attempts.__setitem__} if final_audit else {}
            async with semaphore:
                try:
                    window_issues = await self.ai_client.ai_full_report_audit(
                        window.text,
                        window_hash,
                        structured_context=self._window_audit_context(window), **observers,
                    )
                except asyncio.CancelledError:
                    failed += 1
                    self.ai_errors.append(
                        {
                            "type": "audit_window_cancelled",
                            "window_index": window.window_id,
                            "message": "检查超时或已取消",
                            "timestamp": time.time(),
                        }
                    )
                    if not reached_deadline:
                        raise
                    raw = deadline_outcome(specialty_outcomes, attempts)
                    window_issues = AuditIssueList(raw.issues, raw)
                except Exception as exc:
                    failed += 1
                    error_text = self.ai_client._safe_error_text(exc)
                    logger.warning(
                        "AI window audit failed: window=%s error_type=%s",
                        window.window_id,
                        type(exc).__name__,
                    )
                    self.ai_errors.append(
                        {
                            "type": "audit_window_failed",
                            "window_index": window.window_id,
                            "window_start": window.start,
                            "window_end": window.end,
                            "pages": list(window.pages),
                            "error": error_text,
                            "timestamp": time.time(),
                        }
                    )
                    if self._trace_path is not None:
                        self._write_trace(
                            {
                                "job_id": job_id,
                                "window": window.to_dict(""),
                                "window_text": window.text,
                                "origin": origin,
                                "specialty": "window",
                                "prompt": "",
                                "raw_response": "",
                                "error": {
                                    "error_type": type(exc).__name__,
                                    "message": error_text,
                                },
                                "outcome": {"status": "error"},
                            }
                        )
                    return {
                        "window": window,
                        "issues": [],
                        "origin": origin,
                        "outcome": {
                            "status": "error",
                            "calls": [
                                {
                                    "specialty": specialty,
                                    "status": "error",
                                    "error_type": type(exc).__name__,
                                    "retryable": False,
                                    "attempts": 1,
                                    "retry_count": 0,
                                    "error": error_text,
                                }
                                for specialty in SPECIALTIES
                            ],
                            "attempts": len(SPECIALTIES),
                        },
                    }
                finally:
                    completed += 1
                    if job_id:
                        update_progress(
                            job_id,
                            "ai",
                            completed=completed,
                            failed=failed,
                            current_step=f"已处理 {completed}/{len(windows)} 段文本",
                        )

            raw_outcome = getattr(window_issues, "outcome", None)
            outcome_dict = raw_outcome.to_dict() if hasattr(raw_outcome, "to_dict") else None
            if outcome_dict is None:
                # 兼容测试/旧 client：普通 list 没有 outcome，按“旧调用形态”记录，
                # 不能伪造成已完成，也不能据此判失败。
                outcome_dict = {
                    "status": "legacy_call",
                    "calls": [
                        {
                            "specialty": "legacy_call",
                            "status": "unknown",
                            "contract_mode": "legacy_call",
                        }
                    ],
                }
            elif self._trace_path is not None:
                exchanges = getattr(raw_outcome, "raw_exchanges", None) or []
                if not exchanges:
                    exchanges = [
                        {
                            "specialty": "unknown",
                            "prompt": getattr(raw_outcome, "prompt_text", ""),
                            "raw_response": getattr(raw_outcome, "raw_content", ""),
                        }
                    ]
                for exchange in exchanges:
                    self._write_trace(
                        {
                            "job_id": job_id,
                            "window": window.to_dict(""),
                            "window_text": window.text,
                            "origin": origin,
                            "specialty": exchange.get("specialty"),
                            "attempt": exchange.get("attempt"),
                            "prompt": exchange.get("prompt") or "",
                            "raw_response": exchange.get("raw_response") or "",
                            "error": exchange.get("error"),
                            "outcome": outcome_dict,
                        }
                    )

            kept_issues: List[Dict[str, Any]] = []
            for issued in window_issues:
                if not isinstance(issued, dict):
                    continue
                if self._is_boundary_fragment(issued, window):
                    self.ai_errors.append(
                        {
                            "type": "audit_fragment_from_window_boundary",
                            "window_index": window.window_id,
                            "problem_type": issued.get("problem_type") or issued.get("type"),
                            "span": issued.get("span"),
                            "reason": "窗口起点在句中，半句不得判为原文残句",
                            "timestamp": time.time(),
                        }
                    )
                    continue
                issued["audit_origin"] = dict(origin)
                self._shift_issue_span(issued, window.start, total_text_len)
                self._map_evidence_pair_pages(issued, window)
                kept_issues.append(issued)

            status = str(outcome_dict.get("status") or "unknown")
            for error in outcome_dict.get("errors") or []:
                if not isinstance(error, dict) or error.get("reason") != "call_failed":
                    continue
                self.ai_errors.append(
                    {
                        "type": "audit_specialty_failed",
                        "window_index": window.window_id,
                        "window_start": window.start,
                        "window_end": window.end,
                        "pages": list(window.pages),
                        "specialty": error.get("specialty"),
                        "error": error.get("error"),
                        "error_type": error.get("error_type"),
                        "http_status": error.get("http_status"),
                        "retryable": error.get("retryable"),
                        "attempt": error.get("attempt"),
                        "retry_history": error.get("retry_history"),
                        "timestamp": time.time(),
                    }
                )
            if status in {"invalid", "truncated", "partial", "error"}:
                self.ai_errors.append(
                    {
                        "type": f"audit_window_{status}",
                        "window_index": window.window_id,
                        "window_start": window.start,
                        "window_end": window.end,
                        "pages": list(window.pages),
                        "raw_count": outcome_dict.get("raw_count"),
                        "accepted_count": outcome_dict.get("accepted_count"),
                        "rejected_count": outcome_dict.get("rejected_count"),
                        "rejection_reasons": outcome_dict.get("rejection_reasons"),
                        "attempts": outcome_dict.get("attempts"),
                        "retry_count": outcome_dict.get("retry_count"),
                        "attempts_log": [
                            {
                                "attempt": item.get("attempt"),
                                "status": item.get("status"),
                                "error_type": item.get("error_type"),
                                "http_status": item.get("http_status"),
                                "retryable": item.get("retryable"),
                                "response_chars": item.get("response_chars"),
                                "response_sha256": item.get("response_sha256"),
                            }
                            for item in (outcome_dict.get("attempts_log") or [])
                            if isinstance(item, dict)
                        ],
                        "timestamp": time.time(),
                    }
                )
            return {
                "window": window,
                "issues": kept_issues,
                "origin": origin,
                "outcome": outcome_dict,
            }

        if not final_audit:
            return list(await asyncio.gather(*(audit_one(window) for window in windows)))

        from src.services.ai_model_settings import audit_time_budget

        # 保留截止前已完成的专业窗口。欠缺回执仍进待补跑清单。
        deadline = audit_time_budget(self.ai_client.config.timeout, planned_windows=len(windows),
                                     specialty_count=len(SPECIALTIES), default_concurrency=1) - 10
        tasks = [asyncio.create_task(audit_one(window)) for window in windows]
        try:
            _, pending = await asyncio.wait(tasks, timeout=deadline)
            reached_deadline = bool(pending)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return [task.result() if not task.cancelled() else {
            "window": window, "issues": [], "outcome": deadline_outcome({}, {}).to_dict(),
        } for window, task in zip(windows, tasks, strict=True)]

    def _window_page_context(self, start: int, length: int) -> str:
        """兼容旧调用：页码映射文本。"""
        return window_page_map(start, length, getattr(self, "page_offsets", []))

    def _is_boundary_fragment(self, issue: Dict[str, Any], window: Any) -> bool:
        problem_type = str(issue.get("problem_type") or issue.get("type") or "").lower()
        if problem_type != "fragment":
            return False
        span = self._safe_span(issue.get("span"))
        if span is None or span[0] > 2:
            return False
        prefix = str(getattr(window, "prefix_context", "") or "").rstrip()
        if not prefix:
            return False
        return prefix[-1] not in "。！？；\n"

    def _window_audit_context(self, window: Any) -> str:
        lines = [
            window_page_map(
                window.start,
                len(window.text),
                getattr(self, "page_offsets", []),
            ),
            "【窗口边界信息】",
            f"窗口号 {window.window_id}；全局字符偏移 [{window.start},{window.end})；"
            f"页码 {window.pages or '未映射'}；边界类型 {window.boundary}。",
        ]
        if getattr(window, "section_titles", None):
            lines.append("【章节目次】" + "；".join(window.section_titles)
                         + "。标题仅用于保持章节归属，正文分母不得跨章套用。")
        if window.hard_split:
            lines.append(
                "本窗口在句子中间硬切；边界处被截断的半句话不得判为残句，"
                "只能使用窗口内已完整呈现的句段。"
            )
        if window.prefix_context:
            lines.append(
                "【窗口前文，仅用于理解上下文，不可引用】\n" + window.prefix_context[-160:]
            )
        if window.suffix_context:
            lines.append(
                "【窗口后文，仅用于理解上下文，不可引用】\n" + window.suffix_context[:160]
            )
        return "\n".join(lines) + "\n" + (getattr(self, "structured_context", None) or "")

    def _map_evidence_pair_pages(self, issue: Dict[str, Any], window: Any) -> None:
        from src.engine.ai.audit_contract import locate_quote

        pairs = issue.get("evidence_pairs")
        if not isinstance(pairs, list):
            return
        for pair in pairs:
            if not isinstance(pair, dict):
                continue
            quote = str(pair.get("quote") or "")
            located = locate_quote(window.text, quote) if quote else None
            if located is None:
                continue
            global_start = window.start + located[0]
            page = map_offset_to_page(getattr(self, "page_offsets", []), global_start)
            if page is not None:
                pair["page"] = page
            pair["window_span"] = [located[0], located[1]]

    @staticmethod
    def _read_int_env(name: str, default: int, min_value: int) -> int:
        try:
            value = int(os.getenv(name, str(default)))
            if value < min_value:
                return min_value
            return value
        except Exception:
            return default

    def _shift_issue_span(self, issue: Dict[str, Any], offset: int, total_len: int) -> None:
        if offset <= 0:
            return
        span = issue.get("span")
        if (
            not isinstance(span, list)
            or len(span) != 2
            or not all(isinstance(v, (int, float)) for v in span)
        ):
            return
        start = max(0, int(span[0]) + offset)
        end = max(start, int(span[1]) + offset)
        if total_len > 0:
            start = min(start, total_len)
            end = min(end, total_len)
        issue["span"] = [start, end]

    def _dedupe_semantic_issues(
        self, semantic_issues: List[Dict[str, Any]], *, require_same_edit: bool = False,
    ) -> List[Dict[str, Any]]:
        """Merge overlapping-window duplicates while preserving every evidence origin.

        合并条件：同一逐字引文、同一问题类型（generic 可与具体类型合并）、且 span
        重叠或落在同一页。决算还要求整改动作一致，同一引句的不同改动各自留存。
        """
        merged: List[Dict[str, Any]] = []
        for issue in semantic_issues:
            if not isinstance(issue, dict):
                continue
            quote_norm = self._norm_text(issue.get("quote") or issue.get("original") or "")
            issue_type = str(issue.get("problem_type") or issue.get("type") or "generic")
            _span = self._safe_span(issue.get("span"))
            target = None
            for existing in merged:
                if not self._same_issue_location(existing, issue, quote_norm):
                    continue
                existing_type = str(
                    existing.get("problem_type") or existing.get("type") or "generic"
                )
                if existing_type != issue_type and "generic" not in {existing_type, issue_type}:
                    continue
                if require_same_edit and self._norm_text(existing.get("suggestion")) != self._norm_text(issue.get("suggestion")):
                    continue
                if any(existing.get(field) and issue.get(field)
                       and self._norm_text(existing[field]) != self._norm_text(issue[field])
                       for field in ("actual", "expected", "difference", "relation_id")):
                    continue
                target = existing
                break
            if target is None:
                new_issue = dict(issue)
                new_issue["audit_origins"] = [
                    dict(issue.get("audit_origin") or {})
                ] if issue.get("audit_origin") else []
                new_issue["merged_count"] = 1
                merged.append(new_issue)
                continue
            self._merge_issue(target, issue)

        for issue in merged:
            issue.pop("audit_origin", None)
            issue["audit_origins"] = [
                origin for origin in issue.get("audit_origins") or [] if origin
            ]
            if not issue["audit_origins"]:
                issue.pop("audit_origins", None)
        return merged

    def _merge_issue(self, target: Dict[str, Any], incoming: Dict[str, Any]) -> None:
        target["merged_count"] = int(target.get("merged_count") or 1) + 1
        target_quote = self._norm_text(target.get("quote") or target.get("original") or "")
        incoming_quote = self._norm_text(incoming.get("quote") or incoming.get("original") or "")
        if len(incoming_quote) > len(target_quote):
            for key in ("quote", "original", "context"):
                if incoming.get(key):
                    target[key] = incoming[key]
            incoming_span = self._safe_span(incoming.get("span"))
            if incoming_span is not None:
                target["span"] = [incoming_span[0], incoming_span[1]]
            if incoming.get("page") is not None:
                target["page"] = incoming["page"]
        origin = incoming.get("audit_origin")
        if origin and origin not in (target.get("audit_origins") or []):
            target.setdefault("audit_origins", []).append(dict(origin))
        if incoming.get("audit_specialty") and incoming.get("audit_specialty") != target.get("audit_specialty"):
            target.setdefault("audit_specialties", [target.get("audit_specialty")])
            if incoming["audit_specialty"] not in target["audit_specialties"]:
                target["audit_specialties"].append(incoming["audit_specialty"])
        for key in ("expected", "actual", "difference", "check", "table_or_section"):
            if not target.get(key) and incoming.get(key):
                target[key] = incoming[key]
        for key in ("fact_ids", "evidence_ids"):
            values = list(dict.fromkeys([*(target.get(key) or []), *(incoming.get(key) or [])]))
            if values:
                target[key] = values
        for key in ("semantic_uncertainties", "evidence_pairs", "evidence_pairs_rejected"):
            if incoming.get(key):
                current = target.setdefault(key, [])
                for item in incoming[key]:
                    if item not in current:
                        current.append(item)
        target["confidence"] = max(
            float(target.get("confidence") or 0.0),
            float(incoming.get("confidence") or 0.0),
        )
        target["severity"] = self._more_severe(
            str(target.get("severity") or "medium"),
            str(incoming.get("severity") or "medium"),
        )
        if not target.get("suggestion") and incoming.get("suggestion"):
            target["suggestion"] = incoming["suggestion"]

    @staticmethod
    def _more_severe(left: str, right: str) -> str:
        rank = {
            "manual_review": 6,
            "critical": 5,
            "high": 4,
            "medium": 3,
            "low": 2,
            "info": 1,
        }
        return left if rank.get(left, 0) >= rank.get(right, 0) else right

    @staticmethod
    def _safe_span(span: Any) -> Optional[tuple[int, int]]:
        if (
            isinstance(span, list)
            and len(span) == 2
            and all(isinstance(item, int) and not isinstance(item, bool) for item in span)
            and 0 <= span[0] < span[1]
        ):
            return int(span[0]), int(span[1])
        return None

    def _same_issue_location(
        self,
        left: Dict[str, Any],
        right: Dict[str, Any],
        quote_norm: str,
    ) -> bool:
        left_quote = self._norm_text(left.get("quote") or left.get("original") or "")
        if not quote_norm or not left_quote:
            return False
        same_text = left_quote == quote_norm
        if not same_text:
            shorter, longer = sorted((left_quote, quote_norm), key=len)
            same_text = len(shorter) >= 6 and shorter in longer
        if not same_text:
            return False
        left_span = self._safe_span(left.get("span"))
        right_span = self._safe_span(right.get("span"))
        if left_span is not None and right_span is not None:
            return max(left_span[0], right_span[0]) < min(left_span[1], right_span[1])
        # 两侧都没有可用 span 时，只在同一窗口内合并；不同窗口的相同文字
        # 可能是原文里不同位置的两处问题，不能仅凭文字相似吞掉。
        left_origin = left.get("audit_origin") or {}
        right_origin = right.get("audit_origin") or {}
        if not left_origin or not right_origin:
            return False
        return (
            left_origin.get("window_id") == right_origin.get("window_id")
            and left_origin.get("pages") == right_origin.get("pages")
        )

    @staticmethod
    def _norm_text(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or ""))
    
    def _build_prompt(self, context: JobContext) -> str:
        """构建AI提示词"""
        # 确保所有属性都有合理的默认值
        pages = getattr(context, 'pages', 0)
        ocr_text = getattr(context, 'ocr_text', '')
        tables = getattr(context, 'tables', [])
        
        prompt = f"""
你是一个专业的政府预决算合规检查专家。请对以下预决算文档进行全面的合规性和一致性检查。

## 文档信息
- 文件路径: {context.pdf_path}
- 页数: {pages}
- OCR文本长度: {len(ocr_text or '') // 1000}K字符

## 检查要求
请重点检查以下方面，发现问题时必须提供具体的页码和文本证据：

1. **九张表齐全性**: 检查是否包含完整的预决算表格
2. **目录-正文一致性**: 检查目录与正文内容是否对应
3. **表内勾稽关系**: 检查总表恒等式和明细汇总
4. **预算vs决算差异**: 检查预算执行情况的合理性
5. **比例和百分比**: 检查各项比例计算是否正确
6. **年份和页码**: 检查年份标注和页码连续性
7. **三公经费口径**: 检查三公经费统计口径一致性
8. **政府采购口径**: 检查政府采购统计规范性
9. **类款项编码**: 检查预算科目编码规范性

## OCR文本内容
{ocr_text[:10000] if ocr_text else "无OCR文本"}

## 表格数据
{json.dumps(tables[:5], ensure_ascii=False, indent=2) if tables else "无表格数据"}

## 输出格式要求
请严格按照以下JSON格式输出，每个问题必须包含所有必需字段：

```json
[
  {{"rule_id": "AI-XXX-001",
    "title": "问题标题",
    "message": "详细问题描述",
                "severity": "critical|high|medium|low|info|manual_review",
    "page": 页码数字,
    "section": "所在章节",
    "table": "所在表格名称",
    "evidence": "具体的文本证据摘录",
    "metrics": {{
      "expected": 期望值,
      "actual": 实际值,
      "diff": 差异值,
      "pct": 百分比
    }},
    "suggestion": "改进建议",
    "tags": ["标签1", "标签2"],
    "category": "问题分类"
  }}
]
```

## 重要约束
1. 必须基于实际文本内容，不得编造问题
2. 每个问题必须提供具体的页码和文本证据
3. 金额数据必须准确，不得估算
4. 严重程度要合理评估
5. 建议要具体可操作
6. 如果没有发现问题，返回空数组 []

请开始检查：
"""
        return prompt
    
    async def _call_ai_with_retry(self, prompt: str, context: JobContext) -> str:
        """带重试的AI调用"""
        last_error = None
        
        for attempt in range(self.config.ai_retry + 1):
            try:
                logger.info(f"AI调用尝试 {attempt + 1}/{self.config.ai_retry + 1}")
                
                # 使用现有的AI客户端
                response = await asyncio.wait_for(
                    self._call_ai_client(prompt),
                    timeout=self.config.ai_timeout
                )
                
                if response and response.strip():
                    return response
                else:
                    raise ValueError("AI返回空响应")
                    
            except asyncio.TimeoutError:
                last_error = f"AI调用超时 ({self.config.ai_timeout}s)"
                logger.warning(f"{last_error}, 尝试 {attempt + 1}")
            except Exception as e:
                last_error = f"AI调用失败: {e}"
                logger.warning(f"{last_error}, 尝试 {attempt + 1}")
            
            if attempt < self.config.ai_retry:
                await asyncio.sleep(2 ** attempt)  # 指数退避
        
        raise Exception(f"AI调用最终失败: {last_error}")
    
    async def _call_ai_client(self, prompt: str) -> str:
        """调用AI客户端"""
        try:
            # 注意：现有的ExtractorClient不支持chat_completion方法
            # 这里提供一个默认实现，返回模拟结果
            logger.warning("使用模拟AI响应，因为ExtractorClient不支持chat_completion方法")
            return self._get_mock_ai_response()
        except Exception as e:
            logger.error(f"AI客户端调用失败: {e}")
            raise
    
    # 移除同步AI调用方法，所有AI调用都应该使用异步方式
    # async def _sync_call_ai(self, prompt: str) -> str:
    #     """同步AI调用（兼容现有代码）"""
    #     try:
    #         # 这里需要根据实际的AI客户端接口调整
    #         # 返回模拟结果用于测试
    #         return self._get_mock_ai_response()
    #     except Exception as e:
    #         logger.error(f"同步AI调用失败: {e}")
    #         raise
    
    def _get_mock_ai_response(self) -> str:
        """获取模拟AI响应（用于测试）"""
        mock_response = [
            {
                "rule_id": "AI-COMP-001",
                "title": "预算收支总表缺失",
                "message": "未在文档中发现完整的预算收支总表，可能影响预算执行情况的全面了解",
                "severity": "high",
                "page": 1,
                "section": "预算表",
                "table": "预算收支总表",
                "evidence": "第1页目录显示应有预算收支总表，但正文中未找到对应表格",
                "metrics": {
                    "expected": 1,
                    "actual": 0,
                    "diff": 1
                },
                "suggestion": "请补充完整的预算收支总表，包含收入和支出的详细分类",
                "tags": ["表格完整性", "预算表"],
                "category": "表格缺失"
            },
            {
                "rule_id": "AI-CALC-001", 
                "title": "收入明细汇总不符",
                "message": "各项收入明细汇总与总收入金额不一致，存在计算错误",
                "severity": "medium",
                "page": 3,
                "section": "收入明细",
                "table": "收入明细表",
                "evidence": "第3页收入明细表显示：税收收入800万+非税收入150万=950万，但总收入显示1000万",
                "metrics": {
                    "expected": 10000000,
                    "actual": 9500000,
                    "diff": 500000,
                    "pct": 5.0
                },
                "suggestion": "请核对收入明细计算，确保各项明细汇总与总额一致",
                "tags": ["金额一致性", "收入"],
                "category": "计算错误"
            }
        ]
        return json.dumps(mock_response, ensure_ascii=False, indent=2)
    
    def _parse_ai_response(self, response: str, context: JobContext) -> List[IssueItem]:
        """解析AI响应"""
        discarded_count = 0
        discarded_examples = []
        
        try:
            # 提取JSON内容
            json_content = self._extract_json_from_response(response)
            if not json_content:
                logger.warning("AI响应中未找到有效JSON")
                self.ai_errors.append({
                    "type": "json_extraction_failed",
                    "message": "AI响应中未找到有效JSON",
                    "response_preview": response[:200] + "..." if len(response) > 200 else response
                })
                return []
            
            # 解析JSON
            raw_issues = json.loads(json_content)
            if not isinstance(raw_issues, list):
                logger.warning("AI响应JSON格式错误，应为数组")
                self.ai_errors.append({
                    "type": "json_format_error",
                    "message": "AI响应JSON格式错误，应为数组",
                    "actual_type": type(raw_issues).__name__
                })
                return []
            
            # 转换为IssueItem
            issues = []
            for idx, raw_issue in enumerate(raw_issues):
                try:
                    issue = self._convert_ai_issue(raw_issue, context, idx)
                    if issue:
                        issues.append(issue)
                    else:
                        discarded_count += 1
                        if len(discarded_examples) < 3:  # 只保存前3个示例
                            discarded_examples.append({
                                "index": idx,
                                "issue": raw_issue,
                                "reason": "conversion_failed"
                            })
                except Exception as e:
                    # 同上：raw_issue 里是 AI 回传的证据原文，只能记序号与错误指纹
                    logger.error(
                        "转换AI问题失败",
                        extra=safe_log_extra(
                            {
                                "issue_index": idx,
                                "issue_rule_id": str(raw_issue.get("rule_id") or "")
                                if isinstance(raw_issue, dict)
                                else "",
                                **describe_exception(e),
                            }
                        ),
                    )
                    discarded_count += 1
                    if len(discarded_examples) < 3:
                        discarded_examples.append({
                            "index": idx,
                            "issue": raw_issue,
                            "reason": f"exception: {str(e)}"
                        })
            
            # 记录丢弃统计
            if discarded_count > 0:
                self.ai_errors.append({
                    "type": "items_discarded",
                    "count": discarded_count,
                    "total_items": len(raw_issues),
                    "examples": discarded_examples,
                    "message": f"因格式问题丢弃了 {discarded_count}/{len(raw_issues)} 个AI检测结果"
                })
                logger.warning(f"因格式问题丢弃了 {discarded_count}/{len(raw_issues)} 个AI检测结果")
            
            return issues
            
        except json.JSONDecodeError as e:
            logger.error(f"AI响应JSON解析失败: {e}")
            self.ai_errors.append({
                "type": "json_decode_error",
                "message": f"JSON解析失败: {str(e)}",
                "response_preview": response[:200] + "..." if len(response) > 200 else response
            })
            return []
        except Exception as e:
            logger.error(f"解析AI响应失败: {e}")
            self.ai_errors.append({
                "type": "parse_error",
                "message": f"解析失败: {str(e)}",
                "response_preview": response[:200] + "..." if len(response) > 200 else response
            })
            return []
    
    def _extract_json_from_response(self, response: str) -> Optional[str]:
        """从响应中提取JSON内容"""
        # 尝试直接解析
        response = response.strip()
        if response.startswith('[') and response.endswith(']'):
            return response
        
        # 尝试从代码块中提取
        json_pattern = r'```(?:json)?\s*(\[.*?\])\s*```'
        match = re.search(json_pattern, response, re.DOTALL)
        if match:
            return match.group(1)
        
        # 尝试查找数组结构
        array_pattern = r'(\[.*?\])'
        match = re.search(array_pattern, response, re.DOTALL)
        if match:
            return match.group(1)
        
        return None
    
    def _convert_ai_issue(self, raw_issue: Dict[str, Any], context: JobContext, idx: int) -> Optional[IssueItem]:
        """转换AI问题为IssueItem"""
        try:
            # ZC-00（SYS-07）：AI 没给出有效页码时保持 None，不得默认第 1 页——
            # 假页码会让证据门把无定位条目当成已定位。
            page_number: Optional[int] = None
            try:
                raw_page = int(str(raw_issue.get("page")).strip())
                page_count = len(context.page_texts or [])
                if raw_page > 0 and (page_count == 0 or raw_page <= page_count):
                    page_number = raw_page
            except (TypeError, ValueError):
                page_number = None
            item = self._build_ai_issue_item(
                raw_issue=raw_issue,
                context=context,
                idx=idx,
                page_number=page_number,
            )
            if "category" in raw_issue:
                item.tags = list(dict.fromkeys([*item.tags, str(raw_issue["category"])]))
            return item
            
        except Exception as e:
            logger.warning(
                "转换AI问题失败",
                extra=safe_log_extra(
                    {
                        "issue_index": idx,
                        "issue_rule_id": str(raw_issue.get("rule_id") or ""),
                        "issue_field_names": sorted(str(key) for key in raw_issue),
                        **describe_exception(e),
                    }
                ),
            )
            self.ai_errors.append({
                "type": "conversion_error",
                "error_type": type(e).__name__,
                "issue_index": idx,
            })
            return None
    
    def _normalize_severity(self, severity: str) -> str:
        """标准化严重程度"""
        return normalize_ai_severity(severity)


async def analyze_with_ai(context: JobContext, config: AnalysisConfig) -> List[IssueItem]:
    """使用AI分析的便捷函数"""
    service = AIFindingsService(config)
    return await service.analyze(context)
