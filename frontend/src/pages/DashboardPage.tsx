import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Bell,
  BellOff,
  Check,
  CheckCircle2,
  Circle,
  Clock,
  Cpu,
  ListTodo,
  Loader2,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Square,
  Volume2,
} from 'lucide-react';
import { orchestratorApi } from '../lib/orchestrator';
import { WorkQueuePanel } from '../components/Dashboard/WorkQueuePanel';
import type {
  AgentRun,
  OrchestratorNotification,
  OrchestratorStatus,
  WorkItem,
} from '../lib/orchestrator';
import { useSpeechStore } from '../lib/speechController';

const TERMINAL_RUN_STATES = new Set(['accepted', 'rejected', 'cancelled', 'failed']);
const TERMINAL_ITEM_STATES = new Set(['done', 'cancelled']);

function msg(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatStamp(seconds?: number): string {
  if (!seconds) return '';
  return new Date(seconds * 1000).toLocaleString([], {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function badgeStyle(state: string): { color: string; bg: string; border: string } {
  if (['accepted', 'done', 'completed'].includes(state)) {
    return {
      color: 'var(--color-success)',
      bg: 'color-mix(in srgb, var(--color-success) 12%, transparent)',
      border: 'color-mix(in srgb, var(--color-success) 40%, transparent)',
    };
  }
  if (['failed', 'rejected', 'cancelled'].includes(state)) {
    return {
      color: 'var(--color-error)',
      bg: 'color-mix(in srgb, var(--color-error) 10%, transparent)',
      border: 'color-mix(in srgb, var(--color-error) 40%, transparent)',
    };
  }
  if (['awaiting_user_approval', 'paused', 'needs_clarification', 'blocked_permission', 'blocked_resource', 'blocked_provider_unavailable'].includes(state)) {
    return {
      color: 'var(--color-warning, #d99a2b)',
      bg: 'color-mix(in srgb, var(--color-warning, #d99a2b) 12%, transparent)',
      border: 'color-mix(in srgb, var(--color-warning, #d99a2b) 40%, transparent)',
    };
  }
  if (['running', 'planning', 'in_progress', 'queued', 'scheduled', 'ready'].includes(state)) {
    return {
      color: 'var(--color-accent)',
      bg: 'var(--color-accent-subtle)',
      border: 'var(--color-border)',
    };
  }
  return {
    color: 'var(--color-text-secondary)',
    bg: 'var(--color-bg-secondary)',
    border: 'var(--color-border)',
  };
}

function StateBadge({ state }: { state: string }) {
  const style = badgeStyle(state);
  return (
    <span
      className="inline-flex shrink-0 items-center rounded-full px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide"
      style={{ color: style.color, background: style.bg, border: `1px solid ${style.border}` }}
    >
      {state.replace(/_/g, ' ')}
    </span>
  );
}

function ActionButton({
  children,
  onClick,
  disabled,
  tone = 'neutral',
  title,
}: {
  children: React.ReactNode;
  onClick: () => void;
  disabled?: boolean;
  tone?: 'neutral' | 'primary' | 'danger';
  title?: string;
}) {
  const color =
    tone === 'danger'
      ? 'var(--color-error)'
      : tone === 'primary'
        ? 'var(--color-accent)'
        : 'var(--color-text-secondary)';
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={title}
      className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
      style={{
        color,
        border: `1px solid ${tone === 'danger' ? color : 'var(--color-border)'}`,
        background: tone === 'primary' ? 'var(--color-accent-subtle)' : 'var(--color-bg-secondary)',
      }}
    >
      {children}
    </button>
  );
}

function Card({
  title,
  icon,
  count,
  children,
}: {
  title: string;
  icon: React.ReactNode;
  count?: number;
  children: React.ReactNode;
}) {
  return (
    <section
      className="rounded-xl p-4"
      style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
    >
      <div className="mb-3 flex items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--color-text)' }}>
          <span style={{ color: 'var(--color-accent)' }}>{icon}</span>
          {title}
        </h2>
        {count !== undefined && (
          <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            {count}
          </span>
        )}
      </div>
      {children}
    </section>
  );
}

export function DashboardPage() {
  const [queueRefresh, setQueueRefresh] = useState(0);
  const [workItems, setWorkItems] = useState<WorkItem[]>([]);
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [notifications, setNotifications] = useState<OrchestratorNotification[]>([]);
  const [status, setStatus] = useState<OrchestratorStatus | null>(null);
  const [localModel, setLocalModel] = useState<Record<string, unknown> | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [loading, setLoading] = useState(true);
  const [newTitle, setNewTitle] = useState('');
  const [newRunnable, setNewRunnable] = useState(false);
  const [newProjectPath, setNewProjectPath] = useState('');
  const [defaultProject, setDefaultProject] = useState('');
  const [editingPathId, setEditingPathId] = useState('');
  const [editPathValue, setEditPathValue] = useState('');
  const defaultLoadedRef = useRef(false);

  const speechStatus = useSpeechStore((s) => s.status);
  const speechText = useSpeechStore((s) => s.text);
  const speechSentence = useSpeechStore((s) => s.sentence);
  const speechError = useSpeechStore((s) => s.error);
  const pauseSpeech = useSpeechStore((s) => s.pause);
  const resumeSpeech = useSpeechStore((s) => s.resume);
  const stopSpeech = useSpeechStore((s) => s.stop);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setQueueRefresh(value => value + 1);
    try {
      const [items, runList, notes, statusData, model, workspace] = await Promise.all([
        orchestratorApi.listWorkItems({ limit: 150 }),
        orchestratorApi.listRuns({ limit: 150 }),
        orchestratorApi.listNotifications('', 80),
        orchestratorApi.status().catch(() => null),
        orchestratorApi.localModel().catch(() => null),
        orchestratorApi.workspaceDefault().catch(() => null),
      ]);
      setWorkItems(items.work_items);
      setRuns(runList.runs);
      setNotifications(notes.notifications);
      if (statusData) setStatus(statusData);
      if (model) setLocalModel(model);
      if (workspace && !defaultLoadedRef.current) {
        defaultLoadedRef.current = true;
        const fallback = workspace.default_project || '';
        setDefaultProject(fallback);
        setNewProjectPath((current) => current || fallback);
      }
      if (!quiet) setError('');
    } catch (err) {
      if (!quiet) setError(msg(err));
    } finally {
      if (!quiet) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const interval = window.setInterval(() => void load(true), 1800);
    return () => window.clearInterval(interval);
  }, [load]);

  const act = async (key: string, action: () => Promise<unknown>): Promise<boolean> => {
    setBusy(key);
    setError('');
    try {
      await action();
      await load();
      return true;
    } catch (err) {
      setError(msg(err));
      return false;
    } finally {
      setBusy('');
    }
  };

  const createItem = async (event: React.FormEvent) => {
    event.preventDefault();
    const title = newTitle.trim();
    if (!title) return;
    const projectPath = newProjectPath.trim();
    await act('create', () =>
      orchestratorApi.createWorkItem({
        title,
        runnable: newRunnable,
        ...(projectPath ? { project_path: projectPath } : {}),
      }),
    );
    setNewTitle('');
    setNewRunnable(false);
    setNewProjectPath(defaultProject);
  };

  const startEditPath = (item: WorkItem) => {
    setEditingPathId(item.work_item_id);
    setEditPathValue(item.project_path || defaultProject || '');
  };

  const savePath = async (item: WorkItem) => {
    const projectPath = editPathValue.trim();
    const ok = await act(`path-${item.work_item_id}`, () =>
      orchestratorApi.updateWorkItem(item.work_item_id, {
        project_path: projectPath,
        expected_version: item.version,
      }),
    );
    if (ok) {
      setEditingPathId('');
      setEditPathValue('');
    }
  };

  const runsByItem = useMemo(() => {
    const map = new Map<string, AgentRun[]>();
    for (const run of runs) {
      const list = map.get(run.work_item_id) || [];
      list.push(run);
      map.set(run.work_item_id, list);
    }
    return map;
  }, [runs]);

  const runsById = useMemo(() => new Map(runs.map((run) => [run.run_id, run])), [runs]);
  const unread = notifications.filter((note) => !note.read).length;
  const zeroSpend = (status?.zero_spend || {}) as Record<string, unknown>;
  const localInfo = (localModel || status?.local_interpretation || {}) as Record<string, unknown>;
  const localModelName =
    typeof localInfo.model === 'string'
      ? localInfo.model
      : typeof localInfo.configured_model === 'string'
        ? localInfo.configured_model
        : '';
  const localHealthObj = (localInfo.health || {}) as Record<string, unknown>;
  const localHealthy =
    typeof localHealthObj.available === 'boolean'
      ? localHealthObj.available
      : typeof localHealthObj.model_available === 'boolean'
        ? localHealthObj.model_available
        : typeof localInfo.healthy === 'boolean'
          ? localInfo.healthy
          : typeof localInfo.available === 'boolean'
            ? localInfo.available
            : null;

  return (
    <div className="flex-1 overflow-y-auto px-6 py-8">
      <div className="mx-auto max-w-6xl">
        <header className="mb-5 flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-lg font-semibold" style={{ color: 'var(--color-text)' }}>
              Mission Control
            </h1>
            <p className="mt-1 max-w-2xl text-sm" style={{ color: 'var(--color-text-secondary)' }}>
              Work Items are tracked tasks and missions. Only runnable items start Agent Runs.
              Approvals, run controls, completion summaries and notifications live here.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void load()}
            className="flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium cursor-pointer"
            style={{
              background: 'var(--color-bg-secondary)',
              border: '1px solid var(--color-border)',
              color: 'var(--color-text-secondary)',
            }}
          >
            <RefreshCw size={12} className={loading ? 'animate-spin' : ''} /> Refresh
          </button>
        </header>

        <WorkQueuePanel refresh={queueRefresh} />
        {/* Policy + local model strip */}
        <div className="mb-5 grid grid-cols-1 gap-3 md:grid-cols-3">
          <div
            className="flex items-center gap-3 rounded-xl px-4 py-3"
            style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
          >
            <ShieldCheck size={18} style={{ color: 'var(--color-success)' }} />
            <div className="min-w-0">
              <div className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                Zero-cost policy
              </div>
              <div className="truncate text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {String(zeroSpend.default_state || zeroSpend.state || 'ZERO_COST_ONLY')}
                {zeroSpend.paid_inference === false || zeroSpend.paid_inference === 'disabled'
                  ? ' · paid inference disabled'
                  : ''}
              </div>
            </div>
          </div>
          <div
            className="flex items-center gap-3 rounded-xl px-4 py-3"
            style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
          >
            <Cpu size={18} style={{ color: 'var(--color-accent)' }} />
            <div className="min-w-0">
              <div className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                Local Nemotron interpreter
              </div>
              <div className="truncate text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {localHealthy === true
                  ? 'Online'
                  : localHealthy === false
                    ? 'Unavailable'
                    : localInfo.enabled === true
                      ? 'Configured'
                      : 'Status unknown'}
                {localModelName ? ` · ${localModelName}` : ''}
              </div>
            </div>
          </div>
          <div
            className="flex items-center gap-3 rounded-xl px-4 py-3"
            style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
          >
            <Sparkles size={18} style={{ color: 'var(--color-accent)' }} />
            <div className="min-w-0">
              <div className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                Runs by state
              </div>
              <div className="truncate text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {Object.entries(status?.counts || {})
                  .filter(([, value]) => typeof value === 'number' && value > 0)
                  .slice(0, 4)
                  .map(([key, value]) => `${value} ${key.replace(/_/g, ' ')}`)
                  .join(' · ') || 'No activity yet'}
              </div>
            </div>
          </div>
        </div>

        {/* Speech pause/resume banner */}
        {(speechStatus === 'paused' || speechStatus === 'speaking' || speechStatus === 'synthesizing') && (
          <div
            className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl px-4 py-3"
            style={{
              background: 'var(--color-accent-subtle)',
              border: '1px solid var(--color-accent)',
            }}
            role="status"
          >
            <div className="flex min-w-0 items-center gap-3">
              <Volume2 size={18} style={{ color: 'var(--color-accent)' }} />
              <div className="min-w-0">
                <div className="text-xs font-semibold" style={{ color: 'var(--color-text)' }}>
                  {speechStatus === 'paused'
                    ? 'Speech paused — pick up where Ultron left off'
                    : 'Ultron is speaking'}
                </div>
                <div className="line-clamp-2 text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {speechSentence || speechText.slice(0, 160)}
                </div>
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {speechStatus === 'paused' ? (
                <button
                  type="button"
                  onClick={() => resumeSpeech()}
                  className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold cursor-pointer"
                  style={{ background: 'var(--color-accent)', color: 'var(--color-bg)' }}
                >
                  <Play size={12} /> Resume speech
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => pauseSpeech()}
                  className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium cursor-pointer"
                  style={{
                    background: 'var(--color-bg-secondary)',
                    border: '1px solid var(--color-border)',
                    color: 'var(--color-text)',
                  }}
                >
                  <Pause size={12} /> Pause
                </button>
              )}
              <button
                type="button"
                onClick={() => stopSpeech()}
                className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium cursor-pointer"
                style={{
                  background: 'var(--color-bg-secondary)',
                  border: '1px solid var(--color-border)',
                  color: 'var(--color-text-secondary)',
                }}
              >
                <Square size={11} /> Stop
              </button>
            </div>
          </div>
        )}

        {speechError && (
          <div
            className="mb-4 rounded-lg px-3 py-2 text-xs"
            style={{ color: 'var(--color-error)', border: '1px solid var(--color-error)' }}
          >
            Voice: {speechError}
          </div>
        )}

        {error && (
          <div
            className="mb-4 flex items-center gap-2 rounded-lg px-3 py-2 text-xs"
            role="alert"
            style={{
              color: 'var(--color-error)',
              border: '1px solid var(--color-error)',
              background: 'color-mix(in srgb, var(--color-error) 8%, transparent)',
            }}
          >
            <AlertCircle size={13} /> {error}
          </div>
        )}

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {/* Work Items */}
          <Card title="Work Items" icon={<ListTodo size={16} />} count={workItems.length}>
            <form onSubmit={createItem} className="mb-3 flex flex-wrap items-center gap-2">
              <input
                value={newTitle}
                onChange={(event) => setNewTitle(event.target.value)}
                placeholder="Add a work item or to-do…"
                aria-label="New work item title"
                className="min-w-[180px] flex-1 rounded-lg px-3 py-1.5 text-xs outline-none"
                style={{
                  background: 'var(--color-bg-secondary)',
                  border: '1px solid var(--color-border)',
                  color: 'var(--color-text)',
                }}
              />
              <input
                value={newProjectPath}
                onChange={(event) => setNewProjectPath(event.target.value)}
                placeholder={defaultProject || 'Project path (Git repository)'}
                aria-label="Project path"
                className="min-w-[180px] flex-1 rounded-lg px-3 py-1.5 font-mono text-[11px] outline-none"
                style={{
                  background: 'var(--color-bg-secondary)',
                  border: '1px solid var(--color-border)',
                  color: 'var(--color-text)',
                }}
              />
              <label className="flex items-center gap-1.5 text-[11px]" style={{ color: 'var(--color-text-secondary)' }}>
                <input
                  type="checkbox"
                  checked={newRunnable}
                  onChange={(event) => setNewRunnable(event.target.checked)}
                />
                Runnable
              </label>
              <button
                type="submit"
                disabled={!newTitle.trim() || busy === 'create'}
                className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
                style={{
                  color: 'var(--color-accent)',
                  border: '1px solid var(--color-border)',
                  background: 'var(--color-accent-subtle)',
                }}
              >
                {busy === 'create' ? <Loader2 size={11} className="animate-spin" /> : <Check size={11} />}
                Add
              </button>
            </form>
            {workItems.length === 0 ? (
              <p className="py-6 text-center text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                No work items yet. Ask Ultron in Chat to track a to-do or create one above.
              </p>
            ) : (
              <div className="flex max-h-[520px] flex-col gap-2 overflow-y-auto pr-1">
                {workItems.map((item) => {
                  const itemRuns = runsByItem.get(item.work_item_id) || [];
                  const latestRun = item.latest_run_id ? runsById.get(item.latest_run_id) : itemRuns[0];
                  const activeRun = itemRuns.find(
                    (run) =>
                      !TERMINAL_RUN_STATES.has(run.state) && run.state !== 'blocked_permission',
                  );
                  const terminal = TERMINAL_ITEM_STATES.has(item.state);
                  const canEditPath =
                    !terminal &&
                    (!latestRun ||
                      ((latestRun.state === 'blocked_permission' || latestRun.state === 'failed') &&
                        !latestRun.metadata?.approval));
                  const key = `item-${item.work_item_id}`;
                  return (
                    <article
                      key={item.work_item_id}
                      className="rounded-lg p-3"
                      style={{
                        background: 'var(--color-bg-secondary)',
                        border: '1px solid var(--color-border)',
                      }}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <h3 className="truncate text-sm font-medium" style={{ color: 'var(--color-text)' }}>
                            {item.title}
                          </h3>
                          {item.description && (
                            <p className="mt-1 line-clamp-2 text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                              {item.description}
                            </p>
                          )}
                        </div>
                        <StateBadge state={item.state} />
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                        <span
                          className="rounded px-1.5 py-0.5 font-mono text-[10px]"
                          style={{ background: 'var(--color-bg)', border: '1px solid var(--color-border)' }}
                        >
                          {item.runnable ? 'runnable' : 'to-do'}
                        </span>
                        {item.due_at && (
                          <span className="inline-flex items-center gap-1">
                            <Clock size={10} /> {item.due_at}
                          </span>
                        )}
                        {latestRun && (
                          <span className="inline-flex items-center gap-1">
                            <Sparkles size={10} /> run {latestRun.run_id}
                          </span>
                        )}
                        {item.project_path && (
                          <span className="max-w-full truncate font-mono" title={item.project_path}>
                            {item.project_path}
                          </span>
                        )}
                        <span className="font-mono">{item.work_item_id}</span>
                      </div>
                      {editingPathId === item.work_item_id && (
                        <div className="mt-2 flex flex-wrap items-center gap-2">
                          <input
                            value={editPathValue}
                            onChange={(event) => setEditPathValue(event.target.value)}
                            placeholder={defaultProject || 'Project path (Git repository)'}
                            aria-label={`Project path for ${item.title}`}
                            className="min-w-[200px] flex-1 rounded-md px-2 py-1 font-mono text-[11px] outline-none"
                            style={{
                              background: 'var(--color-bg)',
                              border: '1px solid var(--color-border)',
                              color: 'var(--color-text)',
                            }}
                          />
                          <ActionButton
                            tone="primary"
                            onClick={() => void savePath(item)}
                            disabled={busy !== '' || !editPathValue.trim()}
                          >
                            {busy === `path-${item.work_item_id}` ? (
                              <Loader2 size={11} className="animate-spin" />
                            ) : (
                              <Check size={11} />
                            )}
                            Save path
                          </ActionButton>
                          <ActionButton
                            onClick={() => {
                              setEditingPathId('');
                              setEditPathValue('');
                            }}
                            disabled={busy !== ''}
                          >
                            Close
                          </ActionButton>
                        </div>
                      )}
                      {latestRun && (
                        <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]" style={{ color: 'var(--color-text-secondary)' }}>
                          Latest run: <StateBadge state={latestRun.state} />
                          {latestRun.blocked_reason && (
                            <span className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                              {latestRun.blocked_reason}
                            </span>
                          )}
                        </div>
                      )}
                      <div className="mt-2.5 flex flex-wrap gap-1.5">
                        {!item.runnable && !terminal && (
                          <ActionButton
                            onClick={() =>
                              void act(`runnable-${item.work_item_id}`, () =>
                                orchestratorApi.updateWorkItem(item.work_item_id, {
                                  runnable: true,
                                  expected_version: item.version,
                                }),
                              )
                            }
                            disabled={busy !== ''}
                            title="Mark this work item runnable"
                          >
                            Make runnable
                          </ActionButton>
                        )}
                        {canEditPath && latestRun && (
                          <ActionButton
                            onClick={() => startEditPath(item)}
                            disabled={busy !== ''}
                            title="Set or correct the project path"
                          >
                            <Pencil size={11} /> Project path
                          </ActionButton>
                        )}
                        {item.runnable && !terminal && !activeRun && (
                          <ActionButton
                            tone="primary"
                            onClick={() =>
                              void act(`run-${item.work_item_id}`, () =>
                                orchestratorApi.runWorkItem(item.work_item_id),
                              )
                            }
                            disabled={busy !== ''}
                            title="Start an Agent Run"
                          >
                            {busy === `run-${item.work_item_id}` ? (
                              <Loader2 size={11} className="animate-spin" />
                            ) : (
                              <Play size={11} />
                            )}
                            {latestRun?.state === 'blocked_permission' || latestRun?.state === 'failed'
                              ? 'Retry run'
                              : 'Run'}
                          </ActionButton>
                        )}
                        {!terminal && (
                          <ActionButton
                            tone="danger"
                            onClick={() =>
                              void act(`cancel-item-${item.work_item_id}`, () =>
                                orchestratorApi.cancelWorkItem(item.work_item_id),
                              )
                            }
                            disabled={busy !== ''}
                          >
                            Cancel item
                          </ActionButton>
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </Card>

          {/* Agent Runs */}
          <Card title="Agent Runs" icon={<Sparkles size={16} />} count={runs.length}>
            {runs.length === 0 ? (
              <p className="py-6 text-center text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                No Agent Runs yet. Only runnable Work Items create runs.
              </p>
            ) : (
              <div className="flex max-h-[520px] flex-col gap-2 overflow-y-auto pr-1">
                {runs.map((run) => {
                  const terminal = TERMINAL_RUN_STATES.has(run.state);
                  const awaitingApproval = run.state === 'awaiting_user_approval';
                  const result = run.result || {};
                  const summary =
                    typeof result.executive_summary === 'string'
                      ? result.executive_summary
                      : typeof result.summary === 'string'
                        ? result.summary
                        : '';
                  return (
                    <article
                      key={run.run_id}
                      className="rounded-lg p-3"
                      style={{
                        background: 'var(--color-bg-secondary)',
                        border: '1px solid var(--color-border)',
                      }}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <h3 className="text-sm font-medium" style={{ color: 'var(--color-text)' }}>
                            {run.goal || run.work_item_id}
                          </h3>
                          <div className="mt-1 font-mono text-[10px]" style={{ color: 'var(--color-text-tertiary)' }}>
                            {run.run_id} · attempt {run.attempts || 1} · item {run.work_item_id}
                          </div>
                        </div>
                        <StateBadge state={run.state} />
                      </div>
                      {summary && (
                        <p className="mt-2 text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                          {summary}
                        </p>
                      )}
                      {run.blocked_reason && (
                        <p className="mt-2 text-xs" style={{ color: 'var(--color-warning, #d99a2b)' }}>
                          {run.blocked_reason}
                        </p>
                      )}
                      <div className="mt-2.5 flex flex-wrap gap-1.5">
                        {awaitingApproval && (
                          <>
                            <ActionButton
                              tone="primary"
                              onClick={() =>
                                void act(`approve-${run.run_id}`, () =>
                                  orchestratorApi.approveRun(run.run_id),
                                )
                              }
                              disabled={busy !== ''}
                            >
                              {busy === `approve-${run.run_id}` ? (
                                <Loader2 size={11} className="animate-spin" />
                              ) : (
                                <CheckCircle2 size={11} />
                              )}
                              Approve
                            </ActionButton>
                            <ActionButton
                              tone="danger"
                              onClick={() =>
                                void act(`reject-${run.run_id}`, () =>
                                  orchestratorApi.rejectRun(run.run_id),
                                )
                              }
                              disabled={busy !== ''}
                            >
                              Reject
                            </ActionButton>
                          </>
                        )}
                        {run.state === 'paused' && (
                          <ActionButton
                            tone="primary"
                            onClick={() =>
                              void act(`resume-${run.run_id}`, () =>
                                orchestratorApi.resumeRun(run.run_id),
                              )
                            }
                            disabled={busy !== ''}
                          >
                            <Play size={11} /> Resume run
                          </ActionButton>
                        )}
                        {!terminal &&
                          run.state !== 'paused' &&
                          !run.state.startsWith('blocked_') &&
                          run.state !== 'needs_clarification' && (
                            <ActionButton
                              onClick={() =>
                                void act(`pause-${run.run_id}`, () =>
                                  orchestratorApi.pauseRun(run.run_id),
                                )
                              }
                              disabled={busy !== ''}
                            >
                              <Pause size={11} /> Pause
                            </ActionButton>
                          )}
                        {!terminal && (
                          <ActionButton
                            tone="danger"
                            onClick={() =>
                              void act(`cancel-run-${run.run_id}`, () =>
                                orchestratorApi.cancelRun(run.run_id),
                              )
                            }
                            disabled={busy !== ''}
                          >
                            <Square size={10} /> Cancel
                          </ActionButton>
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </Card>

          {/* Notifications */}
          <div className="lg:col-span-2">
            <Card title="Notifications" icon={unread > 0 ? <Bell size={16} /> : <BellOff size={16} />} count={notifications.length}>
              {notifications.length === 0 ? (
                <p className="py-6 text-center text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                  Completion notifications and their executive summaries appear here.
                </p>
              ) : (
                <div className="flex max-h-[420px] flex-col gap-2 overflow-y-auto pr-1">
                  {notifications.map((note) => (
                    <article
                      key={note.notification_id}
                      className="rounded-lg p-3"
                      style={{
                        background: 'var(--color-bg-secondary)',
                        border: `1px solid ${note.read ? 'var(--color-border)' : 'var(--color-accent)'}`,
                      }}
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            {!note.read ? (
                              <Circle size={8} fill="var(--color-accent)" style={{ color: 'var(--color-accent)' }} />
                            ) : (
                              <CheckCircle2 size={12} style={{ color: 'var(--color-text-tertiary)' }} />
                            )}
                            <h3 className="text-sm font-medium" style={{ color: 'var(--color-text)' }}>
                              {note.title || note.status || 'Run update'}
                            </h3>
                            {note.status && <StateBadge state={note.status} />}
                          </div>
                          {note.summary && (
                            <p className="mt-1.5 text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
                              {note.summary}
                            </p>
                          )}
                          {note.body && (
                            <p className="mt-1 whitespace-pre-wrap text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                              {note.body}
                            </p>
                          )}
                          <div className="mt-1.5 font-mono text-[10px]" style={{ color: 'var(--color-text-tertiary)' }}>
                            {note.run_id || note.work_item_id} {formatStamp(note.created_at)}
                          </div>
                        </div>
                        {!note.read && (
                          <ActionButton
                            onClick={() =>
                              void act(`read-${note.notification_id}`, () =>
                                orchestratorApi.markNotificationRead(note.notification_id),
                              )
                            }
                            disabled={busy !== ''}
                          >
                            Mark read
                          </ActionButton>
                        )}
                      </div>
                    </article>
                  ))}
                </div>
              )}
            </Card>
          </div>
        </div>
      </div>
    </div>
  );
}
