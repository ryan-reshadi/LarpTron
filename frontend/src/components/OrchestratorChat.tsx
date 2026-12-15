import { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router';
import {
  AlertCircle,
  AudioLines,
  Bot,
  CheckCircle2,
  ListTodo,
  Loader2,
  Plus,
  Send,
  Sparkles,
} from 'lucide-react';
import { useOrchestratorSession } from '../hooks/useOrchestratorSession';
import { AnswerSources } from './AnswerSources';
import type { PendingAck } from '../hooks/useOrchestratorSession';
import type { OrchestratorMessage } from '../lib/orchestrator';

const SUGGESTIONS = [
  'What can you do?',
  'Remind me to review the project tomorrow at 9am',
  'Plan the next improvement to this project',
];

function roleLabel(message: OrchestratorMessage): string {
  if (message.role === 'user') return 'You';
  if (message.role === 'assistant') return 'Ultron';
  return 'System';
}

function formatTime(seconds?: number): string {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function MessageRow({ message }: { message: OrchestratorMessage }) {
  const isUser = message.role === 'user';
  const isSystem = message.role === 'system' || message.role === 'tool';
  const workItems = message.work_item_ids ?? message.task_ids ?? [];
  const runs = message.run_ids ?? message.mission_ids ?? [];
  const pending =
    isUser &&
    message.optimistic &&
    (!message.state || message.state === 'received');
  return (
    <div
      data-message-id={message.message_id}
      data-role={message.role}
      className={`flex ${isUser ? 'justify-end' : 'justify-start'} ${
        isSystem ? 'justify-center' : ''
      }`}
    >
      <div
        className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm leading-relaxed ${
          isSystem ? 'max-w-full px-3 py-1.5 text-xs' : ''
        }`}
        style={{
          background: isUser
            ? 'var(--color-accent-subtle, var(--color-bg-tertiary))'
            : isSystem
              ? 'transparent'
              : 'var(--color-surface)',
          border: isSystem
            ? '1px solid var(--color-border-subtle, var(--color-border))'
            : '1px solid var(--color-border)',
          color: isSystem ? 'var(--color-text-tertiary)' : 'var(--color-text)',
        }}
      >
        {!isSystem && (
          <div className="mb-1 flex items-center gap-2 text-[11px] font-medium uppercase tracking-wide"
            style={{ color: isUser ? 'var(--color-text-tertiary)' : 'var(--color-accent, var(--color-text-secondary))' }}>
            {isUser ? null : <Bot size={13} />}
            <span>{roleLabel(message)}</span>
            {formatTime(message.created_at) && (
              <span style={{ color: 'var(--color-text-tertiary)', fontWeight: 400 }}>
                {formatTime(message.created_at)}
              </span>
            )}
            {pending && <Loader2 size={11} className="animate-spin" aria-label="Sending" />}
          </div>
        )}
        <div className="whitespace-pre-wrap break-words">
          {message.content || (
            <span style={{ color: 'var(--color-text-tertiary)' }}>
              {isUser ? message.content : '…'}
            </span>
          )}
        </div>
        <AnswerSources sources={message.sources} />
        {message.error && (
          <div className="mt-2 flex items-center gap-1.5 text-xs" style={{ color: 'var(--color-error)' }}>
            <AlertCircle size={12} /> {message.error}
          </div>
        )}
        {(workItems.length > 0 || runs.length > 0) && !isSystem && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {workItems.map((id) => (
              <span
                key={id}
                className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-mono text-[10px]"
                style={{
                  background: 'var(--color-bg-secondary)',
                  color: 'var(--color-text-secondary)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <ListTodo size={10} /> {id}
              </span>
            ))}
            {runs.map((id) => (
              <span
                key={id}
                className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-mono text-[10px]"
                style={{
                  background: 'var(--color-accent-subtle, var(--color-bg-secondary))',
                  color: 'var(--color-text-secondary)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <Sparkles size={10} /> {id}
              </span>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function AckRow({ ack }: { ack: PendingAck }) {
  return (
    <div className="flex justify-start" data-testid="immediate-ack">
      <div
        className="flex max-w-[85%] items-center gap-2 rounded-2xl px-4 py-3 text-sm"
        style={{
          background: 'var(--color-surface)',
          border: '1px solid var(--color-border)',
          color: 'var(--color-text-secondary)',
        }}
      >
        <Loader2 size={14} className="animate-spin" style={{ color: 'var(--color-accent)' }} />
        <span>{ack.text}</span>
      </div>
    </div>
  );
}

export function OrchestratorChat() {
  const navigate = useNavigate();
  const session = useOrchestratorSession(1400);
  const [draft, setDraft] = useState('');
  const bottomRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  const ackByMessage = useMemo(() => {
    const map = new Map<string, PendingAck>();
    for (const ack of session.pendingAcks) map.set(ack.messageId, ack);
    return map;
  }, [session.pendingAcks]);

  const visibleAcks = session.messages.length === 0 ? session.pendingAcks : [];

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: 'end' });
  }, [session.messages.length, session.pendingAcks.length, session.loading]);

  useEffect(() => {
    if (session.conversationId) inputRef.current?.focus();
  }, [session.conversationId]);

  const submitText = async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed || session.sending) return;
    setDraft('');
    await session.sendMessage(trimmed);
    inputRef.current?.focus();
  };

  const onSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    void submitText(draft);
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      void submitText(draft);
    }
  };

  const activeWorkItems = session.workItems.filter((item) => item.state !== 'cancelled');
  const activeRuns = session.runs.filter(
    (run) => !['accepted', 'rejected', 'cancelled', 'failed'].includes(run.state),
  );

  return (
    <div className="flex h-full min-w-0 flex-1 flex-col" style={{ background: 'var(--color-bg)' }}>
      <header
        className="flex shrink-0 items-center justify-between gap-3 px-5 py-3"
        style={{ borderBottom: '1px solid var(--color-border)' }}
      >
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="grid h-7 w-7 place-items-center rounded-lg" style={{ background: 'var(--color-accent-subtle)', color: 'var(--color-accent)' }}>
              <Sparkles size={15} />
            </span>
            <h1 className="truncate text-sm font-semibold" style={{ color: 'var(--color-text)' }}>
              {session.conversation?.title || 'OpenUltron'}
            </h1>
          </div>
          <p className="mt-0.5 truncate pl-9 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            Zero-cost local Nemotron · Work Items &amp; Agent Runs
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            onClick={() => navigate('/dashboard')}
            className="hidden items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs transition-colors cursor-pointer sm:flex"
            style={{
              color: 'var(--color-text-secondary)',
              border: '1px solid var(--color-border)',
              background: 'var(--color-bg-secondary)',
            }}
            title="Open Work Items and Agent Runs"
          >
            <ListTodo size={13} />
            {activeWorkItems.length} items · {activeRuns.length} runs
          </button>
          <button
            type="button"
            onClick={() => navigate('/ultron')}
            className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs transition-colors cursor-pointer"
            style={{
              color: 'var(--color-text-secondary)',
              border: '1px solid var(--color-border)',
              background: 'var(--color-bg-secondary)',
            }}
            title="Open voice mode"
          >
            <AudioLines size={13} /> Voice
          </button>
          <button
            type="button"
            onClick={() => void session.newConversation()}
            className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs transition-colors cursor-pointer"
            style={{
              color: 'var(--color-text-secondary)',
              border: '1px solid var(--color-border)',
              background: 'var(--color-bg-secondary)',
            }}
            title="New conversation"
          >
            <Plus size={13} /> New
          </button>
        </div>
      </header>

      {session.error && (
        <div
          className="mx-4 mt-3 flex items-start justify-between gap-3 rounded-lg px-3 py-2 text-xs"
          style={{
            background: 'color-mix(in srgb, var(--color-error) 10%, transparent)',
            border: '1px solid var(--color-error)',
            color: 'var(--color-error)',
          }}
          role="alert"
        >
          <span className="flex items-center gap-1.5">
            <AlertCircle size={13} /> {session.error}
          </span>
          <button type="button" onClick={session.clearError} className="cursor-pointer underline">
            Dismiss
          </button>
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-4 px-4 py-6">
          {session.loading && session.messages.length === 0 ? (
            <div className="flex items-center justify-center py-16 text-sm" style={{ color: 'var(--color-text-tertiary)' }}>
              <Loader2 size={16} className="mr-2 animate-spin" /> Loading conversation…
            </div>
          ) : session.messages.length === 0 && session.pendingAcks.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-14 text-center">
              <div
                className="mb-4 grid h-12 w-12 place-items-center rounded-2xl"
                style={{
                  background: 'var(--color-accent-subtle)',
                  color: 'var(--color-accent)',
                  border: '1px solid var(--color-border)',
                }}
              >
                <Sparkles size={22} />
              </div>
              <h2 className="text-lg font-semibold" style={{ color: 'var(--color-text)' }}>
                What should we work on?
              </h2>
              <p className="mt-2 max-w-md text-sm" style={{ color: 'var(--color-text-secondary)' }}>
                Ask a question, track a to-do, or describe something to build. Only runnable Work
                Items start an Agent Run. Everything stays on this machine with local Nemotron.
              </p>
              <div className="mt-6 flex flex-wrap justify-center gap-2">
                {SUGGESTIONS.map((suggestion) => (
                  <button
                    key={suggestion}
                    type="button"
                    onClick={() => void submitText(suggestion)}
                    className="rounded-full px-3.5 py-1.5 text-xs transition-colors cursor-pointer"
                    style={{
                      background: 'var(--color-surface)',
                      border: '1px solid var(--color-border)',
                      color: 'var(--color-text-secondary)',
                    }}
                  >
                    {suggestion}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <>
              {session.messages.map((message) => {
                const ack = message.role === 'user' ? ackByMessage.get(message.message_id) : undefined;
                return (
                  <div key={message.message_id} className="flex flex-col gap-2">
                    <MessageRow message={message} />
                    {ack && <AckRow ack={ack} />}
                  </div>
                );
              })}
              {visibleAcks.map((ack) => (
                <AckRow key={ack.messageId} ack={ack} />
              ))}
            </>
          )}
          {session.sending && !session.pendingAcks.length &&
            session.messages[session.messages.length - 1]?.role !== 'user' && (
              <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                <Loader2 size={13} className="animate-spin" /> Sending…
              </div>
            )}
          <div ref={bottomRef} />
        </div>
      </div>

      <form
        onSubmit={onSubmit}
        className="shrink-0 px-4 pb-4 pt-2"
        style={{ background: 'var(--color-bg)' }}
      >
        <div className="mx-auto w-full max-w-3xl">
          <div
            className="flex items-end gap-2 rounded-2xl p-2"
            style={{
              background: 'var(--color-surface)',
              border: '1px solid var(--color-border)',
            }}
          >
            <label htmlFor="orchestrator-input" className="sr-only">
              Message Ultron
            </label>
            <textarea
              id="orchestrator-input"
              ref={inputRef}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={onKeyDown}
              rows={1}
              placeholder="Message Ultron… (Enter to send, Shift+Enter for a new line)"
              className="max-h-40 min-h-[40px] flex-1 resize-none bg-transparent px-2.5 py-2 text-sm outline-none"
              style={{ color: 'var(--color-text)' }}
            />
            <button
              type="submit"
              disabled={!draft.trim() || session.sending}
              aria-label="Send message"
              className="grid h-10 w-10 shrink-0 place-items-center rounded-xl transition-opacity cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
              style={{
                background: 'var(--color-accent)',
                color: 'var(--color-bg)',
              }}
            >
              {session.sending ? (
                <Loader2 size={16} className="animate-spin" />
              ) : (
                <Send size={16} />
              )}
            </button>
          </div>
          <div className="mt-2 flex items-center justify-between px-1 text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
            <span className="flex items-center gap-1">
              {session.pendingAcks.length > 0 ? (
                <>
                  <Loader2 size={10} className="animate-spin" /> Working on it…
                </>
              ) : (
                <>
                  <CheckCircle2 size={10} /> {session.conversationId ? 'Synced' : 'Connecting…'}
                </>
              )}
            </span>
            <span>Local Nemotron · zero-cost only</span>
          </div>
        </div>
      </form>
    </div>
  );
}
