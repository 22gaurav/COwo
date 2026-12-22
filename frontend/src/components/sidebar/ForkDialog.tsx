"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import type { Branch } from "@/lib/types";
import { Button, Dialog, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function ForkDialog({ parent, messageId, onClose }: { parent: Branch; messageId?: string; onClose: () => void }) {
  const { api, detail, refresh, open } = useWs();
  const [title, setTitle] = useState("");
  const [visibility, setVisibility] = useState<"private" | "team">("private");
  const { busy, error, run } = useAction();
  const parentPrivate = parent.visibility === "private";

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    await run(async () => {
      const branch = await api.fork(detail.workspace.id, parent.id, { title: title.trim(), visibility, from_message_id: messageId });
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
        <fieldset className="space-y-2">
          <legend className="mb-1 text-sm font-medium">Who can see it</legend>
          {([["private", "Only you", "You can share it later, or by opening a merge request."], ["team", "The whole team", "Teammates can read it and join in."]] as const).map(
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
