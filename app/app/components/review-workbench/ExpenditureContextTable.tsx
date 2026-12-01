import type { ExpenditureContext } from "../../../lib/mock";
import { buildExpenditureTableView, formatExpenditureAmount } from "./reviewReadingAdapters";

function renderRowCheckStatus(row: ExpenditureContext["rows"][number]) {
  if (row.rowStatus === "mismatch") return `差${formatExpenditureAmount(row.rowDifference)}`;
  if (row.rowStatus === "rounding_hint") return `舍入差${formatExpenditureAmount(row.rowDifference)}`;
  return "相符";
}

/** 同一原行三列并排；表尾直接对齐展示各类合计、表内总计与列内核对，空白零与相邻项目金额同时可见。 */
export function ExpenditureContextTable({ context, selectedKey, onSelect }: {
  context: ExpenditureContext; selectedKey?: string | null; onSelect?: (key: string) => void;
}) {
  const view = buildExpenditureTableView(context);
  const totalPage = view.totalRow?.cells[0]?.page;
  const totalCrossPage = view.firstPage !== undefined && totalPage !== undefined && totalPage !== view.firstPage;

  return (
    <details open className="mb-3 border-y border-border" data-testid="expenditure-column-reconciliation">
      <summary className="cursor-pointer py-2.5 text-[0.85em] font-medium text-primary-700">
        <span className="mr-1.5 inline-block rounded bg-primary-100 px-1.5 py-0.5 text-[11px] font-semibold text-primary-800">
          ↕ 纵向按列相加
        </span>
        支出三列逐类复算 · {view.classRows.length}个类科目
        {view.distinctPages.length > 1 ? `（跨第 ${view.distinctPages.join("、")} 页）` : ""}
      </summary>
      <p className="mb-2 text-[0.82em] text-slate-600">
        当前校验列：<strong className="font-semibold text-primary-700">{view.checkedLabel}</strong>
        （将下方各“类”科目纵向相加得到“各类合计”，再与原表“表内总计”比对，最末行“列内核对”直观给出每列差额）。
        {view.distinctPages.length > 1 ? `本表跨第 ${view.distinctPages.join("、")} 页，点击任意金额可在左侧定位原格。` : ""}
        {view.showRowCheckColumn && view.hiddenZeroColumns > 0 ? `其余${view.hiddenZeroColumns}列全表为空白或零，已纳入横向核对。` : null}
      </p>
      <div className="overflow-x-auto pb-2">
        <table className="w-full border-collapse text-[0.8em]" aria-label="本年支出、基本支出和项目支出并排复算，金额单位万元">
          <thead>
            <tr className="text-slate-500">
              <th className="px-1 py-2 text-left font-normal">科目</th>
              {view.columnSummaries.map((col) => (
                <th
                  key={col.indicator}
                  className={`px-1 py-2 text-right font-normal ${col.isChecked ? "bg-primary-50 font-semibold text-primary-700" : ""}`}
                >
                  {col.label}（万元）
                  {col.isChecked ? <span className="ml-1 rounded bg-primary-100 px-1 text-[10px] text-primary-700">校验列</span> : null}
                </th>
              ))}
              {view.showRowCheckColumn ? <th className="px-1 py-2 text-right font-normal">横向核对</th> : null}
            </tr>
          </thead>
          <tbody>
            {view.classRows.map((row) => {
              const rowPage = row.cells[0]?.page;
              const isCrossPage = view.firstPage !== undefined && rowPage !== undefined && rowPage !== view.firstPage;
              return (
                <tr key={row.code} className="border-t border-border">
                  <td className="px-1 py-2">
                    <span>{row.code} {row.name}</span>
                    {rowPage ? (
                      <span
                        className={`ml-1.5 inline-block rounded px-1 py-px text-[10px] tabular-nums ${
                          isCrossPage ? "bg-warning-100 font-semibold text-warning-800" : "bg-slate-100 text-slate-500"
                        }`}
                      >
                        P{rowPage}
                      </span>
                    ) : null}
                  </td>
                  {view.columnSummaries.map((col) => {
                    const cell = row.cells.find((item) => item.indicator === col.indicator);
                    if (!cell) {
                      return <td key={col.indicator} className="px-1 py-2 text-right text-slate-400">—</td>;
                    }
                    return (
                      <td
                        key={col.indicator}
                        className={`px-1 py-2 text-right tabular-nums ${
                          cell.key === selectedKey ? "bg-primary-100" : col.isChecked ? "bg-primary-50" : ""
                        }`}
                      >
                        <button
                          type="button"
                          onClick={() => onSelect?.(cell.key)}
                          className="text-primary-700 hover:underline"
                          aria-label={`定位${row.code} ${col.label} ${formatExpenditureAmount(cell.value)}万元，第${cell.page}页`}
                        >
                          {formatExpenditureAmount(cell.value)}
                          {cell.blankAsZero ? <span className="ml-1 text-[0.85em] text-slate-500">（空白）</span> : null}
                        </button>
                      </td>
                    );
                  })}
                  {view.showRowCheckColumn ? (
                    <td className={`px-1 py-2 text-right ${row.rowStatus === "mismatch" ? "font-medium text-danger-700" : "text-slate-500"}`}>
                      {renderRowCheckStatus(row)}
                    </td>
                  ) : null}
                </tr>
              );
            })}
          </tbody>
          <tfoot aria-label="各列合计核对结果">
            <tr className="border-t-2 border-slate-300 bg-slate-50">
              <td className="px-1 py-2">
                <span className="font-medium text-slate-700">各类合计</span>
                <span className="ml-1.5 text-[10px] text-slate-500">上方{view.classRows.length}类相加</span>
              </td>
              {view.columnSummaries.map((col) => (
                <td
                  key={col.indicator}
                  className={`px-1 py-2 text-right font-medium tabular-nums text-slate-800 ${col.isChecked ? "bg-primary-50" : ""}`}
                >
                  {col.computedFormatted}
                </td>
              ))}
              {view.showRowCheckColumn ? <td className="px-1 py-2 text-right text-slate-400">—</td> : null}
            </tr>
            <tr className="border-t border-border bg-slate-50 font-medium">
              <td className="px-1 py-2">
                <span>表内总计</span>
                {totalPage ? (
                  <span
                    className={`ml-1.5 inline-block rounded px-1 py-px text-[10px] font-normal tabular-nums ${
                      totalCrossPage ? "bg-warning-100 font-semibold text-warning-800" : "bg-slate-100 text-slate-500"
                    }`}
                  >
                    P{totalPage}
                  </span>
                ) : null}
                <span className="ml-1.5 text-[10px] font-normal text-slate-500">原表合计行</span>
              </td>
              {view.columnSummaries.map((col) => {
                const cell = col.totalCell;
                return (
                  <td
                    key={col.indicator}
                    className={`px-1 py-2 text-right tabular-nums ${
                      cell?.key === selectedKey ? "bg-primary-100" : col.isChecked ? "bg-primary-50" : ""
                    }`}
                  >
                    {cell ? (
                      <button
                        type="button"
                        onClick={() => onSelect?.(cell.key)}
                        className="text-primary-700 hover:underline"
                        aria-label={`定位total ${col.label} ${formatExpenditureAmount(cell.value)}万元，第${cell.page}页`}
                      >
                        {formatExpenditureAmount(cell.value)}
                      </button>
                    ) : (
                      <span>{col.actualFormatted}</span>
                    )}
                  </td>
                );
              })}
              {view.showRowCheckColumn ? (
                <td className={`px-1 py-2 text-right font-normal ${view.totalRow?.rowStatus === "mismatch" ? "text-danger-700" : "text-slate-500"}`}>
                  {view.totalRow ? renderRowCheckStatus(view.totalRow) : "—"}
                </td>
              ) : null}
            </tr>
            <tr className="border-t border-slate-300 bg-surface-100">
              <td className="px-1 py-2">
                <span className="font-semibold text-slate-800">列内核对</span>
                <span className="ml-1.5 text-[10px] text-slate-500">纵向差额</span>
              </td>
              {view.columnSummaries.map((col) => {
                const cellBg =
                  col.isChecked && col.status === "mismatch"
                    ? "bg-danger-50"
                    : col.isChecked
                      ? "bg-primary-50"
                      : "";
                return (
                  <td key={col.indicator} className={`px-1 py-2 text-right tabular-nums ${cellBg}`}>
                    {col.status === "mismatch" ? (
                      <span className="inline-block rounded bg-danger-50 px-1.5 py-0.5 font-semibold text-danger-700 ring-1 ring-inset ring-danger-200">
                        {col.verdictText}
                      </span>
                    ) : col.status === "rounding_hint" ? (
                      <span className="inline-block rounded bg-warning-50 px-1.5 py-0.5 text-warning-800">
                        {col.verdictText}
                      </span>
                    ) : (
                      <span className="font-medium text-success-700">✓ {col.verdictText}</span>
                    )}
                  </td>
                );
              })}
              {view.showRowCheckColumn ? <td className="px-1 py-2 text-right text-slate-400">—</td> : null}
            </tr>
          </tfoot>
        </table>
      </div>
    </details>
  );
}
