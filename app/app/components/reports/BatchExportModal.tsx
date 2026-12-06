"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, ChevronUp, Download, Loader2, Package, X } from "lucide-react";

import { BUTTON_BASE_CLASSES, BUTTON_SIZE_CLASSES, BUTTON_VARIANT_CLASSES } from "@/components/ui/buttonStyles";
import {
  REVIEWED_BUNDLE_COPY,
  buildBatchExportPayload,
  executeZipDownload,
  fetchBatchExportPreview,
  type BatchExportKind,
  type BatchExportManagementScope,
  type BatchExportPreviewResult,
  type BatchExportRequestPayload,
} from "@/lib/reportExport";
import type { ReportKindFilter } from "./departmentReportAdapters";

export interface BatchExportModalContext {
  scopeTitle: string;
  managementScope: BatchExportManagementScope;
  managementRegion: string;
  defaultAllDepartments: boolean;
  defaultDepartmentId: string;
  defaultIncludeDescendants: boolean;
  defaultYear: string;
  defaultKind: ReportKindFilter;
  lockedUnit?: { id: string; name: string } | null;
  unassigned?: boolean;
  ownLevelOnly?: boolean;
  keyword?: string;
  fallbackFilename: string;
}

export interface BatchExportModalProps {
  open: boolean;
  initialContext: BatchExportModalContext | null;
  departmentOptions: Array<{ id: string; name: string }>;
  fallbackYears: string[];
  onClose: () => void;
  onSuccess: (message: string) => void;
}

const KIND_CHOICES: Array<{ value: BatchExportKind; label: string }> = [
  { value: "all", label: "预算 + 决算" },
  { value: "budget", label: "预算" },
  { value: "final", label: "决算" },
  { value: "unknown", label: "类型待确认" },
];

function kindText(kind?: string | null): string {
  if (kind === "budget") return "预算";
  if (kind === "final") return "决算";
  return "类型待确认";
}

