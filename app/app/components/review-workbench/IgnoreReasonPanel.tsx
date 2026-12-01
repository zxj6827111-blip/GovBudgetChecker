/**
 * 误报忽略弹窗：记录理由 + 可选勾选同检查规则的跨材料同类问题一并处理。
 *
 * 安全约束：
 * - 严重（critical）、较重（high）问题严禁批量忽略，弹窗只允许单条处理；
 * - 默认不勾选任何同类条目，需由复核人逐条或点击全选后提交；
 * - 「其他」必须写明说明。
 */
"use client";

import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";

import {
  IGNORE_DETAIL_MAX_LENGTH,
  IGNORE_REASON_OPTIONS,
  ignoreReasonLabel,
  isIgnoreReasonComplete,
  type IgnoreReason,
} from "./reviewDecisionNotes";
import { isBatchIgnoreAllowed } from "./reviewSeverityTokens";

export interface SimilarFindingItem {
  job_id: string;
  slot_id?: string | null;
  issue_id: string;
  rule_id: string;
  severity: string;
  organization_name: string;
  fiscal_year?: number | null;
  report_kind?: string;
  filename?: string | null;
  page?: number | null;
  title: string;
  brief?: string;
  quote?: string;
  fingerprint?: string | null;
  current_status?: string;
  decision_revision?: number | null;
}

export interface IgnoreReasonPanelProps {
  problemTitle: string;
  isSubmitting: boolean;
  errorMessage?: string | null;
  onSubmit: (reason: IgnoreReason) => void;
  onCancel: () => void;
  jobId?: string;
  issueId?: string;
  ruleId?: string;
  severity?: string;
  isManualReviewKind?: boolean;
  mode?: "single" | "batch";
  batchSelectedCount?: number;
  onSubmitWithSimilar?: (params: {
    reasonCode: string;
    label: string;
    detail: string;
    selectedSimilar: SimilarFindingItem[];
  }) => Promise<void> | void;
}

function reportKindShort(kind?: string): string {
  if (kind === "budget") return "预算";
  if (kind === "final") return "决算";
  return "";
}

