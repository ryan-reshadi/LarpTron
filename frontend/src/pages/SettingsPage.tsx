import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AudioLines,
  Brain,
  Check,
  Cpu,
  Mic,
  Monitor,
  Moon,
  RefreshCw,
  Server,
  ShieldCheck,
  Sun,
  Volume2,
} from 'lucide-react';
import { useAppStore, type ThemeMode } from '../lib/store';
import { deviceTimeZone, listTimeZones, resolveTimeZone, utcOffsetLabel } from '../lib/timezone';
import { apiFetch, isTauri } from '../lib/api';
import { orchestratorApi } from '../lib/orchestrator';
import type { OrchestratorStatus, ProvidersResponse } from '../lib/orchestrator';

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div
      className="rounded-xl p-5"
      style={{ background: 'var(--color-surface)', border: '1px solid var(--color-border)' }}
    >
      <h3 className="text-sm font-semibold mb-4" style={{ color: 'var(--color-text)' }}>
        {title}
      </h3>
      {children}
    </div>
  );
}

function SettingRow({
  label,
  description,
  children,
}: {
  label: string;
  description?: string;
  children: React.ReactNode;
}) {
  return (
    <div
      className="flex items-center justify-between gap-4 py-3"
      style={{ borderBottom: '1px solid var(--color-border-subtle, var(--color-border))' }}
    >
      <div className="min-w-0">
        <div className="text-sm" style={{ color: 'var(--color-text)' }}>
          {label}
        </div>
        {description && (
          <div className="text-xs mt-0.5 break-words" style={{ color: 'var(--color-text-tertiary)' }}>
            {description}
          </div>
        )}
      </div>
      <div className="shrink-0">{children}</div>
    </div>
  );
}

function Toggle({
  on,
  onChange,
  disabled,
}: {
  on: boolean;
  onChange: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onChange}
      disabled={disabled}
      aria-pressed={on}
      className="relative w-11 h-6 rounded-full transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
      style={{ background: on ? 'var(--color-accent)' : 'var(--color-bg-tertiary)' }}
    >
      <span
        className="absolute top-0.5 left-0.5 w-5 h-5 rounded-full transition-transform bg-white"
        style={{
          transform: on ? 'translateX(20px)' : 'translateX(0)',
          boxShadow: '0 1px 3px rgba(0,0,0,0.2)',
        }}
      />
    </button>
  );
}

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : value == null ? fallback : String(value);
}

type MemoryStatus =
  | { kind: 'loading' }
  | { kind: 'ready'; stats: { backend: string; entries: number; status?: string } }
  | { kind: 'error'; message: string };

export function MemoryStatusRow({
  status,
  onRetry,
}: {
  status: MemoryStatus;
  onRetry: () => void;
}) {
  const stats = status.kind === 'ready' ? status.stats : null;
  const description =
    status.kind === 'error'
      ? status.message
      : status.kind === 'loading'
        ? 'Checking memory backend...'
        : stats?.backend === 'none'
          ? 'Memory is not configured'
          : `${stats?.backend} backend — ${stats?.entries} entries`;
  const label =
    status.kind === 'loading'
      ? 'Checking...'
      : stats?.backend === 'none'
        ? 'Not configured'
        : stats
          ? `${stats.entries} entries`
          : 'Unavailable';
  return (
    <SettingRow label="Memory status" description={description}>
      <div className="flex items-center gap-2">
        <Brain size={14} style={{ color: stats && stats.backend !== 'none' ? 'var(--color-accent)' : 'var(--color-text-tertiary)' }} />
        <span className="text-xs whitespace-nowrap" style={{ color: 'var(--color-text-secondary)' }}>
          {label}
        </span>
        {status.kind === 'error' && (
          <button
            type="button"
            onClick={onRetry}
            className="text-xs underline cursor-pointer whitespace-nowrap"
            style={{ color: 'var(--color-accent)' }}
          >
            Retry
          </button>
        )}
      </div>
    </SettingRow>
  );
}

const themeOptions: { value: ThemeMode; label: string; icon: typeof Sun }[] = [
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
  { value: 'system', label: 'System', icon: Monitor },
];

