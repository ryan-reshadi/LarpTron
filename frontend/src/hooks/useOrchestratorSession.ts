import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  NEW_CONVERSATION_EVENT,
  SWITCH_CONVERSATION_EVENT,
  newMessageId,
  orchestratorApi,
  rememberConversationId,
  storedConversationId,
} from '../lib/orchestrator';
import type {
  AgentRun,
  OrchestratorConversation,
  OrchestratorMessage,
  OrchestratorNotification,
  SendMessageResult,
  WorkItem,
} from '../lib/orchestrator';

export interface PendingAck {
  messageId: string;
  text: string;
  sentAt: number;
}

export interface OrchestratorSession {
  conversationId: string;
  conversation: OrchestratorConversation | null;
  messages: OrchestratorMessage[];
  workItems: WorkItem[];
  runs: AgentRun[];
  notifications: OrchestratorNotification[];
  unread: number;
  pendingAcks: PendingAck[];
  loading: boolean;
  sending: boolean;
  error: string | null;
  sendMessage: (text: string) => Promise<SendMessageResult | null>;
  newConversation: () => Promise<void>;
  refresh: () => Promise<void>;
  clearError: () => void;
}

function sameMessage(a: OrchestratorMessage, b: OrchestratorMessage): boolean {
  return a.message_id === b.message_id && a.content === b.content && a.state === b.state;
}

