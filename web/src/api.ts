import type {
  AgentDetail,
  AgentSummary,
  Artifact,
  ArtifactDecision,
  ArtifactFile,
  ArtifactSummary,
  CleanupRequest,
  CleanupResult,
  StorageSummary,
  CostAnalyticsResponse,
  QuotaHistoryResponse,
  OrchestrationGraph,
  OrchestrationQuery,
  ModelEntry,
  ModelsResponse,
  OverviewResponse,
  TerminalsResponse,
  UpdatesResponse,
  UpgradeState,
  DirectoryListing,
  TerminalFile,
  TerminalPreset,
  TerminalSession,
  TerminalUploadItem,
  TerminalTranscriptResponse,
} from "./types";

/** An error response, with the server's 'error_code' and the whole body. */
export class ApiError extends Error {
  readonly code: string;
  constructor(message: string, readonly status: number, readonly payload: Record<string, unknown>) {
    super(message);
    this.code = typeof payload.error_code === "string" ? payload.error_code : "";
  }
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  const text = await res.text();
  let data: unknown = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    throw new Error(`HTTP ${res.status}: Expected a JSON response (${url})`);
  }
  if (!res.ok) {
    const payload = (data ?? {}) as Record<string, unknown>;
    const message = payload.error;
    // Keep the status for outage grouping even when a gateway sends JSON.
    if (res.status >= 500 && typeof message === "string" && message && !message.startsWith(`HTTP ${res.status}`)) {
      throw new ApiError(`HTTP ${res.status}: ${message}`, res.status, payload);
    }
    throw new ApiError(typeof message === "string" && message ? message : `HTTP ${res.status}`, res.status, payload);
  }
  return data as T;
}

export interface ArtifactUpload {
  filename: string;
  content_type: string;
  data_base64: string;
}

export interface ControlResponse {
  task_id: string;
  status: string;
  cancelled?: boolean;
  message?: string;
}