export function SettingsPage() {
  const settings = useAppStore((s) => s.settings);
  const updateSettings = useAppStore((s) => s.updateSettings);
  const timeZones = useMemo(listTimeZones, []);
  const [saved, setSaved] = useState(false);
  const savedTimer = useRef<number | null>(null);

  const [status, setStatus] = useState<OrchestratorStatus | null>(null);
  const [providers, setProviders] = useState<ProvidersResponse | null>(null);
  const [localModel, setLocalModel] = useState<Record<string, unknown> | null>(null);
  const [ttsHealth, setTtsHealth] = useState<{
    available: boolean;
    backend?: string;
    voice_id?: string;
    reason?: string;
  } | null>(null);
  const [speechHealth, setSpeechHealth] = useState<{
    available: boolean;
    backend?: string;
    reason?: string;
  } | null>(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);

  const showSaved = () => {
    setSaved(true);
    if (savedTimer.current) window.clearTimeout(savedTimer.current);
    savedTimer.current = window.setTimeout(() => setSaved(false), 1500);
  };

  const refresh = useCallback(async () => {
    setRefreshing(true);
    try {
      const [statusData, providerData, modelData] = await Promise.all([
        orchestratorApi.status().catch(() => null),
        orchestratorApi.providers().catch(() => null),
        orchestratorApi.localModel().catch(() => null),
      ]);
      setStatus(statusData);
      setProviders(providerData);
      setLocalModel(modelData);
      const [ttsRes, sttRes] = await Promise.all([
        apiFetch('/v1/speech/tts/health')
          .then((res) => (res.ok ? res.json() : { available: false }))
          .catch(() => ({ available: false })),
        apiFetch('/v1/speech/health')
          .then((res) => (res.ok ? res.json() : { available: false }))
          .catch(() => ({ available: false })),
      ]);
      setTtsHealth(ttsRes);
      setSpeechHealth(sttRes);
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const interval = window.setInterval(() => void refresh(), 8000);
    return () => {
      window.clearInterval(interval);
      if (savedTimer.current) window.clearTimeout(savedTimer.current);
    };
  }, [refresh]);

  useEffect(() => {
    if (!settings.apiUrl) return;
    void refresh();
  }, [settings.apiUrl, refresh]);

  const zeroSpend = status?.zero_spend || {};
  const modelEntries = providers?.models || [];
  const localEnabled = localModel?.enabled;
  const localHealthy =
    typeof localModel?.healthy === 'boolean'
      ? localModel.healthy
      : typeof localModel?.available === 'boolean'
        ? localModel.available
        : null;
  const modelId =
    str(localModel?.model) || str(localModel?.configured_model) || str(status?.local_interpretation && (status.local_interpretation as Record<string, unknown>).model);
  const modelBaseUrl =
    str(localModel?.base_url) || str(localModel?.endpoint) || str(localModel?.magnitude_base_url);

  return (
    <div className="flex-1 overflow-y-auto px-6 py-10">
      <div className="max-w-2xl mx-auto">
        <header className="mb-6">
          <div className="flex items-center justify-between gap-3">
            <h1 className="text-lg font-semibold" style={{ color: 'var(--color-text)' }}>
              Settings
            </h1>
            <div className="flex items-center gap-2">
              {saved && (
                <span
                  className="flex items-center gap-1 text-xs px-2 py-1 rounded-full"
                  style={{
                    background: 'var(--color-accent-subtle)',
                    color: 'var(--color-success)',
                  }}
                >
                  <Check size={12} /> Saved
                </span>
              )}
              <button
                type="button"
                onClick={() => void refresh()}
                className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs cursor-pointer"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text-secondary)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <RefreshCw size={12} className={refreshing ? 'animate-spin' : ''} /> Refresh
              </button>
            </div>
          </div>
          <p className="text-sm mt-2 max-w-2xl" style={{ color: 'var(--color-text-secondary)' }}>
            OpenUltron control plane, local Nemotron interpreter, zero-cost policy and local speech.
            Paid and cloud inference paths are disabled.
          </p>
        </header>

        {error && (
          <div
            role="alert"
            className="mb-4 rounded-lg px-3 py-2 text-xs"
            style={{ color: 'var(--color-error)', border: '1px solid var(--color-error)' }}
          >
            {error}
          </div>
        )}

        <div className="flex flex-col gap-4">
          <Section title="Appearance">
            <SettingRow label="Theme" description="Choose how Ultron looks">
              <div className="flex gap-1 p-0.5 rounded-lg" style={{ background: 'var(--color-bg-secondary)' }}>
                {themeOptions.map((opt) => {
                  const isActive = settings.theme === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      onClick={() => {
                        updateSettings({ theme: opt.value });
                        showSaved();
                      }}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-md text-xs font-medium transition-colors cursor-pointer"
                      style={{
                        background: isActive ? 'var(--color-surface)' : 'transparent',
                        color: isActive ? 'var(--color-text)' : 'var(--color-text-tertiary)',
                        boxShadow: isActive ? 'var(--shadow-sm)' : 'none',
                      }}
                    >
                      <opt.icon size={14} />
                      {opt.label}
                    </button>
                  );
                })}
              </div>
            </SettingRow>
            <SettingRow label="Font size">
              <select
                value={settings.fontSize}
                onChange={(event) => {
                  updateSettings({ fontSize: event.target.value as typeof settings.fontSize });
                  showSaved();
                }}
                className="text-sm px-3 py-1.5 rounded-lg outline-none cursor-pointer"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <option value="small">Small</option>
                <option value="default">Default</option>
                <option value="large">Large</option>
              </select>
            </SettingRow>
            <SettingRow
              label="Time zone"
              description={`Dates and times in answers use this zone. Now: ${resolveTimeZone(settings.timeZone)} (${utcOffsetLabel(resolveTimeZone(settings.timeZone))})`}
            >
              <select
                aria-label="Time zone"
                value={settings.timeZone}
                onChange={(event) => {
                  updateSettings({ timeZone: event.target.value });
                  showSaved();
                }}
                className="text-sm px-3 py-1.5 rounded-lg outline-none cursor-pointer max-w-[14rem]"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <option value="">Automatic ({deviceTimeZone()})</option>
                {timeZones.map((zone) => (
                  <option key={zone} value={zone}>
                    {zone}
                  </option>
                ))}
              </select>
            </SettingRow>
          </Section>

          <Section title="Connection">
            <SettingRow
              label="Orchestrator"
              description={
                status
                  ? `${str(status.runtime, 'opencode')} runtime · schema v${str(status.schema_version, '—')} · ${status.started ? 'online' : 'idle'}`
                  : 'Not connected'
              }
            >
              <div className="flex items-center gap-2">
                <span
                  className="w-2 h-2 rounded-full"
                  style={{
                    background: status
                      ? 'var(--color-success)'
                      : 'var(--color-text-tertiary)',
                  }}
                />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {status ? 'Connected' : 'Checking...'}
                </span>
              </div>
            </SettingRow>
            <SettingRow label="Zero-cost policy" description="Hosted models must be free. Paid, unknown and local reasoning providers are blocked.">
              <div className="flex items-center gap-2">
                <ShieldCheck size={15} style={{ color: 'var(--color-success)' }} />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {str(zeroSpend.default_state, 'ZERO_COST_ONLY').replace(/_/g, ' ')}
                </span>
              </div>
            </SettingRow>
            <SettingRow label="API URL" description="Set if the backend runs on a different port or host">
              <input
                type="text"
                value={settings.apiUrl}
                onChange={(event) => {
                  updateSettings({ apiUrl: event.target.value });
                  showSaved();
                }}
                placeholder="http://127.0.0.1:8000"
                className="text-sm px-3 py-1.5 rounded-lg outline-none w-56"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text)',
                  border: '1px solid var(--color-border)',
                }}
              />
            </SettingRow>
            <SettingRow label="API key" description="Required only if the server was started with an API key">
              <input
                type="password"
                value={settings.apiKey}
                onChange={(event) => {
                  updateSettings({ apiKey: event.target.value });
                  showSaved();
                }}
                placeholder="OPENJARVIS_API_KEY"
                autoComplete="off"
                className="text-sm px-3 py-1.5 rounded-lg outline-none w-56"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text)',
                  border: '1px solid var(--color-border)',
                }}
              />
            </SettingRow>
          </Section>

          <Section title="Local Nemotron interpreter">
            <SettingRow
              label="Interpreter status"
              description={
                localModel
                  ? localEnabled === false
                    ? 'Disabled by server configuration'
                    : localHealthy === true
                      ? 'Reachable and serving the configured model'
                      : localHealthy === false
                        ? str(localModel.error, 'Not reachable')
                        : 'Configured'
                  : 'Checking...'
              }
            >
              <div className="flex items-center gap-2">
                <span
                  className="w-2 h-2 rounded-full"
                  style={{
                    background:
                      localHealthy === true
                        ? 'var(--color-success)'
                        : localHealthy === false
                          ? 'var(--color-error)'
                          : 'var(--color-text-tertiary)',
                  }}
                />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {localHealthy === true ? 'Online' : localHealthy === false ? 'Unavailable' : '—'}
                </span>
              </div>
            </SettingRow>
            {modelId && (
              <SettingRow label="Model" description={modelBaseUrl || undefined}>
                <span className="font-mono text-[11px] break-all text-right max-w-[18rem]" style={{ color: 'var(--color-text-secondary)' }}>
                  {modelId}
                </span>
              </SettingRow>
            )}
            <SettingRow label="Pipeline" description="Non-task messages get a short local answer. Task messages become Work Items; only runnable items start Agent Runs.">
              <div className="flex items-center gap-2">
                <Cpu size={15} style={{ color: 'var(--color-accent)' }} />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {localModel?.provider ? str(localModel.provider) : 'Magnitude'}
                </span>
              </div>
            </SettingRow>
            {localModel?.prompt_path ? (
              <SettingRow label="Prompt" description={str(localModel.prompt_path)}>
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  local contract
                </span>
              </SettingRow>
            ) : null}
          </Section>

          <Section title="Providers">
            {modelEntries.length === 0 ? (
              <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                No provider entries configured yet.
              </p>
            ) : (
              <div className="flex flex-col gap-2">
                {modelEntries.map((entry, index) => {
                  const cost = (entry.cost || {}) as Record<string, unknown>;
                  const allowed = cost.allowed === true;
                  const label =
                    str(entry.model) || str(entry.name) || str(entry.id) || `provider-${index + 1}`;
                  return (
                    <div
                      key={`${label}-${index}`}
                      className="flex items-start justify-between gap-3 rounded-lg px-3 py-2"
                      style={{
                        background: 'var(--color-bg-secondary)',
                        border: '1px solid var(--color-border)',
                      }}
                    >
                      <div className="min-w-0">
                        <div className="truncate font-mono text-xs" style={{ color: 'var(--color-text)' }}>
                          {label}
                        </div>
                        <div className="mt-0.5 text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                          {str(entry.runtime, 'runtime')} · {str(entry.cost_class, 'unknown')}
                          {cost.reason ? ` · ${str(cost.reason)}` : ''}
                        </div>
                      </div>
                      <span
                        className="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium"
                        style={{
                          color: allowed ? 'var(--color-success)' : 'var(--color-error)',
                          border: `1px solid ${allowed ? 'var(--color-success)' : 'var(--color-error)'}`,
                        }}
                      >
                        {allowed ? 'allowed' : 'blocked'}
                      </span>
                    </div>
                  );
                })}
              </div>
            )}
          </Section>

          <Section title="Speech (local only)">
            <SettingRow
              label="Text-to-speech"
              description="Piper or Kokoro runs on this PC. No cloud voice fallback."
            >
              <div className="flex items-center gap-2">
                <Volume2 size={14} style={{ color: 'var(--color-accent)' }} />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {ttsHealth === null
                    ? 'Checking...'
                    : ttsHealth.available
                      ? `${ttsHealth.backend || 'local'}${ttsHealth.voice_id ? ` / ${ttsHealth.voice_id}` : ''}`
                      : ttsHealth.reason || 'Unavailable'}
                </span>
                <span
                  className="w-2 h-2 rounded-full"
                  style={{
                    background: ttsHealth?.available
                      ? 'var(--color-success)'
                      : 'var(--color-text-tertiary)',
                  }}
                />
              </div>
            </SettingRow>
            <SettingRow
              label="Speech-to-text"
              description="Local Whisper by default. The browser recognizer is an opt-in in Voice mode and may use a browser vendor service."
            >
              <div className="flex items-center gap-2">
                <Mic size={14} style={{ color: 'var(--color-accent)' }} />
                <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {speechHealth === null
                    ? 'Checking...'
                    : speechHealth.available
                      ? speechHealth.backend || 'Whisper available'
                      : 'Local Whisper unavailable'}
                </span>
                <span
                  className="w-2 h-2 rounded-full"
                  style={{
                    background: speechHealth?.available
                      ? 'var(--color-success)'
                      : 'var(--color-text-tertiary)',
                  }}
                />
              </div>
            </SettingRow>
            <SettingRow label="Voice dictation" description="Allow microphone input for dictation">
              <Toggle
                on={settings.speechEnabled}
                onChange={() => {
                  updateSettings({ speechEnabled: !settings.speechEnabled });
                  showSaved();
                }}
              />
            </SettingRow>
            <SettingRow label="Read-aloud button" description="Show a read-aloud button on assistant replies">
              <Toggle
                on={settings.voiceOutputEnabled}
                onChange={() => {
                  updateSettings({ voiceOutputEnabled: !settings.voiceOutputEnabled });
                  showSaved();
                }}
              />
            </SettingRow>
            <SettingRow label="Speak replies automatically" description="Read every assistant reply aloud as soon as it finishes">
              <Toggle
                on={settings.voiceAutoplay && settings.voiceOutputEnabled}
                disabled={!settings.voiceOutputEnabled}
                onChange={() => {
                  updateSettings({ voiceAutoplay: !settings.voiceAutoplay });
                  showSaved();
                }}
              />
            </SettingRow>
            <div className="pt-3">
              <a
                href="/ultron"
                className="inline-flex items-center gap-2 rounded-lg px-3 py-2 text-xs font-medium cursor-pointer"
                style={{
                  background: 'var(--color-accent-subtle)',
                  color: 'var(--color-text)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <AudioLines size={14} /> Open voice mode (Piper / Kokoro / Whisper)
              </a>
            </div>
          </Section>

          <Section title="Desktop">
            <SettingRow
              label="Platform"
              description={isTauri() ? 'Desktop app' : 'Browser served by the local OpenUltron backend'}
            >
              <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                {isTauri() ? <Brain size={14} /> : <Server size={14} />}
                {isTauri() ? 'Desktop' : 'Browser'}
              </div>
            </SettingRow>
          </Section>
        </div>
      </div>
    </div>
  );
}
