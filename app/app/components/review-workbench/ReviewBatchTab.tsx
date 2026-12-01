"use client";

import Link from "next/link";
import type { Route } from "next";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Lock, Undo2 } from "lucide-react";

import { Badge } from "@/components/ui";
import { IgnoreReasonPanel, type SimilarFindingItem } from "./IgnoreReasonPanel";
import { composeDecisionNote, type IgnoreReason } from "./reviewDecisionNotes";
import { reviewDetailPath } from "./reviewListAdapters";
import {
  getReviewSeverityStyle,
  isBatchIgnoreAllowed,
} from "./reviewSeverityTokens";

export interface BatchFindingGroup {
  rule_id: string;
  rule_name: string;
  severity: string;
  batch_allowed: boolean;
  material_count: number;
  item_count: number;
  history_total: number;
  history_false_positive: number;
  history_false_positive_rate: number;
  items: SimilarFindingItem[];
}

export interface ReviewBatchTabProps {
  returnTo: string;
  refreshTick?: number;
  onDataChanged?: () => void;
  onBatchRuleCountChange?: (count: number) => void;
}

interface BatchUndoState {
  batchId: string;
  label: string;
  count: number;
}

function itemKey(item: SimilarFindingItem): string {
  return `${item.job_id}::${item.issue_id}`;
}

function extractBatchErrorMessage(body: unknown, status: number): string {
  if (body && typeof body === "object") {
    const detail = (body as { detail?: unknown; message?: unknown }).detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (detail && typeof detail === "object") {
      const msg = (detail as { message?: unknown }).message;
      if (typeof msg === "string" && msg.trim()) return msg;
    }
    const topMsg = (body as { message?: unknown }).message;
    if (typeof topMsg === "string" && topMsg.trim()) return topMsg;
  }
  return `HTTP ${status}`;
}

