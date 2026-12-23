"use client";

import { isOpen } from "@/hooks/useRun";
import { prose, RUN_STATUS, STEP_NAME } from "@/lib/domains";
import type { RunDetail, RunStatus, RunStep, StepType } from "@/lib/types";
import { Avatar, Badge, type Tone } from "../ui";
import { useWs } from "../WorkspaceContext";
import { Markdown } from "./Markdown";

export const RUN_TONE: Record<RunStatus, Tone> = {
  queued: "info", running: "accent", paused: "warn", awaiting_handoff: "warn", awaiting_approval: "danger",
  completed: "accent", failed: "danger", canceled: "neutral",
};

const STAGES: { label: string; types: StepType[] }[] = [
  { label: "Plan", types: ["plan"] },
  { label: "Execute", types: ["execute", "tool_call", "artifact_write"] },
  { label: "Contract check", types: ["contract_check"] },
  { label: "Approval gate", types: ["approval_gate"] },
];

/** Where the run stands: the stages at a glance, then every step with what it produced. */
export function RunCard({ run }: { run: RunDetail }) {
  const { nameOf } = useWs();
  const last = run.steps.at(-1);
  const finished = run.status === "completed";
  return (
    <section aria-label="Agent run" className="rounded-xl border border-line bg-panel">
      <header className="space-y-3 border-b border-line px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="font-semibold">Agent run</h2>
          <Badge tone={RUN_TONE[run.status]}>{RUN_STATUS[run.status]}</Badge>
          <span className="flex-1" />
          <span className="text-sm text-muted">Step {Math.min(run.current_step_index, run.max_steps)} of {run.max_steps}</span>
        </div>
        <p className="text-sm break-words">{run.goal}</p>
        <ol className="flex flex-wrap gap-x-1.5 gap-y-1 text-sm" aria-label="Stages">
          {STAGES.map(({ label, types }) => {
            const reached = run.steps.some((s) => types.includes(s.step_type) && s.status === "completed");
            const now = isOpen(run) && last !== undefined && last.status === "running" && types.includes(last.step_type);
            return <Stage key={label} label={label} state={now ? "now" : reached ? "done" : finished ? "skipped" : "later"} />;
          })}
          <Stage label="Done" state={finished ? "done" : "later"} last />
        </ol>
      </header>
      <ol className="divide-y divide-line">
        {run.steps.map((step) => <Step key={step.id} step={step} driver={nameOf(step.actor_driver_id)} />)}
        {run.steps.length === 0 && <li className="px-4 py-3 text-sm text-muted">No step has started yet.</li>}
      </ol>
    </section>
  );
}

function Stage({ label, state, last }: { label: string; state: "done" | "now" | "later" | "skipped"; last?: boolean }) {
  const look = {
    done: "bg-accent-soft text-accent", now: "bg-accent text-on-accent", later: "bg-sunken text-muted",
    skipped: "bg-sunken text-muted",
  }[state];
  const spoken = { done: "done", now: "in progress", later: "not reached", skipped: "not needed" }[state];
  return (
    <li aria-current={state === "now" ? "step" : undefined} className="flex items-center gap-1.5">
      <span className={`rounded-md px-2 py-0.5 font-medium ${look}`}>{label}<span className="sr-only">, {spoken}</span></span>
      {!last && <span aria-hidden className="h-px w-3 bg-line" />}
    </li>
  );
}

function Step({ step, driver }: { step: RunStep; driver: string }) {
  const running = step.status === "running";
  const gate = step.step_type === "approval_gate";
  const text = prose(step.output_content);
  const files = step.step_type === "artifact_write" || step.step_type === "contract_check" || gate;
  const body = files ? <p className="text-sm break-words whitespace-pre-line">{text}</p> : <Markdown>{text}</Markdown>;
  return (
    <li className="px-4 py-2.5">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-medium">{STEP_NAME[step.step_type]}</span>
        {running && !gate && <span className="size-2 animate-pulse rounded-full bg-accent" title="Running" />}
        {step.status === "failed" && <Badge tone="danger">failed</Badge>}
        {step.status === "canceled" && <Badge tone="warn">stopped</Badge>}
        <span className="flex-1" />
        <span className="flex items-center gap-1.5 text-muted"><Avatar name={driver} />{driver}</span>
      </div>
      {gate && running && <p className="mt-1 text-sm text-muted">Waiting for a person to decide.</p>}
      {running && !gate && <div className="mt-1" aria-busy="true">{text ? body : <p className="animate-pulse text-sm text-muted">Working…</p>}</div>}
      {!running && text && (files ? <div className="mt-1">{body}</div> : (
        <details className="mt-1"><summary className="text-sm text-muted">Show output</summary><div className="mt-2">{body}</div></details>
      ))}
    </li>
  );
}
