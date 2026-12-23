"use client";

import { useMemo, useState } from "react";
import { RUN_STATUS } from "@/lib/domains";
import type { Branch } from "@/lib/types";
import { Avatar, Badge, Button, DomainChip } from "../ui";
import { useWs } from "../WorkspaceContext";

/** Depth-first order. A branch whose parent is hidden or closed hangs under main. */
function arrange(branches: Branch[]): { branch: Branch; depth: number }[] {
  const ids = new Set(branches.map((b) => b.id));
  const main = branches.find((b) => b.is_main);
  if (!main) return [];
  const children = new Map<string, Branch[]>();
  for (const branch of branches) {
    if (branch.is_main) continue;
    const parent = branch.parent_branch_id && ids.has(branch.parent_branch_id) ? branch.parent_branch_id : main.id;
    children.set(parent, [...(children.get(parent) ?? []), branch]);
  }
  const walk = (branch: Branch, depth: number): { branch: Branch; depth: number }[] => [
    { branch, depth },
    ...(children.get(branch.id) ?? []).flatMap((child) => walk(child, depth + 1)),
  ];
  return walk(main, 0);
}

export function Sidebar() {
  const { branches, selected, startFork, canEdit } = useWs();
  const [showClosed, setShowClosed] = useState(false);
  const closed = branches.filter((b) => b.status === "merged" || b.status === "archived");
  const rows = useMemo(
    () => arrange(showClosed ? branches : branches.filter((b) => b.status === "active" || b.status === "open_pr" || b.id === selected.id)),
    [branches, showClosed, selected.id],
  );
  const main = branches.find((b) => b.is_main)!;
  return (
    <nav aria-label="Sessions and branches" className="flex h-full flex-col">
      <LiveSessions />
      <div className="flex items-center justify-between px-3 pt-3 pb-2">
        <h2 className="font-semibold">Branches</h2>
        {canEdit && <Button small onClick={() => startFork(main)}>New branch</Button>}
      </div>
      <ul className="flex-1 space-y-0.5 overflow-y-auto px-2 pb-3">
        {rows.map(({ branch, depth }) => <Row key={branch.id} branch={branch} depth={depth} />)}
        {rows.length === 1 && canEdit && (
          <li className="px-2 py-3 text-sm text-muted">
            Fork from any message to explore an idea without changing main.
          </li>
        )}
      </ul>
      {closed.length > 0 && (
        <button onClick={() => setShowClosed(!showClosed)} className="border-t border-line px-4 py-2 text-left text-sm text-muted hover:text-ink">
          {showClosed ? "Hide" : "Show"} {closed.length} merged or archived
        </button>
      )}
    </nav>
  );
}

function LiveSessions() {
  const { sessions, selected, open, nameOf, loadLoginDemo } = useWs();
  return (
    <section aria-labelledby="live-sessions" className="border-b border-line px-2 pt-3 pb-2">
      <h2 id="live-sessions" className="px-1 pb-1.5 font-semibold">Live Sessions</h2>
      {sessions.length === 0 && <p className="px-1 pb-1 text-sm text-muted">No agent is working right now.</p>}
      {loadLoginDemo && <Button small onClick={() => void loadLoginDemo()} className="mx-1 mb-1 md:hidden">Load Login Drift Demo</Button>}
      <ul className="max-h-60 space-y-0.5 overflow-y-auto">
        {sessions.map((s) => {
          const working = s.status === "running" || s.status === "queued";
          return (
            <li key={s.id}>
              <button
                onClick={() => open(s.branch_id)} aria-current={s.branch_id === selected.id ? "page" : undefined}
                className={`w-full rounded-lg px-2 py-1.5 text-left ${s.branch_id === selected.id ? "bg-accent-soft" : "hover:bg-sunken"}`}
              >
                <span className="flex items-center gap-2">
                  <span aria-hidden className={`size-2 shrink-0 rounded-full ${working ? "animate-pulse bg-accent" : s.status === "awaiting_approval" ? "bg-danger" : "bg-warn"}`} />
                  <span className="min-w-0 flex-1 truncate font-medium">{s.branch_title}</span>
                  <Avatar name={nameOf(s.current_driver_id)} />
                </span>
                <span className="mt-1 flex flex-wrap items-center gap-1 pl-4">
                  <DomainChip id={s.domain_role} />
                  {s.open_alerts > 0 && <Badge tone="danger">{s.open_alerts} drift</Badge>}
                  <span className="text-xs text-muted">{RUN_STATUS[s.status]}</span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Row({ branch, depth }: { branch: Branch; depth: number }) {
  const { selected, open, nameOf, alerts } = useWs();
  const drift = alerts.filter((a) => a.source_branch_id === branch.id || a.affected_branch_ids.includes(branch.id)).length;
  const active = branch.id === selected.id;
  const isOpen = branch.status === "active" || branch.status === "open_pr";
  return (
    <li style={{ paddingLeft: Math.min(depth, 5) * 14 }}>
      <button
        onClick={() => open(branch.id)}
        aria-current={active ? "page" : undefined}
        className={`w-full rounded-lg px-2 py-1.5 text-left ${active ? "bg-accent-soft" : "hover:bg-sunken"}`}
      >
        <span className="flex items-center gap-2">
          <span className={`min-w-0 flex-1 truncate ${branch.is_main || active ? "font-semibold" : ""} ${isOpen ? "" : "text-muted"}`}>
            {branch.title}
          </span>
          {branch.is_streaming && <span title="A reply is being written" className="size-2 shrink-0 animate-pulse rounded-full bg-accent" />}
          {branch.assigned_to_user_id && (
            <span title={`Assigned to ${nameOf(branch.assigned_to_user_id)}`}><Avatar name={nameOf(branch.assigned_to_user_id)} /></span>
          )}
        </span>
        {!branch.is_main && (
          <span className="mt-1 flex flex-wrap gap-1">
            <DomainChip id={branch.domain_role} />
            {branch.visibility === "private" && <Badge title="Only you can see this branch"><Lock /> private</Badge>}
            {isOpen && drift > 0 && <Badge tone="danger" title="Open drift alerts raised by or affecting this branch">{drift} drift</Badge>}
            {branch.status === "open_pr" && <Badge tone="info">open PR</Badge>}
            {branch.status === "merged" && <Badge tone="accent">merged</Badge>}
            {branch.status === "archived" && <Badge>archived</Badge>}
            {isOpen && branch.behind_main_by > 0 && (
              <Badge tone="warn">Stale: {branch.behind_main_by} {branch.behind_main_by === 1 ? "merge" : "merges"} behind</Badge>
            )}
          </span>
        )}
      </button>
    </li>
  );
}

function Lock() {
  return (
    <svg viewBox="0 0 16 16" aria-hidden className="mr-1 size-3 fill-current">
      <path d="M8 1a3.5 3.5 0 0 0-3.5 3.5V7H4a1 1 0 0 0-1 1v5a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V8a1 1 0 0 0-1-1h-.5V4.500A3.500 3.500 0 0 0 8 1Zm2 6H6V4.500a2 2 0 1 1 4 0V7Z" />
    </svg>
  );
}