export function useOrchestratorSession(pollMs = 1500): OrchestratorSession {
  const [conversationId, setConversationId] = useState(storedConversationId);
  const [conversation, setConversation] = useState<OrchestratorConversation | null>(null);
  const [serverMessages, setServerMessages] = useState<OrchestratorMessage[]>([]);
  const [optimistic, setOptimistic] = useState<OrchestratorMessage[]>([]);
  const [workItems, setWorkItems] = useState<WorkItem[]>([]);
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [notifications, setNotifications] = useState<OrchestratorNotification[]>([]);
  const [unread, setUnread] = useState(0);
  const [acks, setAcks] = useState<Record<string, PendingAck>>({});
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const conversationRef = useRef(conversationId);
  conversationRef.current = conversationId;
  const refreshTokenRef = useRef(0);

  const refresh = useCallback(async () => {
    const id = conversationRef.current;
    if (!id) return;
    const token = ++refreshTokenRef.current;
    try {
      const [detail, notificationList] = await Promise.all([
        orchestratorApi.getConversation(id),
        orchestratorApi.listNotifications(id, 60).catch(() => ({
          notifications: [] as OrchestratorNotification[],
          unread: 0,
        })),
      ]);
      if (token !== refreshTokenRef.current || conversationRef.current !== id) return;
      setConversation(detail.conversation);
      setServerMessages((previous) => {
        const next = detail.messages;
        if (
          previous.length === next.length &&
          previous.every((message, index) => sameMessage(message, next[index]))
        ) {
          return previous;
        }
        return next;
      });
      setWorkItems(detail.work_items);
      setRuns(detail.runs);
      setNotifications(notificationList.notifications);
      setUnread(notificationList.unread);
      setError(null);
    } catch (err) {
      if (token !== refreshTokenRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const createFresh = useCallback(async () => {
    const created = await orchestratorApi.createConversation();
    conversationRef.current = created.conversation_id;
    rememberConversationId(created.conversation_id);
    setConversationId(created.conversation_id);
    setConversation(created);
    setServerMessages([]);
    setOptimistic([]);
    setWorkItems([]);
    setRuns([]);
    setNotifications([]);
    setUnread(0);
    setAcks({});
    setError(null);
  }, []);

  const newConversation = useCallback(async () => {
    try {
      await createFresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [createFresh]);

  // Ensure the active conversation exists on the backend (create once if the
  // stored id is missing or from an older database).
  useEffect(() => {
    let cancelled = false;
    const boot = async () => {
      setLoading(true);
      try {
        const stored = conversationRef.current;
        if (stored) {
          try {
            const detail = await orchestratorApi.getConversation(stored);
            if (cancelled) return;
            setConversation(detail.conversation);
            setServerMessages(detail.messages);
            setWorkItems(detail.work_items);
            setRuns(detail.runs);
            setLoading(false);
            void refresh();
            return;
          } catch {
            // Stored conversation no longer exists; create a fresh one.
          }
        }
        if (cancelled) return;
        await createFresh();
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void boot();
    return () => {
      cancelled = true;
    };
    // Only run on mount; switching/creating is handled by events below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Poll the conversation and its notifications while active.
  useEffect(() => {
    if (!conversationId) return;
    void refresh();
    const id = window.setInterval(() => {
      void refresh();
    }, pollMs);
    return () => window.clearInterval(id);
  }, [conversationId, pollMs, refresh]);

  // Sidebar / voice mode can request a new conversation or switch chats.
  useEffect(() => {
    const onNew = () => {
      void newConversation();
    };
    const onSwitch = (event: Event) => {
      const id = (event as CustomEvent<string>).detail;
      if (!id) return;
      conversationRef.current = id;
      rememberConversationId(id);
      setConversationId(id);
      setConversation(null);
      setServerMessages([]);
      setOptimistic([]);
      setWorkItems([]);
      setRuns([]);
      setAcks({});
      setError(null);
      // Load the switched conversation immediately; polling keeps it fresh.
      void refresh();
    };
    window.addEventListener(NEW_CONVERSATION_EVENT, onNew);
    window.addEventListener(SWITCH_CONVERSATION_EVENT, onSwitch as EventListener);
    return () => {
      window.removeEventListener(NEW_CONVERSATION_EVENT, onNew);
      window.removeEventListener(SWITCH_CONVERSATION_EVENT, onSwitch as EventListener);
    };
  }, [newConversation, refresh]);

  // Clear immediate acknowledgements once the assistant reply has landed.
  useEffect(() => {
    setAcks((current) => {
      const ids = Object.keys(current);
      if (!ids.length) return current;
      let changed = false;
      const next = { ...current };
      for (const id of ids) {
        const pending = next[id];
        const user = serverMessages.find((message) => message.message_id === id);
        const reply = serverMessages.find(
          (message) =>
            message.role === 'assistant' &&
            (message.seq || 0) > (user?.seq ?? 0) &&
            (!message.reply_to || message.reply_to === id),
        );
        const expired = Date.now() - pending.sentAt > 180000;
        const failed = user?.state === 'failed';
        if (reply || failed || expired) {
          delete next[id];
          changed = true;
        }
      }
      return changed ? next : current;
    });
  }, [serverMessages]);

  const messages = useMemo(() => {
    const ids = new Set(serverMessages.map((message) => message.message_id));
    const pending = optimistic.filter((message) => !ids.has(message.message_id));
    return [...serverMessages, ...pending].sort((a, b) => {
      const aSeq = a.seq || 0;
      const bSeq = b.seq || 0;
      if (aSeq !== bSeq) return aSeq - bSeq;
      // Optimistic messages have seq 0; put them after the server history.
      return Number(Boolean(a.optimistic)) - Number(Boolean(b.optimistic));
    });
  }, [serverMessages, optimistic]);

  const pendingAcks = useMemo(() => {
    const items = Object.values(acks).sort((a, b) => a.sentAt - b.sentAt);
    // Keep the acknowledgement tied to its user message: if the optimistic
    // message is still waiting, show it right after that message in the UI.
    return items.filter((ack) => {
      const user = serverMessages.find((message) => message.message_id === ack.messageId);
      return !user || !user.state || user.state !== 'failed';
    });
  }, [acks, serverMessages]);

  const sendMessage = useCallback(async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return null;
    let id = conversationRef.current;
    if (!id) {
      try {
        const created = await orchestratorApi.createConversation();
        id = created.conversation_id;
        conversationRef.current = id;
        rememberConversationId(id);
        setConversationId(id);
        setConversation(created);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return null;
      }
    }
    const messageId = newMessageId();
    const local: OrchestratorMessage = {
      message_id: messageId,
      conversation_id: id,
      seq: 0,
      role: 'user',
      content: trimmed,
      modality: 'typed',
      state: 'received',
      optimistic: true,
      created_at: Date.now() / 1000,
    };
    setOptimistic((current) => [...current, local]);
    setSending(true);
    setError(null);
    try {
      const result = await orchestratorApi.sendMessage(id, {
        text: trimmed,
        message_id: messageId,
        source: 'web',
      });
      if (result.acknowledgement) {
        setAcks((current) => ({
          ...current,
          [messageId]: {
            messageId,
            text: result.acknowledgement,
            sentAt: Date.now(),
          },
        }));
      }
      window.setTimeout(() => void refresh(), 150);
      window.setTimeout(() => void refresh(), 600);
      return result;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setOptimistic((current) =>
        current.filter((message) => message.message_id !== messageId),
      );
      return null;
    } finally {
      setSending(false);
    }
  }, [refresh]);

  return {
    conversationId,
    conversation,
    messages,
    workItems,
    runs,
    notifications,
    unread,
    pendingAcks,
    loading,
    sending,
    error,
    sendMessage,
    newConversation,
    refresh,
    clearError: () => setError(null),
  };
}
