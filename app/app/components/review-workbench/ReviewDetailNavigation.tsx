"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import type { Route } from "next";
import { ChevronLeft, ChevronRight } from "lucide-react";

import { REVIEW_WORKLIST_INVALIDATED } from "@/lib/reviewWorklistEvents";
import { reviewWorklistNavRequest } from "@/lib/listRequests";
import {
  filterReviewList,
  loadReviewSequence,
  nextReviewItem,
  reviewDetailPath,
  reviewListFilters,
  type ReviewListItem,
} from "./reviewListAdapters";

export interface ReviewSequenceInfo {
  currentIndex: number;
  total: number;
  prevItem: ReviewListItem | null;
  nextItem: ReviewListItem | null;
}

export function resolveReviewSequence(
  items: ReviewListItem[],
  jobId: string,
  returnTo: string,
): ReviewSequenceInfo {
  const stored = loadReviewSequence();
  const byJob = new Map(items.filter((i) => i.job_id).map((i) => [i.job_id!, i]));

  if (stored && stored.jobIds.includes(jobId)) {
    const validIds = stored.jobIds.filter((id) => id === jobId || byJob.has(id));
    const idx = validIds.indexOf(jobId);
    if (idx >= 0) {
      const prevId = idx > 0 ? validIds[idx - 1] : null;
      const nextId = idx < validIds.length - 1 ? validIds[idx + 1] : null;
      return {
        currentIndex: idx,
        total: validIds.length,
        prevItem: prevId ? (byJob.get(prevId) ?? null) : null,
        nextItem: nextId ? (byJob.get(nextId) ?? null) : null,
      };
    }
  }

  if (!returnTo.startsWith("/review")) {
    return { currentIndex: -1, total: 0, prevItem: null, nextItem: null };
  }
  const url = new URL(returnTo, "http://gbc.local");
  const filtered = filterReviewList(items, reviewListFilters(url.searchParams)).filter((item) => item.job_id);
  const current = filtered.findIndex((item) => item.job_id === jobId);
  const next = nextReviewItem(items, jobId, returnTo);
  const prev = current > 0 ? filtered[current - 1] : null;
  return {
    currentIndex: current,
    total: filtered.length,
    prevItem: prev,
    nextItem: next,
  };
}

export function ReviewDetailNavigation({
  jobId,
  returnTo,
  onSequenceResolved,
}: {
  jobId: string;
  returnTo: string;
  onSequenceResolved?: (seq: ReviewSequenceInfo) => void;
}) {
  const [seq, setSeq] = useState<ReviewSequenceInfo>({ currentIndex: -1, total: 0, prevItem: null, nextItem: null });

  useEffect(() => {
    if (!returnTo.startsWith("/review")) {
      const empty: ReviewSequenceInfo = { currentIndex: -1, total: 0, prevItem: null, nextItem: null };
      setSeq(empty);
      onSequenceResolved?.(empty);
      return;
    }
    let cancelled = false;
    let version = 0;
    async function load() {
      const requestVersion = ++version;
      try {
        const data = await reviewWorklistNavRequest.load();
        if (!cancelled && requestVersion === version) {
          const resolved = resolveReviewSequence(data.items, jobId, returnTo);
          setSeq(resolved);
          onSequenceResolved?.(resolved);
        }
      } catch {
        if (!cancelled && requestVersion === version) {
          const empty: ReviewSequenceInfo = { currentIndex: -1, total: 0, prevItem: null, nextItem: null };
          setSeq(empty);
          onSequenceResolved?.(empty);
        }
      }
    }
    void load();
    const refresh = () => void load();
    window.addEventListener(REVIEW_WORKLIST_INVALIDATED, refresh);
    return () => {
      cancelled = true;
      window.removeEventListener(REVIEW_WORKLIST_INVALIDATED, refresh);
    };
  }, [jobId, returnTo, onSequenceResolved]);

  if (seq.total <= 1 && !seq.nextItem && !seq.prevItem) return null;

  return (
    <div
      className="inline-flex shrink-0 items-center gap-0.5 rounded-md bg-surface-100 p-0.5 text-xs text-slate-600"
      data-testid="gbc-review-sequence-nav"
    >
      {seq.prevItem?.job_id ? (
        <Link
          href={reviewDetailPath(seq.prevItem.job_id, returnTo) as Route}
          data-testid="gbc-review-prev"
          title={`上一份：${seq.prevItem.organization_name || seq.prevItem.filename || seq.prevItem.job_id}`}
          aria-label="上一份材料"
          className="rounded px-1.5 py-0.5 text-slate-600 hover:bg-white hover:text-slate-900"
        >
          <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>
      ) : (
        <span className="rounded px-1.5 py-0.5 text-slate-300" aria-hidden="true">
          <ChevronLeft className="h-3.5 w-3.5" />
        </span>
      )}
      <span className="whitespace-nowrap px-1.5 tabular-nums font-medium">
        连续复核 {seq.currentIndex >= 0 && seq.total > 0 ? `第 ${seq.currentIndex + 1} / ${seq.total} 份` : ""}
      </span>
      {seq.nextItem?.job_id ? (
        <Link
          href={reviewDetailPath(seq.nextItem.job_id, returnTo) as Route}
          data-testid="gbc-review-next"
          title={`下一份：${seq.nextItem.organization_name || seq.nextItem.filename || seq.nextItem.job_id}`}
          aria-label="下一份材料"
          className="rounded px-1.5 py-0.5 text-primary-700 hover:bg-white"
        >
          <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>
      ) : null}
    </div>
  );
}
