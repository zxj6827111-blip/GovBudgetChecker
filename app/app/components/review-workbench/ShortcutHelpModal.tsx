"use client";

import { X } from "lucide-react";

const SHORTCUTS: Array<[string, string]> = [
  ["J / ↓", "下一条问题"],
  ["K / ↑", "上一条问题"],
  ["C", "确认是问题，并自动跳到下一条待判定"],
  ["I", "误报忽略（弹出理由和同类问题）"],
  ["N", "编辑补充意见 / 备注"],
  ["Z", "撤销上一步操作（含整批撤销）"],
  ["Shift + ← / →", "连续复核中的上一份 / 下一份"],
  ["?", "打开或关闭快捷键说明"],
  ["Esc", "关闭当前弹窗或菜单"],
];

export function ShortcutHelpModal({ onClose }: { onClose: () => void }) {
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4"
      data-testid="gbc-review-shortcut-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="gbc-shortcut-title"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[calc(100vh-32px)] w-full max-w-[540px] flex-col rounded-[10px] bg-white shadow-dialog">
        <header className="flex items-center border-b border-border px-4 py-3 text-[15px] font-bold text-slate-900">
          <span id="gbc-shortcut-title">快捷键说明</span>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭快捷键说明"
            className="ml-auto rounded p-1 text-slate-500 hover:bg-surface-100"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>
        <div className="grid grid-cols-[150px_1fr] gap-x-4 gap-y-2.5 overflow-y-auto px-5 py-4 text-[13px]">
          {SHORTCUTS.map(([keyLabel, desc]) => (
            <div key={keyLabel} className="contents">
              <div className="font-mono font-semibold text-primary-700">{keyLabel}</div>
              <div className="text-slate-700">{desc}</div>
            </div>
          ))}
        </div>
        <footer className="flex justify-end border-t border-border px-4 py-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-medium text-white hover:bg-primary-700"
          >
            知道了
          </button>
        </footer>
      </div>
    </div>
  );
}

export default ShortcutHelpModal;
