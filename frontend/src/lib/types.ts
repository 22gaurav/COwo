export type Role = "owner" | "admin" | "editor" | "viewer";
export type BillingMode = "workspace_subscription" | "workspace_byok" | "user_byok";
export type KeyProvider = "openai" | "anthropic" | "gemini";

export interface User {
  id: string;
  email: string;
  display_name: string;
}

export interface Workspace {
  id: string;
  name: string;
  main_branch_id: string;
  billing_mode: BillingMode;
  fallback_to_byok: boolean;
  allow_downgrade_on_low_credits: boolean;
  allow_editor_merge_approve: boolean;
  shared_context: string;
}

export interface Member {
  user_id: string;
  email: string;
  display_name: string;
  role: Role;
  status: "active" | "removed";
  member_monthly_cap_micro_usd: number | null;
}

export interface WorkspaceDetail {
  workspace: Workspace;
  my_role: Role;
  members: Member[];
}

export interface Branch {
  id: string;
  workspace_id: string;
  title: string;
  is_main: boolean;
  parent_branch_id: string | null;
  fork_message_id: string | null;
  head_message_id: string | null;
  behind_main_by: number;
  owner_id: string;
  assigned_to_user_id: string | null;
  visibility: "private" | "team";
  status: "active" | "open_pr" | "merged" | "archived";
  model_provider: string;
  model_name: string;
  branch_cap_micro_usd: number | null;
  branch_used_micro_usd: number;
  branch_reserved_micro_usd: number;
  is_streaming: boolean;
  created_at: string;
}

export interface MessageMeta {
  provider?: string;
  model?: string;
  cost_micro_usd?: number;
  cache_read_tokens?: number;
  cache_cold_reason?: string;
  aborted?: boolean;
  finish_reason?: string;
  downgraded?: boolean;
  simulated?: boolean;
  is_demo_free_tier?: boolean;
  source_branch_id?: string;
}

export interface Message {
  id: string;
  branch_id: string;
  parent_message_id: string | null;
  origin_message_id: string | null;
  role: "system" | "user" | "assistant" | "squash_commit" | "rebase_sync" | "compaction";
  author_id: string | null;
  content: string;
  metadata: MessageMeta;
  created_at: string;
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export interface ModelInfo {
  provider: string;
  name: string;
  label: string;
}

export type Classification = "NO_CONFLICT" | "EXTENSION" | "AMBIGUITY" | "CONTRADICTION";

export interface Point {
  statement: string;
  evidence_message_ids: string[];
  topic_key?: string;
}

export interface ConflictItem {
  claim_index: number;
  topic_key: string;
  proposed_statement: string;
  decision_id: string | null;
  existing_statement: string | null;
  classification: Classification;
  reason: string;
}

export interface MergeRequest {
  id: string;
  source_branch_id: string;
  mode: "squash" | "cherry_pick";
  selected_msg_ids: string[];
  squash_summary: {
    decisions: Point[];
    facts: Point[];
    constraints: Point[];
    open_questions: Point[];
  } | null;
  conflict_report: {
    items: ConflictItem[];
    manual_review: boolean;
    manual_review_reason?: string;
  } | null;
  status: "analyzing" | "ready" | "conflicted" | "merged" | "rejected" | "reverted";
  author_id: string;
  reviewer_id: string | null;
  merged_at: string | null;
  created_at: string;
}

export interface MergeRequestDetail extends MergeRequest {
  source_title: string;
  can_approve: boolean;
  is_stale: boolean;
  delta: Message[];
}

export interface Decision {
  id: string;
  source_branch_id: string;
  source_message_id: string | null;
  topic_key: string;
  statement: string;
  status: "active" | "superseded";
  created_at: string;
}

export interface Burn {
  used_micro_usd: number;
  reserved_micro_usd: number;
  cap_micro_usd: number | null;
  byok_estimated_micro_usd: number;
}

export interface Billing {
  billing_mode: BillingMode;
  fallback_to_byok: boolean;
  allow_downgrade_on_low_credits: boolean;
  platform_inference: "mock" | "free_chain";
  period_end: string;
  max_seats: number;
  max_active_branches: number;
  pool_micro_usd: number;
  used_micro_usd: number;
  reserved_micro_usd: number;
  remaining_micro_usd: number;
  by_member: (Burn & { user_id: string; display_name: string })[];
  by_branch: (Burn & { branch_id: string; title: string | null })[];
}

export interface ApiKey {
  id: string;
  scope: "workspace" | "user";
  provider: KeyProvider;
  last4: string;
  last_verified_at: string | null;
}

export interface WsEvent {
  type: string;
  data: Record<string, unknown>;
}
