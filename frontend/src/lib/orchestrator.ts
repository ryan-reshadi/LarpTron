import { apiFetch } from './api';
import { timeZoneHeaders } from './timezone';

/** Shared client for the OpenUltron control plane (`/api/...`). */

export interface OrchestratorConversation {
  speech_muted?: boolean;
  conversation_id: string;
  title: string;
  profile?: string;
  project_path?: string;
  status?: string;
  revision?: number;
  summary?: string;
  created_at?: number;
  updated_at?: number;
}

export interface AnswerSource {
  title: string;
  url: string;
}

export interface OrchestratorMessage {
  sources?: AnswerSource[];
  message_id: string;
  conversation_id: string;
  seq: number;
  role: 'user' | 'assistant' | 'system' | string;
  content: string;
  modality?: string;
  state?: string;
  request_id?: string;
  reply_to?: string;
  work_item_ids?: string[];
  run_ids?: string[];
  task_ids?: string[];
  mission_ids?: string[];
  error?: string;
  created_at?: number;
  updated_at?: number;
  /** Client-only flag for optimistic messages. */
  optimistic?: boolean;
}

export interface WorkItem {
  work_item_id: string;
  conversation_id: string;
  title: string;
  description: string;
  runnable: boolean;
  state: string;
  due_at: string;
  timezone: string;
  priority: number;
  dependencies: string[];
  acceptance_criteria: string[];
  risk: string;
  permissions: string[];
  project_path: string;
  version: number;
  origin_message_id: string;
  latest_run_id: string;
  created_at: number;
  updated_at: number;
}

export interface AgentRun {
  run_id: string;
  mission_id: string;
  work_item_id: string;
  sequence: number;
  conversation_id: string;
  project_path: string;
  goal: string;
  state: string;
  plan: Array<Record<string, unknown>>;
  acceptance_criteria: string[];
  priority: number;
  workspace_id: string;
  base_revision: string;
  revision: number;
  attempts: number;
  blocked_reason: string;
  resume_state: string;
  result: Record<string, unknown>;
  metadata: Record<string, unknown>;
  created_at: number;
  updated_at: number;
}

export interface OrchestratorNotification {
  notification_id: string;
  conversation_id: string;
  run_id: string;
  mission_id: string;
  work_item_id: string;
  status: string;
  title: string;
  summary: string;
  body: string;
  data: Record<string, unknown>;
  read: boolean;
  read_at: number;
  created_at: number;
}

export interface ConversationDetail {
  conversation: OrchestratorConversation;
  messages: OrchestratorMessage[];
  work_items: WorkItem[];
  runs: AgentRun[];
}

export interface SendMessageResult {
  message: OrchestratorMessage;
  state: string;
  reply: string;
  acknowledgement: string;
  request_id: string;
  queued: boolean;
  work_item_id: string;
  run_id: string;
  task_id: string;
  mission_id: string;
  data: Record<string, unknown> & { assistant_message?: OrchestratorMessage; question_pending?: boolean };
}

export interface WorkItemDetail {
  work_item: WorkItem;
  runs: AgentRun[];
  notifications?: OrchestratorNotification[];
  reply?: string;
  run_id?: string;
}

export type QueueGroup = 'in_progress' | 'queued' | 'waiting' | 'open';

export interface QueueRow {
  id: string;
  title: string;
  run_id: string;
  status: QueueGroup;
  stage: string;
  reason: string;
  available_at: number | null;
  updated_at: number;
}

export interface WorkQueue {
  groups: Record<QueueGroup, { total: number; page: number; rows: QueueRow[] }>;
  limit: number;
}

export interface RunDetail {
  mission: AgentRun;
  work_item?: WorkItem;
  notifications?: OrchestratorNotification[];
  tasks?: Array<{ task_id: string; title: string; state: string }>;
  audit?: Array<Record<string, unknown>>;
}

