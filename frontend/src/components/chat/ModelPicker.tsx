"use client";

import { useAction } from "@/hooks/useAction";
import type { Billing, ModelInfo, ApiKey } from "@/lib/types";
import { Badge } from "../ui";
import { useWs } from "../WorkspaceContext";

/** Only models the workspace can use now: platform models with the pool, otherwise the providers it has keys for. */
export function usableModels(models: ModelInfo[], billing: Billing, keys: ApiKey[]): ModelInfo[] {
  if (billing.billing_mode === "workspace_subscription") {
    return models.filter((m) => (billing.platform_inference === "mock" ? m.provider === "mock" : ["gemini", "groq", "openrouter"].includes(m.provider)));
  }
  const scope = billing.billing_mode === "workspace_byok" ? "workspace" : "user";
  return models.filter((m) => keys.some((k) => k.scope === scope && k.provider === m.provider));
}

export function ModelPicker({ lastModel }: { lastModel: string | null }) {
  const { api, selected, models, billing, keys, refresh, notify } = useWs();
  const { busy, run } = useAction();
  const usable = usableModels(models, billing, keys);
  const value = `${selected.model_provider}|${selected.model_name}`;
  const known = usable.some((m) => `${m.provider}|${m.name}` === value);
  const reset = lastModel !== null && known && lastModel !== selected.model_name;

  const change = (next: string) => {
    const [provider, ...name] = next.split("|");
    void run(async () => {
      try {
        await api.patchBranch(selected.id, { model_provider: provider, model_name: name.join("|") });
        await refresh();
      } catch (problem) {
        notify((problem as Error).message, "danger");
      }
    });
  };

  return (
    <span className="flex min-w-0 items-center gap-2">
      <select
        aria-label="Model" value={known ? value : "auto|auto"} disabled={busy} onChange={(e) => change(e.target.value)}
        className="min-w-0 rounded-lg border border-line bg-panel px-2 py-1 text-sm"
      >
        <option value="auto|auto">Automatic model</option>
        {usable.map((m) => <option key={m.name} value={`${m.provider}|${m.name}`}>{m.label}</option>)}
      </select>
      {reset && <Badge title="The new model has not cached this conversation yet, so the next reply costs a little more">cache reset</Badge>}
    </span>
  );
}
