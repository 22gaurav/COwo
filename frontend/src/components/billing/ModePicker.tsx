"use client";

import type { BillingMode } from "@/lib/types";

const MODES: { mode: BillingMode; title: string; text: string }[] = [
  { mode: "workspace_subscription", title: "1 Team Pool (No API Keys Needed)", text: "Everyone draws from one shared monthly pool. You set limits per person and per branch." },
  { mode: "workspace_byok", title: "1 Shared Workspace API Key", text: "An admin adds one key for the whole team. The AI provider bills that key directly." },
  { mode: "user_byok", title: "Each Teammate Brings Own Key", text: "Everyone adds their own key, and only their own messages use it." },
];

export const MODE_TITLE = Object.fromEntries(MODES.map((m) => [m.mode, m.title])) as Record<BillingMode, string>;

export function ModePicker({ value, disabled, onChange }: { value: BillingMode | null; disabled?: boolean; onChange: (mode: BillingMode) => void }) {
  return (
    <fieldset disabled={disabled} className="space-y-2">
      <legend className="sr-only">How your team pays for AI</legend>
      {MODES.map(({ mode, title, text }) => (
        <label key={mode} className={`flex gap-3 rounded-xl border p-3 ${value === mode ? "border-accent bg-accent-soft" : "border-line"} ${disabled ? "" : "cursor-pointer hover:border-accent"}`}>
          <input type="radio" name="billing-mode" className="mt-1.5 accent-accent" checked={value === mode} onChange={() => onChange(mode)} />
          <span><span className="font-medium">{title}</span><span className="block text-sm text-muted">{text}</span></span>
        </label>
      ))}
    </fieldset>
  );
}
