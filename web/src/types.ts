export interface TokenBreakdown {
  input_tokens: number;
  output_tokens: number;
  thinking_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  total_tokens: number;
  estimated_api_equivalent_usd?: number | null;
  actual_api_payg_usd?: number;
}

export interface AgentSummary {
  task_id: string;
  agent_id: string;
  parent_agent_id: string;
  parent_task_id: string | null;
  project_name: string;
  external_project_id: string | null;
  external_task_id: string | null;
  title: string;
  status: string;
  model_requested: string;
  model_used: string | null;
  provider: string | null;
  auth_method: string | null;
  billing_mode: string | null;
  repo_path: string;
  worktree_path: string | null;
  branch_name: string | null;
  depends_on: string[];
  latest_activity: string | null;
  rate_limit_reset_at: string | null;
  error_code: string | null;
  error_message: string | null;
  tokens: TokenBreakdown;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
}

export interface TelemetryEventItem {
  id: number;
  task_id: string;
  event_type: string;
  provider: string;
  model: string;
  tool_name: string | null;
  command: string | null;
  is_cumulative: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  thinking_tokens: number | null;
  cache_read_tokens: number | null;
  cache_creation_tokens: number | null;
  message: string;
  details: Record<string, unknown> | null;
  created_at: string;
}

export interface TokenProgressionPoint {
  turn: number;
  model: string;
  input_tokens: number;
  output_tokens: number;
  thinking_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  turn_total_tokens: number;
  cumulative_tokens: number;
  created_at: string;
}

/** `/api/agents/{id}` does not return the ledger `tokens` object that the list endpoint does. */
export interface AgentDetail extends Omit<AgentSummary, "tokens"> {
  base_commit: string | null;
  head_commit: string | null;
  retry_count: number;
  max_retries: number;
  timeout_seconds: number;
  spec: Record<string, unknown>;
  result: {
    summary?: string;
    changed_files?: Array<{ status: string; path: string }>;
    commits?: Array<{ sha: string; subject: string }>;
    test_results?: Array<{
      command?: string;
      name?: string;
      status?: string;
      passed?: boolean;
      details?: string;
      output?: string;
    }>;
    concerns?: string[];
    uncommitted_files?: string[];
    duration_seconds?: number | null;
    artifacts?: Record<string, string>;
    usage?: TokenBreakdown & { duration_ms?: number; num_turns?: number };
  } | null;
  token_progression: TokenProgressionPoint[];
  events: TelemetryEventItem[];
  tool_calls: TelemetryEventItem[];
  commands: TelemetryEventItem[];
}

export interface AnalyticsRow extends TokenBreakdown {
  dimension: string;
  runs: number;
  duration_ms: number;
  human_effort_minutes: number;
}

export interface QuotaHistoryPoint {
  observed_at: string;
  remaining_fraction: number;
}

export interface QuotaBurndownSeries {
  provider: ProviderId;
  label: string;
  group_name: string;
  bucket_id: string;
  bucket_name: string;
  window: string;
  window_kind: "5h" | "7d" | "other";
  window_seconds: number | null;
  window_start: string | null;
  reset_time: string | null;
  current_remaining: number | null;
  points: QuotaHistoryPoint[];
}

export interface QuotaHistoryResponse {
  generated_at: string;
  sample_interval_seconds: number;
  series: QuotaBurndownSeries[];
}

export interface QuotaBucket {
  id: string;
  name: string;
  window: string;
  remaining_fraction: number | null;
  reset_time?: string | null;
  description?: string;
}

export interface QuotaGroup {
  name: string;
  description?: string;
  buckets: QuotaBucket[];
}

export interface QuotaUsage {
  available: boolean;
  groups: QuotaGroup[];
  collected_at?: string | null;
  reason?: string;
  account?: string | null;
}

export type ProviderId = "antigravity" | "claude" | "codex";

export interface ProviderQuota extends QuotaUsage {
  provider: ProviderId;
  label: string;
  source?: string;
  plan_type?: string | null;
}

export interface ProviderAuth {
  provider: ProviderId;
  label: string;
  ok: boolean;
  auth_method: string;
  billing_mode: string;
  reason: string;
  details?: Record<string, unknown>;
  account?: string | null;
}

export interface ModelEntry {
  name: string;
  provider: string;
  model_id: string;
  canonical_model_id: string;
  role: string;
  config_role?: string;
  effort: string | null;
  enabled: boolean;
  config_enabled?: boolean;
  overridden?: boolean;
  billing_mode: string;
  available?: boolean;
  auth_status?: Pick<ProviderAuth, "ok" | "auth_method" | "billing_mode" | "reason" | "details"> & {
    error_code?: string | null;
  } | null;
}