export interface OrchestratorStatus {
  started?: boolean;
  runtime?: string;
  counts?: Record<string, number>;
  lanes?: Record<string, { queued: number; running: number }>;
  zero_spend?: Record<string, unknown>;
  notifications?: { unread: number; total: number };
  local_interpretation?: Record<string, unknown>;
  speech?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ProvidersResponse {
  models?: Array<Record<string, unknown>>;
  zero_spend?: Record<string, unknown>;
  runtime?: string;
  models_path?: string;
}

export interface NotificationList {
  notifications: OrchestratorNotification[];
  unread: number;
}

export const CONVERSATION_STORAGE_KEY = 'openultron.conversation_id';
export const NEW_CONVERSATION_EVENT = 'openultron:new-conversation';
export const SWITCH_CONVERSATION_EVENT = 'openultron:switch-conversation';

export async function orchestratorRequest<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const res = await apiFetch(path, init);
  if (!res.ok) {
    let detail = '';
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === 'string') detail = body.detail;
      else if (Array.isArray(body.detail)) {
        detail = body.detail
          .map((entry) =>
            entry && typeof entry === 'object' && 'msg' in entry
              ? String((entry as { msg: unknown }).msg)
              : '',
          )
          .filter(Boolean)
          .join('; ');
      } else if (body.detail) {
        detail = JSON.stringify(body.detail);
      }
    } catch {
      // Non-JSON response; keep the status-only message.
    }
    throw new Error(detail || `Request failed (${res.status})`);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

function jsonRequest(method: string, body?: unknown, headers: Record<string, string> = {}): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json', ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  };
}

