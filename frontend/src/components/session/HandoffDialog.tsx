"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import { DOMAINS, domain } from "@/lib/domains";
import type { DomainRole, RunDetail } from "@/lib/types";
import { Button, Dialog, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function HandoffDialog({ run, onClose, onDone }: { run: RunDetail; onClose: () => void; onDone: () => Promise<unknown> }) {
  const { api, me, detail, online } = useWs();
  const [target, setTarget] = useState("");
  const [note, setNote] = useState("");
  const { busy, error, run: act } = useAction();
  // What the person saw when the dialog opened. If the run changes meanwhile, the server says so.
  const [version] = useState(run.state_version);
  const people = detail.members.filter((m) => m.status === "active" && m.role !== "viewer" && m.user_id !== run.current_driver_id);

  return (
    <Dialog title="Hand off this run" onClose={onClose}>
      <form className="space-y-4" onSubmit={(event) => {
        event.preventDefault();
        const [kind, id] = target.split(":") as ["user" | "team", string];
        void act(async () => {
          try {
            await api.handoff(run.id, version, { note: note.trim(), ...(kind === "user" ? { target_user_id: id } : { target_domain: id as DomainRole }) });
          } finally {
            await onDone();
          }
          onClose();
        });
      }}>
        <p className="text-muted">The next driver gets the whole session: every step, instruction and contract. Nothing is copied or retold.</p>
        <Field label="Hand off to">
          <select autoFocus required value={target} onChange={(e) => setTarget(e.target.value)} className={inputClass}>
            <option value="" disabled>Choose a teammate or a team</option>
            <optgroup label="Teammates">
              {people.map((m) => (
                <option key={m.user_id} value={`user:${m.user_id}`}>
                  {m.user_id === me.id ? "Me" : m.display_name} ({domain(m.domain_role).name}{online.includes(m.user_id) ? ", online" : ""})
                </option>
              ))}
            </optgroup>
            <optgroup label="Teams">
              {DOMAINS.map((d) => <option key={d.id} value={`team:${d.id}`}>{d.name} team</option>)}
            </optgroup>
          </select>
        </Field>
        <Field label="Note" hint="What they should know or decide first.">
          <textarea rows={3} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} className={inputClass} />
        </Field>
        {error && <Notice tone="danger">{error}</Notice>}
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" disabled={busy || !target}>Hand off</Button>
        </div>
      </form>
    </Dialog>
  );
}
