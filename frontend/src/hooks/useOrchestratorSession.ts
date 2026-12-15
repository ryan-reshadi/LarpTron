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
  question?: boolean;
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
  sendMessage: (text: string, speech?: boolean) => Promise<SendMessageResult | null>;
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
      setOptimistic((current) => {
        const persisted = new Set(detail.messages.map((m) => m.message_id));
        return current.filter((m) => !persisted.has(m.message_id));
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

  // Check only recent messages while waiting for a short answer. Full polling
  // still reconciles the work items, notifications and conversation history.
  useEffect(() => {
    const pending = new Set(Object.values(acks).filter((ack) => ack.question).map((ack) => ack.messageId));
    if (!conversationId || !pending.size) return;
    let stopped = false;
    let timer: number;
    const check = async () => {
      try {
        const { messages } = await orchestratorApi.recentMessages(conversationId);
        if (stopped || conversationRef.current !== conversationId) return;
        const replies = messages.filter((m) => m.role === 'assistant' && m.reply_to && pending.has(m.reply_to));
        if (replies.length) {
          const ids = new Set(replies.map((m) => m.message_id));
          setOptimistic((current) => [...current.filter((m) => !ids.has(m.message_id)), ...replies]);
          setAcks((current) => {
            const next = { ...current };
            for (const reply of replies) delete next[reply.reply_to!];
            return next;
          });
        }
      } catch {
        // A transient miss is retried by this poll and the regular refresh.
      }
      if (!stopped) timer = window.setTimeout(check, 200);
    };
    timer = window.setTimeout(check, 150);
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [acks, conversationId]);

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
            message.reply_to === id,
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
      return (aSeq || Infinity) - (bSeq || Infinity);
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

  const sendMessage = useCallback(async (text: string, speech = false) => {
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
      modality: speech ? 'speech' : 'typed',
      state: 'received',
      optimistic: true,
      created_at: Date.now() / 1000,
    };
    setOptimistic((current) => [...current, local]);
    setSending(true);
    setError(null);
    try {
      const result = speech
        ? await orchestratorApi.sendSpeech(id, trimmed, messageId)
        : await orchestratorApi.sendMessage(id, {
            text: trimmed, message_id: messageId, source: 'web',
          });
      if ('reason' in result) throw new Error(result.reason);
      if (conversationRef.current !== id) return result;
      const assistant = result.data?.assistant_message;
      if (assistant) {
        setOptimistic((current) => [
          ...current.filter((m) => m.message_id !== messageId && m.message_id !== assistant.message_id),
          result.message, assistant,
        ]);
      }
      if (result.acknowledgement || result.data?.question_pending) {
        setAcks((current) => ({
          ...current,
          [messageId]: {
            messageId,
            text: result.acknowledgement || 'Thinking…',
            sentAt: Date.now(),
            question: result.data?.question_pending,
          },
        }));
      }
      if (!assistant && !result.data?.question_pending) {
        window.setTimeout(() => void refresh(), 150);
        window.setTimeout(() => void refresh(), 600);
      } else if (result.data?.question_pending) {
        setOptimistic((current) => [...current.filter((m) => m.message_id !== messageId), result.message]);
      }
      return result;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setOptimistic((current) =>
        current.filter((message) => message.message_id !== messageId),
      );
      if (speech) throw err;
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
