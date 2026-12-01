import { getSeverityMeta } from "@/lib/issueSeverity";
import type { Problem } from "@/lib/mock";
import type { FindingMemberDecision } from "./review-workbench/reviewWorkbenchAdapters";

const DECISION_LABELS: Record<string, string> = {
  confirmed: "确认问题",
  no_issue: "判定误报",
  in_package: "已入整改包",
  pending: "撤回表态",
  needs_review: "需重新确认",
};

export function FindingSourceDetails({ problem, decisions = [] }: {
  problem: Problem;
  decisions?: FindingMemberDecision[];
}) {
  if (!problem.commonSourceDetails?.length) return null;
  const sources = problem.commonSourceDetails;
  return (
    <details className="mb-3 rounded-md border border-border bg-surface-50 p-2.5 text-xs">
      <summary className="cursor-pointer font-medium">
        查看规则与 AI 各自的证据和意见 {problem.reviewIssueNumber && <span>· {problem.reviewIssueNumber}</span>}
      </summary>
      {sources.map((source) => (
        <section key={source.id} className="mt-2 space-y-1 border-t border-border pt-2">
          <h4 className="font-medium">
            {source.source === "rule" ? "本地规则" : "AI"} · {source.ruleId} · {getSeverityMeta(source.severity).label}
          </h4>
          <p>{source.message || source.title}</p>
          {source.suggestion ? <p>原建议　{source.suggestion}</p> : null}
          {source.evidence.map((ref, index) => (
            <blockquote key={index} className="whitespace-pre-line border-l-2 border-border pl-2">
              {ref.page ? `第 ${ref.page} 页　` : ""}{ref.quote}
            </blockquote>
          ))}
        </section>
      ))}
      {decisions.length > 0 ? (
        <div className="mt-2 space-y-1 border-t border-border pt-2">
          <h4 className="font-medium">归类前的人工表态</h4>
          {decisions.map((decision) => {
            const source = sources.find((item) => item.id === decision.issue_id);
            return (
              <p key={decision.issue_id}>
                {[source?.source === "rule" ? "本地规则" : source?.source === "ai" ? "AI" : decision.issue_id,
                  DECISION_LABELS[decision.status] ?? decision.status,
                  decision.actor, decision.updated_at ? new Date(decision.updated_at).toLocaleString() : null,
                  decision.note].filter(Boolean).join(" · ")}
              </p>
            );
          })}
        </div>
      ) : null}
    </details>
  );
}
