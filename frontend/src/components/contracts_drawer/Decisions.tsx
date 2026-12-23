"use client";

import { useEffect, useState } from "react";
import { errorText } from "@/lib/api";
import type { Decision } from "@/lib/types";
import { Badge, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function Decisions() {
  const { api, detail, branches, open } = useWs();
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
  const shown = decisions?.filter((d) => showOld || d.status === "active") ?? [];
  const old = decisions?.filter((d) => d.status === "superseded").length ?? 0;

  return (
    <section>
      <h2 className="mb-2 font-semibold">Decisions</h2>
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
            {d.source_branch_id && titles.has(d.source_branch_id) && (
              <button className="mt-1 text-accent underline" onClick={() => open(d.source_branch_id!, d.source_message_id ?? undefined)}>From “{titles.get(d.source_branch_id)}”</button>
            )}
          </li>
        ))}
      </ul>
      {old > 0 && <button className="mt-2 text-sm text-muted underline" onClick={() => setShowOld(!showOld)}>{showOld ? "Hide" : "Show"} {old} replaced</button>}
    </section>
  );
}
