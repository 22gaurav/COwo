"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import { parseUsd, usd } from "@/lib/format";
import type { Burn } from "@/lib/types";
import { Button, Dialog, Field, inputClass, Meter, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { KeyManager } from "./KeyManager";
import { MODE_TITLE, ModePicker } from "./ModePicker";

export function BillingDialog({ onClose }: { onClose: () => void }) {
  const { api, billing, detail, keys, isAdmin, canEdit, refresh } = useWs();
  const id = detail.workspace.id;
  const mode = billing.billing_mode;
  const { busy, error, run } = useAction();
  const change = (body: Parameters<typeof api.patchBilling>[1]) => run(async () => { await api.patchBilling(id, body); await refresh(); });

  return (
    <Dialog title="Usage and billing" onClose={onClose} wide>
      <div className="space-y-8">
        <Pool />
        <section className="space-y-3">
          <h3 className="font-semibold">How your team pays for AI</h3>
          {isAdmin ? <ModePicker value={mode} disabled={busy} onChange={(m) => void change({ billing_mode: m })} /> : <p>{MODE_TITLE[mode]}</p>}
          {isAdmin && mode === "workspace_subscription" && (
            <div className="space-y-2">
              <Toggle checked={billing.fallback_to_byok} disabled={busy} onChange={(v) => void change({ fallback_to_byok: v })} label="When the pool or a limit runs out, use the member's or the workspace's own key" />
              <Toggle checked={billing.allow_downgrade_on_low_credits} disabled={busy} onChange={(v) => void change({ allow_downgrade_on_low_credits: v })} label="When the pool runs low, answer with a cheaper model" />
            </div>
          )}
          {error && <Notice tone="danger">{error}</Notice>}
        </section>
        {(mode === "workspace_byok" || billing.fallback_to_byok) && (
          <section className="space-y-3">
            <h3 className="font-semibold">Workspace key</h3>
            <KeyManager api={api} workspaceId={id} scope="workspace" keys={keys} canChange={isAdmin} onChanged={refresh} />
          </section>
        )}
        {(mode === "user_byok" || billing.fallback_to_byok) && canEdit && (
          <section className="space-y-3">
            <h3 className="font-semibold">Your own key</h3>
            <KeyManager api={api} workspaceId={id} scope="user" keys={keys} canChange onChanged={refresh} />
          </section>
        )}
        <Breakdown />
        {isAdmin && mode === "workspace_subscription" && <Credits />}
      </div>
    </Dialog>
  );
}

function Pool() {
  const { billing } = useWs();
  if (billing.billing_mode !== "workspace_subscription") {
    const estimated = billing.by_member.reduce((sum, m) => sum + m.byok_estimated_micro_usd, 0);
    return (
      <section>
        <p className="text-sm text-muted">Estimated spend on your own keys this period</p>
        <p className="text-3xl font-semibold">{usd(estimated)}</p>
        <p className="text-sm text-muted">Your AI provider&apos;s console has the exact bill.</p>
      </section>
    );
  }
  const committed = billing.used_micro_usd + billing.reserved_micro_usd;
  return (
    <section className="space-y-2">
      <p className="text-sm text-muted">Left in the team pool</p>
      <p className="text-3xl font-semibold">{usd(billing.remaining_micro_usd)}</p>
      <Meter label="Team pool used" value={committed} max={billing.pool_micro_usd} />
      <p className="text-sm text-muted">
        {usd(billing.used_micro_usd)} of {usd(billing.pool_micro_usd)} used
        {billing.reserved_micro_usd > 0 && `, ${usd(billing.reserved_micro_usd)} held for replies in progress`}.
        {" "}Resets {new Date(billing.period_end).toLocaleDateString(undefined, { dateStyle: "medium" })}.
      </p>
    </section>
  );
}

function Breakdown() {
  const { api, billing, detail, isAdmin, refresh } = useWs();
  const pooled = billing.billing_mode === "workspace_subscription";
  const people = billing.by_member.map((m) => ({ ...m, id: m.user_id, name: m.display_name }));
  const threads = billing.by_branch.map((b) => ({ ...b, id: b.branch_id, name: b.title ?? "Private branches" }));
  return (
    <>
      <UsageTable title="By teammate" rows={people} pooled={pooled} onCap={isAdmin ? async (id, cap) => { await api.patchMember(detail.workspace.id, id, { member_monthly_cap_micro_usd: cap }); await refresh(); } : undefined} />
      <UsageTable title="By branch" rows={threads} pooled={pooled} onCap={isAdmin ? async (id, cap) => { await api.patchBranch(id, { branch_cap_micro_usd: cap }); await refresh(); } : undefined} canCap={(row) => billing.by_branch.find((b) => b.branch_id === row.id)?.title != null} />
    </>
  );
}

type Row = Burn & { id: string; name: string };

function UsageTable({ title, rows, pooled, onCap, canCap = () => true }: {
  title: string; rows: Row[]; pooled: boolean; onCap?: (id: string, cap: number | null) => Promise<void>; canCap?: (row: Row) => boolean;
}) {
  const spent = (r: Row) => r.used_micro_usd + r.byok_estimated_micro_usd;
  const sorted = [...rows].sort((a, b) => spent(b) - spent(a) || a.name.localeCompare(b.name));
  return (
    <section>
      <h3 className="mb-2 font-semibold">{title}</h3>
      <div className="overflow-x-auto">
        <table className="w-full min-w-md text-left">
          <thead className="text-sm text-muted">
            <tr className="border-b border-line">
              <th className="py-1.5 pr-3 font-medium">{title === "By teammate" ? "Name" : "Branch"}</th>
              <th className="py-1.5 pr-3 text-right font-medium">Pool</th>
              <th className="py-1.5 pr-3 text-right font-medium">Own keys (est.)</th>
              {pooled && <th className="w-52 py-1.5 font-medium">Monthly limit</th>}
            </tr>
          </thead>
          <tbody>
            {sorted.map((row) => (
              <tr key={row.id} className="border-b border-line align-top">
                <td className="max-w-48 truncate py-2 pr-3">{row.name}</td>
                <td className="py-2 pr-3 text-right tabular-nums">{usd(row.used_micro_usd)}</td>
                <td className="py-2 pr-3 text-right tabular-nums">{usd(row.byok_estimated_micro_usd)}</td>
                {pooled && (
                  <td className="py-1.5">
                    {onCap && canCap(row) ? <CapInput key={row.cap_micro_usd} name={row.name} cap={row.cap_micro_usd} onSave={(cap) => onCap(row.id, cap)} />
                      : <span className="text-muted">{row.cap_micro_usd === null ? "No limit" : usd(row.cap_micro_usd)}</span>}
                    {row.cap_micro_usd !== null && <div className="mt-1.5"><Meter label={`${row.name}: limit used`} value={row.used_micro_usd + row.reserved_micro_usd} max={row.cap_micro_usd} /></div>}
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!sorted.length && <p className="mt-2 text-sm text-muted">No usage yet.</p>}
    </section>
  );
}

function CapInput({ name, cap, onSave }: { name: string; cap: number | null; onSave: (cap: number | null) => Promise<void> }) {
  const initial = cap === null ? "" : String(cap / 1_000_000);
  const [text, setText] = useState(initial);
  const { busy, error, run } = useAction();
  const parsed = parseUsd(text);
  return (
    <form onSubmit={(e) => { e.preventDefault(); if (parsed !== undefined) void run(() => onSave(parsed)); }}>
      <div className="flex items-center gap-1.5">
        <span className="text-muted">$</span>
        <input aria-label={`Monthly limit for ${name} in dollars`} inputMode="decimal" placeholder="No limit" value={text} onChange={(e) => setText(e.target.value)} className={`${inputClass} py-0.5`} />
        {text !== initial && <Button small type="submit" variant="primary" disabled={busy || parsed === undefined}>Save</Button>}
      </div>
      {parsed === undefined && <p className="text-sm text-danger">Enter an amount such as 2.50</p>}
      {error && <p className="text-sm text-danger">{error}</p>}
    </form>
  );
}

function Credits() {
  const { api, detail, refresh, notify } = useWs();
  const [amount, setAmount] = useState("5");
  const [secret, setSecret] = useState("");
  const { busy, error, run } = useAction();
  const micro = parseUsd(amount);
  const grant = (mode: "topup" | "reset") =>
    run(async () => {
      await api.grant(detail.workspace.id, secret, micro!, mode);
      await refresh();
      notify(mode === "topup" ? `Added ${usd(micro!)} to the pool` : `Started a new period with ${usd(micro!)}`);
    });
  return (
    <details className="rounded-xl border border-line p-3">
      <summary className="font-semibold">Add test credits</summary>
      <form className="mt-3 space-y-3" onSubmit={(e) => { e.preventDefault(); void grant("topup"); }}>
        <p className="text-sm text-muted">Payments are not connected yet, so credits are granted with the server&apos;s ADMIN_API_SECRET. It is not saved in this browser.</p>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Amount in dollars"><input inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} className={inputClass} /></Field>
          <Field label="Admin secret"><input type="password" autoComplete="off" value={secret} onChange={(e) => setSecret(e.target.value)} className={inputClass} /></Field>
        </div>
        {error && <Notice tone="danger">{error}</Notice>}
        <div className="flex flex-wrap gap-2">
          <Button variant="primary" type="submit" disabled={busy || !secret || !micro}>Add to pool</Button>
          <Button disabled={busy || !secret || !micro} onClick={() => void grant("reset")}>Start a new period with this amount</Button>
        </div>
      </form>
    </details>
  );
}

export function Toggle({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled?: boolean; onChange: (value: boolean) => void }) {
  return (
    <label className="flex gap-2">
      <input type="checkbox" className="mt-1.5 accent-accent" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      <span>{label}</span>
    </label>
  );
}
