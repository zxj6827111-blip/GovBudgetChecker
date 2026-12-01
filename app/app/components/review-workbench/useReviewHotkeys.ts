"use client";

import { useEffect, useRef } from "react";

export interface ReviewHotkeysHandlers {
  enabled: boolean;
  modalOpen: boolean;
  onCloseModal: () => void;
  onNextIssue: () => void;
  onPrevIssue: () => void;
  onConfirm: () => void;
  onIgnore: () => void;
  onNote: () => void;
  onUndo: () => void;
  onNextDocument?: () => void;
  onPrevDocument?: () => void;
  onToggleHelp: () => void;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

/**
 * 审核工作台键盘快捷键（对齐 Plan A Demo §4.7）。
 * 输入框/弹窗激活时不触发单键操作，Esc 关闭当前弹窗。
 */
export function useReviewHotkeys(handlers: ReviewHotkeysHandlers): void {
  const latestRef = useRef(handlers);
  latestRef.current = handlers;

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      const current = latestRef.current;
      if (!current.enabled) return;
      if (event.key === "Escape") {
        if (current.modalOpen) {
          event.preventDefault();
          current.onCloseModal();
        }
        return;
      }
      if (current.modalOpen) return;
      if (isEditableTarget(event.target)) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;

      if (event.shiftKey) {
        if (event.key === "ArrowRight" && current.onNextDocument) {
          event.preventDefault();
          current.onNextDocument();
          return;
        }
        if (event.key === "ArrowLeft" && current.onPrevDocument) {
          event.preventDefault();
          current.onPrevDocument();
          return;
        }
      }

      if (event.key === "?" || (event.key === "/" && event.shiftKey)) {
        event.preventDefault();
        current.onToggleHelp();
        return;
      }

      const lower = event.key.toLowerCase();
      if (lower === "j" || event.key === "ArrowDown") {
        event.preventDefault();
        current.onNextIssue();
      } else if (lower === "k" || event.key === "ArrowUp") {
        event.preventDefault();
        current.onPrevIssue();
      } else if (lower === "c") {
        event.preventDefault();
        current.onConfirm();
      } else if (lower === "i") {
        event.preventDefault();
        current.onIgnore();
      } else if (lower === "n") {
        event.preventDefault();
        current.onNote();
      } else if (lower === "z") {
        event.preventDefault();
        current.onUndo();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);
}
