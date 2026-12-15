import { useEffect, useState } from 'react';
import { useAppStore } from '../lib/store';
import { orchestratorApi } from '../lib/orchestrator';

type PulseState = 'idle' | 'inferencing' | 'agent-active' | 'hidden';

const PULSE_CONFIG: Record<Exclude<PulseState, 'hidden'>, { color: string; animation: string }> = {
  idle: {
    color: 'color-mix(in srgb, var(--color-accent) 22%, transparent)',
    animation: 'none',
  },
  inferencing: {
    color: 'var(--color-accent)',
    animation: 'pulse-glow 2s ease-in-out infinite',
  },
  'agent-active': {
    color: 'var(--color-accent-purple, var(--color-accent))',
    animation: 'pulse-travel 3s linear infinite',
  },
};

export function SystemPulse({ apiReachable }: { apiReachable: boolean | null }) {
  const isStreaming = useAppStore((s) => s.streamState.isStreaming);
  const [hasRunningRun, setHasRunningRun] = useState(false);

  // Poll the orchestrator for active Agent Runs.
  useEffect(() => {
    if (apiReachable === false) return;
    const check = () =>
      orchestratorApi
        .listRuns({ limit: 80 })
        .then((data) =>
          setHasRunningRun(
            data.runs.some((run) =>
              ['running', 'planning', 'scheduled', 'ready', 'review_pending', 'integration_pending', 'implementation_complete', 'acceptance_pending'].includes(run.state),
            ),
          ),
        )
        .catch(() => {});
    void check();
    const interval = setInterval(check, 15000);
    return () => clearInterval(interval);
  }, [apiReachable]);

  if (apiReachable === false) return null;

  let state: PulseState = 'idle';
  if (isStreaming) state = 'inferencing';
  if (hasRunningRun) state = 'agent-active';

  const config = PULSE_CONFIG[state];
  const isTravel = state === 'agent-active';

  return (
    <div
      className="fixed top-0 left-0 right-0 h-[3px] z-50"
      style={{
        backgroundImage: isTravel
          ? `linear-gradient(90deg, transparent, ${config.color}, transparent)`
          : `linear-gradient(90deg, transparent 5%, ${config.color} 30%, ${config.color} 70%, transparent 95%)`,
        backgroundSize: isTravel ? '200% 100%' : '100% 100%',
        animation: config.animation,
      }}
    />
  );
}
