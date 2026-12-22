"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import type { Api } from "@/lib/api";
import { time } from "@/lib/format";
import type { ApiKey, KeyProvider } from "@/lib/types";
import { Button, Field, inputClass, Notice } from "../ui";

const PROVIDERS: Record<KeyProvider, { name: string; url: string }> = {
  gemini: { name: "Google Gemini", url: "https://aistudio.google.com/apikey" },
  openai: { name: "OpenAI", url: "https://platform.openai.com/api-keys" },
  anthropic: { name: "Anthropic", url: "https://platform.claude.com/settings/keys" },
};

interface Props {
  api: Api;
  workspaceId: string;
  scope: "workspace" | "user";
  keys: ApiKey[];
  canChange: boolean;
  onChanged: () => Promise<unknown>;
}

export function KeyManager({ api, workspaceId, scope, keys, canChange, onChanged }: Props) {
  const [provider, setProvider] = useState<KeyProvider>("gemini");
  const [secret, setSecret] = useState("");
  const { busy, error, run } = useAction();
  const mine = keys.filter((k) => k.scope === scope);
  const existing = mine.some((k) => k.provider === provider);

  return (
    <div className="space-y-3">
      {mine.map((key) => (
        <div key={key.id} className="flex flex-wrap items-center gap-2 rounded-lg border border-line px-3 py-2">
          <span className="font-medium">{PROVIDERS[key.provider].name}</span>
          <span className="text-muted">ends in {key.last4}</span>
          <span className="flex-1 text-sm text-muted">{key.last_verified_at ? `Checked ${time(key.last_verified_at)}` : "Not checked yet"}</span>
          {canChange && <>
            <Button small disabled={busy} onClick={() => void run(async () => { await api.verifyKey(workspaceId, key.id); await onChanged(); })}>Check</Button>
            <Button small variant="danger" disabled={busy} onClick={() => void run(async () => { await api.deleteKey(workspaceId, key.id); await onChanged(); })}>Remove</Button>
          </>}
        </div>
      ))}
      {canChange ? (
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void run(async () => {
              await api.addKey(workspaceId, scope, provider, secret.trim());
              setSecret("");
              await onChanged();
            });
          }}
        >
          <Notice tone="warn">
            Consumer ChatGPT Plus / Claude Pro subscriptions do not include API keys. Set a small monthly spend cap in your provider console before pasting.
          </Notice>
          <div className="grid gap-3 sm:grid-cols-[11rem_1fr]">
            <Field label="Provider">
              <select value={provider} onChange={(e) => setProvider(e.target.value as KeyProvider)} className={inputClass}>
                {Object.entries(PROVIDERS).map(([id, p]) => <option key={id} value={id}>{p.name}</option>)}
              </select>
            </Field>
            <Field label="API key">
              <input type="password" autoComplete="off" spellCheck={false} data-1p-ignore data-lpignore="true" value={secret} onChange={(e) => setSecret(e.target.value)} className={inputClass} />
            </Field>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button variant="primary" type="submit" disabled={busy || !secret.trim()}>{existing ? "Replace key" : "Save key"}</Button>
            <a href={PROVIDERS[provider].url} target="_blank" rel="noopener noreferrer" className="text-sm text-accent underline">Get a {PROVIDERS[provider].name} key</a>
          </div>
          <p className="text-sm text-muted">Stored encrypted. Nobody can read it back, including you.</p>
        </form>
      ) : mine.length === 0 && <p className="text-muted">No shared key yet. Ask an owner or admin to add one.</p>}
      {error && <Notice tone="danger">{error}</Notice>}
    </div>
  );
}
