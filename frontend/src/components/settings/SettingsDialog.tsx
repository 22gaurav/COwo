"use client";

import { useEffect, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { DOMAINS, domain } from "@/lib/domains";
import type { DomainRole, Member } from "@/lib/types";
import { Toggle } from "../billing/BillingDialog";
import { Avatar, Button, Dialog, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function SettingsDialog({ onClose }: { onClose: () => void }) {
  const { api, detail, isAdmin, refresh, online } = useWs();
  const ws = detail.workspace;
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("editor");
  const [team, setTeam] = useState<DomainRole>("general");
  const [context, setContext] = useState(ws.shared_context);
  const invite = useAction();
  const save = useAction();
  const members = detail.members.filter((m) => m.status === "active");

  return (
    <Dialog title="Team and settings" onClose={onClose} wide>
      <div className="space-y-8">
        <section className="space-y-3">
          <h3 className="font-semibold">Members</h3>
          <ul className="divide-y divide-line rounded-xl border border-line">
            {members.map((m) => <MemberRow key={m.user_id} member={m} online={online.includes(m.user_id)} />)}
          </ul>
          {isAdmin && (
            <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => {
              e.preventDefault();
              void invite.run(async () => { await api.invite(ws.id, email.trim(), role, team); setEmail(""); await refresh(); });
            }}>
              <div className="min-w-56 flex-1"><Field label="Add someone by email"><input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} className={inputClass} /></Field></div>
              <div><Field label="Role"><RoleSelect value={role} onChange={setRole} /></Field></div>
              <div><Field label="Team"><TeamSelect value={team} onChange={setTeam} /></Field></div>
              <Button variant="primary" type="submit" disabled={invite.busy || !email.trim()}>Add</Button>
            </form>
          )}
          {isAdmin && <p className="text-sm text-muted">No email is sent. They get access when they sign in with this address.</p>}
          {invite.error && <Notice tone="danger">{invite.error}</Notice>}
        </section>
        <section className="space-y-3">
          <h3 className="font-semibold">Instructions for the AI</h3>
          <Field label="Shared context" hint="Included in every conversation in this workspace. Everyone can read it, so keep secrets out.">
            <textarea rows={4} value={context} disabled={!isAdmin} onChange={(e) => setContext(e.target.value)} className={inputClass} />
          </Field>
          {isAdmin && context !== ws.shared_context && (
            <Button variant="primary" disabled={save.busy} onClick={() => void save.run(async () => { await api.patchWorkspace(ws.id, { shared_context: context }); await refresh(); })}>Save</Button>
          )}
          {isAdmin && (
            <Toggle label="Editors can approve and revert merges, not only admins" checked={ws.allow_editor_merge_approve} disabled={save.busy}
              onChange={(v) => void save.run(async () => { await api.patchWorkspace(ws.id, { allow_editor_merge_approve: v }); await refresh(); })} />
          )}
          {isAdmin && (
            <Toggle label="Keep branches out of files that other teams own" checked={ws.enforce_path_ownership} disabled={save.busy}
              onChange={(v) => void save.run(async () => { await api.patchWorkspace(ws.id, { enforce_path_ownership: v }); await refresh(); })} />
          )}
          {save.error && <Notice tone="danger">{save.error}</Notice>}
        </section>
        {isAdmin && <Integrations />}
      </div>
    </Dialog>
  );
}

function RoleSelect({ value, disabled, onChange, label }: { value: string; disabled?: boolean; onChange: (role: string) => void; label?: string }) {
  return (
    <select aria-label={label} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} className={inputClass}>
      {["admin", "editor", "viewer"].map((r) => <option key={r}>{r}</option>)}
    </select>
  );
}

function TeamSelect({ value, disabled, onChange, label }: { value: DomainRole; disabled?: boolean; onChange: (team: DomainRole) => void; label?: string }) {
  return (
    <select aria-label={label} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value as DomainRole)} className={inputClass}>
      {DOMAINS.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
    </select>
  );
}

function Integrations() {
  const { api, detail } = useWs();
  const id = detail.workspace.id;
  const [state, setState] = useState<{ enabled: boolean; token?: string } | null>(null);
  const { busy, error, run } = useAction();
  useEffect(() => { void run(async () => setState(await api.integration(id))); }, [api, id, run]);
  return (
    <section className="space-y-3">
      <h3 className="font-semibold">Editors and other agents</h3>
      <p className="text-sm text-muted">
        With a token, tools such as Claude Code, Cursor or Codex can read main&apos;s contracts and security rules and check a change against them. They cannot see branches, messages or people.
      </p>
      {state?.token && (
        <Notice tone="warn">
          <p>Copy this token now. It is not shown again.</p>
          <p className="mt-1 font-mono break-all select-all">{state.token}</p>
        </Notice>
      )}
      {state && (
        <div className="flex flex-wrap gap-2">
          <Button disabled={busy} onClick={() => void run(async () => setState(await api.createIntegrationToken(id)))}>{state.enabled ? "Replace the token" : "Create a token"}</Button>
          {state.enabled && <Button variant="danger" disabled={busy} onClick={() => void run(async () => setState(await api.deleteIntegrationToken(id)))}>Turn off</Button>}
        </div>
      )}
      {error && <Notice tone="danger">{error}</Notice>}
    </section>
  );
}

function MemberRow({ member, online }: { member: Member; online: boolean }) {
  const { api, detail, me, isAdmin, refresh } = useWs();
  const [confirming, setConfirming] = useState(false);
  const { busy, error, run } = useAction();
  const editable = isAdmin && member.role !== "owner" && member.user_id !== me.id;
  const ws = detail.workspace.id;
  return (
    <li className="px-3 py-2">
      <div className="flex flex-wrap items-center gap-3">
        <Avatar name={member.display_name} online={online} />
        <span className="min-w-40 flex-1"><span className="font-medium">{member.display_name}</span><span className="block text-sm break-all text-muted">{member.email}</span></span>
        {editable ? <>
          <span className="w-28"><RoleSelect label={`Role of ${member.display_name}`} value={member.role} disabled={busy} onChange={(role) => void run(async () => { await api.patchMember(ws, member.user_id, { role }); await refresh(); })} /></span>
          <span className="w-32"><TeamSelect label={`Team of ${member.display_name}`} value={member.domain_role} disabled={busy} onChange={(domain_role) => void run(async () => { await api.patchMember(ws, member.user_id, { domain_role }); await refresh(); })} /></span>
          {confirming
            ? <><Button small variant="danger" disabled={busy} onClick={() => void run(async () => { await api.removeMember(ws, member.user_id); await refresh(); })}>Remove now</Button><Button small onClick={() => setConfirming(false)}>Cancel</Button></>
            : <Button small variant="quiet" onClick={() => setConfirming(true)}>Remove</Button>}
        </> : isAdmin ? <>
          <span className="text-muted">{member.role}</span>
          <span className="w-32"><TeamSelect label={`Team of ${member.display_name}`} value={member.domain_role} disabled={busy} onChange={(domain_role) => void run(async () => { await api.patchMember(ws, member.user_id, { domain_role }); await refresh(); })} /></span>
        </> : <span className="text-muted">{member.role}, {domain(member.domain_role).name}</span>}
      </div>
      {error && <p className="mt-1 text-sm text-danger">{error}</p>}
    </li>
  );
}