export function BatchExportModal({
  open,
  initialContext,
  departmentOptions,
  fallbackYears,
  onClose,
  onSuccess,
}: BatchExportModalProps) {
  const [allDepartments, setAllDepartments] = useState(true);
  const [departmentId, setDepartmentId] = useState("");
  const [includeDescendants, setIncludeDescendants] = useState(true);
  const [year, setYear] = useState("");
  const [kind, setKind] = useState<BatchExportKind>("all");
  const [previewLoading, setPreviewLoading] = useState(false);
  const [preview, setPreview] = useState<BatchExportPreviewResult | null>(null);
  const [showItems, setShowItems] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const [initializedContext, setInitializedContext] = useState<BatchExportModalContext | null>(null);

  const yearInitializedRef = useRef(false);
  const previewAbortRef = useRef<AbortController | null>(null);
  const exportAbortRef = useRef<AbortController | null>(null);
  const departmentOptionsRef = useRef(departmentOptions);
  departmentOptionsRef.current = departmentOptions;

  useEffect(() => {
    if (!open || !initialContext) {
      setInitializedContext(null);
      return;
    }
    const initYear = initialContext.defaultYear;
    const resolvedDept =
      initialContext.defaultDepartmentId || departmentOptionsRef.current[0]?.id || "";

    setAllDepartments(initialContext.defaultAllDepartments);
    setDepartmentId(resolvedDept);
    setIncludeDescendants(initialContext.defaultIncludeDescendants);
    setYear(initYear);
    setKind(initialContext.defaultKind);
    setPreview(null);
    setShowItems(false);
    setExportError(null);
    yearInitializedRef.current = Boolean(initYear || initialContext.keyword) || initialContext.defaultKind !== "all";
    setInitializedContext(initialContext);
  }, [open, initialContext]);

  useEffect(() => {
    if (!open || exporting) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, exporting, onClose]);

  useEffect(() => {
    return () => {
      previewAbortRef.current?.abort();
      exportAbortRef.current?.abort();
    };
  }, []);

  const currentPayload = useMemo<BatchExportRequestPayload | null>(() => {
    if (!initialContext || initializedContext !== initialContext) return null;
    if (initialContext.unassigned) {
      return buildBatchExportPayload({
        scope_type: "all",
        org_id: "unassigned",
        include_descendants: false,
        management_scope: "all",
        management_region: "",
        report_category: "all",
        year,
        kind,
        keyword: initialContext.keyword ?? "",
      });
    }
    if (initialContext.lockedUnit) {
      return buildBatchExportPayload({
        scope_type: initialContext.ownLevelOnly ? "department" : "unit",
        org_id: initialContext.lockedUnit.id,
        include_descendants: false,
        management_scope: initialContext.managementScope,
        management_region: initialContext.managementRegion,
        report_category: initialContext.ownLevelOnly ? "units" : "all",
        year,
        kind,
        keyword: initialContext.keyword ?? "",
      });
    }
    if (allDepartments) {
      return buildBatchExportPayload({
        scope_type: initialContext.managementRegion ? "region" : "all",
        org_id: initialContext.managementRegion || null,
        include_descendants: true,
        management_scope: initialContext.managementScope,
        management_region: initialContext.managementRegion,
        report_category: "all",
        year,
        kind,
        keyword: initialContext.keyword ?? "",
      });
    }
    return buildBatchExportPayload({
      scope_type: "department",
      org_id: departmentId || null,
      include_descendants: includeDescendants,
      management_scope: initialContext.managementScope,
      management_region: initialContext.managementRegion,
      report_category: includeDescendants ? "all" : "department",
      year,
      kind,
      keyword: initialContext.keyword ?? "",
    });
  }, [initialContext, initializedContext, allDepartments, departmentId, includeDescendants, year, kind]);

  const missingDepartmentSelection = Boolean(
    initialContext &&
      !initialContext.unassigned &&
      !initialContext.lockedUnit &&
      !allDepartments &&
      !departmentId,
  );

  useEffect(() => {
    if (!open || !currentPayload || missingDepartmentSelection) {
      previewAbortRef.current?.abort();
      setPreviewLoading(false);
      return;
    }

    const controller = new AbortController();
    previewAbortRef.current?.abort();
    previewAbortRef.current = controller;
    setPreviewLoading(true);
    setExportError(null);

    void fetchBatchExportPreview(currentPayload, controller.signal).then((result) => {
      if (controller.signal.aborted || (result.ok === false && result.aborted)) {
        return;
      }
      if (result.ok && !yearInitializedRef.current) {
        yearInitializedRef.current = true;
        // 无目录筛选时才推荐年度，且该年度必须有通过导出校验的材料。
        const preferred = result.items.reduce((latest, item) => Math.max(latest, item.reporting_year ?? 0), 0);
        if (preferred) {
          setYear(String(preferred));
          return;
        }
      }
      setPreview(result);
      setPreviewLoading(false);
    });

    return () => {
      controller.abort();
    };
  }, [open, currentPayload, missingDepartmentSelection]);

  const yearOptions = useMemo(() => {
    const merged = new Set<string>();
    if (preview && preview.ok) {
      for (const y of preview.available_years) {
        merged.add(String(y));
      }
    }
    for (const y of fallbackYears) {
      if (y && y !== "unknown") merged.add(y);
    }
    if (year && year !== "unknown") merged.add(year);
    const options = Array.from(merged).sort((a, b) => Number(b) - Number(a));
    if (year === "unknown" || initialContext?.defaultYear === "unknown" || fallbackYears.includes("unknown")) {
      options.push("unknown");
    }
    return options;
  }, [preview, fallbackYears, year, initialContext?.defaultYear]);

  if (!open || !initialContext) return null;

  const selectedDeptName =
    departmentOptions.find((opt) => opt.id === departmentId)?.name ?? "指定部门";

  const scopeSummaryLabel = initialContext.unassigned
    ? "待确认归属材料"
    : initialContext.lockedUnit
      ? initialContext.ownLevelOnly
        ? `${initialContext.lockedUnit.name}（本级）`
        : initialContext.lockedUnit.name
      : allDepartments
        ? `${initialContext.scopeTitle} · 全部部门（含下属单位）`
        : `${selectedDeptName}${includeDescendants ? "（含全部下属单位）" : "（仅本部门）"}`;

  const resolvedFallbackFilename = (() => {
    const base = initialContext.unassigned
      ? "待确认归属材料"
      : initialContext.lockedUnit
        ? initialContext.lockedUnit.name
        : allDepartments
          ? initialContext.scopeTitle
          : selectedDeptName;
    const suffixParts = [
      year === "unknown" ? "年度待确认" : year ? `${year}年度` : "",
      kind === "all" ? "" : kindText(kind),
      !initialContext.lockedUnit && !initialContext.unassigned && !allDepartments && includeDescendants
        ? "含下属单位"
        : "",
    ].filter(Boolean);
    return suffixParts.length > 0
      ? `${base}_${suffixParts.join("_")}_复核报告批量导出.zip`
      : initialContext.fallbackFilename;
  })();

  const matchedCount = preview && preview.ok ? preview.total_completed : 0;
  const canConfirm =
    !exporting &&
    !previewLoading &&
    !missingDepartmentSelection &&
    Boolean(currentPayload) &&
    Boolean(preview && preview.ok && preview.total_completed > 0);

  const handleConfirm = async () => {
    if (!currentPayload || !canConfirm) return;
    exportAbortRef.current?.abort();
    const controller = new AbortController();
    exportAbortRef.current = controller;
    setExporting(true);
    setExportError(null);
    try {
      const result = await executeZipDownload({
        url: "/api/reports/batch-export",
        method: "POST",
        body: currentPayload,
        fallbackFilename: resolvedFallbackFilename,
        signal: controller.signal,
      });
      if (!result.ok) {
        if (!result.aborted) {
          setExportError(result.message);
        }
        return;
      }
      const countText =
        typeof result.exportedCount === "number"
          ? `共 ${result.exportedCount} 份`
          : `共 ${matchedCount} 份`;
      onSuccess(`已开始下载 ${result.filename}（${countText}已完成复核材料）。`);
      onClose();
    } finally {
      setExporting(false);
    }
  };

  const canPickDepartments = !initialContext.lockedUnit && !initialContext.unassigned;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="gbc-batch-export-title"
      data-testid="gbc-batch-export-modal"
      onClick={(event) => {
        if (event.target === event.currentTarget && !exporting) onClose();
      }}
    >
      <div className="flex max-h-[calc(100vh-32px)] w-full max-w-xl flex-col rounded-card border border-border bg-white shadow-xl">
        <header className="flex items-center justify-between gap-3 border-b border-border px-5 py-3.5">
          <div className="min-w-0">
            <h2 id="gbc-batch-export-title" className="text-base font-semibold text-slate-900">
              批量导出复核报告（.zip）
            </h2>
            <p className="mt-0.5 truncate text-xs text-slate-500">{scopeSummaryLabel}</p>
          </div>
          <button
            type="button"
            disabled={exporting}
            onClick={onClose}
            aria-label="关闭导出弹窗"
            data-testid="gbc-batch-export-close"
            className="rounded p-1 text-slate-500 hover:bg-surface-100 disabled:opacity-50"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4 text-sm text-slate-700">
          {canPickDepartments ? (
            <div className="space-y-2.5 rounded-md border border-border bg-slate-50/70 p-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-semibold text-slate-700">部门范围</span>
                <label className="inline-flex cursor-pointer items-center gap-2 text-xs font-medium text-slate-800">
                  <input
                    type="checkbox"
                    checked={allDepartments}
                    disabled={exporting}
                    onChange={(event) => {
                      const checked = event.target.checked;
                      setAllDepartments(checked);
                      if (!checked && !departmentId && departmentOptions[0]?.id) {
                        setDepartmentId(departmentOptions[0].id);
                      }
                    }}
                    data-testid="gbc-batch-export-all-depts"
                    className="h-4 w-4 rounded border-border text-primary-600 focus:ring-primary-400"
                  />
                  全部部门（含下属单位）
                </label>
              </div>

              {!allDepartments ? (
                <div className="space-y-2 border-t border-border/70 pt-2.5">
                  <label className="block text-xs text-slate-600">
                    指定单一部门
                    <select
                      aria-label="指定导出部门"
                      value={departmentId}
                      disabled={exporting || departmentOptions.length === 0}
                      onChange={(event) => setDepartmentId(event.target.value)}
                      data-testid="gbc-batch-export-dept-select"
                      className="mt-1 w-full rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 disabled:bg-slate-100"
                    >
                      {departmentOptions.length === 0 ? (
                        <option value="">当前范围暂无可选部门</option>
                      ) : (
                        departmentOptions.map((dept) => (
                          <option key={dept.id} value={dept.id}>
                            {dept.name}
                          </option>
                        ))
                      )}
                    </select>
                  </label>
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-slate-700">
                    <input
                      type="checkbox"
                      checked={includeDescendants}
                      disabled={exporting}
                      onChange={(event) => setIncludeDescendants(event.target.checked)}
                      data-testid="gbc-batch-export-include-descendants"
                      className="h-4 w-4 rounded border-border text-primary-600 focus:ring-primary-400"
                    />
                    包含该部门全部下属单位
                  </label>
                </div>
              ) : null}
            </div>
          ) : null}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block text-xs font-semibold text-slate-700">
              指定报告年度
              <select
                aria-label="选择导出报告年度"
                value={year}
                disabled={exporting}
                onChange={(event) => {
                  yearInitializedRef.current = true;
                  setYear(event.target.value);
                }}
                data-testid="gbc-batch-export-year"
                className="mt-1.5 w-full rounded-md border border-border bg-white px-3 py-2 text-sm font-normal text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 disabled:bg-slate-100"
              >
                <option value="">全部年度</option>
                {yearOptions.map((y) => (
                    <option key={y} value={y}>
                      {y === "unknown" ? "年度待确认" : `${y} 年度`}
                    </option>
                ))}
              </select>
            </label>

            <div>
              <span className="block text-xs font-semibold text-slate-700">材料类型</span>
              <div
                className="mt-1.5 grid grid-cols-2 gap-1 rounded-md border border-border bg-slate-50 p-1"
                role="radiogroup"
                aria-label="选择材料类型"
                data-testid="gbc-batch-export-kind"
              >
                {KIND_CHOICES.map((choice) => {
                  const active = kind === choice.value;
                  return (
                    <button
                      key={choice.value}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      disabled={exporting}
                      onClick={() => setKind(choice.value)}
                      data-testid={`gbc-batch-export-kind-${choice.value}`}
                      className={`rounded px-2 py-1.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 ${
                        active
                          ? "bg-primary-600 text-white shadow-sm"
                          : "text-slate-600 hover:bg-white hover:text-slate-900"
                      }`}
                    >
                      {choice.label}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          <div
            className="rounded-md border border-border bg-white p-3.5"
            data-testid="gbc-batch-export-preview"
          >
            {missingDepartmentSelection ? (
              <p className="text-xs text-warning-700">当前范围内没有可选部门，请勾选“全部部门”或切换区域。</p>
            ) : previewLoading ? (
              <div className="flex items-center gap-2 text-xs text-slate-500">
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                <span>正在统计当前条件下已完成人工复核的材料…</span>
              </div>
            ) : preview && !preview.ok ? (
              <p role="alert" className="text-xs text-danger-700">
                {preview.message}
              </p>
            ) : preview && preview.ok ? (
              <div className="space-y-2">
                {preview.total_completed > 0 ? (
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-xs font-medium text-slate-800">
                      <Package className="h-4 w-4 text-primary-700" aria-hidden="true" />
                      <span>
                        当前匹配到 <strong className="text-primary-700">{preview.total_completed}</strong> 份已完成人工复核材料（涉及{" "}
                        {preview.org_count} 个部门/单位）
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => setShowItems((v) => !v)}
                      data-testid="gbc-batch-export-toggle-items"
                      className="inline-flex items-center gap-1 text-xs text-primary-700 hover:underline"
                    >
                      {showItems ? "收起清单" : "查看命中清单"}
                      {showItems ? (
                        <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
                      ) : (
                        <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                      )}
                    </button>
                  </div>
                ) : (
                  <div className="flex items-start gap-2 rounded border border-warning-200 bg-warning-50 px-3 py-2 text-xs text-warning-800">
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    <span>{REVIEWED_BUNDLE_COPY.emptyBatchMessage}，请调整年度、类型或部门范围。</span>
                  </div>
                )}

                {preview.excluded_uncompleted > 0 ? (
                  <p className="text-xs text-slate-500">
                    另有 {preview.excluded_uncompleted} 份未完成人工复核的材料，已按规则自动排除。
                  </p>
                ) : null}

                {preview.excluded_organization_pending > 0 ? (
                  <p className="text-xs text-slate-500">
                    {preview.excluded_organization_pending} 份已完成复核的部门决算材料暂缓导出，区财政核归属后派单。
                  </p>
                ) : null}

                {preview.excluded_unexportable > preview.excluded_organization_pending ? (
                  <p className="text-xs text-slate-500">
                    另有 {preview.excluded_unexportable - preview.excluded_organization_pending} 份已完成复核的材料未通过原件、版本或材料身份校验，无法导出。
                  </p>
                ) : null}

                {showItems && preview.items.length > 0 ? (
                  <ul
                    className="max-h-44 space-y-1.5 overflow-y-auto rounded border border-border/80 bg-slate-50 p-2.5 text-xs"
                    data-testid="gbc-batch-export-preview-items"
                  >
                    {preview.items.map((item) => (
                      <li
                        key={item.slot_id ?? item.job_id}
                        className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-1 last:border-b-0 last:pb-0"
                      >
                        <span className="min-w-0 flex-1 truncate font-medium text-slate-800">
                          {item.organization_name ?? item.department_name ?? "未命名主体"}
                          <span className="ml-1.5 font-normal text-slate-500">
                            · {item.fiscal_year ? `${item.fiscal_year}年` : ""}{kindText(item.report_kind)}
                          </span>
                        </span>
                        <span className="shrink-0 text-slate-500">
                          {typeof item.confirmed_count === "number"
                            ? `确认 ${item.confirmed_count} 项问题`
                            : "已复核"}
                        </span>
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </div>

          <p className="text-xs text-slate-500">
            打包规则：{REVIEWED_BUNDLE_COPY.bundleContentsHint}；按「区域 / 部门 / 单位」目录结构归档，只导各材料当前最新已完成复核版本。
          </p>

          {exportError ? (
            <p
              role="alert"
              data-testid="gbc-batch-export-error"
              className="rounded-md border border-danger-200 bg-danger-50 px-3 py-2 text-xs text-danger-700"
            >
              {exportError}
            </p>
          ) : null}
        </div>

        <footer className="flex flex-wrap items-center justify-end gap-2 border-t border-border px-5 py-3">
          <button
            type="button"
            disabled={exporting}
            onClick={onClose}
            data-testid="gbc-batch-export-cancel"
            className={`${BUTTON_BASE_CLASSES} ${BUTTON_SIZE_CLASSES.sm} ${BUTTON_VARIANT_CLASSES.secondary}`}
          >
            取消
          </button>
          <button
            type="button"
            disabled={!canConfirm}
            onClick={() => void handleConfirm()}
            data-testid="gbc-batch-export-confirm"
            className={`${BUTTON_BASE_CLASSES} ${BUTTON_SIZE_CLASSES.sm} ${BUTTON_VARIANT_CLASSES.primary} gap-1.5`}
          >
            {exporting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Download className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            {exporting
              ? "正在打包导出…"
              : matchedCount > 0
                ? `确认导出（${matchedCount} 份 .zip）`
                : "确认导出 (.zip)"}
          </button>
        </footer>
      </div>
    </div>
  );
}

export default BatchExportModal;
