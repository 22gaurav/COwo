"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import { domain, pauseReason, RUN_STATUS } from "@/lib/domains";
import type { RunDetail } from "@/lib/types";
import { Avatar, Badge, Button, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { HandoffDialog } from "./HandoffDialog";
import { RUN_TONE } from "./RunCard";

/** Who drives the live run, and everything a teammate can do about it. */
export function RunBar({ run, reload, onBilling }: { run: RunDetail; reload: () => Promise<void>; onBilling: () => void }) {
  const { api, me, detail, isAdmin, canEdit, nameOf, refresh } = useWs();
  const [handing, setHanding] = useState(false);
  const { busy, error, run: act } = useAction();
  const does = (work: () => Promise<unknown>) =>
    act(async () => { try { await work(); } finally { await Promise.all([reload(), refresh()]); } });

  const iDrive = run.current_driver_id === me.id;
  const myDomain = detail.members.find((m) => m.user_id === me.id)?.domain_role;
  const offeredToMe = run.status === "awaiting_handoff" && (
    isAdmin || iDrive || run.handoff_target_user_id === me.id ||
    (run.handoff_target_user_id === null && (run.handoff_target_domain === null || run.handoff_target_domain === myDomain))
  );
  const canTake = canEdit && (offeredToMe || (run.status === "paused" && !iDrive));
  const target = run.handoff_target_user_id
    ? nameOf(run.handoff_target_user_id)
    : run.handoff_target_domain ? `the ${domain(run.handoff_target_domain).name} team` : "anyone";

  return (
    <div className="space-y-2 border-b border-line bg-panel px-4 py-2" role="region" aria-label="Live session controls">
      <div className="flex flex-wrap items-center gap-2">
        <span className="flex items-center gap-2 text-sm">
          <Avatar name={nameOf(run.current_driver_id)} />
          <span><span className="text-muted">Current driver </span><span className="font-medium">{iDrive ? "You" : nameOf(run.current_driver_id)}</span></span>
        </span>
        <Badge tone={RUN_TONE[run.status]}>{RUN_STATUS[run.status]}</Badge>
        <span className="flex-1" />
        {canEdit && <>
          {(run.status === "running" || run.status === "queued") && <Button small disabled={busy} onClick={() => void does(() => api.pauseRun(run.id))}>Pause</Button>}
          {run.status === "paused" && <Button small variant={canTake ? "plain" : "primary"} disabled={busy} onClick={() => void does(() => api.resumeRun(run.id))}>Resume</Button>}
          {canTake && <Button small variant="primary" disabled={busy} onClick={() => void does(() => api.claim(run.id, run.state_version))}>Take the Wheel</Button>}
          {run.status !== "awaiting_handoff" && <Button small disabled={busy} onClick={() => setHanding(true)}>Hand off</Button>}
          <Button small variant="quiet" disabled={busy} onClick={() => void does(() => api.cancelRun(run.id))}>End run</Button>
        </>}
      </div>
      {run.status === "paused" && (
        <p className="text-sm text-muted">
          {pauseReason(run.error_reason)}{" "}
          {run.error_reason && /POOL|CAP|BYOK/.test(run.error_reason) && <button className="text-accent underline" onClick={onBilling}>Open usage and billing</button>}
        </p>
      )}
      {run.status === "awaiting_handoff" && (
        <p className="text-sm break-words"><span className="font-medium">Offered to {target}.</span>{run.handoff_note && ` “${run.handoff_note}”`}</p>
      )}
      {run.status === "awaiting_approval" && <Gate key={run.state_version} run={run} busy={busy} does={does} />}
      {error && <Notice tone="danger">{error}</Notice>}
      {handing && <HandoffDialog run={run} onClose={() => setHanding(false)} onDone={() => Promise.all([reload(), refresh()])} />}
    </div>
  );
}

function Gate({ run, busy, does }: { run: RunDetail; busy: boolean; does: (work: () => Promise<unknown>) => Promise<boolean> }) {
  const { api, alerts, isAdmin, canEdit, showDrawer } = useWs();
  const [deciding, setDeciding] = useState<"override" | "accept_contract" | null>(null);
  const [reason, setReason] = useState("");
  const blockers = alerts.filter((a) => a.source_branch_id === run.branch_id && a.severity === "blocker");
  const unreadable = run.pending_approval_payload?.unreadable_output;
  const settle = (decision: "recheck" | "override" | "accept_contract") =>
    void does(() => api.approveStep(run.id, run.state_version, decision, reason.trim()));

  return (
    <div className="space-y-2 rounded-lg bg-danger-soft px-3 py-2 text-sm">
      {blockers.length > 0 && (
        <ul className="space-y-0.5 text-danger">{blockers.map((a) => <li key={a.id} className="break-words">{a.message}</li>)}</ul>
      )}
      {unreadable && <p className="text-danger">The agent&apos;s answer could not be checked automatically. Read it, then say why it is safe to go on.</p>}
      {!blockers.length && !unreadable && <p>The problems are gone. Let the agent go on.</p>}
      {canEdit && <p className="text-muted">Steer the agent below to fix this, or decide here.</p>}
      {canEdit && (deciding || unreadable ? (
        <form className="flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); settle(deciding ?? "recheck"); }}>
          <input autoFocus={deciding !== null} aria-label="Reason" required maxLength={2000} placeholder="Why is this safe? Your team will see it." value={reason} onChange={(e) => setReason(e.target.value)} className={`${inputClass} min-w-48 flex-1`} />
          <Button small type="submit" variant="primary" disabled={busy || !reason.trim()}>
            {deciding === "override" ? "Override and go on" : deciding === "accept_contract" ? "Change main and go on" : "Go on"}
          </Button>
          {deciding && <Button small onClick={() => setDeciding(null)}>Cancel</Button>}
        </form>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button small disabled={busy} onClick={() => settle("recheck")}>{blockers.length ? "Check again" : "Go on"}</Button>
          {blockers.length > 0 && <Button small onClick={() => showDrawer("drift")}>See the details</Button>}
          {isAdmin && blockers.length > 0 && <>
            {blockers.every((a) => ["BREAKING_API_CHANGE", "DB_SCHEMA_DRIFT"].includes(a.alert_type)) && (
              <Button small title="Makes this branch's contract the agreed one" onClick={() => setDeciding("accept_contract")}>Accept on main</Button>
            )}
            <Button small variant="danger" onClick={() => setDeciding("override")}>Override</Button>
          </>}
        </div>
      ))}
    </div>
  );
}
