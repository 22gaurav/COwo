"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import type { Member } from "@/lib/types";
import { Toggle } from "../billing/BillingDialog";
import { Avatar, Button, Dialog, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function SettingsDialog({ onClose }: { onClose: () => void }) {
  const { api, detail, isAdmin, refresh, online } = useWs();
  const ws = detail.workspace;
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("editor");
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
              void invite.run(async () => { await api.invite(ws.id, email.trim(), role); setEmail(""); await refresh(); });
            }}>
              <div className="min-w-56 flex-1"><Field label="Add someone by email"><input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} className={inputClass} /></Field></div>
              <div><Field label="Role"><RoleSelect value={role} onChange={setRole} /></Field></div>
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
          {save.error && <Notice tone="danger">{save.error}</Notice>}
        </section>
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
          {confirming
            ? <><Button small variant="danger" disabled={busy} onClick={() => void run(async () => { await api.removeMember(ws, member.user_id); await refresh(); })}>Remove now</Button><Button small onClick={() => setConfirming(false)}>Cancel</Button></>
            : <Button small variant="quiet" onClick={() => setConfirming(true)}>Remove</Button>}
        </> : <span className="text-muted">{member.role}</span>}
      </div>
      {error && <p className="mt-1 text-sm text-danger">{error}</p>}
    </li>
  );
}
