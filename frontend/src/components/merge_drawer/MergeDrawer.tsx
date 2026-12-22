"use client";

import { useWs } from "../WorkspaceContext";
import { MergeRequestView } from "./MergeRequestView";
import { OpenMergeRequest } from "./OpenMergeRequest";
import { Overview } from "./Overview";

const newest = (a: { created_at: string }, b: { created_at: string }) => b.created_at.localeCompare(a.created_at);

export function MergeDrawer() {
  const { selected, mergeRequests } = useWs();
  if (selected.is_main) return <Overview />;
  const mr = mergeRequests.filter((m) => m.source_branch_id === selected.id).sort(newest)[0];
  const closed = mr?.status === "rejected" || mr?.status === "reverted";
  return (
    <div className="space-y-6 p-4">
      {mr && <MergeRequestView key={mr.id} id={mr.id} />}
      {(!mr || closed) && <OpenMergeRequest key={selected.id} />}
    </div>
  );
}