export const api = {
  setConcurrency: (max_concurrency: number) =>
    fetchJson<{ max_concurrency: number; max_concurrency_limit: number; running: number }>("/api/system/concurrency", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ max_concurrency }),
    }),
  getUpdates: (refresh = false) =>
    fetchJson<UpdatesResponse>(`/api/system/updates${refresh ? "?refresh=true" : ""}`),
  startUpgrade: () => fetchJson<UpgradeState>("/api/system/upgrade", { method: "POST" }),
  /** `checkAuth=false` skips the `claude auth status` subprocess; the response then has no auth info. */
  getOverview: (includeLiveAuth = true, refresh = false) => {
    const query = new URLSearchParams({ include_live_auth: String(includeLiveAuth) });
    if (!includeLiveAuth) query.set("check_auth", "false"); // Older daemons
    if (refresh) query.set("refresh", "true");
    return fetchJson<OverviewResponse>(`/api/overview?${query}`);
  },
  getModels: (refresh = false) =>
    fetchJson<ModelsResponse>(`/api/models?check_auth=true&refresh=${refresh}`),
  setModelEnabled: (name: string, enabled: boolean) => api.updateModel(name, { enabled }),
  updateModel: (name: string, patch: { enabled?: boolean; role?: string | null }) =>
    fetchJson<ModelEntry>(`/api/models/${encodeURIComponent(name)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    }),
  resetModels: (model?: string) =>
    fetchJson<{ reset: true; models: ModelEntry[] }>("/api/models/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    }),
  getAgents: (params?: { status?: string; model?: string; project?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.status) q.set("status", params.status);
    if (params?.model) q.set("model", params.model);
    if (params?.project) q.set("project", params.project);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return fetchJson<{ count: number; agents: AgentSummary[] }>(`/api/agents${qs ? `?${qs}` : ""}`);
  },
  getAgentDetail: (taskId: string) => fetchJson<AgentDetail>(`/api/agents/${encodeURIComponent(taskId)}`),
  getAgentDiff: (taskId: string) =>
    fetchJson<{ task_id: string; diff: string; available: boolean }>(
      `/api/agents/${encodeURIComponent(taskId)}/diff`
    ),
  getAgentLogs: (taskId: string) =>
    fetchJson<{ task_id: string; log: string; available: boolean }>(
      `/api/agents/${encodeURIComponent(taskId)}/logs`
    ),
  cancelAgent: (taskId: string) =>
    fetchJson<ControlResponse>(`/api/agents/${encodeURIComponent(taskId)}/cancel`, { method: "POST" }),
  retryAgent: (taskId: string, force = false) =>
    fetchJson<ControlResponse>(`/api/agents/${encodeURIComponent(taskId)}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
    }),
  resumeAgent: (taskId: string) =>
    fetchJson<ControlResponse>(`/api/agents/${encodeURIComponent(taskId)}/resume`, { method: "POST" }),
  getCostAnalytics: () => fetchJson<CostAnalyticsResponse>("/api/analytics/cost"),
  getQuotaHistory: () => fetchJson<QuotaHistoryResponse>("/api/analytics/quota-history"),
  getOrchestration: (query: OrchestrationQuery) => {
    const params = new URLSearchParams({
      scope: query.scope,
      orchestrator_limit: String(query.orchestratorLimit),
    });
    for (const project of query.projects) params.append("project", project);
    if (query.q) params.set("q", query.q);
    return fetchJson<OrchestrationGraph>(`/api/orchestration?${params}`);
  },
  getStorageSummary: () => fetchJson<StorageSummary>("/api/storage/summary"),
  cleanupStorage: (body: CleanupRequest) =>
    fetchJson<CleanupResult>("/api/storage/cleanup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  deleteArtifact: (id: string) =>
    fetchJson<{ deleted: boolean; artifact_id: string; freed_bytes: number }>(
      `/api/artifacts/${encodeURIComponent(id)}`,
      { method: "DELETE" }
    ),
  getArtifacts: (pendingOnly = false, includeArchived = false) =>
    fetchJson<{ count: number; artifacts: ArtifactSummary[] }>(
      `/api/artifacts?limit=500${pendingOnly ? "&pending_only=true" : ""}${includeArchived ? "&include_archived=true" : ""}`
    ),
  setArtifactArchived: (id: string, archived: boolean) =>
    fetchJson<Artifact>(`/api/artifacts/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archived }),
    }),
  getArtifact: (artifactId: string) => fetchJson<Artifact>(`/api/artifacts/${encodeURIComponent(artifactId)}`),
  addArtifactResponse: (
    artifactId: string,
    body: {
      decision?: ArtifactDecision;
      comment: string;
      attachments: ArtifactUpload[];
      payload?: unknown;
    }
  ) =>
    fetchJson<Artifact>(`/api/artifacts/${encodeURIComponent(artifactId)}/responses`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  uploadArtifactFile: (artifactId: string, body: ArtifactUpload) =>
    fetchJson<ArtifactFile>(`/api/artifacts/${encodeURIComponent(artifactId)}/files`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  browseDirectories: (path?: string, showHidden = false, signal?: AbortSignal) => {
    const query = new URLSearchParams({ show_hidden: String(showHidden) });
    if (path) query.set("path", path);
    return fetchJson<DirectoryListing>(`/api/terminals/directories?${query}`, { signal });
  },
  createDirectory: (parent: string, name: string) =>
    fetchJson<{ path: string; display_path: string; name: string }>("/api/terminals/directories", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ parent, name }),
    }),
  getTerminals: () => fetchJson<TerminalsResponse>("/api/terminals"),
  getTerminalFile: (terminalId: string, path: string, signal: AbortSignal) =>
    fetchJson<TerminalFile>(
      `/api/terminals/${encodeURIComponent(terminalId)}/file/meta?path=${encodeURIComponent(path)}`, { signal }
    ),
  getTerminalTranscript: (terminalId: string, { conversationId, limit }: { conversationId?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (conversationId) query.set("conversation_id", conversationId);
    if (limit !== undefined) query.set("limit", String(limit));
    return fetchJson<TerminalTranscriptResponse>(
      `/api/terminals/${encodeURIComponent(terminalId)}/transcript${query.size ? `?${query}` : ""}`
    );
  },
  createTerminal: (body: {
    preset?: TerminalPreset; cwd?: string; cols?: number; rows?: number; title?: string; create_cwd?: boolean;
  }) =>
    fetchJson<TerminalSession>("/api/terminals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  renameTerminal: (terminalId: string, title: string) =>
    fetchJson<TerminalSession>(`/api/terminals/${encodeURIComponent(terminalId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    }),
  deleteTerminal: (terminalId: string) =>
    fetchJson<TerminalSession>(`/api/terminals/${encodeURIComponent(terminalId)}`, { method: "DELETE" }),
  getTerminalUploads: (terminalId?: string) => {
    const query = terminalId ? `?terminal_id=${encodeURIComponent(terminalId)}` : "";
    return fetchJson<{ count: number; uploads: TerminalUploadItem[] }>(`/api/terminals/uploads${query}`);
  },
  deleteTerminalUpload: (filename: string) =>
    fetchJson<{ deleted: boolean; filename: string; freed_bytes: number }>(
      `/api/terminals/uploads/${encodeURIComponent(filename)}`, { method: "DELETE" }
    ),
  uploadTerminalFile: (
    file: File,
    meta?: { terminalId?: string | null; projectName?: string | null; terminalTitle?: string | null }
  ) => {
    const headers: Record<string, string> = { "Content-Type": "application/octet-stream" };
    if (file.name) headers["X-Upload-Filename"] = encodeURIComponent(file.name);
    if (file.type) headers["X-Upload-Mime-Type"] = file.type;
    if (meta?.terminalId) headers["X-Upload-Terminal-Id"] = meta.terminalId;
    if (meta?.projectName) headers["X-Upload-Project-Name"] = encodeURIComponent(meta.projectName);
    if (meta?.terminalTitle) headers["X-Upload-Terminal-Title"] = encodeURIComponent(meta.terminalTitle);
    return fetchJson<TerminalUploadItem>("/api/terminals/uploads", {
      method: "POST",
      headers,
      body: file,
    });
  },
  terminalSocketUrl: (terminalId: string) =>
    `${window.location.protocol === "https:" ? "wss:" : "ws:"}//${window.location.host}/ws/terminals/${encodeURIComponent(terminalId)}`,
  usageExportUrl: (format: "csv" | "json") => `/api/analytics/usage/export?format=${format}`,
};

export function formatBytes(bytes: number): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (bytes >= 1024 && i < units.length - 1) {
    bytes /= 1024;
    i++;
  }
  return `${bytes.toLocaleString("en-US", { maximumFractionDigits: 1 })} ${units[i]}`;
}

export function formatUsd(n: number | null | undefined): string {
  if (n == null) return "N/A";
  return `$${n.toFixed(4)}`;
}

export function formatElapsed(startIso: string | null, endIso: string | null): string {
  if (!startIso) return "—";
  const start = Date.parse(startIso);
  if (Number.isNaN(start)) return "—";
  const end = endIso ? Date.parse(endIso) : Date.now();
  const sec = Math.max(0, Math.floor((end - start) / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
  }
  return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-GB", {
    month: "short",
    day: "2-digit",
    hourCycle: "h23",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}
