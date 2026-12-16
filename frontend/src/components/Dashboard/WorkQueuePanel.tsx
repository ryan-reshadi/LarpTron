import { useCallback, useEffect, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { orchestratorApi } from '../../lib/orchestrator';
import type { QueueGroup, QueueRow } from '../../lib/orchestrator';

const groups: Record<QueueGroup, string> = {
  in_progress: 'In progress', queued: 'Queued', waiting: 'Waiting', open: 'Open',
};

// Serialize each resource's polls. Changing the page or run discards late replies.
function useQueuePoll<T>(read: () => Promise<T>, refresh: number) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    let timer: number;
    async function poll() {
      try {
        const next = await read();
        if (active) {
          setData(next);
          setError('');
        }
      } catch (err) {
        if (active) setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (active) timer = window.setTimeout(poll, 1800);
      }
    }
    void poll();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [read, refresh]);
  return { data, error };
}

function Steps({ runId, refresh }: { runId: string; refresh: number }) {
  const read = useCallback(() => orchestratorApi.getRun(runId), [runId]);
  const { data, error } = useQueuePoll(read, refresh);
  return (
    <div className="ml-5 mt-2 border-l border-[var(--color-border)] pl-3">
      {error && <p role="status">{data ? 'Steps may be stale.' : 'Could not load steps.'} {error}</p>}
      {data ? (
        data.tasks?.length ? (
          <ul className="space-y-1">
            {data.tasks.map(step => (
              <li key={step.task_id}>{step.title} · {step.state.replace(/_/g, ' ')}</li>
            ))}
          </ul>
        ) : <p>No recorded steps yet.</p>
      ) : !error && <p>Loading steps…</p>}
    </div>
  );
}

function Row({ row, expanded, toggle, refresh }: {
  row: QueueRow; expanded: boolean; toggle: () => void; refresh: number;
}) {
  const Icon = expanded ? ChevronDown : ChevronRight;
  return (
    <li className="border-t border-[var(--color-border)] py-2 text-xs">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        {row.run_id ? (
          <button type="button" onClick={toggle} aria-expanded={expanded}
            className="inline-flex items-center gap-1 text-left text-sm font-medium">
            <Icon size={14} aria-hidden />{row.title}
          </button>
        ) : <span className="text-sm font-medium">{row.title}</span>}
        <span>{row.stage}</span>
      </div>
      {row.reason && <p className="mt-1">{row.reason}</p>}
      {!!row.available_at && row.available_at * 1000 > Date.now() && (
        <p className="mt-1">{row.status === 'waiting' ? 'Retry scheduled' : 'Scheduled'}{' '}
          {new Date(row.available_at * 1000).toLocaleString()}</p>
      )}
      {row.run_id && expanded && <Steps key={row.run_id} runId={row.run_id} refresh={refresh} />}
    </li>
  );
}

export function WorkQueuePanel({ refresh }: { refresh: number }) {
  const [pages, setPages] = useState<Partial<Record<QueueGroup, number>>>({});
  const [collapsed, setCollapsed] = useState<Partial<Record<QueueGroup, boolean>>>({ open: true });
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const read = useCallback(() => orchestratorApi.workQueue(pages), [pages]);
  const { data, error } = useQueuePoll(read, refresh);
  return (
    <section aria-label="Work queue" className="mb-5 rounded-xl border border-[var(--color-border)] bg-[var(--color-surface)] p-4">
      <h2 className="mb-2 text-base font-semibold">Work Queue</h2>
      {error && <p role="status" className="text-sm">{data ? 'Queue may be stale.' : 'Could not load the queue.'} {error}</p>}
      {!data && !error && <p className="text-sm">Loading queue…</p>}
      {data && (Object.values(data.groups).every(group => !group.total)
        ? <p className="text-sm">The work queue is empty.</p>
        : (Object.keys(groups) as QueueGroup[]).map(name => {
          const { total, page, rows } = data.groups[name];
          const visible = !collapsed[name];
          const pageCount = Math.ceil(total / data.limit);
          const changePage = (next: number) => setPages(prev => ({ ...prev, [name]: next }));
          return (
            <section key={name} className="mt-2">
              <h3>
                <button type="button" aria-expanded={visible} className="flex items-center gap-2 py-1 text-sm font-semibold"
                  onClick={() => setCollapsed(prev => ({ ...prev, [name]: visible }))}>
                  {visible ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
                  {groups[name]} <span className="font-normal">{total}</span>
                </button>
              </h3>
              {visible && (
                <>
                  <ul>{rows.map(row => <Row key={row.id} row={row} expanded={!!expanded[row.id]} refresh={refresh}
                    toggle={() => setExpanded(prev => ({ ...prev, [row.id]: !prev[row.id] }))} />)}</ul>
                  {pageCount > 1 && (
                    <nav aria-label={`${groups[name]} queue pages`} className="flex items-center gap-4 py-1 text-xs">
                      <button type="button" disabled={!page} className="disabled:opacity-40" onClick={() => changePage(page - 1)}>Previous</button>
                      <span>Page {page + 1} of {pageCount}</span>
                      <button type="button" disabled={page + 1 >= pageCount} className="disabled:opacity-40" onClick={() => changePage(page + 1)}>Next</button>
                    </nav>
                  )}
                </>
              )}
            </section>
          );
        }))}
    </section>
  );
}
