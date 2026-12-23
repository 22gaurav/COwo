"use client";

import { time } from "@/lib/format";
import type { MergeRequest } from "@/lib/types";
import { Badge } from "../ui";
import { useWs } from "../WorkspaceContext";
import { STATUS } from "./MergeRequestView";

/** Shown beside main: what is waiting for review, and what was merged. */
export function Overview() {
  const { mergeRequests, branches, open } = useWs();
  const titles = new Map(branches.map((b) => [b.id, b.title]));
  const waiting = mergeRequests.filter((m) => ["analyzing", "ready", "conflicted", "blocked_by_drift"].includes(m.status));
  const merged = mergeRequests.filter((m) => m.status === "merged");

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
      {merged.length > 0 && <section><h2 className="mb-2 font-semibold">Merged</h2>{list(merged.slice(0, 10))}</section>}
    </div>
  );
}
