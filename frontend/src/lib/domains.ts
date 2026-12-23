import type { DomainRole, RunStatus, StepType } from "./types";

export const DOMAINS: { id: DomainRole; name: string; short: string }[] = [
  { id: "frontend", name: "Frontend", short: "FE" },
  { id: "backend", name: "Backend", short: "BE" },
  { id: "security", name: "Security", short: "SEC" },
  { id: "infra", name: "Infra", short: "INF" },
  { id: "general", name: "General", short: "GEN" },
];
export const domain = (id: DomainRole) => DOMAINS.find((d) => d.id === id)!;

export const STEP_NAME: Record<StepType, string> = {
  plan: "Plan",
  execute: "Execute",
  tool_call: "Tool call",
  artifact_write: "Write files",
  contract_check: "Contract check",
  approval_gate: "Approval gate",
  summary: "Summary",
};

export const RUN_STATUS: Record<RunStatus, string> = {
  queued: "starting",
  running: "running",
  paused: "paused",
  awaiting_handoff: "waiting for a driver",
  awaiting_approval: "needs approval",
  completed: "done",
  failed: "failed",
  canceled: "canceled",
};

const PAUSE_REASONS: Record<string, string> = {
  POOL_EXHAUSTED: "The team pool is empty. Add credits or use a key, then resume.",
  MEMBER_CAP_REACHED: "The driver reached their monthly limit. Someone else can take the wheel.",
  BRANCH_CAP_REACHED: "This branch reached its budget. An admin can raise it.",
  BYOK_KEY_MISSING: "The driver has no API key. Add one, or let someone else take the wheel.",
  BYOK_INVALID_KEY_401: "The AI provider rejected the key. Check it, then resume.",
  BYOK_RATE_LIMIT_429: "The AI provider is limiting this key. Resume in a minute.",
  DEMO_DAILY_CAP: "Daily free demo quota reached. Wait until it resets, or paste your own key.",
  MAX_STEPS_REACHED: "The agent used all its steps. Resume to give it more.",
  PAUSED_BY_TEAMMATE: "A teammate paused this run.",
  DEMO_BURST_LIMIT: "Too many requests in a minute on the free demo. Resume shortly.",
  INTERRUPTED: "The step was interrupted. Resume to go on.",
  SERVER_RESTARTED: "The server restarted. Finished steps are safe; resume to go on.",
};
export const pauseReason = (code: string | null) =>
  code === null ? null : (PAUSE_REASONS[code] ?? `Stopped: ${code.replaceAll("_", " ").toLowerCase()}.`);

/** An agent's answer without the machine-readable block, which the contracts panel shows better. */
export const prose = (output: string) => output.replace(/```cowo\b[\s\S]*?(```|$)/g, "").trim();

export const splitPaths = (text: string) => text.split(",").map((p) => p.trim()).filter(Boolean);