export function ReviewBatchTab({
  returnTo,
  refreshTick = 0,
  onDataChanged,
  onBatchRuleCountChange,
}: ReviewBatchTabProps) {
  const [groups, setGroups] = useState<BatchFindingGroup[]>([]);
  const [batchableCount, setBatchableCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expandedRules, setExpandedRules] = useState<Set<string>>(new Set());
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(new Set());
  const [showIgnoreModal, setShowIgnoreModal] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [undoToast, setUndoToast] = useState<BatchUndoState | null>(null);

  const loadGroups = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch("/api/reviews/finding-groups", {
        cache: "no-store",
      });
      const body = await res.json().catch(() => null);
      if (!res.ok || !body?.ok) {
        throw new Error(extractBatchErrorMessage(body, res.status));
      }
      const nextGroups = Array.isArray(body.data?.groups)
        ? (body.data.groups as BatchFindingGroup[])
        : [];
      setGroups(nextGroups);
      setBatchableCount(Number(body.data?.batchable_item_count ?? 0));
      const multiCount =
        typeof body.data?.multi_item_group_count === "number"
          ? Number(body.data.multi_item_group_count)
          : nextGroups.filter((g) => Number(g.item_count ?? 0) >= 2).length;
      onBatchRuleCountChange?.(multiCount);
      setExpandedRules((prev) => {
        if (prev.size > 0) return prev;
        const firstBatchable = nextGroups.find(
          (g) => g.batch_allowed && isBatchIgnoreAllowed(g.severity)
        );
        const first = firstBatchable || nextGroups[0];
        return first ? new Set([first.rule_id]) : new Set();
      });
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "加载同类问题分组失败"
      );
    } finally {
      setLoading(false);
    }
  }, [onBatchRuleCountChange]);

  useEffect(() => {
    void loadGroups();
  }, [loadGroups, refreshTick]);

  const allAllowedItemMap = useMemo(() => {
    const map = new Map<string, SimilarFindingItem>();
    for (const group of groups) {
      if (!group.batch_allowed || !isBatchIgnoreAllowed(group.severity)) {
        continue;
      }
      for (const item of group.items) {
        map.set(itemKey(item), item);
      }
    }
    return map;
  }, [groups]);

  const selectedItems = useMemo(() => {
    const list: SimilarFindingItem[] = [];
    for (const key of Array.from(selectedKeys)) {
      const item = allAllowedItemMap.get(key);
      if (item) list.push(item);
    }
    return list;
  }, [allAllowedItemMap, selectedKeys]);

  const selectedMaterialCount = useMemo(() => {
    return new Set(selectedItems.map((item) => item.job_id)).size;
  }, [selectedItems]);

  const toggleExpand = (ruleId: string) => {
    setExpandedRules((prev) => {
      const next = new Set(prev);
      if (next.has(ruleId)) next.delete(ruleId);
      else next.add(ruleId);
      return next;
    });
  };

  const toggleGroupSelection = (group: BatchFindingGroup) => {
    if (!group.batch_allowed || !isBatchIgnoreAllowed(group.severity)) return;
    const keys = group.items.map(itemKey);
    const allSelected =
      keys.length > 0 && keys.every((key) => selectedKeys.has(key));
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      for (const key of keys) {
        if (allSelected) next.delete(key);
        else next.add(key);
      }
      return next;
    });
  };

  const toggleOneSelection = (
    group: BatchFindingGroup,
    item: SimilarFindingItem
  ) => {
    if (!group.batch_allowed || !isBatchIgnoreAllowed(group.severity)) return;
    const key = itemKey(item);
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const runBatchUpdate = async (
    status: "confirmed" | "no_issue",
    reason?: IgnoreReason
  ) => {
    if (selectedItems.length === 0 || submitting) return;
    setSubmitting(true);
    setActionError(null);
    try {
      const res = await fetch("/api/workflow", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "cross_job_batch_update",
          status,
          reason_code: reason?.code,
          note: reason
            ? composeDecisionNote(reason, "")
            : "跨材料同类问题批量确认",
          items: selectedItems.map((item) => ({
            job_id: item.job_id,
            issue_id: item.issue_id,
            fingerprint: item.fingerprint ?? undefined,
            ...(typeof item.decision_revision === "number"
              ? { expected_decision_revision: item.decision_revision }
              : {}),
          })),
        }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error(extractBatchErrorMessage(body, res.status));
      }
      const batchId = String(body?.batch_id ?? "");
      const updatedCount = Number(
        body?.updated_count ?? selectedItems.length
      );
      setShowIgnoreModal(false);
      setSelectedKeys(new Set());
      if (batchId) {
        setUndoToast({
          batchId,
          count: updatedCount,
          label:
            status === "no_issue"
              ? `已批量忽略 ${updatedCount} 条误报`
              : `已批量确认 ${updatedCount} 条问题`,
        });
      }
      await loadGroups();
      onDataChanged?.();
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "跨材料批量处理失败"
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleUndoBatch = useCallback(async () => {
    if (!undoToast || submitting) return;
    setSubmitting(true);
    setActionError(null);
    try {
      const res = await fetch("/api/workflow", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "undo_batch",
          batch_id: undoToast.batchId,
        }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error(extractBatchErrorMessage(body, res.status));
      }
      setUndoToast(null);
      await loadGroups();
      onDataChanged?.();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "撤回批量操作失败");
    } finally {
      setSubmitting(false);
    }
  }, [loadGroups, onDataChanged, submitting, undoToast]);

  useEffect(() => {
    if (!undoToast) return;
    const timer = window.setTimeout(() => setUndoToast(null), 8000);
    return () => window.clearTimeout(timer);
  }, [undoToast]);

  useEffect(() => {
    if (!undoToast || showIgnoreModal || submitting) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target;
      if (
        target instanceof HTMLElement &&
        (["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) || target.isContentEditable)
      ) {
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      if (event.key.toLowerCase() === "z") {
        event.preventDefault();
        void handleUndoBatch();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleUndoBatch, showIgnoreModal, submitting, undoToast]);

  if (loading) {
    return (
      <div
        className="rounded-lg border border-slate-200 bg-white p-6 text-xs text-slate-500"
        data-testid="gbc-review-batch-loading"
      >
        正在汇总跨材料同类问题…
      </div>
    );
  }

  if (error) {
    return (
      <div className="rounded-lg border border-danger-200 bg-danger-50 p-4 text-xs text-danger-800">
        加载同类问题失败：{error}
      </div>
    );
  }

  return (
    <div className="space-y-3 pb-20" data-testid="gbc-review-batch-tab">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-surface-100 px-4 py-2.5 text-xs text-slate-600">
        <div>
          共{" "}
          <strong className="font-semibold text-slate-900">
            {groups.length}
          </strong>{" "}
          类待判定同类问题，其中可跨材料批量处理{" "}
          <strong className="font-semibold text-primary-700">
            {batchableCount}
          </strong>{" "}
          条
        </div>
        <div className="flex items-center gap-1.5 text-danger-700">
          <Lock className="h-3.5 w-3.5" aria-hidden="true" />
          <span>「严重」「较重」等级严禁跨材料批量忽略，须逐份人工核实</span>
        </div>
      </div>

      {actionError ? (
        <div
          className="rounded-lg border border-danger-200 bg-danger-50 px-4 py-2.5 text-xs text-danger-800"
          role="alert"
        >
          {actionError}
        </div>
      ) : null}

      {groups.length === 0 ? (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-500">
          当前暂无需要跨材料汇总的同类待判定问题。
        </div>
      ) : (
        <div className="space-y-2.5">
          <div className="hidden grid-cols-[minmax(0,1fr)_90px_90px_210px_110px] items-center gap-3 px-4 text-xs text-slate-500 md:grid">
            <span>检查规则</span>
            <span>涉及材料</span>
            <span>待判定</span>
            <span>历史判定参考</span>
            <span />
          </div>
          {groups.map((group) => {
            const expanded = expandedRules.has(group.rule_id);
            const batchAllowed =
              group.batch_allowed && isBatchIgnoreAllowed(group.severity);
            const style = getReviewSeverityStyle(group.severity);
            const groupKeys = group.items.map(itemKey);
            const selectedInGroup = groupKeys.filter((key) =>
              selectedKeys.has(key)
            ).length;
            const allGroupSelected =
              batchAllowed &&
              groupKeys.length > 0 &&
              selectedInGroup === groupKeys.length;
            const fpPct = Math.round(group.history_false_positive_rate * 100);

            return (
              <section
                key={group.rule_id}
                data-testid={`gbc-review-batch-group-${group.rule_id}`}
                className="overflow-hidden rounded-lg border border-slate-200 bg-white"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 transition hover:bg-surface-50">
                  <button
                    type="button"
                    onClick={() => toggleExpand(group.rule_id)}
                    aria-expanded={expanded}
                    className="flex min-w-0 flex-1 items-center gap-2.5 text-left"
                  >
                    {expanded ? (
                      <ChevronDown className="h-4 w-4 shrink-0 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 shrink-0 text-slate-400" />
                    )}
                    <span
                      className={`shrink-0 rounded px-2 py-0.5 text-xs font-semibold ${style.pillClass}`}
                    >
                      {style.label}
                    </span>
                    <span className="truncate text-sm font-semibold text-slate-900">
                      {group.rule_name}
                    </span>
                    <span className="shrink-0 font-mono text-[11px] text-slate-400">
                      {group.rule_id}
                    </span>
                  </button>

                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    {!batchAllowed ? (
                      <span
                        data-testid={`gbc-review-batch-locked-${group.rule_id}`}
                        className="inline-flex items-center gap-1 rounded border border-danger-200 bg-danger-50 px-2 py-0.5 font-medium text-danger-700"
                      >
                        <Lock className="h-3 w-3" aria-hidden="true" />
                        禁止批量
                      </span>
                    ) : null}
                    {group.history_total > 0 ? (
                      <Badge tone={fpPct >= 60 ? "review" : "neutral"}>
                        历史误报率 {fpPct}%（{group.history_false_positive}/
                        {group.history_total}）
                      </Badge>
                    ) : null}
                    <span className="text-slate-500">
                      {group.material_count} 份材料 · {group.item_count} 条待判定
                    </span>
                    {batchAllowed ? (
                      <button
                        type="button"
                        onClick={() => toggleGroupSelection(group)}
                        data-testid={`gbc-review-batch-select-group-${group.rule_id}`}
                        className="rounded border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:border-primary-400 hover:text-primary-700"
                      >
                        {allGroupSelected ? "取消全选" : "全选本类"}
                      </button>
                    ) : null}
                  </div>
                </div>

                {expanded ? (
                  <div className="border-t border-slate-200 bg-surface-50 px-4 py-3">
                    {!batchAllowed ? (
                      <div className="mb-3 rounded border border-danger-200 bg-danger-50 px-3 py-2 text-xs text-danger-800">
                        {group.rule_id === "UNKNOWN"
                          ? "这些问题缺少规则编号，请点击「在工作台查看」逐条核对原文。"
                          : `该规则属于「${style.label}」严重度，请点击「在工作台查看」逐份核对原文。`}
                      </div>
                    ) : null}

                    <ul className="space-y-2">
                      {group.items.map((item) => {
                        const key = itemKey(item);
                        const checked = selectedKeys.has(key);
                        const summaryText = item.brief && item.brief !== item.quote ? item.brief : "";
                        const quoteText =
                          item.quote || item.brief || item.title;
                        return (
                          <li
                            key={key}
                            className={`rounded-md border px-3 py-2.5 transition ${
                              checked
                                ? "border-primary-300 bg-primary-50/40"
                                : "border-slate-200 bg-white"
                            }`}
                          >
                            <div className="flex flex-wrap items-start justify-between gap-3">
                              <label className="flex min-w-0 flex-1 cursor-pointer items-start gap-2.5">
                                <input
                                  type="checkbox"
                                  disabled={!batchAllowed}
                                  checked={checked}
                                  onChange={() =>
                                    toggleOneSelection(group, item)
                                  }
                                  data-testid={`gbc-review-batch-check-${item.job_id}-${item.issue_id}`}
                                  className="mt-1 h-4 w-4 rounded border-slate-300 accent-primary-600 disabled:cursor-not-allowed disabled:opacity-40"
                                />
                                <div className="min-w-0 flex-1">
                                  <div className="flex flex-wrap items-center gap-2 text-xs">
                                    <span className="font-semibold text-slate-900">
                                      {item.organization_name ||
                                        item.filename ||
                                        item.job_id}
                                    </span>
                                    {item.fiscal_year ? (
                                      <span className="text-slate-500">
                                        {item.fiscal_year}年
                                      </span>
                                    ) : null}
                                    {item.page ? (
                                      <span className="rounded bg-surface-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                                        P{item.page}
                                      </span>
                                    ) : null}
                                  </div>
                                  {summaryText ? (
                                    <p className="mt-1 text-xs leading-relaxed text-slate-600">
                                      {summaryText}
                                    </p>
                                  ) : null}
                                  <blockquote className="mt-1.5 rounded border border-slate-200 bg-surface-100 px-2.5 py-1.5 font-serif text-xs leading-relaxed text-slate-800">
                                    {quoteText}
                                  </blockquote>
                                </div>
                              </label>
                              <Link
                                href={
                                  reviewDetailPath(
                                    item.job_id,
                                    returnTo,
                                    undefined,
                                    item.issue_id
                                  ) as Route
                                }
                                data-testid={`gbc-review-batch-open-${item.job_id}-${item.issue_id}`}
                                className="shrink-0 whitespace-nowrap text-xs font-medium text-primary-700 hover:underline"
                              >
                                在工作台查看 →
                              </Link>
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                ) : null}
              </section>
            );
          })}
        </div>
      )}

      {selectedItems.length > 0 ? (
        <div
          data-testid="gbc-review-batch-bar"
          className="fixed bottom-4 left-1/2 z-30 flex w-[calc(100%-32px)] max-w-[960px] -translate-x-1/2 flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-300 bg-white px-4 py-3 shadow-dialog"
        >
          <div className="text-xs text-slate-700">
            已选中{" "}
            <strong className="font-semibold text-slate-900">
              {selectedItems.length}
            </strong>{" "}
            条待判定问题（涉及{" "}
            <strong className="font-semibold text-slate-900">
              {selectedMaterialCount}
            </strong>{" "}
            份材料，已排除严重/较重等级）
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => setSelectedKeys(new Set())}
              disabled={submitting}
              className="rounded border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50"
            >
              清空选择
            </button>
            <button
              type="button"
              onClick={() => void runBatchUpdate("confirmed")}
              disabled={submitting}
              data-testid="gbc-review-batch-confirm"
              className="rounded border border-danger-300 bg-danger-50 px-3 py-1.5 text-xs font-semibold text-danger-800 hover:bg-danger-100 disabled:opacity-50"
            >
              批量确认是问题
            </button>
            <button
              type="button"
              onClick={() => setShowIgnoreModal(true)}
              disabled={submitting}
              data-testid="gbc-review-batch-ignore"
              className="rounded bg-primary-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-primary-700 disabled:opacity-50"
            >
              批量判为误报（{selectedItems.length}）…
            </button>
          </div>
        </div>
      ) : null}

      {undoToast ? (
        <div
          role="status"
          data-testid="gbc-review-batch-undo-toast"
          className="fixed bottom-6 left-1/2 z-50 flex max-w-[85vw] -translate-x-1/2 items-center gap-3 rounded-lg bg-slate-900 px-4 py-2.5 text-[13px] text-white shadow-dialog"
        >
          <span>{undoToast.label}</span>
          <button
            type="button"
            onClick={() => void handleUndoBatch()}
            disabled={submitting}
            data-testid="gbc-review-batch-undo-btn"
            className="inline-flex shrink-0 items-center gap-1 rounded border border-slate-500 px-2.5 py-0.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            <Undo2 className="h-3.5 w-3.5" aria-hidden="true" />
            撤销 Z
          </button>
          <button
            type="button"
            onClick={() => setUndoToast(null)}
            className="text-slate-400 hover:text-white"
            aria-label="关闭撤回提示"
          >
            ×
          </button>
        </div>
      ) : null}

      {showIgnoreModal ? (
        <IgnoreReasonPanel
          mode="batch"
          batchSelectedCount={selectedItems.length}
          problemTitle={`批量判为误报：已选 ${selectedItems.length} 条同类问题（涉及 ${selectedMaterialCount} 份材料）`}
          isSubmitting={submitting}
          onSubmit={(reason) => void runBatchUpdate("no_issue", reason)}
          onCancel={() => setShowIgnoreModal(false)}
        />
      ) : null}
    </div>
  );
}
