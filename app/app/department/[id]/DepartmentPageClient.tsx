"use client";

import type { Route } from "next";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { Download, Filter, PencilLine, RefreshCw, UploadCloud } from "lucide-react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { useEffect, useMemo, useRef, useState } from "react";

import AssociateDialog from "@/components/AssociateDialog";
import BatchUploadModal from "@/components/BatchUploadModal";
import { ReanalyzeMethodDialog,
  buildReanalyzeRequestBody,
  type ReanalyzeMethodValue,
} from "@/components/ReanalyzeMethodPicker";
import { formatInheritanceWarnings, inheritanceWarningsFromResponse } from "@/components/reanalyzeOptions";
import { ORG_TREE_REFRESH_EVENT, dispatchOrgTreeRefresh } from "@/lib/orgTreeEvents";
import { cn } from "@/lib/utils";
import type { JobSummaryRecord } from "@/lib/uiAdapters";
import {
  getDisplayIssueTotal,
  getHighRiskCount,
  normalizeUiTaskStatus,
  toUiTask,
} from "@/lib/uiAdapters";
import DepartmentJobTable from "./DepartmentJobTable";
import {
  type AdvancedFilters,
  type DepartmentTab,
  downloadBlob,
  escapeCsvCell,
  fetchJson,
  getDispositionFilename,
  needsIngestReview,
  normalizeSearchValue,
  readErrorMessage,
} from "./helpers";

type OrganizationSummary = {
  id: string;
  name: string;
  level: string;
  level_name?: string;
  parent_id?: string | null;
};

type OrganizationsResponse = {
  organizations?: OrganizationSummary[];
};

type OrganizationJobsResponse = {
  jobs?: JobSummaryRecord[];
  total?: number | null;
  limit?: number | null;
  offset?: number | null;
};

/** 批量重分析完整回执：告警只存在于提交响应，必须在页面保留，不能只截前几条进 alert。 */
type BatchReanalyzeOutcome = {
  submitted: Array<{ jobId: string; filename: string }>;
  failures: Array<{ jobId: string; filename: string; message: string }>;
  warnings: Array<{ jobId: string; filename: string; messages: string[] }>;
};

// pending_analysis（uploaded 待分析）是修复 3 新增的独立静止态，与 analyzing 分列。
type SearchStatus =
  | "all"
  | "completed"
  | "analyzing"
  | "pending_analysis"
  | "failed"
  | "review"
  | "review_required";

const defaultAdvancedFilters: AdvancedFilters = {
  highRiskOnly: false,
  unlinkedOnly: false,
  pendingReviewOnly: false,
};
const JOBS_PAGE_SIZE = 80;

function getSearchStatusLabel(status: SearchStatus) {
  if (status === "completed") return "已完成 completed";
  if (status === "failed") return "失败 failed";
  // review_required 是任务级质量门禁未通过；review 是结构化入库产生的待复核项，两者不同
  if (status === "review_required") return "需人工复核 review_required";
  if (status === "review") return "入库待复核 review";
  if (status === "analyzing") return "分析中 analyzing";
  if (status === "pending_analysis") return "待分析 pending_analysis";
  return "全部 all";
}

function collectExportRows(job: JobSummaryRecord, payload: any) {
  const issues = Array.isArray(payload?.issues) ? payload.issues : [];
  if (issues.length === 0) {
    return [
      [
        job.organization_name ?? "",
        job.filename ?? "",
        job.job_id,
        job.report_year ?? "",
        job.report_kind ?? "",
        normalizeUiTaskStatus(job.status),
        getDisplayIssueTotal(job),
        getHighRiskCount(job),
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
      ],
    ];
  }

  return issues.map((issue: any) => {
    const location = issue?.export_location ?? {};
    return [
      job.organization_name ?? "",
      job.filename ?? "",
      job.job_id,
      job.report_year ?? "",
      job.report_kind ?? "",
      normalizeUiTaskStatus(job.status),
      getDisplayIssueTotal(job),
      getHighRiskCount(job),
      issue?.id ?? "",
      issue?.rule_id ?? issue?.rule ?? "",
      issue?.title ?? issue?.message ?? "",
      issue?.severity ?? "",
      issue?.page ?? location?.page ?? "",
      location?.role_summary ?? "",
      location?.table ?? "",
      issue?.suggestion ?? "",
    ];
  });
}

