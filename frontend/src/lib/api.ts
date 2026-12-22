import type {
  ApiKey, Billing, BillingMode, Branch, Decision, KeyProvider, MergeRequest, MergeRequestDetail, Message, ModelInfo,
  Page, User, Workspace, WorkspaceDetail,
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
    invite: (id: string, email: string, role: string) => call("POST", `/workspaces/${id}/members/invite`, { email, role }),
    patchMember: (id: string, userId: string, body: { role?: string; member_monthly_cap_micro_usd?: number | null }) =>
      call("PATCH", `/workspaces/${id}/members/${userId}`, body),
    removeMember: (id: string, userId: string) => call("DELETE", `/workspaces/${id}/members/${userId}`),

    branches: (ws: string) => all<Branch>(`/workspaces/${ws}/branches`),
    fork: (ws: string, parent: string, body: { title: string; visibility: string; from_message_id?: string }) =>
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