export interface ModelsResponse {
  models: ModelEntry[];
  available_models: string[];
  max_concurrency: number;
  max_concurrency_per_project: number;
  max_concurrency_limit: number;
  billing_policy: Pick<OverviewResponse["billing_policy"], "prefer_subscription" | "allow_paid_api" | "allow_auto_fallback_to_paid">;
}

export interface ReleaseEntry {
  version: string;
  tag: string;
  published_at: string | null;
  notes: string;
  release_url: string | null;
}

export interface UpgradeState {
  status: "idle" | "running" | "succeeded" | "failed";
  target_version: string | null;
  message: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface UpdatesSummary {
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  checked_at: string | null;
  release_url: string | null;
  upgrading: boolean;
}

export interface UpdatesResponse extends UpdatesSummary {
  latest: ReleaseEntry | null;
  releases: ReleaseEntry[];
  upgrade_state: UpgradeState;
  enabled: boolean;
  error: string | null;
}

export interface OverviewResponse {
  version?: string;
  updates?: UpdatesSummary;
  ui_build?: string | null;
  agents: {
    running: number;
    max_concurrency: number;
    max_concurrency_limit?: number;
    max_concurrency_per_project: number;
    queued: number;
    rate_limited: number;
    completed: number;
    failed: number;
    cancelled: number;
    counts_by_status: Record<string, number>;
  };
  periods: Record<string, TokenBreakdown & { runs: number }>;
  by_model: AnalyticsRow[];
  by_project: AnalyticsRow[];
  provider_quotas?: Record<ProviderId, ProviderQuota>;
  provider_auth?: Record<ProviderId, ProviderAuth> | null;
  claude_subscription_auth: Omit<ProviderAuth, "provider" | "label"> | null;
  antigravity_orchestrator_usage: QuotaUsage;
  billing_policy: {
    prefer_subscription: boolean;
    allow_paid_api: boolean;
    allow_auto_fallback_to_paid: boolean;
    wait_and_resume_on_rate_limit: boolean;
  };
  warnings: Array<{ level: string; code: string; message: string }>;
  telemetry_policy: {
    passive_only: boolean;
    ai_summary_enabled: boolean;
  };
}

export interface CostAnalyticsResponse {
  subscription_fixed_monthly_usd: Record<string, number | null>;
  api_payg_actual_usd: { month: number; all_time: number };
  estimated_api_equivalent_usd: {
    today: number;
    week: number;
    month: number;
    all_time: number;
    note: string;
  };
  actual_extra_billing_usd: { status: string; value: number | null; note: string };
  plan_limits_and_resets: {
    providers?: Record<ProviderId, ProviderQuota>;
    antigravity: QuotaUsage;
    claude_recent_limit_events: Array<{
      provider: string;
      scope: string;
      reset_at: string | null;
      message: string;
      observed_at: string;
    }>;
    claude_plan_quota: { status: string; note: string };
  };
  auth_and_models: Array<{
    name: string;
    provider: string;
    canonical_model_id: string;
    role: string;
    enabled: boolean;
    billing_mode: string;
    auth_status?: { ok: boolean; auth_method: string; reason: string } | null;
  }>;
  billing_policy?: { extra_usage_check_url?: string };
  by_project: AnalyticsRow[];
  by_model: AnalyticsRow[];
}

export interface OrchestrationNode {
  id: string;
  kind: "orchestrator" | "agent";
  label: string;
  task_id?: string;
  status: string;
  model: string;
  project: string;
  /** Agent: its work branch. Orchestrator: the latest branch it delegated from. */
  branch_name?: string | null;
  /** Orchestrator only: every branch it delegated from, latest first. */
  branches?: string[];
  /** Orchestrator only. */
  session_id?: string | null;
  agent_count?: number;
  running_count?: number;
  last_activity_at?: string;
  lifecycle?: "live" | "ended";
  total_tokens?: number;
  latest_activity?: string | null;
  error_code?: string | null;
  rate_limit_reset_at?: string | null;
}

export interface OrchestrationEdge {
  source: string;
  target: string;
  relation: "delegated" | "follow_up" | "depends_on";
}

export interface OrchestrationGraph {
  nodes: OrchestrationNode[];
  edges: OrchestrationEdge[];
  total_orchestrators: number;
  shown_orchestrators: number;
  has_more: boolean;
  /** Every project with a task, regardless of filters. */
  available_projects: string[];
}

export type OrchestrationScope = "active" | "live_recent" | "all";

export interface OrchestrationQuery {
  scope: OrchestrationScope;
  projects: string[];
  q: string;
  orchestratorLimit: number;
}

export type ArtifactDecision = "ok" | "ng" | "comment" | "submitted";
export type ArtifactStatus = "pending" | "ok" | "ng" | "submitted" | "info";

export interface ArtifactSummary {
  archived_at?: string | null;
  terminal_id?: string | null;
  artifact_id: string;
  title: string;
  project_name: string;
  task_id: string | null;
  format: "markdown" | "html" | "svg";
  summary: string;
  requires_response: boolean;
  interactive: boolean;
  status: ArtifactStatus;
  response_count: number;
  url: string;
  local_url: string;
  created_at: string;
  updated_at: string;
}

export interface ArtifactAttachment {
  filename: string;
  original_name: string;
  content_type: string;
  size: number;
  local_path: string;
  url: string;
}

export interface ArtifactResponseItem {
  response_id: string;
  decision: ArtifactDecision;
  comment: string;
  attachments: ArtifactAttachment[];
  /** Raw JSON from a custom form; null when the response has none. */
  payload: unknown;
  created_at: string;
}

/** A file uploaded on its own through window.overtone.uploadFile. */
export interface ArtifactFile {
  file_id: string;
  filename: string;
  original_name: string;
  content_type: string;
  size_bytes: number;
  local_path: string;
  url: string;
  created_at?: string;
}

export interface ArtifactDetail extends ArtifactSummary {
  content: string;
  responses: ArtifactResponseItem[];
  files: ArtifactFile[];
}

export type Artifact = ArtifactDetail;

export type TerminalPreset = "shell" | "agy" | "claude" | "codex";

export interface DirectoryEntry {
  name: string;
  path: string;
  readable: boolean;
  writable: boolean;
  is_git_repo: boolean;
  is_symlink: boolean;
}

export interface DirectoryListing {
  path: string;
  display_path: string;
  parent: string | null;
  home: string;
  can_create: boolean;
  requested_missing: boolean;
  entries: DirectoryEntry[];
  total_entries: number;
  truncated: boolean;
}

export interface TerminalFile {
  kind: "image" | "video" | "audio" | "pdf" | "html" | "markdown" | "text" | "binary" | "directory";
  path: string;
  display_path: string;
  name: string;
  size: number;
  mime_type: string;
  text: string | null;
  truncated: boolean;
  line_start: number | null;
  line_end: number | null;
  raw_url: string;
  download_url: string;
  entries?: { name: string; path: string; is_dir: boolean; size: number | null }[];
}

export interface TranscriptConversation {
  conversation_id: string;
  provider: Exclude<TerminalPreset, "shell">;
  title: string;
  updated_at: string;
}

export interface TranscriptMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  timestamp?: string | null;
  model?: string | null;
  thinking?: string | null;
  tools?: string[];
}

