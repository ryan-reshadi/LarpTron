import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router';
import {
  NEW_CONVERSATION_EVENT,
  SWITCH_CONVERSATION_EVENT,
  orchestratorApi,
  requestSwitchConversation,
  storedConversationId,
} from '../../lib/orchestrator';
import type { OrchestratorConversation } from '../../lib/orchestrator';

interface Props {
  searchQuery: string;
}

function formatRelativeTime(seconds?: number): string {
  if (!seconds) return '';
  const diff = Date.now() - seconds * 1000;
  const minutes = Math.floor(diff / 60000);
  if (minutes < 1) return 'Just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return new Date(seconds * 1000).toLocaleDateString();
}

export function ConversationList({ searchQuery }: Props) {
  const navigate = useNavigate();
  const [conversations, setConversations] = useState<OrchestratorConversation[]>([]);
  const [activeId, setActiveId] = useState(storedConversationId());

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const data = await orchestratorApi.listConversations(80);
        if (!cancelled) setConversations(data.conversations);
      } catch {
        // The list is non-critical; chat still works when it fails.
      }
    };
    void load();
    const interval = window.setInterval(() => void load(), 3000);
    const onNew = () => setActiveId(storedConversationId());
    const onSwitch = (event: Event) =>
      setActiveId((event as CustomEvent<string>).detail || storedConversationId());
    window.addEventListener(NEW_CONVERSATION_EVENT, onNew);
    window.addEventListener(SWITCH_CONVERSATION_EVENT, onSwitch as EventListener);
    return () => {
      cancelled = true;
      window.clearInterval(interval);
      window.removeEventListener(NEW_CONVERSATION_EVENT, onNew);
      window.removeEventListener(SWITCH_CONVERSATION_EVENT, onSwitch as EventListener);
    };
  }, []);

  const query = searchQuery.trim().toLowerCase();
  const filtered = query
    ? conversations.filter((conversation) =>
        (conversation.title || 'Untitled conversation').toLowerCase().includes(query),
      )
    : conversations;

  if (filtered.length === 0) {
    return (
      <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
        {query ? 'No matching chats' : 'No conversations yet'}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-0.5 py-1">
      {filtered.map((conversation) => {
        const isActive = conversation.conversation_id === activeId;
        return (
          <div
            key={conversation.conversation_id}
            className="group flex items-center rounded-lg cursor-pointer transition-colors"
            style={{
              background: isActive ? 'var(--color-bg-tertiary)' : 'transparent',
            }}
          >
            <button
              type="button"
              onClick={() => {
                setActiveId(conversation.conversation_id);
                requestSwitchConversation(conversation.conversation_id);
                navigate('/');
              }}
              className="flex-1 text-left px-3 py-2 min-w-0 cursor-pointer"
            >
              <div
                className="text-sm truncate"
                style={{
                  color: isActive ? 'var(--color-text)' : 'var(--color-text-secondary)',
                  fontWeight: isActive ? 500 : 400,
                }}
              >
                {conversation.title || 'Untitled conversation'}
              </div>
              <div className="text-[11px] mt-0.5" style={{ color: 'var(--color-text-tertiary)' }}>
                {formatRelativeTime(conversation.updated_at)}
              </div>
            </button>
          </div>
        );
      })}
    </div>
  );
}
