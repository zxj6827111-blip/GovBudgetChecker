"use client";

import { Fragment, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";

import type { Problem } from "../../../lib/mock";
import {
  buildHorizontalReconciliationView,
  buildStructuredIssueBreakdown,
  formatExpenditureAmount,
  type CalculationGroup,
} from "./reviewReadingAdapters";

function PageChip({ page, isCrossPage }: { page?: number; isCrossPage?: boolean }) {
  if (!page || page <= 0) return null;
  return (
    <span
      className={`ml-1.5 inline-block rounded px-1 py-px text-[10px] font-normal tabular-nums ${
        isCrossPage ? "bg-warning-100 font-semibold text-warning-800" : "bg-slate-100 text-slate-500"
      }`}
    >
      P{page}
    </span>
  );
}

function VerdictBadge({ status, text }: { status: CalculationGroup["verdictStatus"]; text: string }) {
  if (!text) return <span className="text-slate-400">—</span>;
  if (status === "mismatch") {
    return (
      <span className="inline-block rounded bg-danger-50 px-1.5 py-0.5 font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
        {text}
      </span>
    );
  }
  if (status === "rounding_hint") {
    return (
      <span className="inline-block rounded bg-warning-50 px-1.5 py-0.5 text-warning-800">
        {text}
      </span>
    );
  }
  return <span className="font-medium text-success-700">✓ {text}</span>;
}

/**
 * 纵向层级 / 分项归集复算表：与《支出三列逐类复算表》同构——
 * 上方逐项列示子科目，表尾三行对齐输出「下级明细合计 → 原表本级金额 → 层级核对」。
 */
export function VerticalCalculationTable({
  problem,
  group,
  selectedKey,
  onSelect,
  defaultOpen = true,
  attachTestId = true,
}: {
  problem: Problem;
  group: CalculationGroup;
  selectedKey?: string | null;
  onSelect?: (refKey: string) => void;
  defaultOpen?: boolean;
  attachTestId?: boolean;
}) {
  const [showAllBlankItems, setShowAllBlankItems] = useState(false);
  const nonZeroItems = group.items.filter((item) => !item.blankAsZero);
  const blankItems = group.items.filter((item) => item.blankAsZero);
  const shouldCompactBlanks = nonZeroItems.length > 0 && blankItems.length > 3;
  const visibleItems = shouldCompactBlanks && !showAllBlankItems ? nonZeroItems : group.items;

  const colLabel = group.columnLabel || "金额";
  const pageHint = group.distinctPages.length > 1 ? `（跨第 ${group.distinctPages.join("、")} 页）` : "";
  const totalCrossPage =
    group.firstPage !== undefined && group.total.page > 0 && group.total.page !== group.firstPage;
  const isHierarchicalSubject = Boolean(group.total.subjectCode && group.total.subjectCode !== "total");
  const parentHeading = isHierarchicalSubject
    ? [group.total.subjectCode, group.total.subjectName].filter(Boolean).join(" ")
    : group.total.displaySubject || "原表合计";

  const isCrossPageGroup = group.distinctPages.length > 1;
  const childPagesText = Array.from(
    new Set(group.items.map((item) => item.page).filter((p) => p > 0 && p !== group.total.page)),
  )
    .sort((a, b) => a - b)
    .join("、");
  const firstChildKey = group.items.find((item) => item.page > 0 && item.page !== group.total.page)?.key;

  return (
    <details
      open={defaultOpen}
      className="gbc-fold mb-3 border-y border-border"
      data-testid={attachTestId ? `gbc-review-calc-${problem.id}` : undefined}
    >
      <summary className="cursor-pointer py-2.5 text-[0.85em] font-medium text-primary-700">
        <span className="mr-1.5 inline-block rounded bg-primary-100 px-1.5 py-0.5 text-[11px] font-semibold text-primary-800">
          ↕ 纵向按列相加
        </span>
        {isHierarchicalSubject ? `科目层级复算 · ${parentHeading}` : "分项加总复算"} · {group.items.length}项明细
        {pageHint}
      </summary>
      <p className="mb-2 text-[0.82em] text-slate-600">
        {group.tableName ? <span className="font-medium text-slate-700">{group.tableName} · </span> : null}
        在「<strong className="font-semibold text-primary-700">{colLabel}</strong>」列中，
        {isHierarchicalSubject ? (
          <>
            上级科目「<strong className="font-medium text-slate-800">{parentHeading}</strong>」
            （第 {group.total.page} 页填 {formatExpenditureAmount(group.total.valueText)}）应等于下方 {group.items.length} 个子科目纵向相加之和
          </>
        ) : (
          <>
            「<strong className="font-medium text-slate-800">{parentHeading}</strong>」
            （第 {group.total.page} 页填 {formatExpenditureAmount(group.total.valueText)}）应等于下方 {group.items.length} 项明细纵向相加之和
          </>
        )}
        （点击金额或页码可定位左侧原格）：
      </p>
      {isCrossPageGroup ? (
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning-200 bg-warning-50 px-2.5 py-1.5 text-[11.5px] text-warning-900">
          <span>
            跨页核对：上级「{parentHeading}」在<strong>第 {group.total.page} 页</strong>，下级子科目跨至
            <strong>第 {childPagesText || group.distinctPages.join("、")} 页</strong>。
          </span>
          <span className="inline-flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => onSelect?.(group.total.key)}
              className="rounded border border-warning-300 bg-white px-1.5 py-0.5 font-medium text-warning-800 hover:bg-warning-100"
            >
              定位第 {group.total.page} 页上级
            </button>
            {firstChildKey ? (
              <button
                type="button"
                onClick={() => onSelect?.(firstChildKey)}
                className="rounded border border-warning-300 bg-white px-1.5 py-0.5 font-medium text-warning-800 hover:bg-warning-100"
              >
                定位跨页子科目
              </button>
            ) : null}
          </span>
        </div>
      ) : null}
      {group.roundingSummary ? (
        <p className="mb-2 text-xs leading-relaxed text-warning-700">{group.roundingSummary}</p>
      ) : null}
      <div className="overflow-x-auto pb-2">
        <table className="w-full border-collapse text-[0.8em]" aria-label="参与计算的合计与明细，金额单位万元">
          <thead>
            <tr className="text-slate-500">
              <th scope="col" className="px-1 py-2 text-left font-normal">下级 / 分项科目</th>
              <th scope="col" className="bg-primary-50 px-1.5 py-2 text-right font-semibold text-primary-700">
                {colLabel}（万元）
                <span className="ml-1 rounded bg-primary-100 px-1 text-[10px] text-primary-700">校验列</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {visibleItems.map((row) => {
              const isCrossPage = group.firstPage !== undefined && row.page > 0 && row.page !== group.firstPage;
              return (
                <tr
                  key={row.key}
                  className="border-t border-border"
                  data-testid={`gbc-review-calc-row-${row.key}`}
                >
                  <td className="px-1 py-2 align-top">
                    <span className="text-slate-800">{row.displaySubject || row.label}</span>
                    {row.page > 0 ? (
                      <button
                        type="button"
                        onClick={() => onSelect?.(row.key)}
                        title={`定位到第 ${row.page} 页该格`}
                        className="hover:opacity-80"
                      >
                        <PageChip page={row.page} isCrossPage={isCrossPage} />
                      </button>
                    ) : null}
                  </td>
                  <td
                    className={`px-1.5 py-2 text-right align-top tabular-nums ${
                      selectedKey === row.key ? "bg-primary-100" : "bg-primary-50"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => onSelect?.(row.key)}
                      className="text-primary-700 hover:underline"
                      aria-label={`定位${row.displaySubject || row.label}，第 ${row.page} 页`}
                    >
                      {formatExpenditureAmount(row.valueText)}
                      {row.blankAsZero ? <span className="ml-1 text-[0.85em] text-slate-500">（空白）</span> : null}
                    </button>
                  </td>
                </tr>
              );
            })}
            {shouldCompactBlanks ? (
              <tr className="border-t border-border bg-surface-50">
                <td colSpan={2} className="px-1 py-1.5 text-[11.5px] text-slate-600">
                  <button
                    type="button"
                    onClick={() => setShowAllBlankItems((prev) => !prev)}
                    className="inline-flex items-center gap-1 font-medium text-primary-700 hover:underline"
                  >
                    {showAllBlankItems ? (
                      <>
                        收起 {blankItems.length} 个空白子科目（合计 0.00）
                        <ChevronUp className="h-3 w-3" aria-hidden="true" />
                      </>
                    ) : (
                      <>
                        另有 {blankItems.length} 个子科目在原件为空白（按 0.00 计入），点击展开逐项查看
                        <ChevronDown className="h-3 w-3" aria-hidden="true" />
                      </>
                    )}
                  </button>
                </td>
              </tr>
            ) : null}
          </tbody>
          <tfoot>
            <tr className="border-t-2 border-slate-300 bg-slate-50">
              <td className="px-1 py-2">
                <span className="font-medium text-slate-700">{isHierarchicalSubject ? "下级明细相加" : "分项相加"}</span>
                <span className="ml-1.5 text-[10px] text-slate-500">上方{group.items.length}项之和</span>
              </td>
              <td className="bg-primary-50 px-1.5 py-2 text-right font-medium tabular-nums text-slate-800">
                {group.itemsSum !== null ? formatExpenditureAmount(group.itemsSum) : "—"}
              </td>
            </tr>
            <tr
              className="border-t border-border bg-slate-50 font-medium"
              data-testid={`gbc-review-calc-row-${group.total.key}`}
            >
              <td className="px-1 py-2">
                <span>{isHierarchicalSubject ? "原表上级所填" : "原表所填合计"}</span>
                {group.total.page > 0 ? (
                  <button
                    type="button"
                    onClick={() => onSelect?.(group.total.key)}
                    title={`定位到第 ${group.total.page} 页该格`}
                    className="hover:opacity-80"
                  >
                    <PageChip page={group.total.page} isCrossPage={totalCrossPage} />
                  </button>
                ) : null}
                <span className="ml-1.5 text-[10px] font-normal text-slate-500">{parentHeading}</span>
              </td>
              <td
                className={`px-1.5 py-2 text-right tabular-nums ${
                  selectedKey === group.total.key ? "bg-primary-100" : "bg-primary-50"
                }`}
              >
                <button
                  type="button"
                  onClick={() => onSelect?.(group.total.key)}
                  className="text-primary-700 hover:underline"
                  aria-label={`定位${parentHeading}，第 ${group.total.page} 页`}
                >
                  {formatExpenditureAmount(group.total.valueText)}
                  {group.total.blankAsZero ? <span className="ml-1 text-[0.85em] font-normal text-slate-500">（空白）</span> : null}
                </button>
              </td>
            </tr>
            <tr className="border-t border-slate-300 bg-surface-100">
              <td className="px-1 py-2">
                <span className="font-semibold text-slate-800">{isHierarchicalSubject ? "上下级核对" : "合计核对"}</span>
                <span className="ml-1.5 text-[10px] text-slate-500">原表所填 − 明细相加</span>
              </td>
              <td
                className={`px-1.5 py-2 text-right tabular-nums ${
                  group.verdictStatus === "mismatch" ? "bg-danger-50" : "bg-primary-50"
                }`}
              >
                <VerdictBadge status={group.verdictStatus} text={group.verdictText} />
              </td>
            </tr>
          </tfoot>
        </table>
      </div>
    </details>
  );
}

/**
 * 横向多行勾稽并排复算表（如 V33-233 多行勾稽不平：决算金额 = 基本支出 + 项目支出）。
 */
export function HorizontalReconciliationTable({
  problem,
  groups,
  selectedKey,
  onSelect,
  defaultOpen = true,
  attachTestId = true,
}: {
  problem: Problem;
  groups: CalculationGroup[];
  selectedKey?: string | null;
  onSelect?: (refKey: string) => void;
  defaultOpen?: boolean;
  attachTestId?: boolean;
}) {
  const view = buildHorizontalReconciliationView(groups);
  const pageHint = view.distinctPages.length > 1 ? `（第 ${view.distinctPages.join("、")} 页）` : "";
  const formulaRight = view.measureColumns.map((col) => `「${col.label}」`).join(" + ");

  return (
    <details
      open={defaultOpen}
      className="gbc-fold mb-3 border-y border-border"
      data-testid={attachTestId ? `gbc-review-calc-${problem.id}` : undefined}
    >
      <summary className="cursor-pointer py-2.5 text-[0.85em] font-medium text-primary-700">
        <span className="mr-1.5 inline-block rounded bg-info-100 px-1.5 py-0.5 text-[11px] font-semibold text-info-800">
          ↔ 横向逐行核对
        </span>
        同一行内左右加总核对 · {view.rows.length}行不平{pageHint}
      </summary>
      <p className="mb-2 text-[0.82em] text-slate-600">
        {view.tableName ? <span className="font-medium text-slate-700">{view.tableName} · </span> : null}
        核对方向：<strong className="font-semibold text-slate-800">同行内横向相加</strong>（非上下列相加）。原表每一行第 1 列「
        <strong className="font-semibold text-danger-700">{view.totalColumnLabel}</strong>」须等于同排右侧 {formulaRight}{" "}
        之和（空白格按 0 计；点击任意数字可在左侧定位原格）：
      </p>
      <div className="overflow-x-auto pb-2">
        <table className="w-full border-collapse text-[0.8em]" aria-label="行内横向并排复算，金额单位万元">
          <thead>
            <tr className="text-slate-500">
              <th scope="col" className="px-1 py-2 text-left font-normal">科目</th>
              <th scope="col" className="px-1.5 py-2 text-right font-semibold text-danger-700">
                原表「{view.totalColumnLabel}」列
              </th>
              <th scope="col" className="px-0.5 py-2 text-center font-normal" aria-label="核对关系" />
              {view.measureColumns.map((col, idx) => (
                <Fragment key={col.key}>
                  {idx > 0 ? <th scope="col" className="px-0.5 py-2 text-center font-normal" aria-hidden="true">+</th> : null}
                  <th scope="col" className="px-1 py-2 text-right font-normal text-info-800">
                    {col.label}（万元）
                  </th>
                </Fragment>
              ))}
              <th scope="col" className="px-1.5 py-2 text-right font-medium text-slate-700">= 分项横向相加</th>
              <th scope="col" className="px-1 py-2 text-right font-normal">横向核对结论</th>
            </tr>
          </thead>
          <tbody>
            {view.rows.map((row) => {
              const isCrossPage = view.firstPage !== undefined && row.page > 0 && row.page !== view.firstPage;
              return (
                <tr key={row.groupKey} className="border-t border-border">
                  <td className="px-1 py-2 align-top">
                    <span className="font-medium text-slate-800">{row.subjectLabel}</span>
                    <PageChip page={row.page} isCrossPage={isCrossPage} />
                  </td>
                  <td
                    className={`px-1.5 py-2 text-right align-top font-semibold tabular-nums ${
                      selectedKey === row.totalCell.key ? "bg-danger-100" : "bg-danger-50/40"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => onSelect?.(row.totalCell.key)}
                      className="text-danger-700 hover:underline"
                      data-testid={`gbc-review-calc-row-${row.totalCell.key}`}
                    >
                      {row.totalCell.formattedValue}
                      {row.totalCell.blankAsZero ? <span className="ml-0.5 text-[0.85em] font-normal text-slate-500">（空白）</span> : null}
                    </button>
                  </td>
                  <td className="px-0.5 py-2 text-center align-top font-bold">
                    {row.verdictStatus === "mismatch" ? (
                      <span className="text-danger-700">≠</span>
                    ) : (
                      <span className="text-slate-400">=</span>
                    )}
                  </td>
                  {row.cells.map((cell, idx) => (
                    <Fragment key={view.measureColumns[idx].key}>
                      {idx > 0 ? <td className="px-0.5 py-2 text-center align-top text-slate-400">+</td> : null}
                      <td
                        className={`px-1 py-2 text-right align-top tabular-nums ${
                          cell && selectedKey === cell.key ? "bg-info-100" : ""
                        }`}
                      >
                        {cell ? (
                          <button
                            type="button"
                            onClick={() => onSelect?.(cell.key)}
                            className="text-info-700 hover:underline"
                            data-testid={`gbc-review-calc-row-${cell.key}`}
                          >
                            {cell.formattedValue}
                            {cell.blankAsZero ? <span className="ml-0.5 text-[0.85em] text-slate-500">（空白）</span> : null}
                          </button>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </Fragment>
                  ))}
                  <td className="px-1.5 py-2 text-right align-top font-medium tabular-nums text-slate-800">
                    <span className="mr-0.5 text-slate-400">=</span>
                    {row.itemsSumFormatted}
                  </td>
                  <td
                    className={`px-1 py-2 text-right align-top tabular-nums ${
                      row.verdictStatus === "mismatch" ? "bg-danger-50/40" : ""
                    }`}
                  >
                    <VerdictBadge
                      status={row.verdictStatus}
                      text={
                        row.verdictStatus === "mismatch"
                          ? row.verdictText.replace(/^相差/, "横向差")
                          : row.verdictText
                      }
                    />
                    {row.missingHint ? (
                      <div className="mt-0.5 text-[10.5px] text-slate-500">{row.missingHint}</div>
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </details>
  );
}

/**
 * 非单元格加总类问题（同比复算、表文金额/占比对照、说明总分对照、科目名称对照、文字规范）的对账表。
 */
export function StructuredBreakdownPanel({
  problem,
  onSelect,
  onSelectPage,
}: {
  problem: Problem;
  onSelect?: (refKey: string) => void;
  onSelectPage?: (page: number) => void;
}) {
  const breakdown = buildStructuredIssueBreakdown(problem);
  if (!breakdown) return null;
  if (breakdown.kind === "column_shift") {
    const firstPage = breakdown.rows[0]?.page;
    const firstRefKey = breakdown.rows[0]?.refKey;
    return (
      <details open className="gbc-fold mb-3 border-y border-border" data-testid={`gbc-review-breakdown-${problem.id}`}>
        <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-2 py-2.5 text-[0.85em] font-medium text-primary-700">
          <span>
            <span className="mr-1.5 inline-block rounded bg-danger-50 px-1.5 py-0.5 text-[11px] font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
              ⇄ 整行错列对照
            </span>
            {breakdown.summaryTitle}
          </span>
          {firstPage ? (
            firstRefKey && onSelect ? (
              <button
                type="button"
                onClick={(e) => {
                  e.preventDefault();
                  onSelect(firstRefKey);
                }}
                className="rounded border border-primary-200 bg-primary-50 px-1.5 py-0.5 text-[11px] font-medium text-primary-700 hover:bg-primary-100"
              >
                定位第 {firstPage} 页 ↖
              </button>
            ) : (
              <span className="text-[11px] text-slate-500">第 {firstPage} 页</span>
            )
          ) : null}
        </summary>
        <div className="overflow-x-auto pb-2">
          <table className="w-full border-collapse text-[0.8em]" aria-label="表格明细行错列移位对照">
            <thead>
              <tr className="text-slate-500">
                {breakdown.headers.map((head, idx) => (
                  <th
                    key={head}
                    scope="col"
                    className={`px-1.5 py-2 font-normal ${idx === 1 ? "text-right" : idx === 3 ? "text-center" : "text-left"}`}
                  >
                    {head}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {breakdown.rows.map((row, idx) => (
                <tr key={`${row.label}-${idx}`} className="border-t border-border">
                  <td className={`break-words px-1.5 py-2 align-top ${row.tone === "danger" ? "font-medium text-slate-900" : "text-slate-500"}`}>
                    {row.label}
                  </td>
                  <td className={`whitespace-nowrap px-1.5 py-2 text-right align-top tabular-nums ${row.tone === "danger" ? "font-semibold text-danger-700" : "text-slate-400"}`}>
                    {row.value}
                  </td>
                  <td className={`break-words px-1.5 py-2 align-top ${row.tone === "danger" ? "font-semibold text-primary-700" : "text-slate-500"}`}>
                    <span className="mr-1 text-slate-400">= 合计行</span>
                    {row.rightValue}
                  </td>
                  <td className="whitespace-nowrap px-1.5 py-2 text-center align-top">
                    <span
                      className={`inline-block rounded px-1.5 py-0.5 text-[11px] font-medium ${
                        row.tone === "danger"
                          ? "bg-danger-50 text-danger-700"
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {row.badgeText ?? "错移 1 列"}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
            {breakdown.footer ? (
              <tfoot>
                <tr className="border-t-2 border-slate-300 bg-surface-100">
                  <td className="px-1.5 py-2 font-semibold text-slate-800">{breakdown.footer.label}</td>
                  <td colSpan={3} className="bg-danger-50 px-1.5 py-2 text-right">
                    <span className="inline-block max-w-full whitespace-normal break-words rounded bg-danger-50 px-1.5 py-0.5 text-left font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
                      {breakdown.footer.verdictText}
                    </span>
                  </td>
                </tr>
              </tfoot>
            ) : null}
          </table>
        </div>
        {breakdown.footnote ? <p className="pb-2 text-[11.5px] text-slate-600">{breakdown.footnote}</p> : null}
      </details>
    );
  }
  const isDualMetric = breakdown.rows.some((r) => r.rightValue !== undefined);

  return (
    <details open className="gbc-fold mb-3 border-y border-border" data-testid={`gbc-review-breakdown-${problem.id}`}>
      <summary className="cursor-pointer py-2.5 text-[0.85em] font-medium text-primary-700">
        {breakdown.summaryTitle}
      </summary>
      <div className="overflow-x-auto pb-2">
        <table className="w-full border-collapse text-[0.8em]">
          <thead>
            <tr className="text-slate-500">
              {breakdown.headers.map((head, idx) => (
                <th
                  key={head}
                  scope="col"
                  className={`px-1.5 py-2 font-normal ${idx === 0 ? "text-left" : "text-right"}`}
                >
                  {head}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {breakdown.rows.map((row, idx) => (
              <tr key={`${row.label}-${idx}`} className="border-t border-border">
                <td className="break-words px-1.5 py-2 align-top">
                  <span className="text-slate-800">{row.label}</span>
                  {row.subLabel ? <span className="ml-1.5 text-[11px] text-slate-500">{row.subLabel}</span> : null}
                </td>
                <td
                  className={`break-words px-1.5 py-2 text-right align-top tabular-nums ${
                    row.tone === "expected"
                      ? "font-semibold text-primary-700"
                      : row.tone === "actual" || row.tone === "danger"
                        ? "font-semibold text-danger-700"
                        : "text-slate-800"
                  }`}
                >
                  {row.value}
                </td>
                {isDualMetric ? (
                  <td className="break-words px-1.5 py-2 text-right align-top tabular-nums text-slate-800">
                    {row.rightValue ?? "—"}
                  </td>
                ) : (
                  <td className="px-1.5 py-2 text-right align-top">
                    {(() => {
                      const displayPage = row.pageLabel ?? (row.page ? `P${row.page}` : null);
                      if (!displayPage) return <span className="text-slate-400">—</span>;
                      if (row.refKey && onSelect) {
                        return (
                          <button
                            type="button"
                            onClick={() => onSelect(row.refKey!)}
                            className="whitespace-nowrap text-primary-700 hover:underline"
                          >
                            {displayPage} ↖
                          </button>
                        );
                      }
                      if (row.page && onSelectPage) {
                        return (
                          <button
                            type="button"
                            onClick={() => onSelectPage(row.page!)}
                            className="whitespace-nowrap text-primary-700 hover:underline"
                          >
                            {displayPage} ↖
                          </button>
                        );
                      }
                      return <span className="whitespace-nowrap text-slate-500">{displayPage}</span>;
                    })()}
                  </td>
                )}
              </tr>
            ))}
          </tbody>
          {breakdown.footer ? (
            <tfoot>
              <tr className="border-t-2 border-slate-300 bg-surface-100">
                <td className="px-1.5 py-2">
                  <span className="font-semibold text-slate-800">{breakdown.footer.label}</span>
                  {breakdown.footer.subLabel ? (
                    <span className="ml-1.5 text-[10px] text-slate-500">{breakdown.footer.subLabel}</span>
                  ) : null}
                </td>
                {isDualMetric ? (
                  <>
                    <td className="bg-danger-50 px-1.5 py-2 text-right tabular-nums">
                      <span className="inline-block max-w-full whitespace-normal break-words rounded bg-danger-50 px-1.5 py-0.5 font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
                        {breakdown.footer.verdictText}
                      </span>
                    </td>
                    <td className="bg-danger-50 px-1.5 py-2 text-right tabular-nums">
                      {breakdown.footer.rightVerdictText ? (
                        <span className="inline-block max-w-full whitespace-normal break-words rounded bg-danger-50 px-1.5 py-0.5 font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
                          {breakdown.footer.rightVerdictText}
                        </span>
                      ) : (
                        "—"
                      )}
                    </td>
                  </>
                ) : (
                  <td
                    colSpan={2}
                    className={`px-1.5 py-2 text-right ${breakdown.footer.tone === "danger" ? "bg-danger-50" : "bg-warning-50"}`}
                  >
                    <span
                      className={`inline-block max-w-full whitespace-normal break-words rounded px-1.5 py-0.5 text-left font-semibold ring-1 ring-inset ${
                        breakdown.footer.tone === "danger"
                          ? "bg-danger-50 text-danger-700 ring-danger-200"
                          : "bg-warning-50 text-warning-800 ring-warning-200"
                      }`}
                    >
                      {breakdown.footer.verdictText}
                    </span>
                  </td>
                )}
              </tr>
            </tfoot>
          ) : null}
        </table>
      </div>
      {breakdown.narrativeSumGroups?.length ? (
        <details
          className="mb-2 rounded-md border border-border bg-surface-50"
          data-testid={`gbc-review-narrative-items-${problem.id}`}
        >
          <summary className="cursor-pointer px-2.5 py-1.5 text-[11.5px] font-medium text-primary-700">
            {breakdown.narrativeSumGroups.length === 1
              ? `查看参与相加的 ${breakdown.narrativeSumGroups[0].items.length} 项正文明细${
                  breakdown.narrativeSumGroups[0].pageRangeLabel
                    ? `（${breakdown.narrativeSumGroups[0].pageRangeLabel}，点击页码定位原文）`
                    : ""
                }`
              : `查看参与相加的逐项正文明细（${breakdown.narrativeSumGroups
                  .map((g) => `${g.label} ${g.items.length} 项${g.pageRangeLabel ? ` · ${g.pageRangeLabel}` : ""}`)
                  .join(" / ")}）`}
          </summary>
          <div className="space-y-2 border-t border-border px-2.5 py-2">
            {breakdown.narrativeSumGroups.map((group, gIdx) => (
              <div key={`${group.label}-${gIdx}`}>
                {breakdown.narrativeSumGroups!.length > 1 ? (
                  <div className="mb-1 text-[11px] font-semibold text-slate-700">
                    {group.label}（{group.items.length}项{group.pageRangeLabel ? ` · ${group.pageRangeLabel}` : ""}）
                  </div>
                ) : null}
                <div className="max-h-72 overflow-y-auto">
                  <table className="w-full border-collapse text-[11.5px]">
                    <thead>
                      <tr className="text-slate-500">
                        <th scope="col" className="w-8 px-1 py-1 text-left font-normal">#</th>
                        <th scope="col" className="px-1 py-1 text-left font-normal">科目 / 原文片段</th>
                        <th scope="col" className="px-1 py-1 text-right font-normal">金额（万元）</th>
                        <th scope="col" className="w-14 px-1 py-1 text-right font-normal">页</th>
                      </tr>
                    </thead>
                    <tbody>
                      {group.items.map((item) => (
                        <tr key={`${group.label}-${item.index}`} className="border-t border-border">
                          <td className="px-1 py-1 align-top tabular-nums text-slate-400">{item.index}</td>
                          <td className="break-words px-1 py-1 align-top text-slate-800">
                            <div>{item.label}</div>
                            {item.span ? (
                              <div className="text-[10.5px] text-slate-500">{item.span}</div>
                            ) : null}
                            {item.unitNote ? (
                              <div className="text-[10.5px] text-warning-700">{item.unitNote}</div>
                            ) : null}
                          </td>
                          <td className="whitespace-nowrap px-1 py-1 text-right align-top tabular-nums text-slate-800">
                            {item.amountText}
                          </td>
                          <td className="whitespace-nowrap px-1 py-1 text-right align-top">
                            {item.page ? (
                              onSelectPage ? (
                                <button
                                  type="button"
                                  onClick={() => onSelectPage(item.page!)}
                                  className="text-primary-700 hover:underline"
                                >
                                  P{item.page} ↖
                                </button>
                              ) : (
                                <span className="text-slate-500">P{item.page}</span>
                              )
                            ) : (
                              <span className="text-slate-400">—</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ))}
          </div>
        </details>
      ) : null}
      {breakdown.footnote ? <p className="pb-2 text-[11.5px] text-slate-500">{breakdown.footnote}</p> : null}
    </details>
  );
}
