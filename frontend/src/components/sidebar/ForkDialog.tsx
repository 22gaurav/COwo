"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import { DOMAINS, splitPaths } from "@/lib/domains";
import type { Branch, DomainRole } from "@/lib/types";
import { Button, Dialog, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function ForkDialog({ parent, messageId, onClose }: { parent: Branch; messageId?: string; onClose: () => void }) {
  const { api, me, detail, refresh, open } = useWs();
  const [title, setTitle] = useState("");
  const [visibility, setVisibility] = useState<"private" | "team">(parent.visibility);
  const [team, setTeam] = useState<DomainRole>(detail.members.find((m) => m.user_id === me.id)?.domain_role ?? "general");
  const [paths, setPaths] = useState("");
  const { busy, error, run } = useAction();
  const parentPrivate = parent.visibility === "private";

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    await run(async () => {
      const branch = await api.fork(detail.workspace.id, parent.id, { title: title.trim(), visibility, domain_role: team, owned_paths: splitPaths(paths), from_message_id: messageId });
      await refresh();
      onClose();
      open(branch.id);
    });
  };

  return (
    <Dialog title="New branch" onClose={onClose}>
      <form onSubmit={submit} className="space-y-4">
        <p className="text-muted">
          Starts from {messageId ? "the message you chose" : "the latest message"} on “{parent.title}”, with everything said up to that point.
        </p>
        <Field label="Name">
          <input autoFocus required maxLength={200} value={title} onChange={(e) => setTitle(e.target.value)} className={inputClass} placeholder="Try usage-based pricing" />
        </Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Team">
            <select value={team} onChange={(e) => setTeam(e.target.value as DomainRole)} className={inputClass}>
              {DOMAINS.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
            </select>
          </Field>
          <Field label="Owned paths (optional)" hint="Separate with commas.">
            <input value={paths} onChange={(e) => setPaths(e.target.value)} placeholder="frontend/**" className={inputClass} />
          </Field>
        </div>
        <fieldset className="space-y-2">
          <legend className="mb-1 text-sm font-medium">Who can see it</legend>
          {([["team", "The whole team", "Teammates can watch, steer and join in."], ["private", "Only you", "A scratchpad. You can share it later, or by opening a merge request."]] as const).map(
            ([value, label, hint]) => (
              <label key={value} className="flex gap-2">
                <input
                  type="radio" name="visibility" className="mt-1.5 accent-accent" checked={visibility === value}
                  disabled={value === "team" && parentPrivate} onChange={() => setVisibility(value)}
                />
                <span>{label}<span className="block text-sm text-muted">
                  {value === "team" && parentPrivate ? "Not available, because the parent branch is private." : hint}
                </span></span>
              </label>
            ),
          )}
        </fieldset>
        {error && <Notice tone="danger">{error}</Notice>}
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" disabled={busy || !title.trim()}>Create branch</Button>
        </div>
      </form>
    </Dialog>
  );
}
