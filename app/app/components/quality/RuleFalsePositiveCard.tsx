"use client";

import { useEffect, useState } from "react";
import { Badge, Card } from "@/components/ui";
import { ignoreReasonLabel } from "../review-workbench/reviewSeverityTokens";

export interface RuleFalsePositiveItem {
  rule_id: string;
  total_decided: number;
  false_positive_count: number;
  confirmed_count: number;
  false_positive_rate: number;
  reason_counts: Record<string, number>;
}

export function RuleFalsePositiveCard() {
  const [items, setItems] = useState<RuleFalsePositiveItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    fetch("/api/reviews/false-positive-stats", { cache: "no-store" })
      .then(async (res) => {
        const body = await res.json().catch(() => null);
        if (!res.ok || !body?.ok) {
          throw new Error(body?.detail || `HTTP ${res.status}`);
        }
        if (!cancelled) {
          setItems(
            Array.isArray(body.data?.items)
              ? (body.data.items as RuleFalsePositiveItem[])
              : []
          );
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "加载失败");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <Card data-testid="gbc-quality-fp-stats-card">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-base font-semibold text-slate-900">
            规则误报反馈（来自人工复核）
          </h3>
          <p className="mt-1 text-xs text-slate-500">
            汇总各检查规则在人工复核中的误报率与原因分布，协助规则阈值持续优化。
          </p>
        </div>
        {items.length > 0 ? (
          <Badge tone="neutral">已统计 {items.length} 条规则</Badge>
        ) : null}
      </div>

      {loading ? (
        <div className="mt-4 space-y-2">
          <div className="h-10 animate-pulse rounded bg-surface-100" />
          <div className="h-10 animate-pulse rounded bg-surface-100" />
        </div>
      ) : error ? (
        <p className="mt-4 text-xs text-slate-500">
          暂未获取到规则误报统计（{error}）。
        </p>
      ) : items.length === 0 ? (
        <p className="mt-4 rounded-md border border-slate-200 bg-surface-100 px-3 py-2.5 text-xs text-slate-500">
          暂无人工复核统计数据；在复核工作台或批量处理页提交“确认是问题 / 判为误报”后自动汇总。
        </p>
      ) : (
        <ul className="mt-4 divide-y divide-slate-200">
          {items.slice(0, 12).map((item) => {
            const pct = Math.round(item.false_positive_rate * 100);
            const rateTone =
              pct >= 70 ? "failed" : pct >= 40 ? "review" : "neutral";
            const reasonEntries = Object.entries(item.reason_counts || {}).sort(
              (a, b) => b[1] - a[1]
            );
            return (
              <li
                key={item.rule_id}
                data-testid={`gbc-quality-fp-rule-${item.rule_id}`}
                className="flex flex-wrap items-center justify-between gap-3 py-2.5 text-xs"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono font-semibold text-slate-900">
                      {item.rule_id}
                    </span>
                    <Badge tone={rateTone}>误报率 {pct}%</Badge>
                    <span className="text-slate-500">
                      误报 {item.false_positive_count} · 确认{" "}
                      {item.confirmed_count} · 共 {item.total_decided} 次
                    </span>
                  </div>
                  {reasonEntries.length > 0 ? (
                    <div className="mt-1 flex flex-wrap gap-1.5 text-[11px] text-slate-500">
                      {reasonEntries.map(([code, count]) => (
                        <span
                          key={code}
                          className="rounded bg-surface-100 px-1.5 py-0.5"
                        >
                          {ignoreReasonLabel(code) || code}: {count}
                        </span>
                      ))}
                    </div>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}
