"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import type { Api } from "@/lib/api";
import type { ApiKey, BillingMode } from "@/lib/types";
import { KeyManager } from "../billing/KeyManager";
import { ModePicker } from "../billing/ModePicker";
import { Button, Field, inputClass, Notice } from "../ui";

/** Name the workspace, choose how to pay, then add a key if that choice needs one. */
export function Onboarding({ api, onDone, onCancel }: { api: Api; onDone: (workspaceId: string) => void; onCancel?: () => void }) {
  const [name, setName] = useState("");
  const [mode, setMode] = useState<BillingMode>("workspace_subscription");
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const { busy, error, run } = useAction();

  const create = () =>
    run(async () => {
      const { workspace } = await api.createWorkspace(name.trim());
      if (mode === "workspace_subscription") return onDone(workspace.id);
      setWorkspaceId(workspace.id); // it exists now, so a failure below must not create a second one
      await api.patchBilling(workspace.id, { billing_mode: mode });
    });

  return (
    <main className="mx-auto flex min-h-dvh max-w-xl flex-col justify-center gap-6 p-6">
      {!workspaceId ? (
        <form className="space-y-6" onSubmit={(e) => { e.preventDefault(); void create(); }}>
          <h1 className="text-2xl font-semibold">Set up your workspace</h1>
          <Field label="Workspace name"><input autoFocus required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} className={inputClass} /></Field>
          <div className="space-y-2">
            <p className="text-sm font-medium">How will your team pay for AI? You can change this later.</p>
            <ModePicker value={mode} disabled={busy} onChange={setMode} />
          </div>
          {error && <Notice tone="danger">{error}</Notice>}
          <div className="flex gap-2">
            <Button variant="primary" type="submit" disabled={busy || !name.trim()}>Create workspace</Button>
            {onCancel && <Button onClick={onCancel}>Cancel</Button>}
          </div>
        </form>
      ) : (
        <div className="space-y-6">
          <h1 className="text-2xl font-semibold">{mode === "workspace_byok" ? "Add the team's API key" : "Add your API key"}</h1>
          {error && <Notice tone="danger">{error} You can change the payment choice under Usage and billing.</Notice>}
          <KeyManager api={api} workspaceId={workspaceId} scope={mode === "workspace_byok" ? "workspace" : "user"} keys={keys} canChange onChanged={async () => setKeys(await api.keys(workspaceId))} />
          <Button variant={keys.length ? "primary" : "plain"} onClick={() => onDone(workspaceId)}>{keys.length ? "Open workspace" : "Skip for now"}</Button>
        </div>
      )}
    </main>
  );
}
