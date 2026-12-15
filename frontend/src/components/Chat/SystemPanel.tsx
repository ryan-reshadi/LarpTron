import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router';
import {
  Activity,
  Bell,
  CheckCircle2,
  Cpu,
  ListTodo,
  Pause,
  Play,
  ShieldCheck,
  Sparkles,
  Square,
  Volume2,
  X,
  Zap,
} from 'lucide-react';
import { useAppStore } from '../../lib/store';
import { orchestratorApi } from '../../lib/orchestrator';
import type { OrchestratorStatus } from '../../lib/orchestrator';
import { useSpeechStore } from '../../lib/speechController';

/** Right-hand live panel for the shared orchestrator conversation. */
export function SystemPanel() {
  const navigate = useNavigate();
  const toggleSystemPanel = useAppStore((s) => s.toggleSystemPanel);
  const [status, setStatus] = useState<OrchestratorStatus | null>(null);
  const [itemsCount, setItemsCount] = useState(0);
  const [activeRuns, setActiveRuns] = useState(0);
  const [unread, setUnread] = useState(0);
  const speechStatus = useSpeechStore((s) => s.status);
  const speechSentence = useSpeechStore((s) => s.sentence);
  const speechText = useSpeechStore((s) => s.text);
  const pauseSpeech = useSpeechStore((s) => s.pause);
  const resumeSpeech = useSpeechStore((s) => s.resume);
  const stopSpeech = useSpeechStore((s) => s.stop);

  const load = useCallback(async () => {
    try {
      const [statusData, items, runs, notes] = await Promise.all([
        orchestratorApi.status().catch(() => null),
        orchestratorApi.listWorkItems({ limit: 100 }).catch(() => ({ work_items: [] })),
        orchestratorApi.listRuns({ limit: 100 }).catch(() => ({ runs: [] })),
        orchestratorApi.listNotifications('', 30).catch(() => ({ notifications: [], unread: 0 })),
      ]);
      if (statusData) setStatus(statusData);
      setItemsCount(
        items.work_items.filter((item) => item.state !== 'cancelled' && item.state !== 'done').length,
      );
      setActiveRuns(
        runs.runs.filter((run) => !['accepted', 'rejected', 'cancelled', 'failed'].includes(run.state))
          .length,
      );
      setUnread(notes.unread);
    } catch {
      // non-critical panel
    }
  }, []);

  useEffect(() => {
    void load();
    const interval = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(interval);
  }, [load]);

  const zeroSpend = (status?.zero_spend || {}) as Record<string, unknown>;
  const local = (status?.local_interpretation || {}) as Record<string, unknown>;
  const modelName = typeof local.model === 'string' ? local.model : '';
  const speechBusy = speechStatus !== 'idle';

  return (
    <div
      className="flex flex-col h-full overflow-y-auto"
      style={{
        width: 280,
        minWidth: 280,
        background: 'var(--color-bg)',
        borderLeft: '1px solid var(--color-border)',
      }}
    >
      <div
        className="flex items-center justify-between px-4 py-3 shrink-0"
        style={{ borderBottom: '1px solid var(--color-border)' }}
      >
        <span className="text-xs font-semibold tracking-wide uppercase" style={{ color: 'var(--color-text-secondary)' }}>
          System
        </span>
        <button
          onClick={toggleSystemPanel}
          className="p-1 rounded-md transition-colors cursor-pointer"
          style={{ color: 'var(--color-text-tertiary)' }}
          title="Close panel"
        >
          <X size={14} />
        </button>
      </div>

      <div className="flex flex-col gap-4 p-4">
        <section>
          <h4 className="text-[11px] font-medium uppercase tracking-wide mb-2" style={{ color: 'var(--color-text-tertiary)' }}>
            Session
          </h4>
          <div className="grid grid-cols-2 gap-2">
            <MiniStat icon={ListTodo} label="Open items" value={String(itemsCount)} />
            <MiniStat icon={Sparkles} label="Active runs" value={String(activeRuns)} />
            <MiniStat icon={Bell} label="Unread" value={String(unread)} />
            <MiniStat icon={Activity} label="Runtime" value={String(status?.runtime || '—')} />
          </div>
        </section>

        <section>
          <h4 className="text-[11px] font-medium uppercase tracking-wide mb-2" style={{ color: 'var(--color-text-tertiary)' }}>
            Local model
          </h4>
          <div
            className="rounded-lg px-3 py-2.5 mb-2"
            style={{ background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)' }}
          >
            <div className="flex items-center gap-2">
              <Cpu size={14} style={{ color: 'var(--color-accent)' }} />
              <span className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                Nemotron interpreter
              </span>
            </div>
            <div className="mt-1 text-[11px] leading-relaxed break-words" style={{ color: 'var(--color-text-tertiary)' }}>
              {typeof local.provider === 'string' ? local.provider : 'magnitude'}
              {modelName ? ` · ${modelName.split('/').pop()}` : ''}
            </div>
          </div>
          <div
            className="flex items-center gap-2 rounded-lg px-3 py-2.5"
            style={{
              background: 'var(--color-accent-subtle)',
              border: '1px solid var(--color-accent)',
            }}
          >
            <ShieldCheck size={14} style={{ color: 'var(--color-success)' }} />
            <div className="flex-1 min-w-0">
              <div className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                Zero-cost policy
              </div>
              <div className="text-[10px]" style={{ color: 'var(--color-text-tertiary)' }}>
                {String(zeroSpend.default_state || 'ZERO_COST_ONLY').replace(/_/g, ' ')} · paid blocked
              </div>
            </div>
            <Zap size={13} style={{ color: 'var(--color-success)' }} />
          </div>
        </section>

        <section>
          <h4 className="text-[11px] font-medium uppercase tracking-wide mb-2" style={{ color: 'var(--color-text-tertiary)' }}>
            Speech
          </h4>
          <div
            className="rounded-lg px-3 py-2.5"
            style={{ background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)' }}
          >
            <div className="flex items-center gap-2">
              <Volume2 size={14} style={{ color: speechBusy ? 'var(--color-accent)' : 'var(--color-text-tertiary)' }} />
              <span className="text-xs font-medium" style={{ color: 'var(--color-text)' }}>
                {speechStatus === 'paused'
                  ? 'Paused'
                  : speechStatus === 'speaking'
                    ? 'Speaking'
                    : speechStatus === 'synthesizing'
                      ? 'Preparing voice'
                      : 'Idle'}
              </span>
            </div>
            {speechBusy && (
              <>
                <p className="mt-1.5 line-clamp-2 text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                  {speechSentence || speechText.slice(0, 120)}
                </p>
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {speechStatus === 'paused' ? (
                    <button
                      type="button"
                      onClick={() => resumeSpeech()}
                      className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium cursor-pointer"
                      style={{ background: 'var(--color-accent)', color: 'var(--color-bg)' }}
                    >
                      <Play size={10} /> Resume
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => pauseSpeech()}
                      className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium cursor-pointer"
                      style={{
                        background: 'var(--color-bg)',
                        color: 'var(--color-text)',
                        border: '1px solid var(--color-border)',
                      }}
                    >
                      <Pause size={10} /> Pause
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => stopSpeech()}
                    className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium cursor-pointer"
                    style={{
                      background: 'var(--color-bg)',
                      color: 'var(--color-text-secondary)',
                      border: '1px solid var(--color-border)',
                    }}
                  >
                    <Square size={9} /> Stop
                  </button>
                </div>
              </>
            )}
          </div>
        </section>

        <section>
          <button
            type="button"
            onClick={() => navigate('/dashboard')}
            className="w-full flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 transition-colors cursor-pointer"
            style={{
              background: 'var(--color-bg-secondary)',
              border: '1px solid var(--color-border)',
              color: 'var(--color-text-secondary)',
            }}
          >
            <CheckCircle2 size={14} style={{ color: 'var(--color-accent)' }} />
            <span className="text-xs">Open Mission Control</span>
          </button>
        </section>
      </div>
    </div>
  );
}

function MiniStat({
  icon: Icon,
  label,
  value,
}: {
  icon: typeof Zap;
  label: string;
  value: string;
}) {
  return (
    <div
      className="rounded-lg px-2.5 py-2"
      style={{ background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)' }}
    >
      <div className="flex items-center gap-1 mb-0.5">
        <Icon size={10} style={{ color: 'var(--color-accent)' }} />
        <span className="text-[10px]" style={{ color: 'var(--color-text-tertiary)' }}>
          {label}
        </span>
      </div>
      <div className="truncate text-sm font-semibold capitalize" style={{ color: 'var(--color-text)' }}>
        {value}
      </div>
    </div>
  );
}
