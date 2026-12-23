"use client";

import { useState } from "react";
import { useAction } from "@/hooks/useAction";
import { usd } from "@/lib/format";
import type { RunDetail } from "@/lib/types";
import { Button, inputClass, Meter, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { ModelPicker } from "./ModelPicker";

interface Props {
  streaming: boolean;
  blocked: boolean;
  lastModel: string | null;
  onSend: (text: string) => Promise<boolean>;
  onStop: () => void;
  onRunStarted: () => Promise<void>;
}

/** One box, two ways to work: a single answer, or an agent that works through steps. */
export function Composer({ streaming, blocked, lastModel, onSend, onStop, onRunStarted }: Props) {
  const { api, selected: branch } = useWs();
  const [text, setText] = useState("");
  const [mode, setMode] = useState<"chat" | "run">("chat");
  const { busy, error, run } = useAction();
  const agent = mode === "run" && !branch.is_main;

  const submit = async () => {
    const content = text.trim();
    if (!content || streaming || blocked || busy) return;
    setText("");
    const accepted = agent
      ? await run(async () => { try { await api.startRun(branch.id, content); } finally { await onRunStarted(); } })
      : await onSend(content);
    // A refused message (no credit, busy branch) goes back in the box unless something new was typed.
    if (!accepted) setText((now) => now || content);
  };

  return (
    <Frame onSubmit={submit}>
      {!branch.is_main && (
        <div role="radiogroup" aria-label="How to work" className="inline-flex rounded-lg bg-sunken p-0.5 text-sm">
          {([["chat", "Chat turn"], ["run", "Start Agent Run"]] as const).map(([value, label]) => (
            <button key={value} type="button" role="radio" aria-checked={mode === value} onClick={() => setMode(value)}
              className={`rounded-md px-2.5 py-1 font-medium ${mode === value ? "bg-panel text-ink shadow-sm" : "text-muted hover:text-ink"}`}>{label}</button>
          ))}
        </div>
      )}
      <Box
        label={agent ? "Goal" : "Message"} value={text} onChange={setText} onSubmit={submit}
        placeholder={agent ? "What should the agent get done? Your team can watch and steer it." : branch.is_main ? "Message the team thread" : `Message “${branch.title}”`}
        maxLength={agent ? 8000 : 32_000}
      />
      {error && <Notice tone="danger">{error}</Notice>}
      <div className="flex items-center gap-3">
        <ModelPicker lastModel={lastModel} />
        <Budget />
        <span className="flex-1" />
        {streaming
          ? <Button onClick={onStop}>Stop generating</Button>
          : <Button variant="primary" type="submit" disabled={!text.trim() || blocked || busy}>{agent ? "Start run" : "Send"}</Button>}
      </div>
    </Frame>
  );
}

/** Replaces the composer while a run is open. Instructions queue up and are read in order at the next step. */
export function SteerBox({ run, reload }: { run: RunDetail; reload: () => Promise<void> }) {
  const { api, nameOf } = useWs();
  const [text, setText] = useState("");
  const { busy, error, run: act } = useAction();
  const waiting = run.steers.filter((s) => s.consumed_at_step_index === null);

  const submit = async () => {
    const content = text.trim();
    if (!content || busy) return;
    setText("");
    const accepted = await act(async () => { try { await api.steer(run.id, content); } finally { await reload(); } });
    if (!accepted) setText((now) => now || content);
  };

  return (
    <Frame onSubmit={submit}>
      {waiting.length > 0 && (
        <div className="text-sm">
          <p className="mb-1 text-muted">Waiting for the next step, in this order:</p>
          <ol aria-label="Queued instructions" className="max-h-28 space-y-1 overflow-y-auto">
            {waiting.map((s) => (
              <li key={s.id} className="flex gap-2 rounded-lg bg-sunken px-2.5 py-1">
                <span className="text-muted tabular-nums">{s.seq}</span>
                <span className="min-w-0 break-words"><span className="font-medium">{nameOf(s.author_id)}:</span> {s.content}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
      <Box label="Steer the agent" value={text} onChange={setText} onSubmit={submit} maxLength={8000} placeholder="Steer or redirect the agent. It reads this before its next step." />
      {error && <Notice tone="danger">{error}</Notice>}
      <div className="flex items-center gap-3">
        <Budget />
        <span className="flex-1" />
        <Button variant="primary" type="submit" disabled={busy || !text.trim()}>Steer</Button>
      </div>
    </Frame>
  );
}

function Frame({ onSubmit, children }: { onSubmit: () => Promise<void>; children: React.ReactNode }) {
  return (
    <footer className="border-t border-line bg-panel px-4 py-3">
      <form className="mx-auto max-w-3xl space-y-2" onSubmit={(e) => { e.preventDefault(); void onSubmit(); }}>{children}</form>
    </footer>
  );
}

function Box({ label, value, placeholder, maxLength, onChange, onSubmit }: {
  label: string; value: string; placeholder: string; maxLength: number; onChange: (text: string) => void; onSubmit: () => Promise<void>;
}) {
  return (
    <textarea
      aria-label={label} rows={Math.min(8, Math.max(2, value.split("\n").length))} maxLength={maxLength} placeholder={placeholder}
      value={value} onChange={(e) => onChange(e.target.value)} className={`${inputClass} resize-none`}
      onKeyDown={(e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void onSubmit(); }
      }}
    />
  );
}

function Budget() {
  const { selected: branch, billing } = useWs();
  const cap = billing.billing_mode === "workspace_subscription" ? branch.branch_cap_micro_usd : null;
  if (cap === null) return null;
  const used = branch.branch_used_micro_usd + branch.branch_reserved_micro_usd;
  return (
    <span className="hidden w-40 sm:block" title="This branch's monthly budget">
      <span className="block text-xs text-muted">{usd(used)} of {usd(cap)}</span>
      <Meter label="Branch budget used" value={used} max={cap} />
    </span>
  );
}
