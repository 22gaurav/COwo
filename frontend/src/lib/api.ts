import type {
  ApiKey, Artifact, Billing, BillingMode, Branch, Contract, Decision, DomainRole, DriftAlert, Invariant, KeyProvider,
  LiveSession, LoginDemo, MergeRequest, MergeRequestDetail, Message, ModelInfo, Page, Proposal, Run, RunDetail, Steer,
  User, Workspace, WorkspaceDetail,
} from "./types";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");
const BASE = `${API_URL}/api/v1`;

/** How this tab proves who it is: a demo email, or a Clerk session token (`fresh` skips Clerk's cache). */
export type Credentials = (fresh?: boolean) => Promise<{ dev_user: string } | { token: string }>;

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly details: Record<string, unknown> = {},
  ) {
    super(message);
  }
}

export async function errorFrom(response: Response): Promise<ApiError> {
  try {
    const { error } = await response.json();
    return new ApiError(response.status, error.code, error.message, error.details);
  } catch {
    return new ApiError(response.status, "UNKNOWN", `The server answered with an error (${response.status})`);
  }
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof TypeError) return "Cannot reach the server. Check that it is running and try again.";
  return error instanceof Error ? error.message : "Something went wrong";
}

export function createApi(credentials: Credentials) {
  async function headers(extra: Record<string, string> = {}): Promise<Record<string, string>> {
    const who = await credentials();
    const auth: Record<string, string> =
      "token" in who ? { Authorization: `Bearer ${who.token}` } : { "X-Dev-User": who.dev_user };
    return { ...auth, ...extra };
  }

  async function call<T>(method: string, path: string, body?: unknown, extra: Record<string, string> = {}): Promise<T> {
    const isPost = method === "POST";
    const response = await fetch(BASE + path, {
      method,
      headers: await headers({
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...(isPost ? { "Idempotency-Key": crypto.randomUUID() } : {}),
        ...extra,
      }),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) throw await errorFrom(response);
    return response.json();
  }

  async function all<T>(path: string): Promise<T[]> {
    const items: T[] = [];
    let cursor: string | null = null;
    do {
      const params: string = new URLSearchParams({ limit: "200", ...(cursor ? { cursor } : {}) }).toString();
      const page: Page<T> = await call("GET", `${path}${path.includes("?") ? "&" : "?"}${params}`);
      items.push(...page.items);
      cursor = page.next_cursor;
    } while (cursor);
    return items;
  }

  return {
    credentials,
    me: () => call<User>("GET", "/me"),
    models: () => call<ModelInfo[]>("GET", "/models"),
    workspaces: () => call<Workspace[]>("GET", "/workspaces"),
    createWorkspace: (name: string) => call<WorkspaceDetail>("POST", "/workspaces", { name }),
    workspace: (id: string) => call<WorkspaceDetail>("GET", `/workspaces/${id}`),
    patchWorkspace: (id: string, body: Partial<Workspace>) => call<WorkspaceDetail>("PATCH", `/workspaces/${id}`, body),
    invite: (id: string, email: string, role: string, domain_role: DomainRole) =>
      call("POST", `/workspaces/${id}/members/invite`, { email, role, domain_role }),
    patchMember: (
      id: string,
      userId: string,
      body: { role?: string; domain_role?: DomainRole; member_monthly_cap_micro_usd?: number | null },
    ) =>
      call("PATCH", `/workspaces/${id}/members/${userId}`, body),
    removeMember: (id: string, userId: string) => call("DELETE", `/workspaces/${id}/members/${userId}`),

    branches: (ws: string) => all<Branch>(`/workspaces/${ws}/branches`),
    fork: (ws: string, parent: string, body: { title: string; visibility: string; domain_role: DomainRole; owned_paths: string[]; from_message_id?: string }) =>
      call<Branch>("POST", `/workspaces/${ws}/branches/${parent}/fork`, body),
    patchBranch: (id: string, body: Record<string, unknown>) => call<Branch>("PATCH", `/branches/${id}`, body),
    sync: (id: string) => call<{ branch: Branch; message: Message | null }>("POST", `/branches/${id}/rebase`),
    messages: (id: string, cursor?: string | null) =>
      call<Page<Message>>("GET", `/branches/${id}/messages?${new URLSearchParams({ limit: "50", ...(cursor ? { cursor } : {}) })}`),
    async stream(
      id: string,
      body: { content?: string; retry_message_id?: string },
      signal: AbortSignal,
    ): Promise<Response> {
      const response = await fetch(`${BASE}/branches/${id}/messages/stream`, {
        method: "POST",
        headers: await headers({ "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() }),
        body: JSON.stringify(body),
        signal,
      });
      if (!response.ok) throw await errorFrom(response);
      return response;
    },

    liveSessions: (ws: string) => all<LiveSession>(`/workspaces/${ws}/runs`),
    latestRun: async (ws: string, branch: string): Promise<Run | null> => {
      const query = new URLSearchParams({ status: "all", branch_id: branch, limit: "1" });
      return (await call<Page<Run>>("GET", `/workspaces/${ws}/runs?${query}`)).items[0] ?? null;
    },
    run: (id: string) => call<RunDetail>("GET", `/runs/${id}`),
    startRun: (branch: string, goal: string) => call<RunDetail>("POST", `/branches/${branch}/runs`, { goal }),
    pauseRun: (id: string) => call<RunDetail>("POST", `/runs/${id}/pause`),
    resumeRun: (id: string) => call<RunDetail>("POST", `/runs/${id}/resume`),
    cancelRun: (id: string) => call<RunDetail>("POST", `/runs/${id}/cancel`),
    steer: (id: string, content: string) => call<Steer>("POST", `/runs/${id}/steer`, { content }),
    // `version` is the state the person saw. The server refuses the action when it has changed since.
    handoff: (id: string, version: number, body: { target_user_id?: string; target_domain?: DomainRole; note: string }) =>
      call<RunDetail>("POST", `/runs/${id}/handoff`, { expected_state_version: version, ...body }),
    claim: (id: string, version: number) => call<RunDetail>("POST", `/runs/${id}/claim`, { expected_state_version: version }),
    approveStep: (id: string, version: number, decision: "recheck" | "accept_contract" | "override", reason: string) =>
      call<RunDetail>("POST", `/runs/${id}/approve-step`, { expected_state_version: version, decision, reason }),

    contracts: (ws: string) => all<Contract>(`/workspaces/${ws}/contracts`),
    invariants: (ws: string) => all<Invariant>(`/workspaces/${ws}/security-invariants`),
    openAlerts: (ws: string) => all<DriftAlert>(`/workspaces/${ws}/drift-alerts?status=open`),
    /** The newest settled alerts, enough to see what was decided. */
    settledAlerts: async (ws: string): Promise<DriftAlert[]> => {
      const page = (status: string) => call<Page<DriftAlert>>("GET", `/workspaces/${ws}/drift-alerts?status=${status}&limit=20`);
      const [overridden, resolved] = await Promise.all([page("overridden"), page("resolved")]);
      return [...overridden.items, ...resolved.items].sort((a, b) => b.created_at.localeCompare(a.created_at));
    },
    resolveAlert: (id: string) => call<DriftAlert>("POST", `/drift-alerts/${id}/resolve`),
    overrideAlert: (id: string, reason: string) => call<DriftAlert>("POST", `/drift-alerts/${id}/override`, { reason }),
    proposals: (branch: string) => call<Proposal[]>("GET", `/branches/${branch}/contracts`),
    withdraw: (branch: string, p: Proposal) =>
      call<Proposal[]>("DELETE", `/branches/${branch}/contracts?${new URLSearchParams({ contract_type: p.contract_type, contract_key: p.contract_key })}`),
    artifacts: (branch: string) => all<Artifact>(`/branches/${branch}/artifacts`),
    integration: (ws: string) => call<{ enabled: boolean }>("GET", `/workspaces/${ws}/integration-token`),
    createIntegrationToken: (ws: string) => call<{ enabled: boolean; token: string }>("POST", `/workspaces/${ws}/integration-token`),
    deleteIntegrationToken: (ws: string) => call<{ enabled: boolean }>("DELETE", `/workspaces/${ws}/integration-token`),
    loadLoginDemo: (ws: string) => call<LoginDemo>("POST", `/admin/workspaces/${ws}/seed-login-demo`),

    mergeRequests: (ws: string) => all<MergeRequest>(`/workspaces/${ws}/merge-requests`),
    mergeRequest: (id: string) => call<MergeRequestDetail>("GET", `/merge-requests/${id}`),
    openMergeRequest: (
      branch: string,
      body: { mode: string; selected_msg_ids: string[]; confirm_visibility_change: boolean },
    ) => call<MergeRequest>("POST", `/branches/${branch}/merge-requests`, body),
    approve: (id: string, body: Record<string, unknown>) => call<MergeRequest>("POST", `/merge-requests/${id}/approve`, body),
    reject: (id: string) => call<MergeRequest>("POST", `/merge-requests/${id}/reject`),
    recheck: (id: string) => call<MergeRequest>("POST", `/merge-requests/${id}/recheck`),
    revert: (id: string) => call<{ how: string }>("POST", `/merge-requests/${id}/revert`),
    decisions: (ws: string) => all<Decision>(`/workspaces/${ws}/decisions`),
    supersede: (id: string) => call<Decision>("PATCH", `/decisions/${id}`, { status: "superseded" }),

    billing: (ws: string) => call<Billing>("GET", `/workspaces/${ws}/billing`),
    patchBilling: (
      ws: string,
      body: { billing_mode?: BillingMode; fallback_to_byok?: boolean; allow_downgrade_on_low_credits?: boolean },
    ) => call<Billing>("PATCH", `/workspaces/${ws}/billing/mode`, body),
    grant: (ws: string, secret: string, amount: number, mode: "topup" | "reset") =>
      call("POST", `/admin/workspaces/${ws}/grant-credits`, { amount_micro_usd: amount, mode }, { "X-Admin-Secret": secret }),
    keys: (ws: string) => call<ApiKey[]>("GET", `/workspaces/${ws}/keys`),
    addKey: (ws: string, scope: "workspace" | "user", provider: KeyProvider, api_key: string) =>
      call<ApiKey>("POST", `/workspaces/${ws}/keys`, { scope, provider, api_key }),
    verifyKey: (ws: string, id: string) => call<ApiKey>("POST", `/workspaces/${ws}/keys/${id}/verify`),
    deleteKey: (ws: string, id: string) => call("DELETE", `/workspaces/${ws}/keys/${id}`),
  };
}

export type Api = ReturnType<typeof createApi>;
