"use client";

import { useEffect, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { errorText } from "@/lib/api";
import type { DriftAlert } from "@/lib/types";
import { Badge, Button, DomainChip, inputClass, Notice, type Tone } from "../ui";
import { useWs } from "../WorkspaceContext";

const TONE: Record<DriftAlert["severity"], Tone> = { blocker: "danger", warning: "warn", info: "info" };
const ORDER = ["blocker", "warning", "info"];

export function DriftPanel() {
  const { api, detail, alerts, selected } = useWs();
  const [settled, setSettled] = useState<DriftAlert[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    api.settledAlerts(detail.workspace.id).then(
      (list) => { if (current) { setSettled(list); setError(null); } },
      (problem) => { if (current) setError(errorText(problem)); },
    );
    return () => { current = false; };
  }, [api, detail, alerts]);

  const touches = (a: DriftAlert) => a.source_branch_id === selected.id || a.affected_branch_ids.includes(selected.id);
  const sorted = [...alerts].sort((a, b) => ORDER.indexOf(a.severity) - ORDER.indexOf(b.severity) || b.created_at.localeCompare(a.created_at));
  const here = selected.is_main ? sorted : sorted.filter(touches);
  const elsewhere = selected.is_main ? [] : sorted.filter((a) => !touches(a));

  return (
    <div className="space-y-6 p-4">
      <section className="space-y-2" aria-live="polite">
        <h2 className="font-semibold">{selected.is_main ? "Open alerts" : "Touching this branch"}</h2>
        {here.length === 0 && <p className="text-sm text-muted">No drift. Every contract change and security rule is checked as people and agents work.</p>}
        <ul className="space-y-3">{here.map((a) => <AlertCard key={a.id} alert={a} />)}</ul>
      </section>
      {elsewhere.length > 0 && (
        <section className="space-y-2">
          <h2 className="font-semibold">Elsewhere</h2>
          <ul className="space-y-3">{elsewhere.map((a) => <AlertCard key={a.id} alert={a} />)}</ul>
        </section>
      )}
      {error && <Notice tone="danger">{error}</Notice>}
      {settled && settled.length > 0 && (
        <details>
          <summary className="font-semibold">Recently settled</summary>
          <ul className="mt-2 space-y-3">{settled.map((a) => <AlertCard key={a.id} alert={a} />)}</ul>
        </details>
      )}
    </div>
  );
}

const show = (value: unknown) =>
  value === undefined || value === null ? "nothing" : typeof value === "string" ? value : Array.isArray(value) ? value.join(", ") : JSON.stringify(value);

function AlertCard({ alert }: { alert: DriftAlert }) {
  const { api, branches, selected, detail, me, isAdmin, canEdit, open, refresh, nameOf } = useWs();
  const [overriding, setOverriding] = useState(false);
  const [reason, setReason] = useState("");
  const { busy, error, run } = useAction();
  const act = (work: () => Promise<unknown>) => run(async () => { try { await work(); } finally { await refresh(); } });

  const onSecurity = detail.members.some((m) => m.user_id === me.id && m.domain_role === "security") && canEdit;
  const mayOverride = isAdmin || (onSecurity && !(alert.alert_type === "SECURITY_INVARIANT_VIOLATION" && alert.severity === "blocker"));
  const affected = alert.affected_branch_ids.map((id) => branches.find((b) => b.id === id)).filter((b) => b !== undefined);
  const { path, expected, proposed } = alert.diff_payload;

  return (
    <li className="space-y-2 rounded-xl border border-line p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={alert.status === "open" ? TONE[alert.severity] : "neutral"}>{alert.status === "open" ? alert.severity : alert.status}</Badge>
        <span className="min-w-0 font-mono text-xs break-all text-muted">{alert.alert_type}</span>
      </div>
      <p className="font-medium break-words">{alert.message}</p>
      {(expected !== undefined || proposed !== undefined) && (
        <dl className="overflow-hidden rounded-lg border border-line font-mono text-xs">
          {path && <div className="border-b border-line bg-sunken px-2.5 py-1 break-all text-muted">{path}</div>}
          <div className="flex gap-2 bg-danger-soft px-2.5 py-1 text-danger"><dt aria-label="Expected">-</dt><dd className="break-all">{show(expected)}</dd></div>
          <div className="flex gap-2 bg-accent-soft px-2.5 py-1 text-accent"><dt aria-label="Proposed">+</dt><dd className="break-all">{show(proposed)}</dd></div>
        </dl>
      )}
      {alert.invariant_rule_key && <p className="text-muted">Rule <span className="font-mono break-all">{alert.invariant_rule_key}</span></p>}
      <p className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-muted">
        Raised by <DomainChip id={alert.source_domain} />
        <BranchLink here={selected.id === alert.source_branch_id} title={alert.source_branch_title} onOpen={() => open(alert.source_branch_id)} />
      </p>
      {affected.length > 0 && (
        <p className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-muted">
          Affects {affected.map((b) => (
            <span key={b.id} className="inline-flex items-center gap-1.5"><DomainChip id={b.domain_role} /><BranchLink here={b.id === selected.id} title={b.title} onOpen={() => open(b.id)} /></span>
          ))}
        </p>
      )}
      {alert.status === "overridden" && <p className="break-words">{nameOf(alert.overridden_by_id)} overrode this: “{alert.override_reason}”</p>}
      {error && <Notice tone="danger">{error}</Notice>}
      {alert.status === "open" && canEdit && (overriding ? (
        <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); void act(() => api.overrideAlert(alert.id, reason.trim())); }}>
          <textarea autoFocus required aria-label="Reason for the override" rows={2} maxLength={2000} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Why is this safe? It goes in the audit log." className={inputClass} />
          <div className="flex gap-2">
            <Button small type="submit" variant="danger" disabled={busy || !reason.trim()}>Override</Button>
            <Button small onClick={() => setOverriding(false)}>Cancel</Button>
          </div>
        </form>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button small disabled={busy} title="Checks the branch again" onClick={() => void act(() => api.resolveAlert(alert.id))}>Resolve</Button>
          {mayOverride && <Button small variant="danger" onClick={() => setOverriding(true)}>Admin Override</Button>}
        </div>
      ))}
    </li>
  );
}

function BranchLink({ here, title, onOpen }: { here: boolean; title: string; onOpen: () => void }) {
  return here ? <span className="text-ink">this branch</span> : <button className="text-left break-words text-accent underline" onClick={onOpen}>{title}</button>;
}
