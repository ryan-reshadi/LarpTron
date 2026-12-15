import { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router';
import {
  AudioLines,
  BarChart3,
  MessageSquare,
  Plus,
  ScrollText,
  Settings,
} from 'lucide-react';
import { useAppStore } from '../lib/store';
import { requestNewConversation } from '../lib/orchestrator';

interface Command {
  id: string;
  label: string;
  hint: string;
  icon: React.ReactNode;
  run: () => void;
}

/** Local-only command palette: no model manager or remote inference controls. */
export function CommandPalette() {
  const navigate = useNavigate();
  const setCommandPaletteOpen = useAppStore((s) => s.setCommandPaletteOpen);
  const [query, setQuery] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setCommandPaletteOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [setCommandPaletteOpen]);

  const commands = useMemo<Command[]>(() => {
    const close = () => setCommandPaletteOpen(false);
    const go = (path: string) => () => {
      close();
      navigate(path);
    };
    return [
      {
        id: 'new-chat',
        label: 'New chat',
        hint: 'Start a conversation with local Nemotron',
        icon: <Plus size={15} />,
        run: () => {
          close();
          void requestNewConversation();
          navigate('/');
        },
      },
      {
        id: 'chat',
        label: 'Chat',
        hint: 'Shared orchestrator conversation',
        icon: <MessageSquare size={15} />,
        run: go('/'),
      },
      {
        id: 'voice',
        label: 'Voice mode',
        hint: 'Local HUD with Piper/Kokoro and Whisper',
        icon: <AudioLines size={15} />,
        run: go('/ultron'),
      },
      {
        id: 'dashboard',
        label: 'Mission Control',
        hint: 'Work Items, Agent Runs, approvals and notifications',
        icon: <BarChart3 size={15} />,
        run: go('/dashboard'),
      },
      {
        id: 'logs',
        label: 'Logs',
        hint: 'Audit events from the local orchestrator',
        icon: <ScrollText size={15} />,
        run: go('/logs'),
      },
      {
        id: 'settings',
        label: 'Settings',
        hint: 'Local model, zero-cost policy and speech health',
        icon: <Settings size={15} />,
        run: go('/settings'),
      },
    ];
  }, [navigate, setCommandPaletteOpen]);

  const needle = query.trim().toLowerCase();
  const filtered = needle
    ? commands.filter((command) =>
        `${command.label} ${command.hint}`.toLowerCase().includes(needle),
      )
    : commands;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 px-4 pt-[12vh]"
      onClick={() => setCommandPaletteOpen(false)}
    >
      <div
        role="dialog"
        aria-label="Command palette"
        aria-modal="true"
        className="w-full max-w-lg overflow-hidden rounded-xl shadow-2xl"
        style={{
          background: 'var(--color-surface)',
          border: '1px solid var(--color-border)',
        }}
        onClick={(event) => event.stopPropagation()}
      >
        <div
          className="flex items-center gap-2 px-4 py-3"
          style={{ borderBottom: '1px solid var(--color-border)' }}
        >
          <input
            ref={inputRef}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Jump to a page or start a new chat…"
            aria-label="Search commands"
            className="flex-1 bg-transparent text-sm outline-none"
            style={{ color: 'var(--color-text)' }}
          />
          <kbd
            className="rounded px-1.5 py-0.5 font-mono text-[10px]"
            style={{
              background: 'var(--color-bg-secondary)',
              color: 'var(--color-text-tertiary)',
            }}
          >
            Esc
          </kbd>
        </div>
        <div className="max-h-80 overflow-y-auto p-2">
          {filtered.length === 0 ? (
            <p
              className="px-3 py-6 text-center text-xs"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              No matching commands
            </p>
          ) : (
            filtered.map((command) => (
              <button
                key={command.id}
                type="button"
                onClick={command.run}
                className="flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left transition-colors cursor-pointer"
                style={{ color: 'var(--color-text)' }}
                onMouseEnter={(event) => {
                  event.currentTarget.style.background = 'var(--color-bg-secondary)';
                }}
                onMouseLeave={(event) => {
                  event.currentTarget.style.background = 'transparent';
                }}
              >
                <span style={{ color: 'var(--color-accent)' }}>{command.icon}</span>
                <span className="min-w-0 flex-1">
                  <span className="block text-sm">{command.label}</span>
                  <span
                    className="block truncate text-[11px]"
                    style={{ color: 'var(--color-text-tertiary)' }}
                  >
                    {command.hint}
                  </span>
                </span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
