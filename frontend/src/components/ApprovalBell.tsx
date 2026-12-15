import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router';
import { Bell, CheckCircle, Clock, XCircle } from 'lucide-react';
import { orchestratorApi } from '../lib/orchestrator';
import type { AgentRun } from '../lib/orchestrator';

export function ApprovalBell() {
  const navigate = useNavigate();
  const [approvals, setApprovals] = useState<AgentRun[]>([]);
  const [open, setOpen] = useState(false);
  const [processing, setProcessing] = useState<Record<string, boolean>>({});
  const [error, setError] = useState('');
  const containerRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const data = await orchestratorApi.listRuns({ limit: 80 });
      setApprovals(data.runs.filter((run) => run.state === 'awaiting_user_approval'));
      setError('');
    } catch {
      // backend may not be running yet
    }
  }, []);

  useEffect(() => {
    void load();
    const id = setInterval(() => void load(), 8000);
    return () => clearInterval(id);
  }, [load]);

  useEffect(() => {
    if (!open) return;
    const handler = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  const decide = async (run: AgentRun, approve: boolean) => {
    setProcessing((current) => ({ ...current, [run.run_id]: true }));
    setError('');
    try {
      if (approve) await orchestratorApi.approveRun(run.run_id);
      else await orchestratorApi.rejectRun(run.run_id);
      setApprovals((current) => current.filter((item) => item.run_id !== run.run_id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      void load();
    } finally {
      setProcessing((current) => ({ ...current, [run.run_id]: false }));
    }
  };

  const count = approvals.length;

  return (
    <div ref={containerRef} className="fixed top-2 right-3 z-40">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="relative p-2 rounded-lg transition-colors cursor-pointer"
        title="Agent approvals"
        style={{
          color: count > 0 ? 'var(--color-text)' : 'var(--color-text-secondary)',
          background: open
            ? 'var(--color-bg-tertiary)'
            : count > 0
              ? 'color-mix(in srgb, var(--color-error) 8%, transparent)'
              : 'transparent',
        }}
      >
        <Bell size={17} />
        {count > 0 && (
          <span
            className="absolute -top-0.5 -right-0.5 min-w-[16px] h-4 flex items-center justify-center rounded-full text-[10px] font-bold px-1 leading-none"
            style={{ background: 'var(--color-error)', color: '#fff' }}
          >
            {count > 99 ? '99+' : count}
          </span>
        )}
      </button>

      {open && (
        <div
          className="absolute right-0 top-full mt-1 rounded-xl shadow-2xl overflow-hidden flex flex-col"
          style={{
            width: '340px',
            maxHeight: '480px',
            background: 'var(--color-bg-secondary)',
            border: '1px solid var(--color-border)',
          }}
        >
          <div
            className="flex items-center justify-between px-4 py-3 shrink-0"
            style={{ borderBottom: '1px solid var(--color-border)' }}
          >
            <div className="flex items-center gap-2">
              <Bell size={13} style={{ color: 'var(--color-accent)' }} />
              <span className="text-sm font-semibold" style={{ color: 'var(--color-text)' }}>
                Agent Approvals
              </span>
            </div>
            {count > 0 && (
              <span
                className="text-[11px] font-medium px-2 py-0.5 rounded-full"
                style={{
                  background: 'color-mix(in srgb, var(--color-error) 12%, transparent)',
                  color: 'var(--color-error)',
                }}
              >
                {count} pending
              </span>
            )}
          </div>

          <div className="overflow-y-auto flex-1">
            {error && (
              <div className="px-4 py-2 text-[11px]" style={{ color: 'var(--color-error)' }}>
                {error}
              </div>
            )}
            {count === 0 ? (
              <div className="flex flex-col items-center justify-center py-10 gap-2">
                <CheckCircle size={26} style={{ color: 'var(--color-text-secondary)', opacity: 0.35 }} />
                <span className="text-sm" style={{ color: 'var(--color-text-secondary)' }}>
                  No pending approvals
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    navigate('/dashboard');
                  }}
                  className="text-xs underline cursor-pointer"
                  style={{ color: 'var(--color-accent)' }}
                >
                  Open Mission Control
                </button>
              </div>
            ) : (
              approvals.map((run, idx) => {
                const isLoading = Boolean(processing[run.run_id]);
                return (
                  <div
                    key={run.run_id}
                    className="px-4 py-3"
                    style={{
                      borderBottom: idx < count - 1 ? '1px solid var(--color-border)' : 'none',
                    }}
                  >
                    <div className="flex items-center justify-between mb-1.5 gap-2">
                      <span
                        className="text-[11px] font-mono font-semibold truncate"
                        style={{ color: 'var(--color-accent)' }}
                      >
                        {run.run_id}
                      </span>
                      <span
                        className="shrink-0 text-[10px] flex items-center gap-0.5"
                        style={{ color: 'var(--color-text-secondary)' }}
                      >
                        <Clock size={9} />
                        {new Date((run.created_at || 0) * 1000).toLocaleTimeString([], {
                          hour: '2-digit',
                          minute: '2-digit',
                        })}
                      </span>
                    </div>
                    <p className="text-[13px] mb-1 leading-snug" style={{ color: 'var(--color-text)' }}>
                      {run.goal || run.work_item_id}
                    </p>
                    {run.blocked_reason && (
                      <p className="text-[11px] mb-2 leading-snug" style={{ color: 'var(--color-text-secondary)' }}>
                        {run.blocked_reason}
                      </p>
                    )}
                    <div className="flex gap-2 mt-2">
                      <button
                        type="button"
                        onClick={() => void decide(run, true)}
                        disabled={isLoading}
                        className="flex-1 flex items-center justify-center gap-1.5 py-1.5 rounded-lg text-xs font-semibold transition-opacity cursor-pointer disabled:opacity-40"
                        style={{
                          background: 'color-mix(in srgb, var(--color-success) 12%, transparent)',
                          color: 'var(--color-success)',
                          border: '1px solid color-mix(in srgb, var(--color-success) 22%, transparent)',
                        }}
                      >
                        <CheckCircle size={12} /> Approve
                      </button>
                      <button
                        type="button"
                        onClick={() => void decide(run, false)}
                        disabled={isLoading}
                        className="flex-1 flex items-center justify-center gap-1.5 py-1.5 rounded-lg text-xs font-semibold transition-opacity cursor-pointer disabled:opacity-40"
                        style={{
                          background: 'color-mix(in srgb, var(--color-error) 12%, transparent)',
                          color: 'var(--color-error)',
                          border: '1px solid color-mix(in srgb, var(--color-error) 22%, transparent)',
                        }}
                      >
                        <XCircle size={12} /> Reject
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}