export function newMessageId(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
    return `msg-${crypto.randomUUID()}`;
  }
  return `msg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function newClientId(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
    return crypto.randomUUID();
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function storedConversationId(): string {
  try {
    return localStorage.getItem(CONVERSATION_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

export function rememberConversationId(id: string): void {
  try {
    if (id) localStorage.setItem(CONVERSATION_STORAGE_KEY, id);
    else localStorage.removeItem(CONVERSATION_STORAGE_KEY);
  } catch {
    // private mode: keep the id in memory only
  }
}

/** Create a new conversation even when no chat/voice view is mounted. */
export async function requestNewConversation(): Promise<void> {
  try {
    const created = await orchestratorApi.createConversation();
    requestSwitchConversation(created.conversation_id);
  } catch {
    // Creation failed (for example offline): ask any mounted session to retry.
    window.dispatchEvent(new Event(NEW_CONVERSATION_EVENT));
  }
}

export function requestSwitchConversation(conversationId: string): void {
  rememberConversationId(conversationId);
  window.dispatchEvent(
    new CustomEvent<string>(SWITCH_CONVERSATION_EVENT, {
      detail: conversationId,
    }),
  );
}

export const orchestratorApi = {
  status: () => orchestratorRequest<OrchestratorStatus>('/api/status'),
  workspaceDefault: () =>
    orchestratorRequest<{ project_root: string; default_project?: string; runtime?: string }>(
      '/api/workspace/default',
    ),
  localModel: (probe = false) =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/local-model${probe ? '?probe=true' : ''}`,
    ),
  providers: () => orchestratorRequest<ProvidersResponse>('/api/providers'),
  audit: (params: { run_id?: string; conversation_id?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.run_id) query.set('run_id', params.run_id);
    if (params.conversation_id) query.set('conversation_id', params.conversation_id);
    query.set('limit', String(params.limit ?? 150));
    return orchestratorRequest<{ events: Array<Record<string, unknown>> }>(
      `/api/audit?${query.toString()}`,
    );
  },

  listConversations: (limit = 60) =>
    orchestratorRequest<{ conversations: OrchestratorConversation[] }>(
      `/api/conversations?limit=${limit}`,
    ),
  createConversation: (title = '', projectPath = '') =>
    orchestratorRequest<OrchestratorConversation>(
      '/api/conversations',
      jsonRequest('POST', { title, project_path: projectPath }),
    ),
  getConversation: (conversationId: string) =>
    orchestratorRequest<ConversationDetail>(
      `/api/conversations/${encodeURIComponent(conversationId)}`,
    ),
  recentMessages: (conversationId: string) =>
    orchestratorRequest<{ messages: OrchestratorMessage[] }>(
      `/api/conversations/${encodeURIComponent(conversationId)}/messages?limit=32`,
    ),
  sendMessage: (
    conversationId: string,
    payload: { text: string; message_id?: string; source?: string },
  ) =>
    orchestratorRequest<SendMessageResult>(
      `/api/conversations/${encodeURIComponent(conversationId)}/messages`,
      jsonRequest('POST', payload, timeZoneHeaders()),
    ),
  sendSpeech: (conversationId: string, transcript: string, messageId: string) =>
    orchestratorRequest<SendMessageResult | { state: 'muted'; reason: string }>(
      `/api/conversations/${encodeURIComponent(conversationId)}/speech`,
      jsonRequest('POST', { transcript, message_id: messageId }, timeZoneHeaders()),
    ),

  listWorkItems: (params: { conversation_id?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.conversation_id) query.set('conversation_id', params.conversation_id);
    query.set('limit', String(params.limit ?? 100));
    return orchestratorRequest<{ work_items: WorkItem[] }>(
      `/api/work-items?${query.toString()}`,
    );
  },
  workQueue: (pages: Partial<Record<QueueGroup, number>>) => {
    const query = new URLSearchParams();
    for (const [name, page] of Object.entries(pages)) query.set(name, String(page));
    return orchestratorRequest<WorkQueue>(`/api/work-queue?${query}`);
  },
  getWorkItem: (workItemId: string) =>
    orchestratorRequest<WorkItemDetail>(
      `/api/work-items/${encodeURIComponent(workItemId)}`,
    ),
  createWorkItem: (payload: Record<string, unknown>) =>
    orchestratorRequest<WorkItemDetail>(
      '/api/work-items',
      jsonRequest('POST', payload),
    ),
  updateWorkItem: (workItemId: string, payload: Record<string, unknown>) =>
    orchestratorRequest<WorkItemDetail>(
      `/api/work-items/${encodeURIComponent(workItemId)}`,
      jsonRequest('PATCH', payload),
    ),
  runWorkItem: (workItemId: string) =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/work-items/${encodeURIComponent(workItemId)}/run`,
      jsonRequest('POST'),
    ),
  cancelWorkItem: (workItemId: string, reason = '') =>
    orchestratorRequest<WorkItemDetail>(
      `/api/work-items/${encodeURIComponent(workItemId)}/cancel`,
      jsonRequest('POST', { reason }),
    ),

  listRuns: (params: { conversation_id?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.conversation_id) query.set('conversation_id', params.conversation_id);
    query.set('limit', String(params.limit ?? 100));
    return orchestratorRequest<{ runs: AgentRun[] }>(
      `/api/runs?${query.toString()}`,
    );
  },
  getRun: (runId: string) =>
    orchestratorRequest<RunDetail>(`/api/runs/${encodeURIComponent(runId)}`),
  approveRun: (runId: string, reason = '') =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/runs/${encodeURIComponent(runId)}/approve`,
      jsonRequest('POST', { reason }),
    ),
  rejectRun: (runId: string, reason = '') =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/runs/${encodeURIComponent(runId)}/reject`,
      jsonRequest('POST', { reason }),
    ),
  cancelRun: (runId: string, reason = '') =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/runs/${encodeURIComponent(runId)}/cancel`,
      jsonRequest('POST', { reason }),
    ),
  pauseRun: (runId: string) =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/runs/${encodeURIComponent(runId)}/pause`,
      jsonRequest('POST'),
    ),
  resumeRun: (runId: string) =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/runs/${encodeURIComponent(runId)}/resume`,
      jsonRequest('POST'),
    ),

  listNotifications: (conversationId = '', limit = 80) => {
    const query = new URLSearchParams();
    if (conversationId) query.set('conversation_id', conversationId);
    query.set('limit', String(limit));
    return orchestratorRequest<NotificationList>(
      `/api/notifications?${query.toString()}`,
    );
  },
  markNotificationRead: (notificationId: string) =>
    orchestratorRequest<Record<string, unknown>>(
      `/api/notifications/${encodeURIComponent(notificationId)}/read`,
      jsonRequest('POST'),
    ),
};
