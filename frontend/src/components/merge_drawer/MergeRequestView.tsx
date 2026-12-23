"use client";

import { useCallback, useEffect, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { ApiError, errorText } from "@/lib/api";
import type { Classification, ConflictItem, MergeRequestDetail, Point } from "@/lib/types";
import { Badge, Button, inputClass, Notice, type Tone } from "../ui";
import { useWs } from "../WorkspaceContext";

export const STATUS: Record<MergeRequestDetail["status"], { label: string; tone: Tone }> = {
  analyzing: { label: "checking", tone: "info" },
  ready: { label: "ready", tone: "accent" },
  conflicted: { label: "needs a decision", tone: "danger" },
  blocked_by_drift: { label: "blocked by drift", tone: "danger" },
  merged: { label: "merged", tone: "accent" },
  rejected: { label: "closed", tone: "neutral" },
  reverted: { label: "reverted", tone: "neutral" },
};

const CONFLICT_TONE: Record<Classification, Tone> = { NO_CONFLICT: "accent", EXTENSION: "info", AMBIGUITY: "warn", CONTRADICTION: "danger" };
const SEVERITY: Classification[] = ["CONTRADICTION", "AMBIGUITY", "EXTENSION", "NO_CONFLICT"];
type Choice = "supersede" | "keep_existing";

export function MergeRequestView({ id }: { id: string }) {
  const { api, me, canEdit, selected, alerts, showDrawer, mergeRequests, branches, refresh, notify, open, nameOf } = useWs();
  const [mr, setMr] = useState<MergeRequestDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [reviewed, setReviewed] = useState(false);
  const [summary, setSummary] = useState("");
  const [confirmRevert, setConfirmRevert] = useState(false);
  const { busy, error, run } = useAction();

  const load = useCallback(() => api.mergeRequest(id).then(
    (next) => { setMr(next); setLoadError(null); },
    (problem) => setLoadError(errorText(problem)),
  ), [api, id]);

  // Workspace data is replaced on every realtime event, including a merge that makes this check stale.
  useEffect(() => { void load(); }, [load, mergeRequests, branches]);

  const act = (work: () => Promise<unknown>) =>
    run(async () => {
      try {
        await work();
      } catch (problem) {
        // Someone else merged first: is_stale turns on and offers the re-check.
        if (problem instanceof ApiError && ["STALE_TARGET_VERSION", "STALE_SOURCE_HEAD"].includes(problem.code)) return;
        throw problem;
      } finally {
        await Promise.all([load(), refresh()]);
      }
    });

  if (!mr) return loadError ? <Notice tone="danger">{loadError}</Notice> : <p className="text-muted">Loading merge request…</p>;

  const report = mr.conflict_report;
  const items = [...(report?.items ?? [])].sort((a, b) => SEVERITY.indexOf(a.classification) - SEVERITY.indexOf(b.classification));
  const contradictions = [...new Set(items.filter((i) => i.classification === "CONTRADICTION").map((i) => i.decision_id!))];
  const openForReview = mr.status === "ready" || mr.status === "conflicted" || mr.status === "blocked_by_drift";
  const drift = mr.status === "blocked_by_drift";
  const blockers = alerts.filter((a) => a.source_branch_id === mr.source_branch_id && a.severity === "blocker");
  const needsSummary = mr.mode === "squash" && !mr.squash_summary;
  const blocked = drift || contradictions.some((d) => !choices[d]) || (report?.manual_review && !reviewed) || (needsSummary && !summary.trim());
  const canClose = mr.can_approve || mr.author_id === me.id || selected.owner_id === me.id;

  const recheck = () => act(async () => { setChoices({}); setReviewed(false); await api.recheck(mr.id); });
  const approve = () => act(async () => {
    await api.approve(mr.id, {
      resolutions: contradictions.map((decision_id) => ({ decision_id, action: choices[decision_id] })),
      acknowledge_manual_review: reviewed,
      manual_summary: needsSummary ? summary.trim() : null,
    });
    notify(`“${mr.source_title}” is now on main`);
  });
  const revert = () => act(async () => {
    const { how } = await api.revert(mr.id);
    setConfirmRevert(false);
    notify(how === "pointer_restored" ? "main is back to where it was before this merge" : "main has newer messages, so a note that cancels this merge was added");
  });

  return (
    <section aria-label="Merge request" className="space-y-4">
      <header>
        <div className="flex items-center gap-2">
          <h2 className="font-semibold">Merge request</h2>
          <Badge tone={STATUS[mr.status].tone}>{STATUS[mr.status].label}</Badge>
        </div>
        <p className="text-sm text-muted">
          {nameOf(mr.author_id)} proposed {mr.mode === "squash" ? "a summary" : `${mr.selected_msg_ids.length} chosen ${mr.selected_msg_ids.length === 1 ? "message" : "messages"}`} of “{mr.source_title}”.
          {mr.reviewer_id && mr.status !== "analyzing" && ` ${nameOf(mr.reviewer_id)} ${mr.status === "rejected" ? "closed" : "approved"} it.`}
        </p>
      </header>

      {mr.status === "analyzing" && <Notice tone="info">Reading the branch and checking it against main&apos;s contracts, security rules and decisions…</Notice>}
      {openForReview && mr.is_stale && (
        <Notice tone="warn">
          <p className="mb-2">This check is out of date, because main or the branch changed after it ran.</p>
          {canEdit && <Button small disabled={busy} onClick={() => void recheck()}>Re-run Conflict Check</Button>}
        </Notice>
      )}

      {openForReview && drift && (
        <Notice tone="danger">
          <p className="font-medium">Merging is blocked until this drift is fixed or overridden:</p>
          <ul className="my-1 list-disc pl-5">{blockers.map((a) => <li key={a.id} className="break-words">{a.message}</li>)}</ul>
          <Button small onClick={() => showDrawer("drift")}>Open Drift Alerts</Button>
        </Notice>
      )}

      {mr.status !== "analyzing" && mr.proposed_contract_changes.length > 0 && (
        <div>
          <h3 className="mb-1 font-medium">Contract changes on main</h3>
          <ul className="space-y-1.5">
            {mr.proposed_contract_changes.map((c) => (
              <li key={c.contract_type + c.contract_key} className="rounded-lg border border-line px-3 py-2 text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="min-w-0 flex-1 font-mono break-all">{c.contract_key}</span>
                  <Badge tone={c.action === "remove" ? "danger" : "info"}>{{ add: "new", change: "changed", remove: "removed" }[c.action]}</Badge>
                </div>
                {c.changes.map((change) => <p key={change.text} className={`break-words ${change.breaking ? "text-danger" : "text-muted"}`}>{change.text}</p>)}
              </li>
            ))}
          </ul>
        </div>
      )}
      {mr.status !== "analyzing" && mr.squash_summary && <Summary mr={mr} onEvidence={(messageId) => open(mr.source_branch_id, messageId)} />}
      {mr.mode === "cherry_pick" && mr.status !== "analyzing" && (
        <div>
          <h3 className="mb-1 font-medium">Messages to copy</h3>
          <ul className="space-y-1 text-sm">
            {mr.delta.filter((m) => mr.selected_msg_ids.includes(m.id)).map((m) => (
              <li key={m.id}>
                <button onClick={() => open(mr.source_branch_id, m.id)} className="line-clamp-2 text-left break-words text-accent underline">{m.content}</button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {mr.status !== "analyzing" && items.length > 0 && (
        <div>
          <h3 className="mb-2 font-medium">Checked against the team&apos;s decisions</h3>
          <ul className="space-y-2">
            {items.map((item, index) => (
              <Conflict
                key={index} item={item} choice={item.decision_id ? choices[item.decision_id] : undefined}
                onChoose={openForReview && !mr.is_stale && mr.can_approve ? (c) => setChoices((old) => ({ ...old, [item.decision_id!]: c })) : undefined}
              />
            ))}
          </ul>
        </div>
      )}

      {openForReview && report?.manual_review && (
        <Notice tone="warn">
          <p className="mb-2">The automatic check did not finish{report.manual_review_reason ? `: ${report.manual_review_reason}` : ""}. Read the branch before you approve it.</p>
          <label className="flex gap-2">
            <input type="checkbox" className="mt-1 accent-warn" checked={reviewed} onChange={(e) => setReviewed(e.target.checked)} />
            I read this branch and checked it myself
          </label>
        </Notice>
      )}
      {openForReview && needsSummary && mr.can_approve && (
        <label className="block">
          <span className="mb-1 block text-sm font-medium">Summary for main</span>
          <textarea rows={5} maxLength={10_000} value={summary} onChange={(e) => setSummary(e.target.value)} className={inputClass} />
        </label>
      )}

      {(error || loadError) && <Notice tone="danger">{error ?? loadError}</Notice>}

      {openForReview && (
        <div className="space-y-2">
          {mr.can_approve
            ? <Button variant="primary" className="w-full" disabled={busy || mr.is_stale || !!blocked} onClick={() => void approve()}>Approve Merge</Button>
            : <p className="text-sm text-muted">An owner or admin can approve this.</p>}
          {mr.can_approve && contradictions.some((d) => !choices[d]) && !mr.is_stale && <p className="text-sm text-muted">Choose what to do with each contradiction first.</p>}
          <div className="flex gap-2">
            {canEdit && !mr.is_stale && <Button small disabled={busy} onClick={() => void recheck()}>Re-check</Button>}
            {canEdit && canClose && <Button small variant="danger" disabled={busy} onClick={() => void act(() => api.reject(mr.id))}>Close without merging</Button>}
          </div>
        </div>
      )}
      {mr.status === "merged" && mr.can_approve && (
        confirmRevert ? (
          <div className="space-y-2">
            <p className="text-sm">This takes the merge off main and restores the contracts and decisions it replaced. Branches already forked from it keep their history.</p>
            <div className="flex gap-2">
              <Button variant="danger" disabled={busy} onClick={() => void revert()}>Revert this merge</Button>
              <Button onClick={() => setConfirmRevert(false)}>Cancel</Button>
            </div>
          </div>
        ) : <Button variant="danger" onClick={() => setConfirmRevert(true)}>Revert</Button>
      )}
    </section>
  );
}

function Summary({ mr, onEvidence }: { mr: MergeRequestDetail; onEvidence: (messageId: string) => void }) {
  const summary = mr.squash_summary!;
  const sections: [string, Point[]][] = [
    ["Decisions", summary.decisions], ["Facts", summary.facts], ["Constraints", summary.constraints], ["Open Questions", summary.open_questions],
  ];
  const filled = sections.filter(([, points]) => points.length > 0);
  return (
    <div className="space-y-3 rounded-xl border border-line p-3">
      {filled.length === 0 && <p className="text-sm text-muted">The check found no decisions, facts or open questions in this branch.</p>}
      {filled.map(([title, points]) => (
        <div key={title}>
          <h3 className="font-medium">{title}</h3>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
            {points.map((point, index) => (
              <li key={index} className="break-words">
                {point.statement}
                {point.evidence_message_ids.map((id, n) => (
                  <button key={id} onClick={() => onEvidence(id)} className="ml-1.5 text-accent underline">
                    source{point.evidence_message_ids.length > 1 ? ` ${n + 1}` : ""}
                  </button>
                ))}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

function Conflict({ item, choice, onChoose }: { item: ConflictItem; choice?: Choice; onChoose?: (choice: Choice) => void }) {
  return (
    <li className="space-y-1.5 rounded-xl border border-line p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={CONFLICT_TONE[item.classification]}>{item.classification}</Badge>
        <span className="min-w-0 break-words text-muted">{item.topic_key}</span>
      </div>
      <p className="break-words"><span className="text-muted">New: </span>{item.proposed_statement}</p>
      {item.existing_statement && <p className="break-words"><span className="text-muted">On main: </span>{item.existing_statement}</p>}
      {item.reason && <p className="break-words text-muted">{item.reason}</p>}
      {item.classification === "CONTRADICTION" && onChoose && (
        <fieldset className="space-y-1 pt-1">
          <legend className="sr-only">Which decision stands?</legend>
          {([["supersede", "Use the new one"], ["keep_existing", "Keep what is on main"]] as const).map(([value, label]) => (
            <label key={value} className="flex items-center gap-2">
              <input type="radio" name={`c-${item.claim_index}-${item.decision_id}`} className="accent-accent" checked={choice === value} onChange={() => onChoose(value)} />
              {label}
            </label>
          ))}
        </fieldset>
      )}
    </li>
  );
}