export function IgnoreReasonPanel({
  problemTitle,
  isSubmitting,
  errorMessage = null,
  onSubmit,
  onCancel,
  jobId,
  issueId,
  ruleId,
  severity,
  isManualReviewKind = false,
  mode = "single",
  batchSelectedCount = 0,
  onSubmitWithSimilar,
}: IgnoreReasonPanelProps) {
  const [code, setCode] = useState("");
  const [detail, setDetail] = useState("");
  const [similarLoading, setSimilarLoading] = useState(false);
  const [sameMaterial, setSameMaterial] = useState<SimilarFindingItem[]>([]);
  const [otherMaterials, setOtherMaterials] = useState<SimilarFindingItem[]>([]);
  const [checkedKeys, setCheckedKeys] = useState<Set<string>>(new Set());
  const similarAbortRef = useRef<AbortController | null>(null);

  const complete = isIgnoreReasonComplete(code, detail);
  const batchAllowed = mode === "batch" ? true : isBatchIgnoreAllowed(severity, isManualReviewKind);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !isSubmitting) {
        event.preventDefault();
        onCancel();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isSubmitting, onCancel]);

  useEffect(() => {
    similarAbortRef.current?.abort();
    similarAbortRef.current = null;
    if (mode !== "single" || !jobId || !issueId || !ruleId || !batchAllowed) {
      setSameMaterial([]);
      setOtherMaterials([]);
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    similarAbortRef.current = controller;
    setSimilarLoading(true);
    const params = new URLSearchParams({
      rule_id: ruleId,
      exclude_job_id: jobId,
      exclude_issue_id: issueId,
    });
    fetch(`/api/reviews/similar-findings?${params.toString()}`, {
      cache: "no-store",
      signal: controller.signal,
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload) => {
        if (cancelled) return;
        const data = payload?.data;
        setSameMaterial(Array.isArray(data?.same_material) ? data.same_material : []);
        setOtherMaterials(Array.isArray(data?.other_materials) ? data.other_materials : []);
      })
      .catch(() => {
        if (!cancelled) {
          setSameMaterial([]);
          setOtherMaterials([]);
        }
      })
      .finally(() => {
        if (similarAbortRef.current === controller) {
          similarAbortRef.current = null;
        }
        if (!cancelled) setSimilarLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
      if (similarAbortRef.current === controller) {
        similarAbortRef.current = null;
      }
    };
  }, [batchAllowed, issueId, jobId, mode, ruleId]);

  const keyOf = (item: SimilarFindingItem) => `${item.job_id}::${item.issue_id}`;
  const toggleGroup = (items: SimilarFindingItem[], select: boolean) => {
    setCheckedKeys((prev) => {
      const next = new Set(prev);
      for (const item of items) {
        if (select) next.add(keyOf(item));
        else next.delete(keyOf(item));
      }
      return next;
    });
  };
  const toggleOne = (key: string) => {
    setCheckedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const allSimilar = [...sameMaterial, ...otherMaterials];
  const selectedSimilar = allSimilar.filter((item) => checkedKeys.has(keyOf(item)));

  const handleConfirm = () => {
    const label = ignoreReasonLabel(code);
    if (!label || !complete || isSubmitting) return;
    similarAbortRef.current?.abort();
    similarAbortRef.current = null;
    if ((mode === "batch" || selectedSimilar.length > 0) && onSubmitWithSimilar) {
      void onSubmitWithSimilar({
        reasonCode: code,
        label,
        detail: detail.trim(),
        selectedSimilar,
      });
      return;
    }
    onSubmit({ code, label, detail: detail.trim() });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4"
      data-testid="gbc-review-ignore-panel"
      role="dialog"
      aria-modal="true"
      aria-labelledby="gbc-ignore-modal-title"
      onKeyDown={(event) => {
        if (event.key === "Escape") onCancel();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) onCancel();
      }}
    >
      <div className="flex max-h-[calc(100vh-32px)] w-full max-w-[720px] flex-col rounded-[10px] bg-white shadow-dialog">
        <header className="flex items-center border-b border-border px-4 py-3 text-[15px] font-bold text-slate-900">
          <span id="gbc-ignore-modal-title">
            {mode === "batch"
              ? `批量判为误报（已选 ${batchSelectedCount} 条）`
              : isManualReviewKind
                ? "核实无误 · 记录依据"
                : "误报，忽略 · 选择理由"}
          </span>
          <button
            type="button"
            onClick={onCancel}
            aria-label="关闭忽略弹窗"
            className="ml-auto rounded p-1 text-slate-500 hover:bg-surface-100"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 text-sm">
          <p className="mb-1 font-medium text-slate-800">{problemTitle}</p>
          <p className="mb-3 text-xs leading-relaxed text-slate-500">
            选择本次判定的理由，理由会随处理记录保存，并计入规则误报统计。
          </p>

          <fieldset className="mb-3 flex flex-wrap gap-2" aria-label="忽略理由">
            {IGNORE_REASON_OPTIONS.map((option) => (
              <label
                key={option.code}
                className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1.5 text-xs transition-colors ${
                  code === option.code
                    ? "border-primary-600 bg-primary-50 font-semibold text-primary-700"
                    : "border-border text-slate-700 hover:bg-surface-50"
                }`}
              >
                <input
                  type="radio"
                  name="gbc-ignore-reason"
                  value={option.code}
                  checked={code === option.code}
                  onChange={() => setCode(option.code)}
                  data-testid={`gbc-review-ignore-reason-${option.code}`}
                  className="accent-primary-600"
                />
                {option.label}
              </label>
            ))}
          </fieldset>

          <label htmlFor="gbc-ignore-detail" className="mb-1 block text-xs text-slate-600">
            补充说明{code === "other" ? "（必填）" : "（可选）"}
          </label>
          <textarea
            id="gbc-ignore-detail"
            value={detail}
            maxLength={IGNORE_DETAIL_MAX_LENGTH}
            onChange={(event) => setDetail(event.target.value)}
            rows={3}
            placeholder="例如核对的页码、口径依据或已在其他章节披露的位置"
            data-testid="gbc-review-ignore-detail"
            className="w-full rounded-md border border-border px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
          />
          {code === "other" && !detail.trim() ? (
            <p className="mt-1 text-xs text-warning-700">选择“其他”时须填写说明。</p>
          ) : null}

          {mode === "single" && !batchAllowed ? (
            <div className="mt-3 rounded-lg border border-border bg-surface-50 px-3 py-2 text-xs text-slate-500">
              严重/较重问题不支持跨材料批量忽略，请逐条对照原文核实。
            </div>
          ) : null}

          {mode === "single" && batchAllowed && (similarLoading || allSimilar.length > 0) ? (
            <div
              className="mt-3 rounded-lg border border-warning-200 bg-warning-50 px-3.5 py-3"
              data-testid="gbc-review-similar-findings"
            >
              <div className="mb-1 flex items-center justify-between gap-2">
                <h5 className="text-[13px] font-bold text-warning-800">
                  同类问题一并处理？（同规则 {ruleId}）
                </h5>
                {allSimilar.length > 0 ? (
                  <span className="text-xs text-warning-700">默认不勾选，可按需选择</span>
                ) : null}
              </div>

              {similarLoading ? (
                <p className="text-xs text-slate-500">正在查找相同检查规则的待判定条目…</p>
              ) : (
                <div className="space-y-2.5">
                  {[
                    { title: `本材料其余同类（${sameMaterial.length} 条）`, items: sameMaterial },
                    { title: `其他未完成材料（${otherMaterials.length} 条）`, items: otherMaterials },
                  ]
                    .filter((grp) => grp.items.length > 0)
                    .map((grp) => (
                      <div key={grp.title}>
                        <div className="mb-1 flex items-center gap-2 text-xs font-semibold text-slate-600">
                          <span>{grp.title}</span>
                          <button
                            type="button"
                            onClick={() => toggleGroup(grp.items, true)}
                            className="text-primary-700 hover:underline"
                          >
                            全选
                          </button>
                          <button
                            type="button"
                            onClick={() => toggleGroup(grp.items, false)}
                            className="text-slate-500 hover:underline"
                          >
                            清空
                          </button>
                        </div>
                        <div className="divide-y divide-dashed divide-warning-200">
                          {grp.items.map((item) => {
                            const key = keyOf(item);
                            const checked = checkedKeys.has(key);
                            return (
                              <label
                                key={key}
                                className="grid cursor-pointer grid-cols-[20px_minmax(0,1fr)_44px] items-start gap-2 py-1.5 text-xs"
                              >
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  onChange={() => toggleOne(key)}
                                  data-testid={`gbc-similar-check-${item.job_id}-${item.issue_id}`}
                                  className="mt-0.5 accent-primary-600"
                                />
                                <div className="min-w-0">
                                  <div className="font-medium text-slate-800">
                                    {item.organization_name}
                                    {item.fiscal_year ? ` · ${item.fiscal_year}` : ""}
                                    {reportKindShort(item.report_kind) ? ` ${reportKindShort(item.report_kind)}` : ""}
                                  </div>
                                  {item.quote ? (
                                    <div className="mt-0.5 truncate rounded bg-white/80 px-1.5 py-0.5 font-serif text-[11.5px] text-slate-600">
                                      {item.quote}
                                    </div>
                                  ) : (
                                    <div className="mt-0.5 truncate text-[11.5px] text-slate-600">{item.title}</div>
                                  )}
                                </div>
                                <span className="text-right tabular-nums text-slate-500">
                                  {item.page ? `P${item.page}` : "—"}
                                </span>
                              </label>
                            );
                          })}
                        </div>
                      </div>
                    ))}
                  <p className="pt-1 text-xs text-warning-800">
                    ⚠ 批量判定会逐条记录理由和操作人；其他材料的复核人进入时会看到“已由他人批量判为误报”，并可改回待判定。
                  </p>
                </div>
              )}
            </div>
          ) : null}
        </div>

        {errorMessage ? (
          <div
            role="alert"
            data-testid="gbc-review-ignore-error"
            className="mx-4 mb-2 rounded-md border border-danger-200 bg-danger-50 px-3 py-2 text-xs text-danger-800"
          >
            {errorMessage}
          </div>
        ) : null}

        <footer className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
          <span className="mr-auto text-xs tabular-nums text-slate-500">
            共 {mode === "batch" ? batchSelectedCount : selectedSimilar.length + 1} 条
          </span>
          <button
            type="button"
            onClick={onCancel}
            className="rounded-md border border-border bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
          >
            取消
          </button>
          <button
            type="button"
            disabled={!complete || isSubmitting}
            onClick={handleConfirm}
            data-testid="gbc-review-ignore-save"
            className="rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-primary-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {isSubmitting
              ? "保存中…"
              : mode === "batch"
                ? `确认批量判为误报（${batchSelectedCount} 条）`
                : selectedSimilar.length > 0
                  ? `忽略当前及所选共 ${selectedSimilar.length + 1} 条`
                  : "确认忽略"}
          </button>
        </footer>
      </div>
    </div>
  );
}

export default IgnoreReasonPanel;