export interface TerminalTranscriptResponse {
  terminal_id: string;
  provider: TranscriptConversation["provider"] | null;
  conversation_id: string | null;
  title: string;
  updated_at: string | null;
  conversations: TranscriptConversation[];
  messages: TranscriptMessage[];
  total_messages: number;
  truncated: boolean;
}

export interface TerminalUploadItem {
  filename: string;
  display_name: string;
  local_path: string;
  size: number;
  mime_type: string;
  is_image: boolean;
  created_at: string;
  url: string;
  terminal_id?: string | null;
  project_name?: string | null;
  terminal_title?: string | null;
}

export interface TerminalsResponse {
  count: number;
  terminals: TerminalSession[];
  server_time: string;
  available_presets?: Record<TerminalPreset, { installed: boolean; binary: string }>;
}

export interface TerminalSession {
  conversation_title?: string | null;
  terminal_id: string;
  preset: TerminalPreset;
  cwd: string;
  title: string;
  project_name: string;
  /** null outside a Git repository. */
  branch: string | null;
  last_output_at: string;
  pid: number;
  cols: number;
  rows: number;
  created_at: string;
  status: "running" | "exited";
  exit_code: number | null;
}

/** JSON text frames from WS /ws/terminals/{id}; PTY output itself arrives as binary frames. */
export type TerminalMessage =
  | { type: "exit"; exit_code: number | null }
  | { type: "pong" }
  | { type: "error"; error: string };

/** SSE `notification` event, raised by agent hooks. */
export interface HookNotification {
  kind: "notification";
  notification_id: string;
  event: string;
  title: string;
  message: string;
  source: string;
  terminal_id: string;
  cwd: string;
  created_at: string;
}

export type CleanupTarget = "uploads" | "artifacts" | "worktrees";

interface StorageItem {
  bytes: number;
  count: number;
}

export interface StorageSummary {
  total_bytes: number;
  items: {
    uploads: StorageItem;
    artifacts: StorageItem & { responded_count: number };
    worktrees: StorageItem & { removable_count: number };
    database: { bytes: number };
    tasks_logs: StorageItem;
  };
}

export interface CleanupRequest {
  targets: CleanupTarget[];
  older_than_days: number | null;
  responded_only: boolean;
  dry_run: boolean;
}

export interface CleanupResult {
  dry_run: boolean;
  freed_bytes: number;
  removed: Record<CleanupTarget | "branches", number>;
  details: string[];
}