export default function DepartmentPageClient() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const searchParams = useSearchParams();
  const searchQuery = searchParams.get("q") ?? "";
  const normalizedSearchQuery = useMemo(
    () => normalizeSearchValue(searchQuery),
    [searchQuery],
  );

  const [organizations, setOrganizations] = useState<OrganizationSummary[]>([]);
  const [jobs, setJobs] = useState<JobSummaryRecord[]>([]);
  const [jobsTotal, setJobsTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedTasks, setSelectedTasks] = useState<string[]>([]);
  const [includeSubPreference, setIncludeSubPreference] = useState(true);
  const [activeTab, setActiveTab] = useState<DepartmentTab>("budget");
  const [selectedYear, setSelectedYear] = useState("all");
  const [selectedStatus, setSelectedStatus] = useState<SearchStatus>("all");
  const [showAdvancedFilters, setShowAdvancedFilters] = useState(false);
  const [advancedFilters, setAdvancedFilters] = useState(defaultAdvancedFilters);
  const [openMenuId, setOpenMenuId] = useState<string | null>(null);
  const [isUploadModalOpen, setIsUploadModalOpen] = useState(false);
  const [deletingJobId, setDeletingJobId] = useState<string | null>(null);
  const [reanalyzingJobId, setReanalyzingJobId] = useState<string | null>(null);
  const [exportingJobId, setExportingJobId] = useState<string | null>(null);
  const [isBatchDeleting, setIsBatchDeleting] = useState(false);
  const [isBatchReanalyzing, setIsBatchReanalyzing] = useState(false);
  const [batchReanalyzeResult, setBatchReanalyzeResult] = useState<BatchReanalyzeOutcome | null>(null);
  const [isBatchExporting, setIsBatchExporting] = useState(false);
  const [isBatchZipExporting, setIsBatchZipExporting] = useState(false);
  // 检查方式继承（2026-11-08）：单条/批量都经对话框选择，默认按上次方式逐条继承。
  // 旧的“默认关闭 AI”勾选框状态由统一选择器取代：无法继承时阻断，用户主动选择才启用 AI。
  const [reanalyzeDialogJobId, setReanalyzeDialogJobId] = useState<string | null>(null);
  const [isBatchReanalyzeDialogOpen, setIsBatchReanalyzeDialogOpen] = useState(false);
  const [associatingJobId, setAssociatingJobId] = useState<string | null>(null);
  const [isAssociatingJob, setIsAssociatingJob] = useState(false);
  const [isRenameModalOpen, setIsRenameModalOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const [isRenamingOrg, setIsRenamingOrg] = useState(false);
  const [refreshSeed, setRefreshSeed] = useState(0);

  const menuRef = useRef<HTMLDivElement>(null);
  const jobsRequestIdRef = useRef(0);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(event.target as Node)) {
        setOpenMenuId(null);
      }
    };

    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, []);

  useEffect(() => {
    const handleTreeRefresh = () => {
      setRefreshSeed((current) => current + 1);
    };

    window.addEventListener(ORG_TREE_REFRESH_EVENT, handleTreeRefresh);
    return () => window.removeEventListener(ORG_TREE_REFRESH_EVENT, handleTreeRefresh);
  }, []);

  const currentOrg = useMemo(
    () => organizations.find((org) => org.id === id) ?? null,
    [id, organizations],
  );

  const includeSub = currentOrg?.level === "unit" ? false : includeSubPreference;
  const hasMoreJobs = jobs.length < jobsTotal;

  useEffect(() => {
    let alive = true;
    const controller = new AbortController();
    const requestId = ++jobsRequestIdRef.current;

    async function load() {
      setLoading(true);
      setLoadingMore(false);
      const [organizationPayload, jobsPayload] = await Promise.all([
        fetchJson<OrganizationsResponse>(
          "/api/organizations/list",
          { organizations: [] },
          { signal: controller.signal },
        ),
        fetchJson<OrganizationJobsResponse>(
          `/api/organizations/${encodeURIComponent(id)}/jobs?include_children=${includeSub ? "true" : "false"}&limit=${JOBS_PAGE_SIZE}&offset=0`,
          { jobs: [], total: 0, limit: JOBS_PAGE_SIZE, offset: 0 },
          { signal: controller.signal },
        ),
      ]);

      if (!alive || requestId !== jobsRequestIdRef.current) {
        return;
      }

      setOrganizations(
        Array.isArray(organizationPayload.organizations) ? organizationPayload.organizations : [],
      );
      const nextJobs = Array.isArray(jobsPayload.jobs) ? jobsPayload.jobs : [];
      setJobs(nextJobs);
      setJobsTotal(Number(jobsPayload.total ?? nextJobs.length) || nextJobs.length);
      setSelectedTasks([]);
      setOpenMenuId(null);
      setLoading(false);
    }

    void load();
    return () => {
      alive = false;
      controller.abort();
    };
  }, [id, includeSub, refreshSeed]);

  const associatingJob = useMemo(
    () => jobs.find((job) => job.job_id === associatingJobId) ?? null,
    [associatingJobId, jobs],
  );

  const pendingReviewCount = useMemo(
    () => jobs.filter((job) => needsIngestReview(job)).length,
    [jobs],
  );

  const totalIssueCount = useMemo(
    () => jobs.reduce((sum, job) => sum + getDisplayIssueTotal(job), 0),
    [jobs],
  );

  useEffect(() => {
    const hasBudgetJobs = jobs.some((job) => job.report_kind === "budget");
    const hasFinalJobs = jobs.some((job) => job.report_kind === "final");
    const hasReviewJobs = jobs.some((job) => needsIngestReview(job));

    setActiveTab((current) => {
      if (current === "budget" && hasBudgetJobs) return current;
      if (current === "final" && hasFinalJobs) return current;
      if (current === "review" && hasReviewJobs) return current;
      if (hasBudgetJobs) return "budget";
      if (hasFinalJobs) return "final";
      if (hasReviewJobs) return "review";
      return "budget";
    });
  }, [jobs]);

  const years = useMemo(() => {
    const uniqueYears = new Set<number>();
    for (const job of jobs) {
      if (typeof job.report_year === "number" && job.report_year > 0) {
        uniqueYears.add(job.report_year);
      }
    }
    return Array.from(uniqueYears).sort((left, right) => right - left);
  }, [jobs]);

  useEffect(() => {
    if (selectedYear === "all") {
      return;
    }
    if (years.some((year) => String(year) === selectedYear)) {
      return;
    }
    setSelectedYear("all");
  }, [selectedYear, years]);

  const filteredTasks = useMemo(() => {
    return jobs.filter((job) => {
      if (activeTab === "review") {
        if (!needsIngestReview(job)) return false;
      } else if (job.report_kind !== activeTab) {
        return false;
      }

      if (selectedYear !== "all" && String(job.report_year ?? "") !== selectedYear) {
        return false;
      }

      const status = normalizeUiTaskStatus(job.status);
      if (selectedStatus === "review") {
        if (!needsIngestReview(job)) return false;
      } else if (selectedStatus !== "all" && status !== selectedStatus) {
        return false;
      }

      if (normalizedSearchQuery) {
        const task = toUiTask(job);
        const searchText = normalizeSearchValue(
          [
            task.filename,
            task.department,
            job.filename,
            job.organization_name,
            job.doc_type,
            job.report_year,
            getSearchStatusLabel(status),
            job.job_id,
          ].join(" "),
        );
        if (!searchText.includes(normalizedSearchQuery)) {
          return false;
        }
      }

      if (advancedFilters.highRiskOnly && getHighRiskCount(job) <= 0) {
        return false;
      }
      if (advancedFilters.unlinkedOnly && String(job.organization_id ?? "").trim()) {
        return false;
      }
      if (advancedFilters.pendingReviewOnly && !needsIngestReview(job)) {
        return false;
      }

      return true;
    });
  }, [activeTab, advancedFilters, jobs, normalizedSearchQuery, selectedStatus, selectedYear]);

  const activeAdvancedFilterCount = useMemo(
    () => Object.values(advancedFilters).filter(Boolean).length,
    [advancedFilters],
  );

  useEffect(() => {
    const visibleTaskIds = new Set(filteredTasks.map((task) => task.job_id));
    setSelectedTasks((current) => current.filter((taskId) => visibleTaskIds.has(taskId)));
    if (openMenuId && !visibleTaskIds.has(openMenuId)) {
      setOpenMenuId(null);
    }
  }, [filteredTasks, openMenuId]);

  const toggleSelect = (taskId: string) => {
    setSelectedTasks((current) =>
      current.includes(taskId)
        ? current.filter((item) => item !== taskId)
        : [...current, taskId],
    );
  };

  const toggleAll = () => {
    if (selectedTasks.length === filteredTasks.length) {
      setSelectedTasks([]);
      return;
    }
    setSelectedTasks(filteredTasks.map((task) => task.job_id));
  };

  const openAssociateDialog = (jobId: string, event?: ReactMouseEvent<HTMLButtonElement>) => {
    event?.stopPropagation();
    setOpenMenuId(null);
    setAssociatingJobId(jobId);
  };

  const closeAssociateDialog = () => {
    if (!isAssociatingJob) {
      setAssociatingJobId(null);
    }
  };

  const handleRenameOrganization = async () => {
    const nextName = renameValue.trim();
    if (!currentOrg || !nextName || isRenamingOrg) return;

    setIsRenamingOrg(true);
    try {
      const response = await fetch(`/api/organizations/${encodeURIComponent(currentOrg.id)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: nextName }),
      });
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      setOrganizations((current) =>
        current.map((org) => (org.id === currentOrg.id ? { ...org, name: nextName } : org)),
      );
      setJobs((current) =>
        current.map((job) =>
          job.organization_id === currentOrg.id ? { ...job, organization_name: nextName } : job,
        ),
      );
      setIsRenameModalOpen(false);
      setRenameValue("");
      dispatchOrgTreeRefresh();
      alert(`组织名称已更新为 ${nextName}`);
    } catch (error) {
      console.error("Failed to rename organization:", error);
      alert(error instanceof Error ? error.message : "修改名称失败，请稍后重试。");
    } finally {
      setIsRenamingOrg(false);
    }
  };

  const loadMoreJobs = async () => {
    if (loading || loadingMore || !hasMoreJobs) {
      return;
    }

    const requestId = ++jobsRequestIdRef.current;
    setLoadingMore(true);
    try {
      const offset = jobs.length;
      const payload = await fetchJson<OrganizationJobsResponse>(
        `/api/organizations/${encodeURIComponent(id)}/jobs?include_children=${includeSub ? "true" : "false"}&limit=${JOBS_PAGE_SIZE}&offset=${offset}`,
        { jobs: [], total: jobsTotal, limit: JOBS_PAGE_SIZE, offset },
      );
      if (requestId !== jobsRequestIdRef.current) {
        return;
      }

      const nextJobs = Array.isArray(payload.jobs) ? payload.jobs : [];
      setJobs((current) => {
        const seen = new Set(current.map((job) => job.job_id));
        const merged = [...current];
        for (const job of nextJobs) {
          if (!job?.job_id || seen.has(job.job_id)) {
            continue;
          }
          merged.push(job);
          seen.add(job.job_id);
        }
        return merged;
      });
      setJobsTotal(Number(payload.total ?? jobsTotal) || jobsTotal);
    } finally {
      if (requestId === jobsRequestIdRef.current) {
        setLoadingMore(false);
      }
    }
  };

  const handleDelete = async (jobId: string, event: ReactMouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    setOpenMenuId(null);
    if (!confirm("确定要删除这份报告吗？此操作不可恢复。")) return;

    setDeletingJobId(jobId);
    try {
      const response = await fetch("/api/jobs/batch-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_ids: [jobId] }),
      });
      const payload = (await response.json().catch(() => ({}))) as {
        deleted_job_ids?: string[];
        failed?: Array<{ detail?: string }>;
      };
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      const deletedIds = Array.isArray(payload.deleted_job_ids) ? payload.deleted_job_ids : [jobId];
      const deletedSet = new Set(deletedIds);
      setJobs((current) => current.filter((job) => !deletedSet.has(job.job_id)));
      setSelectedTasks((current) => current.filter((taskId) => !deletedSet.has(taskId)));
      dispatchOrgTreeRefresh();
      alert(payload.failed?.length ? "报告已部分删除。" : "报告已删除。");
    } catch (error) {
      console.error("Failed to delete report:", error);
      alert(error instanceof Error ? error.message : "删除报告失败，请稍后重试。");
    } finally {
      setDeletingJobId(null);
    }
  };

  const handleReanalyze = async (jobId: string, event?: ReactMouseEvent<HTMLButtonElement>) => {
    event?.stopPropagation();
    setOpenMenuId(null);
    setReanalyzeDialogJobId(jobId);
  };

  const submitReanalyze = async (jobId: string, method: ReanalyzeMethodValue) => {
    setReanalyzingJobId(jobId);
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/reanalyze`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(buildReanalyzeRequestBody(method)),
      });
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }
      const payload = await response.json().catch(() => null);
      const warnings = formatInheritanceWarnings(inheritanceWarningsFromResponse(payload));

      setJobs((current) =>
        current.map((job) =>
          job.job_id === jobId
            ? {
                ...job,
                status: "started",
                updated_ts: Math.floor(Date.now() / 1000),
              }
            : job,
        ),
      );
      alert(`已触发重新分析。${warnings ? `\n注意：${warnings}` : ""}`);
    } catch (error) {
      console.error("Failed to reanalyze report:", error);
      alert(error instanceof Error ? error.message : "重新分析失败，请稍后重试。");
    } finally {
      setReanalyzingJobId(null);
      setReanalyzeDialogJobId(null);
    }
  };

  const handleDownloadReport = async (
    jobId: string,
    fallbackName: string,
    event?: ReactMouseEvent<HTMLButtonElement>,
  ) => {
    event?.stopPropagation();
    setOpenMenuId(null);
    setExportingJobId(jobId);
    try {
      const response = await fetch(
        `/api/reports/download?job_id=${encodeURIComponent(jobId)}&format=pdf`,
      );
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      const blob = await response.blob();
      const filename = getDispositionFilename(
        response.headers.get("content-disposition"),
        `${fallbackName.replace(/\.[^.]+$/u, "") || jobId}.pdf`,
      );
      downloadBlob(blob, filename);
    } catch (error) {
      console.error("Failed to download report:", error);
      alert(error instanceof Error ? error.message : "导出报告失败，请稍后重试。");
    } finally {
      setExportingJobId(null);
    }
  };

  const handleBatchReanalyze = async (method: ReanalyzeMethodValue) => {
    const selectedJobs = filteredTasks.filter((job) => selectedTasks.includes(job.job_id));
    const eligibleJobs = selectedJobs.filter(
      (job) => normalizeUiTaskStatus(job.status) !== "analyzing",
    );

    if (eligibleJobs.length === 0) {
      alert("选中的报告都已在分析中。");
      setIsBatchReanalyzeDialogOpen(false);
      return;
    }

    setIsBatchReanalyzing(true);
    setBatchReanalyzeResult(null);
    try {
      const results = await Promise.allSettled(
        eligibleJobs.map(async (job) => {
          const response = await fetch(`/api/jobs/${encodeURIComponent(job.job_id)}/reanalyze`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(buildReanalyzeRequestBody(method)),
          });
          if (!response.ok) {
            throw new Error(await readErrorMessage(response));
          }
          return {
            jobId: job.job_id,
            warnings: inheritanceWarningsFromResponse(await response.json().catch(() => null)),
          };
        }),
      );

      const settled = results.map((item, index) => ({ item, job: eligibleJobs[index] }));
      const submitted = settled
        .filter(
          (entry): entry is {
            item: PromiseFulfilledResult<{ jobId: string; warnings: string[] }>;
            job: (typeof eligibleJobs)[number];
          } => entry.item.status === "fulfilled",
        )
        .map(({ item, job }) => ({ jobId: item.value.jobId, filename: job.filename || job.job_id }));
      const succeeded = new Set(submitted.map((entry) => entry.jobId));
      const failures = settled
        .filter(
          (entry): entry is { item: PromiseRejectedResult; job: (typeof eligibleJobs)[number] } =>
            entry.item.status === "rejected",
        )
        .map(({ item, job }) => ({
          jobId: job.job_id,
          filename: job.filename || job.job_id,
          message: item.reason instanceof Error ? item.reason.message : "提交未成功",
        }));
      const warnings = settled
        .filter(
          (entry): entry is {
            item: PromiseFulfilledResult<{ jobId: string; warnings: string[] }>;
            job: (typeof eligibleJobs)[number];
          } => entry.item.status === "fulfilled" && entry.item.value.warnings.length > 0,
        )
        .map(({ item, job }) => ({
          jobId: job.job_id,
          filename: job.filename || job.job_id,
          messages: item.value.warnings,
        }));

      setJobs((current) =>
        current.map((job) =>
          succeeded.has(job.job_id)
            ? {
                ...job,
                status: "started",
                updated_ts: Math.floor(Date.now() / 1000),
              }
            : job,
        ),
      );
      setSelectedTasks((current) => current.filter((taskId) => !succeeded.has(taskId)));
      setBatchReanalyzeResult({ submitted, failures, warnings });
      const summary = [
        `已触发 ${submitted.length} 份报告重新分析`,
        failures.length > 0 ? `未提交 ${failures.length} 份` : "",
        warnings.length > 0 ? `模型配置变化 ${warnings.length} 份` : "",
      ].filter(Boolean).join("，");
      alert(`${summary}。完整结果见页面「批量重新分析结果」。`);
    } catch (error) {
      console.error("Failed to batch reanalyze reports:", error);
      alert(error instanceof Error ? error.message : "批量重新分析失败，请稍后重试。");
    } finally {
      setIsBatchReanalyzing(false);
      setIsBatchReanalyzeDialogOpen(false);
    }
  };

  const handleBatchExport = async () => {
    const selectedJobs = filteredTasks.filter((job) => selectedTasks.includes(job.job_id));
    if (selectedJobs.length === 0) {
      alert("请先选择要导出的报告。");
      return;
    }

    setIsBatchExporting(true);
    try {
      const results = await Promise.allSettled(
        selectedJobs.map(async (job) => {
          const response = await fetch(
            `/api/reports/download?job_id=${encodeURIComponent(job.job_id)}&format=json`,
          );
          if (!response.ok) {
            throw new Error(await readErrorMessage(response));
          }
          return { job, payload: await response.json() };
        }),
      );

      const succeeded = results.filter(
        (
          item,
        ): item is PromiseFulfilledResult<{ job: JobSummaryRecord; payload: any }> =>
          item.status === "fulfilled",
      );
      if (succeeded.length === 0) {
        throw new Error("选中的报告都未能成功导出。");
      }

      const header = [
        "organization_name",
        "filename",
        "job_id",
        "report_year",
        "report_kind",
        "status",
        "issue_total",
        "high_risk_total",
        "issue_id",
        "rule_id",
        "title",
        "severity",
        "page",
        "location",
        "table",
        "suggestion",
      ];
      const rows: Array<Array<string | number>> = [header];
      succeeded.forEach(({ value }) => {
        collectExportRows(value.job, value.payload).forEach((row: Array<string | number>) =>
          rows.push(row),
        );
      });

      const csvText = `\ufeff${rows
        .map((row: Array<string | number>) => row.map((cell) => escapeCsvCell(cell)).join(","))
        .join("\r\n")}`;
      const scopeName = currentOrg?.name?.trim() || "department";
      const filename = `${scopeName}-${new Date().toISOString().slice(0, 10)}-reports.csv`;
      downloadBlob(new Blob([csvText], { type: "text/csv;charset=utf-8;" }), filename);

      const failedCount = results.length - succeeded.length;
      alert(
        failedCount > 0
          ? `已导出 ${succeeded.length} 份报告，另有 ${failedCount} 份导出失败。`
          : `已导出 ${succeeded.length} 份报告。`,
      );
    } catch (error) {
      console.error("Failed to batch export reports:", error);
      alert(error instanceof Error ? error.message : "批量导出失败，请稍后重试。");
    } finally {
      setIsBatchExporting(false);
    }
  };

  const handleBatchExportZip = async () => {
    const selectedJobs = filteredTasks.filter((job) => selectedTasks.includes(job.job_id));
    if (selectedJobs.length === 0) {
      alert("请先选择要导出的报告。");
      return;
    }

    setIsBatchZipExporting(true);
    try {
      const response = await fetch("/api/reports/download-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_ids: selectedJobs.map((job) => job.job_id) }),
      });
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      const blob = await response.blob();
      const scopeName = currentOrg?.name?.trim() || "department";
      const fallbackFilename = `${scopeName}-${new Date().toISOString().slice(0, 10)}-reports.zip`;
      const filename = getDispositionFilename(
        response.headers.get("content-disposition"),
        fallbackFilename,
      );
      downloadBlob(blob, filename);
      alert(`已打包导出 ${selectedJobs.length} 份 PDF 报告。`);
    } catch (error) {
      console.error("Failed to batch export report pdf zip:", error);
      alert(error instanceof Error ? error.message : "批量导出 PDF 失败，请稍后重试。");
    } finally {
      setIsBatchZipExporting(false);
    }
  };

  const handleBatchDelete = async () => {
    if (selectedTasks.length === 0) {
      alert("请先选择要删除的报告。");
      return;
    }
    if (!confirm(`确定要批量删除选中的 ${selectedTasks.length} 份报告吗？此操作不可恢复。`)) {
      return;
    }

    setIsBatchDeleting(true);
    try {
      const response = await fetch("/api/jobs/batch-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_ids: selectedTasks }),
      });
      const payload = (await response.json().catch(() => ({}))) as {
        deleted_job_ids?: string[];
        failed?: Array<{ detail?: string }>;
      };
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      const deletedIds = Array.isArray(payload.deleted_job_ids)
        ? payload.deleted_job_ids
        : selectedTasks;
      const deletedSet = new Set(deletedIds);
      setJobs((current) => current.filter((job) => !deletedSet.has(job.job_id)));
      setSelectedTasks([]);
      dispatchOrgTreeRefresh();
      alert(payload.failed?.length ? "报告已部分删除。" : "选中报告已删除。");
    } catch (error) {
      console.error("Failed to batch delete reports:", error);
      alert(error instanceof Error ? error.message : "批量删除失败，请稍后重试。");
    } finally {
      setIsBatchDeleting(false);
    }
  };

  const handleAssociateJob = async (orgId: string) => {
    if (!associatingJob) return;

    setIsAssociatingJob(true);
    try {
      const response = await fetch(
        `/api/jobs/${encodeURIComponent(associatingJob.job_id)}/associate`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ org_id: orgId }),
        },
      );
      const payload = (await response.json().catch(() => ({}))) as {
        organization_id?: string;
        organization_name?: string;
        organization_match_type?: string;
        organization_match_confidence?: number;
      };
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }

      const nextOrganizationName = String(payload.organization_name ?? "").trim();
      const nextOrganizationId = String(payload.organization_id ?? "").trim();
      setJobs((current) =>
        current.map((job) =>
          job.job_id === associatingJob.job_id
            ? {
                ...job,
                organization_id: nextOrganizationId || job.organization_id,
                organization_name: nextOrganizationName || job.organization_name,
                organization_match_type:
                  payload.organization_match_type || job.organization_match_type,
                organization_match_confidence:
                  typeof payload.organization_match_confidence === "number"
                    ? payload.organization_match_confidence
                    : job.organization_match_confidence,
              }
            : job,
        ),
      );
      setAssociatingJobId(null);
      dispatchOrgTreeRefresh();
      alert(nextOrganizationName ? `报告已关联到 ${nextOrganizationName}` : "报告关联已更新。");
    } catch (error) {
      console.error("Failed to associate report:", error);
      alert(error instanceof Error ? error.message : "关联报告失败，请稍后重试。");
    } finally {
      setIsAssociatingJob(false);
    }
  };

  const uploadTargetOrgId = currentOrg?.id;
  const includeDescendantsLabel =
    currentOrg?.level === "department" ? "包含下属单位" : "包含下级组织";

  return (
    <>
      <div className="mx-auto max-w-7xl p-8">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <p className="text-sm text-slate-500">
              <Link href={"/" as Route} className="hover:text-primary-600">
                首页
              </Link>
              <span className="mx-2 text-slate-300">/</span>
              <span>{currentOrg?.level === "unit" ? "单位详情" : "部门详情"}</span>
            </p>
            <h1 className="mt-2 text-3xl font-bold tracking-tight text-slate-900">
              {currentOrg?.name || "组织详情"}
            </h1>
            <p className="mt-2 text-sm text-slate-500">
              已加载 {jobs.length}
              {jobsTotal > jobs.length ? ` / ${jobsTotal}` : ""} 份报告，当前加载范围内问题总数 {totalIssueCount}，待复核 {pendingReviewCount}
              {normalizedSearchQuery ? `，搜索关键词：${searchQuery}` : ""}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              data-testid="org-rename-button"
              onClick={() => {
                setRenameValue(currentOrg?.name ?? "");
                setIsRenameModalOpen(true);
              }}
              className="flex items-center gap-2 rounded-lg border border-border bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-colors hover:bg-slate-50"
            >
              <PencilLine className="h-4 w-4" />
              修改名称
            </button>
            <div className="hidden h-6 w-px bg-border md:block" />
            <label
              data-testid="toggle-include-sub-control"
              className={cn(
                "inline-flex items-center gap-3",
                currentOrg?.level === "unit"
                  ? "cursor-not-allowed opacity-60"
                  : "cursor-pointer",
              )}
            >
              <div className="relative">
                <input
                  type="checkbox"
                  className="sr-only"
                  data-testid="toggle-include-sub"
                  checked={includeSub}
                  disabled={currentOrg?.level === "unit"}
                  onChange={() => setIncludeSubPreference((current) => !current)}
                  aria-label={includeDescendantsLabel}
                />
                <div
                  className={cn(
                    "block h-6 w-10 rounded-full transition-colors",
                    includeSub ? "bg-primary-600" : "bg-slate-300",
                  )}
                />
                <div
                  className={cn(
                    "absolute left-1 top-1 h-4 w-4 rounded-full bg-white transition-transform",
                    includeSub && "translate-x-4",
                  )}
                />
              </div>
              <span className="text-sm font-medium text-slate-700">{includeDescendantsLabel}</span>
            </label>
            <button
              type="button"
              onClick={() => setIsUploadModalOpen(true)}
              className="flex items-center gap-2 rounded-lg bg-primary-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-primary-700"
            >
              <UploadCloud className="h-4 w-4" />
              上传报告
            </button>
          </div>
        </div>

        <div className="mt-8 rounded-2xl border border-border bg-white p-5 shadow-sm">
          <div className="flex flex-wrap items-center gap-3">
            {([
              { id: "budget", label: "预算报告" },
              { id: "final", label: "决算报告" },
              { id: "review", label: "待复核" },
            ] as Array<{ id: DepartmentTab; label: string }>).map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => setActiveTab(tab.id)}
                className={cn(
                  "rounded-full px-4 py-2 text-sm font-medium transition-colors",
                  activeTab === tab.id
                    ? "bg-primary-600 text-white"
                    : "bg-slate-100 text-slate-600 hover:bg-slate-200",
                )}
              >
                {tab.label}
              </button>
            ))}

            <label className="ml-auto hidden items-center gap-2 text-sm text-slate-600">
              <input
                type="checkbox"
                checked={includeSub}
                disabled={currentOrg?.level === "unit"}
                onChange={() => setIncludeSubPreference((current) => !current)}
                className="rounded border-slate-300 text-primary-600 focus:ring-primary-500"
              />
              包含下级组织
            </label>
            <button
              type="button"
              data-testid="toggle-include-sub-legacy"
              disabled={currentOrg?.level === "unit"}
              onClick={() => setIncludeSubPreference((current) => !current)}
              className={cn(
                "ml-auto hidden items-center rounded-full border px-4 py-2 text-sm font-medium transition-colors",
                currentOrg?.level === "unit"
                  ? "cursor-not-allowed border-slate-200 bg-slate-100 text-slate-400"
                  : includeSub
                    ? "border-primary-200 bg-primary-50 text-primary-700 hover:bg-primary-100"
                    : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50",
              )}
              title={
                currentOrg?.level === "unit"
                  ? "当前为单位层级，无下级组织可展开"
                  : includeSub
                    ? "点击后关闭下级组织"
                    : "点击后包含下级组织"
              }
            >
              {currentOrg?.level === "unit"
                ? "当前单位无下级组织"
                : includeSub
                  ? "包含下级组织：开"
                  : "包含下级组织：关"}
            </button>
          </div>

          <div className="mt-4 flex flex-wrap items-center gap-3">
            <select
              value={selectedYear}
              onChange={(event) => setSelectedYear(event.target.value)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
            >
              <option value="all">全部年度（已加载）</option>
              {years.map((year) => (
                <option key={year} value={String(year)}>
                  {year} 年
                </option>
              ))}
            </select>
            <select
              value={selectedStatus}
              onChange={(event) => setSelectedStatus(event.target.value as SearchStatus)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
            >
              <option value="all">全部状态（已加载）</option>
              <option value="completed">已完成</option>
              <option value="review_required">需人工复核</option>
              <option value="analyzing">分析中</option>
              <option value="failed">失败</option>
              <option value="review">入库待复核</option>
            </select>
            <button
              type="button"
              onClick={() => setShowAdvancedFilters((current) => !current)}
              className={cn(
                "inline-flex items-center gap-2 rounded-lg border px-3 py-2 text-sm font-medium transition-colors",
                showAdvancedFilters || activeAdvancedFilterCount > 0
                  ? "border-primary-200 bg-primary-50 text-primary-700"
                  : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50",
              )}
            >
              <Filter className="h-4 w-4" />
              高级筛选
              {activeAdvancedFilterCount > 0 ? (
                <span className="rounded-full bg-primary-600 px-2 py-0.5 text-xs text-white">
                  {activeAdvancedFilterCount}
                </span>
              ) : null}
            </button>
          </div>

          {showAdvancedFilters ? (
            <div className="mt-4 flex flex-wrap items-center gap-4 rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={advancedFilters.highRiskOnly}
                  onChange={() =>
                    setAdvancedFilters((current) => ({
                      ...current,
                      highRiskOnly: !current.highRiskOnly,
                    }))
                  }
                />
                仅看高风险
              </label>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={advancedFilters.unlinkedOnly}
                  onChange={() =>
                    setAdvancedFilters((current) => ({
                      ...current,
                      unlinkedOnly: !current.unlinkedOnly,
                    }))
                  }
                />
                仅看未关联
              </label>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={advancedFilters.pendingReviewOnly}
                  onChange={() =>
                    setAdvancedFilters((current) => ({
                      ...current,
                      pendingReviewOnly: !current.pendingReviewOnly,
                    }))
                  }
                />
                仅看待复核
              </label>
            </div>
          ) : null}

        </div>

        {selectedTasks.length > 0 ? (
          <div
            data-testid="selected-actions-bar"
            className="mt-6 flex flex-wrap items-center gap-3 rounded-2xl border border-primary-200 bg-primary-50 px-5 py-4"
          >
            <span className="text-sm font-medium text-primary-800">
              已选择 {selectedTasks.length} 份报告
            </span>
            <button
              type="button"
              data-testid="batch-reanalyze-button"
              onClick={() => setIsBatchReanalyzeDialogOpen(true)}
              disabled={isBatchReanalyzing}
              className="inline-flex items-center gap-2 rounded-lg border border-primary-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 disabled:opacity-60"
            >
              <RefreshCw className="h-4 w-4" />
              {isBatchReanalyzing ? "批量重分析中..." : "批量重分析"}
            </button>
            <button
              type="button"
              data-testid="batch-export-button"
              onClick={() => void handleBatchExport()}
              disabled={isBatchExporting}
              className="inline-flex items-center gap-2 rounded-lg border border-primary-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 disabled:opacity-60"
            >
              <Download className="h-4 w-4" />
              {isBatchExporting ? "批量导出中..." : "批量导出"}
            </button>
            <button
              type="button"
              data-testid="batch-export-zip-button"
              onClick={() => void handleBatchExportZip()}
              disabled={isBatchZipExporting}
              className="inline-flex items-center gap-2 rounded-lg border border-primary-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 disabled:opacity-60"
            >
              <Download className="h-4 w-4" />
              {isBatchZipExporting ? "打包中..." : "打包导出 PDF"}
            </button>
            <button
              type="button"
              data-testid="batch-delete-button"
              onClick={() => void handleBatchDelete()}
              disabled={isBatchDeleting}
              className="inline-flex items-center gap-2 rounded-lg bg-red-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-60"
            >
              {isBatchDeleting ? "批量删除中..." : "批量删除"}
            </button>
          </div>
        ) : null}

        {batchReanalyzeResult ? (
          <section
            className="mt-6 rounded-2xl border border-border bg-white px-5 py-4"
            data-testid="department-batch-reanalyze-result"
          >
            <div className="flex items-start justify-between gap-3">
              <p className="text-sm text-slate-700" role="status">
                批量重新分析结束：已提交 {batchReanalyzeResult.submitted.length} 份，未提交{" "}
                {batchReanalyzeResult.failures.length} 份
                {batchReanalyzeResult.warnings.length > 0
                  ? `，模型配置有变化 ${batchReanalyzeResult.warnings.length} 份`
                  : ""}
                。
              </p>
              <button
                type="button"
                onClick={() => setBatchReanalyzeResult(null)}
                data-testid="department-batch-reanalyze-dismiss"
                className="shrink-0 text-xs text-slate-500 underline"
              >
                关闭
              </button>
            </div>
            {batchReanalyzeResult.warnings.length > 0 ? (
              <div className="mt-3">
                <p className="text-xs font-medium text-warning-700">
                  模型配置已变化（已按上次方式继续），逐条如下：
                </p>
                <ul
                  className="mt-1 max-h-40 space-y-1 overflow-y-auto text-xs text-warning-700"
                  aria-label="模型配置变化提示"
                  data-testid="department-batch-reanalyze-warnings"
                >
                  {batchReanalyzeResult.warnings.map((warning) => (
                    <li key={warning.jobId}>
                      {warning.filename}：{formatInheritanceWarnings(warning.messages)}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {batchReanalyzeResult.failures.length > 0 ? (
              <div className="mt-3">
                <p className="text-xs font-medium text-danger-700">
                  未提交的 {batchReanalyzeResult.failures.length} 份：
                </p>
                <ul
                  className="mt-1 max-h-40 space-y-1 overflow-y-auto text-xs text-danger-700"
                  aria-label="未提交材料及原因"
                  data-testid="department-batch-reanalyze-failures"
                >
                  {batchReanalyzeResult.failures.map((failure) => (
                    <li key={failure.jobId}>
                      {failure.filename}：{failure.message}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
          </section>
        ) : null}

        <div className="mt-6">
          <DepartmentJobTable
            jobs={filteredTasks}
            loading={loading}
            normalizedSearchQuery={normalizedSearchQuery}
            selectedTasks={selectedTasks}
            openMenuId={openMenuId}
            menuRef={menuRef}
            routerPush={(href) => router.push(href as Route)}
            toggleAll={toggleAll}
            toggleSelect={toggleSelect}
            setOpenMenuId={setOpenMenuId}
            openAssociateDialog={openAssociateDialog}
            handleReanalyze={handleReanalyze}
            handleDownloadReport={handleDownloadReport}
            handleDelete={handleDelete}
            deletingJobId={deletingJobId}
            reanalyzingJobId={reanalyzingJobId}
            exportingJobId={exportingJobId}
            isAssociatingJob={isAssociatingJob}
            associatingJobId={associatingJobId}
          />
          {hasMoreJobs ? (
            <div className="mt-4 flex justify-center">
              <button
                type="button"
                data-testid="load-more-jobs"
                onClick={() => void loadMoreJobs()}
                disabled={loadingMore}
                className="rounded-lg border border-primary-200 bg-primary-50 px-4 py-2 text-sm font-medium text-primary-700 transition-colors hover:bg-primary-100 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {loadingMore ? "正在加载..." : `加载更多报告（${jobs.length}/${jobsTotal}）`}
              </button>
            </div>
          ) : null}
        </div>
      </div>

      {isUploadModalOpen ? (
        <BatchUploadModal
          orgUnitId={uploadTargetOrgId}
          defaultDocType="dept_budget"
          onClose={() => setIsUploadModalOpen(false)}
          onComplete={(jobIds) => {
            setIsUploadModalOpen(false);
            setRefreshSeed((current) => current + 1);
            dispatchOrgTreeRefresh();
            if (jobIds.length === 0) {
              return;
            }
            // 刚上传完成的任务仍在排队/分析中，先回队列看实时进度；
            // 直接进 /task/<id> 会落入“尚未分析完成”空态。
            const targetPath =
              jobIds.length === 1
                ? `/queue?job=${encodeURIComponent(jobIds[0])}`
                : "/queue";
            router.push(targetPath as Route);
          }}
        />
      ) : null}

      {associatingJob ? (
        <AssociateDialog
          isOpen
          jobId={associatingJob.job_id}
          filename={String(associatingJob.filename ?? associatingJob.job_id)}
          isSubmitting={isAssociatingJob}
          onClose={closeAssociateDialog}
          onAssociate={handleAssociateJob}
        />
      ) : null}

      {reanalyzeDialogJobId ? (
        <ReanalyzeMethodDialog
          jobId={reanalyzeDialogJobId}
          title="重新分析这份报告"
          submitting={reanalyzingJobId === reanalyzeDialogJobId}
          onConfirm={(value) => void submitReanalyze(reanalyzeDialogJobId, value)}
          onCancel={() => {
            if (!reanalyzingJobId) setReanalyzeDialogJobId(null);
          }}
        />
      ) : null}
      {isBatchReanalyzeDialogOpen ? (
        <ReanalyzeMethodDialog
          batch
          title={`批量重新分析 ${selectedTasks.length} 份报告`}
          confirmLabel="开始批量重新分析"
          submitting={isBatchReanalyzing}
          onConfirm={(value) => void handleBatchReanalyze(value)}
          onCancel={() => {
            if (!isBatchReanalyzing) setIsBatchReanalyzeDialogOpen(false);
          }}
        />
      ) : null}

      {isRenameModalOpen && currentOrg ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 px-4">
          <div className="w-full max-w-md rounded-2xl bg-white p-6 shadow-2xl">
            <h2 className="text-lg font-semibold text-slate-900">
              {currentOrg.level === "unit" ? "修改单位名称" : "修改部门名称"}
            </h2>
            <p className="mt-2 text-sm text-slate-500">
              修改后会同步到组织树和当前页面的报告归属展示。
            </p>
            <input
              type="text"
              autoFocus
              data-testid="org-rename-input"
              value={renameValue}
              onChange={(event) => setRenameValue(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  void handleRenameOrganization();
                }
              }}
              className="mt-4 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-100"
            />
            <div className="mt-5 flex items-center justify-end gap-3">
              <button
                type="button"
                onClick={() => {
                  if (!isRenamingOrg) {
                    setIsRenameModalOpen(false);
                    setRenameValue("");
                  }
                }}
                disabled={isRenamingOrg}
                className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-600"
              >
                取消
              </button>
              <button
                type="button"
                data-testid="org-rename-submit"
                onClick={() => void handleRenameOrganization()}
                disabled={!renameValue.trim() || isRenamingOrg}
                className="rounded-lg bg-primary-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-60"
              >
                {isRenamingOrg ? "保存中..." : "保存"}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
