import { useCallback, useEffect, useMemo, useState } from 'react';
import { Copy, RefreshCw } from 'lucide-react';
import { orchestratorApi } from '../lib/orchestrator';

type AuditEvent = Record<string, unknown>;

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : value == null ? fallback : String(value);
}

function eventTime(event: AuditEvent): number {
  const raw = event.created_at ?? event.timestamp ?? event.ts ?? 0;
  const num = typeof raw === 'number' ? raw : Number(raw);
  return Number.isFinite(num) ? num : 0;
}

function formatTime(seconds: number): string {
  if (!seconds) return '--:--:--';
  const ms = seconds > 1e12 ? seconds : seconds * 1000;
  return new Date(ms).toLocaleTimeString('en-US', {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

function eventKind(event: AuditEvent): string {
  return str(event.kind ?? event.event ?? event.action ?? event.event_type ?? event.subject_type, 'event');
}

function eventMessage(event: AuditEvent): string {
  const base = str(event.message ?? event.summary ?? event.detail ?? '');
  const subject = str(event.subject_id ?? '');
  const actor = str(event.actor ?? '');
  const pieces = [base];
  if (subject) pieces.push(`[${subject}]`);
  if (actor && !base) pieces.push(`(${actor})`);
  return pieces.filter(Boolean).join(' ') || JSON.stringify(event);
}

function eventLevel(event: AuditEvent): 'error' | 'warn' | 'info' {
  const text = `${eventKind(event)} ${str(event.status ?? '')}`.toLowerCase();
  if (/fail|error|reject|cancel|denied|violation/.test(text)) return 'error';
  if (/warn|block|pause|retry|await/.test(text)) return 'warn';
  return 'info';
}

const LEVEL_COLORS: Record<string, string> = {
  info: 'var(--color-text)',
  warn: 'var(--color-warning, #d99a2b)',
  error: 'var(--color-error)',
};

export function LogsPage() {
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  const load = useCallback(async (quiet = false) => {
    try {
      const data = await orchestratorApi.audit({ limit: 300 });
      setEvents([...data.events].reverse());
      if (!quiet) setError('');
    } catch (err) {
      if (!quiet) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!quiet) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const interval = window.setInterval(() => void load(true), 3000);
    return () => window.clearInterval(interval);
  }, [load]);

  const lines = useMemo(
    () =>
      events.map((event) => ({
        event,
        level: eventLevel(event),
        kind: eventKind(event),
        message: eventMessage(event),
        time: eventTime(event),
      })),
    [events],
  );

  const handleCopy = async () => {
    const text = lines
      .map((line) => `${formatTime(line.time)} [${line.kind}] ${line.message}`)
      .join('\n');
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // clipboard may be blocked outside a secure context
    }
  };

  return (
    <div className="flex-1 flex flex-col overflow-hidden px-6 py-10">
      <div className="max-w-4xl mx-auto w-full flex flex-col flex-1 overflow-hidden">
        <header className="mb-6 shrink-0">
          <div className="flex items-center justify-between gap-3">
            <h1 className="text-lg font-semibold" style={{ color: 'var(--color-text)' }}>
              Logs
            </h1>
            <div className="flex items-center gap-2">
              <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {events.length} events
              </span>
              <button
                type="button"
                onClick={() => void load()}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors cursor-pointer"
                style={{ background: 'var(--color-bg-secondary)', color: 'var(--color-text-secondary)', border: '1px solid var(--color-border)' }}
              >
                <RefreshCw size={12} className={loading ? 'animate-spin' : ''} /> Refresh
              </button>
              <button
                type="button"
                onClick={() => void handleCopy()}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors cursor-pointer"
                style={{ background: 'var(--color-bg-secondary)', color: 'var(--color-text-secondary)', border: '1px solid var(--color-border)' }}
              >
                <Copy size={12} /> Copy All
              </button>
            </div>
          </div>
          <p className="text-sm mt-2 max-w-2xl" style={{ color: 'var(--color-text-secondary)' }}>
            Orchestrator audit trail — messages interpreted, work items changed, agent runs, approvals,
            notifications and local model calls. Newest first.
          </p>
        </header>

        {error && (
          <div
            role="alert"
            className="mb-3 rounded-lg px-3 py-2 text-xs"
            style={{ color: 'var(--color-error)', border: '1px solid var(--color-error)' }}
          >
            {error}
          </div>
        )}

        <div
          className="flex-1 overflow-y-auto rounded-xl p-4 font-mono text-xs leading-relaxed"
          style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
        >
          {lines.length === 0 ? (
            <div className="text-center py-12" style={{ color: 'var(--color-text-tertiary)' }}>
              {loading ? 'Loading audit events…' : 'No audit events yet. Activity appears as you chat and run work items.'}
            </div>
          ) : (
            lines.map((line, index) => (
              <div key={str(line.event.audit_id ?? line.event.id) || index} className="py-0.5">
                <span style={{ color: 'var(--color-text-tertiary)' }}>{formatTime(line.time)}</span>{' '}
                <span style={{ color: LEVEL_COLORS[line.level] }}>[{line.kind}]</span>{' '}
                <span style={{ color: LEVEL_COLORS[line.level] }}>{line.message}</span>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
