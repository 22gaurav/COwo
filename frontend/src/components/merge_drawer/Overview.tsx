"use client";

import { useEffect, useState } from "react";
import { errorText } from "@/lib/api";
import { time } from "@/lib/format";
import type { Decision, MergeRequest } from "@/lib/types";
import { Badge, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { STATUS } from "./MergeRequestView";

/** Shown beside main: what is waiting for review, and what the team has decided. */
export function Overview() {
  const { api, detail, mergeRequests, branches, open } = useWs();
  const [decisions, setDecisions] = useState<Decision[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showOld, setShowOld] = useState(false);

  useEffect(() => {
    let current = true;
    api.decisions(detail.workspace.id).then(
      (all) => { if (current) { setDecisions(all); setError(null); } },
      (problem) => { if (current) setError(errorText(problem)); },
    );
    return () => { current = false; };
  }, [api, detail]);

  const titles = new Map(branches.map((b) => [b.id, b.title]));
  const waiting = mergeRequests.filter((m) => ["analyzing", "ready", "conflicted"].includes(m.status));
  const merged = mergeRequests.filter((m) => m.status === "merged");
  const shown = decisions?.filter((d) => showOld || d.status === "active") ?? [];
  const old = decisions?.filter((d) => d.status === "superseded").length ?? 0;

  const list = (items: MergeRequest[]) => (
    <ul className="space-y-1">
      {items.map((mr) => (
        <li key={mr.id}>
          <button onClick={() => open(mr.source_branch_id)} className="flex w-full items-center gap-2 rounded-lg border border-line px-3 py-2 text-left hover:bg-sunken">
            <span className="min-w-0 flex-1 truncate">{titles.get(mr.source_branch_id) ?? "Branch"}</span>
            {mr.status === "merged" ? <span className="text-sm text-muted">{time(mr.merged_at!)}</span> : <Badge tone={STATUS[mr.status].tone}>{STATUS[mr.status].label}</Badge>}
          </button>
        </li>
      ))}
    </ul>
  );

  return (
    <div className="space-y-6 p-4">
      <section>
        <h2 className="mb-2 font-semibold">Waiting for review</h2>
        {waiting.length ? list(waiting) : <p className="text-sm text-muted">No open merge requests.</p>}
      </section>
      <section>
        <h2 className="mb-2 font-semibold">Team decisions</h2>
        {error && <Notice tone="danger">{error}</Notice>}
        {decisions && !shown.length && <p className="text-sm text-muted">Decisions appear here when a branch is merged. Later branches are checked against them.</p>}
        <ul className="space-y-2">
          {shown.map((d) => (
            <li key={d.id} className={`rounded-xl border border-line p-3 text-sm ${d.status === "superseded" ? "text-muted" : ""}`}>
              <div className="mb-1 flex flex-wrap items-center gap-2">
                <span className="min-w-0 break-words text-muted">{d.topic_key}</span>
                {d.status === "superseded" && <Badge>replaced</Badge>}
              </div>
              <p className="break-words">{d.statement}</p>
              {titles.has(d.source_branch_id) && (
                <button className="mt-1 text-accent underline" onClick={() => open(d.source_branch_id, d.source_message_id ?? undefined)}>From “{titles.get(d.source_branch_id)}”</button>
              )}
            </li>
          ))}
        </ul>
        {old > 0 && <button className="mt-2 text-sm text-muted underline" onClick={() => setShowOld(!showOld)}>{showOld ? "Hide" : "Show"} {old} replaced</button>}
      </section>
      {merged.length > 0 && <section><h2 className="mb-2 font-semibold">Merged</h2>{list(merged.slice(0, 10))}</section>}
    </div>
  );
}
