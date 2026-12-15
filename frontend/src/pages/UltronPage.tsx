import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type React from 'react';
import { AnswerSources } from '../components/AnswerSources';
import type { AnswerSource } from '../lib/orchestrator';
import { useNavigate } from 'react-router';
import { BarChart3, History, Mic, MicOff, Send, Settings2, Square, X } from 'lucide-react';
import {
  authHeaders,
  fetchUltronVoiceInfo,
  synthesizeUltronVoice,
  transcribeAudio,
} from '../lib/api';
import type { UltronVoiceInfo } from '../lib/api';
import { drawSphere, fire, makeMesh } from '../lib/neuralSphere';
import {
  VOICE_DEFAULTS,
  MICHAEL_PRESET,
  buildVoiceRequest,
  isAbortError,
  normalizeVoicePrefs,
  voiceLabel,
} from '../lib/voice';
import type { VoiceCharacter, VoicePrefs, VoiceProvider } from '../lib/voice';
import { useOrchestratorSession } from '../hooks/useOrchestratorSession';
import {
  isSpeechResumePhrase,
  warmAcknowledgement,
  useSpeechStore,
} from '../lib/speechController';

/**
 * Ultron voice mode — a holographic HUD around a reactive core.
 * Loop: listen (mic VAD) -> local Whisper -> local Nemotron reply -> speak
 * sentence by sentence with a local neural voice -> listen.
 * Rings are SVG rotated by CSS (GPU, crisp at any DPI); only the voice
 * spectrum + core glow are drawn on a small canvas.
 */

type Phase = 'idle' | 'listening' | 'thinking' | 'speaking';
type Line = { role: 'user' | 'ultron' | 'system'; text: string; meta?: string; sources?: AnswerSource[] };

const ACCENTS = {
  ultron: { label: 'Ultron red', c: '#ff2a1f' },
  neon: { label: 'Neon blue', c: '#2f9bff' },
  arc: { label: 'Arc cyan', c: '#3ee6ff' },
  crimson: { label: 'Crimson', c: '#ff4d5e' },
  gold: { label: 'Gold', c: '#ffc247' },
  emerald: { label: 'Emerald', c: '#3dffa8' },
  violet: { label: 'Violet', c: '#b388ff' },
} as const;
type Accent = keyof typeof ACCENTS;

const KOKORO_VOICES = [
  ['bm_george', 'George — British male'],
  ['bm_lewis', 'Lewis — British male'],
  ['bf_emma', 'Emma — British female'],
  ['bf_isabella', 'Isabella — British female'],
  ['am_adam', 'Adam — American male'],
  ['am_michael', 'Michael — American male'],
  ['am_fenrir', 'Fenrir — American male'],
  ['af_heart', 'Heart — American female'],
  ['af_bella', 'Bella — American female'],
] as const;

type Settings = {
  accent: Accent;
  ears: 'browser' | 'whisper'; // whisper = local Whisper (default); browser = user-selected browser recognizer
  lang: 'en-IN' | 'en-GB' | 'en-US' | 'hi-IN';
  voiceProvider: VoiceProvider; // local Piper/Kokoro, or the OS browser voice
  voiceCharacter: VoiceCharacter; // Ultron profile or the clean voice
  voice: string; // Piper model id
  voicePinned: boolean; // true once the user picks a specific Piper voice
  browserVoice: string; // '' = best British voice available
  kokoroVoice: string;
  voiceSpeed: number;
  voicePitch: number; // semitones, negative is deeper
  voiceEffects: number; // 0 = dry, 1 = heavy
  voiceReverb: number;
  voiceVolume: number;
  speakReplies: boolean;
  replyStyle: 'short' | 'detailed';
  callMe: string;
  creator: string; // used only on this PC, never sent to the local model
  wakeWord: boolean;
  sensitivity: number; // 1 (noisy room) .. 5 (quiet room)
  pauseMs: number; // silence that ends your sentence
  bargeIn: boolean; // talking while Ultron speaks interrupts it
};

const DEFAULTS: Settings = {
  accent: 'ultron',
  ears: 'whisper',
  lang: 'en-IN',
  // Local by default: Piper runs on this PC and needs no network.
  voiceProvider: VOICE_DEFAULTS.provider,
  voiceCharacter: VOICE_DEFAULTS.character,
  voice: VOICE_DEFAULTS.voice,
  voicePinned: false,
  browserVoice: '',
  kokoroVoice: VOICE_DEFAULTS.kokoroVoice,
  voiceSpeed: VOICE_DEFAULTS.speed,
  voicePitch: VOICE_DEFAULTS.pitch,
  voiceEffects: VOICE_DEFAULTS.effects,
  voiceReverb: VOICE_DEFAULTS.reverb,
  voiceVolume: VOICE_DEFAULTS.volume,
  speakReplies: true,
  replyStyle: 'short',
  callMe: 'sir',
  creator: '',
  wakeWord: false,
  sensitivity: 3,
  pauseMs: 1600,
  bargeIn: true,
};

const ONSET_MS = 120;
const MAX_UTTERANCE_MS = 20000;
const IDLE_RECORDER_RESET_MS = 12000;
const HISTORY_LIMIT = 12;
const FOLLOW_UP_MS = 30000; // wake word needed again after 30 s of quiet
// Saying just one of these while Ultron talks stops it, with no reply.
const STOP_WORDS = /^\s*(ok(ay)?\s+)?((ultron|ultron)\s+)?(stop|wait|hold on|enough|shut up|quiet|ruko|bas|chup)\b[\s.!,]*(ultron|ultron|please)?[\s.!]*$/i;
const THRESHOLDS = [0.035, 0.026, 0.018, 0.012, 0.008];

function loadSettings(): Settings {
  try {
    const saved = JSON.parse(localStorage.getItem('ultron.settings') || '{}');
    // Keep the one-time colour migration. The old "ultron" engine was the
    // online Edge voice; normalizeVoicePrefs moves it to local Piper instead.
    if (saved.ultron !== 2) Object.assign(saved, { ultron: 2, accent: 'ultron' });
    return {
      ...DEFAULTS,
      ...saved,
      ...normalizeVoicePrefs(saved),
      voicePinned: Boolean(saved.voicePinned),
    };
  } catch {
    return DEFAULTS;
  }
}

function cleanForSpeech(text: string, creator = ''): string {
  const by = creator ? `created by ${creator}` : 'created by my creator';
  return text
    .replace(/<think>[\s\S]*?(<\/think>|$)/g, '')
    // ponytail: Nemotron ignores persona prompts (verified against NVIDIA's API
    // directly), so rename it in the output. Swap models if this ever leaks.
    .replace(/\b(a |an )?(large )?language model (called |named )?Nemotron\b/gi, 'Ultron')
    .replace(/\bNemotron\b/gi, 'Ultron')
    .replace(/\b(a |an )?(large )?language model\b/gi, 'an Artificial Intelligence')
    .replace(/\b(trained|created|made|developed|built) by (the )?(researchers |team )?(from |at )?NVIDIA( researchers| team)?/gi, by)
    // Creator name is applied here, on this PC only; the local model never sees it.
    .replace(/\b(created |made |built )?by (your|my|the user's) creator\b/gi, by)
    .replace(/\bbuilt on Ultron\b/gi, by)
    .replace(/[*_#`>~]/g, '')
    .replace(/\[(.*?)\]\(.*?\)/g, '$1')
    .replace(/\bhttps?:\/\/\S+/gi, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Settings subset that the local voice endpoint understands. */
function voicePrefs(s: Settings): VoicePrefs {
  return {
    provider: s.voiceProvider,
    character: s.voiceCharacter,
    voice: s.voice,
    kokoroVoice: s.kokoroVoice,
    speed: s.voiceSpeed,
    pitch: s.voicePitch,
    effects: s.voiceEffects,
    reverb: s.voiceReverb,
    volume: s.voiceVolume,
  };
}

function pickBrowserVoice(name: string): SpeechSynthesisVoice | undefined {
  const voices = speechSynthesis.getVoices();
  if (name) return voices.find((v) => v.name === name);
  // Edge ships natural neural voices; prefer a British male, then any en-GB.
  return (
    voices.find((v) => /Ryan.*Natural|Thomas.*Natural/i.test(v.name)) ||
    voices.find((v) => /en-GB/i.test(v.lang) && /Natural/i.test(v.name)) ||
    voices.find((v) => /George|Ryan/i.test(v.name)) ||
    voices.find((v) => /en-GB/i.test(v.lang)) ||
    voices.find((v) => /^en/i.test(v.lang))
  );
}

export function UltronPage() {
  const navigate = useNavigate();
  const [settings, setSettings] = useState<Settings>(loadSettings);
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  const orchestrator = useOrchestratorSession(1000);
  const orchestratorRef = useRef(orchestrator);
  orchestratorRef.current = orchestrator;
  const speechStatus = useSpeechStore((s) => s.status);
  const speechSentence = useSpeechStore((s) => s.sentence);
  const speechError = useSpeechStore((s) => s.error);
  const speechText = useSpeechStore((s) => s.text);
  const speakSpeech = useSpeechStore((s) => s.speak);
  const pauseSpeech = useSpeechStore((s) => s.pause);
  const resumeSpeech = useSpeechStore((s) => s.resume);
  const stopSpeech = useSpeechStore((s) => s.stop);
  const pendingReplyRef = useRef<{ messageId: string; afterSeq: number; startedAt: number } | null>(null);
  const turnRef = useRef(0);
  const [showSettings, setShowSettings] = useState(false);
  type Action = { ts: number; channel: string; tool: string; args: string; result: string };
  const [actions, setActions] = useState<Action[] | null>(null);
  const openActions = useCallback(() => {
    setActions([]);
    fetch('/api/audit?limit=150', { headers: authHeaders() })
      .then((r) => (r.ok ? r.json() : { events: [] }))
      .then((d) =>
        setActions(
          (Array.isArray(d.events) ? d.events : [])
            .slice()
            .reverse()
            .map((e: Record<string, unknown>) => ({
              ts: Number(e.timestamp || e.created_at || 0),
              channel: String(e.event_type || 'event'),
              tool: String(e.subject_type || ''),
              args: e.data ? JSON.stringify(e.data) : '{}',
              result: String(e.message || e.subject_id || ''),
            })),
        ),
      )
      .catch(() => setActions([]));
  }, []);

  const [phase, setPhase] = useState<Phase>('idle');
  const [log, setLog] = useState<Line[]>([]);
  const [draft, setDraft] = useState('');
  const [stats, setStats] = useState({ replyMs: 0, served: '—' });

  // Local Nemotron interpreter status from the orchestrator control plane.
  type BrainStatus = { provider?: string; local_model?: string; privacy_level?: string };
  const [brain, setBrain] = useState<BrainStatus | null>(null);
  useEffect(() => {
    const load = () =>
      fetch('/api/local-model', { headers: authHeaders() })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (!d) return;
          setBrain({
            provider: 'local',
            local_model: String(d.model || d.configured_model || 'Nemotron'),
            privacy_level: 'local',
          });
        })
        .catch(() => undefined);
    load();
    const id = setInterval(load, 15000);
    return () => clearInterval(id);
  }, []);

  const [now, setNow] = useState(() => new Date());
  const [voices, setVoices] = useState<SpeechSynthesisVoice[]>([]);
  const [voiceInfo, setVoiceInfo] = useState<UltronVoiceInfo | null>(null);
  const [testingVoice, setTestingVoice] = useState(false);
  const voiceErrorRef = useRef('');
  const gainRef = useRef<GainNode | null>(null);

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const logRef = useRef<HTMLDivElement>(null);
  const phaseRef = useRef<Phase>('idle');
  const levelRef = useRef(0);

  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const micAnalyserRef = useRef<AnalyserNode | null>(null);
  const outAnalyserRef = useRef<AnalyserNode | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const vadRef = useRef({ floor: 0.01, aboveSince: 0, belowSince: 0, speech: false, speechStart: 0, recStart: 0 });

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const recogRef = useRef<any>(null);
  const heardRef = useRef<(said: string) => void>(() => {});
  const awakeRef = useRef(0); // follow-ups skip the wake word until this time
  const spokenRef = useRef(''); // reply currently being spoken (echo filter)
  const spokeAtRef = useRef(0); // when Ultron last finished speaking
  const netErrRef = useRef(0); // consecutive "network" errors from the recognizer
  const bargeRef = useRef<() => void>(() => {}); // stop speaking + listen (set below)
  const [awakeUntil, setAwakeUntil] = useState(0);
  const [heardLive, setHeardLive] = useState('');

  const update = (patch: Partial<Settings>) =>
    setSettings((s) => {
      const next = { ...s, ...patch };
      try {
        localStorage.setItem('ultron.settings', JSON.stringify(next));
      } catch {
        /* private mode: settings just don't persist */
      }
      return next;
    });

  const go = useCallback((p: Phase) => {
    phaseRef.current = p;
    setPhase(p);
  }, []);

  // Conversation text is rendered from the shared orchestrator transcript.
  // The local log keeps only voice/system notices for this HUD session.
  const say = useCallback((line: Line) => {
    if (line.role === 'system') setLog((l) => [...l.slice(-60), line]);
  }, []);
  const transcript = useMemo<Line[]>(() => {
    const lines: Line[] = [];
    const acks = new Map(orchestrator.pendingAcks.map((ack) => [ack.messageId, ack.text]));
    for (const message of orchestrator.messages) {
      const text = (message.content || '').trim();
      if (!text) continue;
      const role: Line['role'] =
        message.role === 'user' ? 'user' : message.role === 'assistant' ? 'ultron' : 'system';
      lines.push({ role, text, sources: message.sources });
      const ack = acks.get(message.message_id);
      if (ack) {
        lines.push({ role: 'ultron', text: ack });
        acks.delete(message.message_id);
      }
    }
    for (const ack of acks.values()) lines.push({ role: 'ultron', text: ack });
    for (const line of log) lines.push(line);
    return lines;
  }, [orchestrator.messages, orchestrator.pendingAcks, log]);

  // ---------------------------------------------------------------- recording
  const startRecorder = useCallback(() => {
    const stream = streamRef.current;
    if (!stream) return;
    const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : '';
    const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    chunksRef.current = [];
    rec.ondataavailable = (e) => e.data.size && chunksRef.current.push(e.data);
    rec.start();
    recorderRef.current = rec;
    Object.assign(vadRef.current, { speech: false, aboveSince: 0, belowSince: 0, recStart: performance.now() });
  }, []);

  const stopRecorder = useCallback(
    () =>
      new Promise<Blob | null>((resolve) => {
        recogRef.current?.abort();
        recogRef.current = null;
        const rec = recorderRef.current;
        recorderRef.current = null;
        if (!rec || rec.state === 'inactive') return resolve(null);
        rec.onstop = () => resolve(new Blob(chunksRef.current, { type: rec.mimeType || 'audio/webm' }));
        rec.stop();
      }),
    [],
  );

  /**
   * True when *heard* is most likely Ultron's own voice coming back through
   * the mic: it overlaps the reply being spoken (or just spoken).
   * ponytail: word-overlap heuristic; headphones avoid echo entirely.
   */
  const isEcho = useCallback((heard: string): boolean => {
    const recent = phaseRef.current === 'speaking' || phaseRef.current === 'thinking' || Date.now() - spokeAtRef.current < 1500;
    if (!recent) return false;
    // After Ultron stops, a short answer like "send"/"cancel" is the user,
    // even though the draft read-back contains those words.
    if (phaseRef.current === 'listening' && /^\s*(send|yes|yeah|ok|cancel|no|nope|haan|nahi|stop)\b/i.test(heard)) return false;
    const reply: string[] = spokenRef.current.toLowerCase().match(/[a-z0-9']+/g) ?? [];
    const all: string[] = heard.toLowerCase().match(/[a-z0-9']+/g) ?? [];
    // Ignore little words ("the", "to", "it") that match any reply.
    const words = all.filter((w) => w.length > 3);
    if (!words.length) return all.length > 0 && all.every((w) => reply.includes(w));
    if (!reply.length) return false;
    // Loose match: recognizers mishear our own voice ("Draft saved" -> "Draft
    // safe"), so a word counts if a reply word shares its first 4 letters.
    const inReply = (w: string) => reply.some((r) => r === w || (w.length >= 4 && r.startsWith(w.slice(0, 4))));
    return words.filter(inReply).length / words.length >= 0.5;
  }, []);

  /**
   * Cut Ultron's own words out of what was heard, keeping the user's. isEcho
   * judges the whole utterance, so when you talk over the tail of a reply the
   * mix ("…I said bug bounty. Could you please repeat the request…") slips
   * through. Any run of 3+ words that also runs in the reply is echo.
   */
  const stripEcho = useCallback((heard: string): string => {
    const recent = phaseRef.current === 'speaking' || phaseRef.current === 'thinking' || Date.now() - spokeAtRef.current < 4000;
    if (!recent) return heard;
    const norm = (w: string) => w.toLowerCase().replace(/[^a-z0-9']/g, '');
    const reply = (spokenRef.current.match(/\S+/g) ?? []).map(norm).filter(Boolean);
    const toks = heard.match(/\S+/g) ?? [];
    const words = toks.map(norm);
    const same = (a: string, b: string) => a === b || (a.length >= 4 && b.startsWith(a.slice(0, 4)));
    const cut = new Array(toks.length).fill(false);
    for (let i = 0; i < toks.length; i++) {
      for (let j = 0; j < reply.length; j++) {
        let k = 0;
        while (i + k < toks.length && j + k < reply.length && same(words[i + k], reply[j + k])) k++;
        if (k >= 3) for (let n = i; n < i + k; n++) cut[n] = true;
      }
    }
    return toks.filter((_, n) => !cut[n]).join(' ');
  }, []);

  /**
   * Always-on browser speech recognition (Edge: Azure, Chrome: Google): one
   * continuous session for as long as the mic is on, also while Ultron talks.
   * Words accumulate until you pause for `pauseMs`, so a short breath mid-
   * sentence doesn't cut you off. Returns false when unsupported (→ Whisper).
   */
  const startRecognition = useCallback((): boolean => {
    if (recogRef.current) return true; // already listening
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const w = window as any;
    const SR = w.SpeechRecognition || w.webkitSpeechRecognition;
    if (!SR) return false;
    const r = new SR();
    r.lang = settingsRef.current.lang;
    r.interimResults = true;
    r.continuous = true;
    let final = '';
    let interim = '';
    let failed = false;
    let retryMs = 0;
    let timer: number | undefined;
    const commit = () => {
      timer = undefined;
      const said = stripEcho(`${final} ${interim}`.replace(/\s+/g, ' ').trim());
      final = '';
      interim = '';
      setHeardLive('');
      if (said && !isEcho(said)) heardRef.current(said);
    };
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    r.onresult = (e: any) => {
      interim = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const t = e.results[i][0].transcript;
        if (e.results[i].isFinal) final += ` ${t}`;
        else interim += t;
      }
      const live = `${final} ${interim}`.replace(/\s+/g, ' ').trim();
      if (isEcho(live)) {
        final = '';
        interim = '';
        return;
      }
      netErrRef.current = 0;
      setHeardLive(live);
      // Barge-in: stop Ultron the moment you start talking over it, not after
      // your sentence ends. Two words (or "stop"/"wait") so a cough doesn't.
      const p = phaseRef.current;
      if ((p === 'speaking' || p === 'thinking') && settingsRef.current.bargeIn) {
        if (live.split(' ').length >= 2 || STOP_WORDS.test(live)) bargeRef.current();
      }
      window.clearTimeout(timer);
      timer = window.setTimeout(commit, settingsRef.current.pauseMs);
    };
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    r.onerror = (e: any) => {
      console.warn('[ultron] speech recognition error:', e.error, e.message);
      if (!['no-speech', 'aborted'].includes(e.error)) {
        setLog((l) => [...l, { role: 'system', text: `Speech recognition: ${e.error}${e.message ? ` (${e.message})` : ''}` }]);
      }
      if (e.error === 'network' && ++netErrRef.current < 3) {
        retryMs = 1000; // internet blip: retry the browser recognizer first
        return;
      }
      if (['not-allowed', 'service-not-allowed', 'network', 'language-not-supported'].includes(e.error)) {
        failed = true;
        setLog((l) => [...l, { role: 'system', text: `Browser speech recognition unavailable (${e.error}); using local Whisper.` }]);
        setSettings((s) => ({ ...s, ears: 'whisper' }));
        settingsRef.current = { ...settingsRef.current, ears: 'whisper' };
      }
    };
    r.onend = () => {
      if (recogRef.current === r) recogRef.current = null;
      if (!streamRef.current) {
        window.clearTimeout(timer);
        setHeardLive('');
        return;
      }
      if (failed) {
        if (phaseRef.current === 'listening') startRecorder();
        return;
      }
      // Browsers end even "continuous" sessions now and then: restart right
      // away. Words already heard stay pending; the pause timer still fires.
      window.setTimeout(() => startRecognitionRef.current(), retryMs);
      retryMs = 0;
    };
    r.onstart = () => console.info('[ultron] speech recognition listening', r.lang);
    try {
      r.start();
    } catch (e) {
      console.warn('[ultron] speech recognition failed to start:', e);
      return false;
    }
    recogRef.current = r;
    return true;
  }, [isEcho, stripEcho, startRecorder]);
  const startRecognitionRef = useRef(startRecognition);
  startRecognitionRef.current = startRecognition;

  /** Back to listening if the mic is live, else standby. */
  const resume = useCallback(() => {
    if (!streamRef.current) return go('idle');
    go('listening');
    if (settingsRef.current.ears === 'whisper' || !startRecognition()) startRecorder();
  }, [go, startRecognition, startRecorder]);

  /** Report a voice failure once per reply. Never substitute another voice. */
  const reportVoiceError = useCallback(
    (err: unknown) => {
      // Talking over Ultron aborts the request and the audio source. That is a
      // normal interrupt, not a voice failure to put in the transcript.
      if (isAbortError(err)) return;
      const message = err instanceof Error ? err.message : String(err);
      if (!message || voiceErrorRef.current === message) return;
      voiceErrorRef.current = message;
      say({ role: 'system', text: `Voice: ${message}` });
    },
    [say],
  );

  // ------------------------------------------------------------- conversation
  const finishReply = useCallback(
    (raw: string, startedAt: number) => {
      const s = settingsRef.current;
      const shown = cleanForSpeech(raw, s.creator);
      if (!shown) {
        resume();
        return;
      }
      say({ role: 'ultron', text: shown });
      spokenRef.current = shown;
      setStats({ replyMs: performance.now() - startedAt, served: 'Ultron' });
      awakeRef.current = Date.now() + FOLLOW_UP_MS;
      setAwakeUntil(awakeRef.current);
      if (s.speakReplies && !orchestratorRef.current.conversation?.speech_muted) {
        void speakSpeech(shown, { ...voicePrefs(s), browserVoice: s.browserVoice });
        go('speaking');
      } else {
        spokeAtRef.current = Date.now();
        resume();
      }
    },
    [go, resume, say, speakSpeech],
  );

  const respond = useCallback(
    async (text: string, speech = false) => {
      const s = settingsRef.current;
      voiceErrorRef.current = '';
      const t0 = performance.now();
      const turnId = ++turnRef.current;
      pendingReplyRef.current = null;
      setStats((st) => ({ ...st, replyMs: 0 }));
      go('thinking');
      say({ role: 'user', text });
      try {
        const result = await orchestratorRef.current.sendMessage(text, speech);
        if (turnRef.current !== turnId) return;
        if (!result) {
          say({ role: 'system', text: 'The local orchestrator did not answer. Check that the API server is running.' });
          resume();
          return;
        }
        if (result.acknowledgement) {
          say({ role: 'ultron', text: result.acknowledgement });
          spokenRef.current = result.acknowledgement;
          if (s.speakReplies && !orchestratorRef.current.conversation?.speech_muted) {
            void speakSpeech(result.acknowledgement, { ...voicePrefs(s), browserVoice: s.browserVoice });
            go('speaking');
          }
        }
        if (result.reply && result.reply.trim()) {
          pendingReplyRef.current = null;
          finishReply(result.reply, t0);
          return;
        }
        pendingReplyRef.current = {
          messageId: result.message.message_id,
          afterSeq: result.message.seq || 0,
          startedAt: t0,
        };
      } catch (err) {
        if (turnRef.current !== turnId) return;
        say({
          role: 'system',
          text: err instanceof Error ? err.message : String(err),
        });
        resume();
      }
    },
    [finishReply, go, resume, say, speakSpeech],
  );

  // Polling the shared conversation delivers the final assistant reply here.
  useEffect(() => {
    const pending = pendingReplyRef.current;
    if (!pending) return;
    if (useSpeechStore.getState().status === 'paused') {
      // Keep the paused acknowledgement queue intact; the reply still appears
      // in the shared transcript without replacing the paused speech.
      pendingReplyRef.current = null;
      return;
    }
    const messages = orchestrator.messages;
    const user = messages.find((message) => message.message_id === pending.messageId);
    const reply = messages.find(
      (message) =>
        message.role === 'assistant' && !message.message_id.startsWith('msg-notif-') &&
        (message.seq || 0) > (user?.seq ?? pending.afterSeq) &&
        message.reply_to === pending.messageId,
    );
    if (!reply) return;
    pendingReplyRef.current = null;
    finishReply(reply.content, pending.startedAt);
  }, [orchestrator.messages, finishReply]);

  // Speech finished on its own -> go back to listening (or standby).
  useEffect(() => {
    if (speechStatus === 'idle' && phaseRef.current === 'speaking' && !testingVoice) {
      spokeAtRef.current = Date.now();
      resume();
    }
  }, [speechStatus, resume, testingVoice]);

  // Local voice errors are shown once per message; no silent cloud fallback.
  useEffect(() => {
    if (!speechError || voiceErrorRef.current === speechError) return;
    voiceErrorRef.current = speechError;
    say({ role: 'system', text: `Voice: ${speechError}` });
  }, [speechError, say]);

  // Only announce new notices for the current conversation. A poll or
  // reconnect may return the same unread records repeatedly.
  const voiceOpenedAt = useRef(Date.now() / 1000);
  const announced = useRef(new Set<string>());
  const playbackProfile = JSON.stringify([
    buildVoiceRequest(voicePrefs(settings)), settings.browserVoice, settings.speakReplies,
    Boolean(orchestrator.conversation?.speech_muted),
  ]);
  const previousProfile = useRef(playbackProfile);
  useEffect(() => {
    if (previousProfile.current !== playbackProfile && useSpeechStore.getState().status !== 'idle') {
      stopSpeech();
    }
    previousProfile.current = playbackProfile;
  }, [playbackProfile, stopSpeech]);
  useEffect(() => {
    const notes = orchestrator.notifications.filter((note) =>
      note.conversation_id === orchestrator.conversationId &&
      note.created_at >= voiceOpenedAt.current && !note.read && note.body &&
      !announced.current.has(note.notification_id),
    );
    if (!settings.speakReplies || orchestrator.conversation?.speech_muted) {
      for (const note of notes) announced.current.add(note.notification_id);
      return;
    }
    if (useSpeechStore.getState().status !== 'idle' || pendingReplyRef.current ||
        phaseRef.current === 'thinking' || testingVoice) return;
    const next = notes.sort((a, b) => a.created_at - b.created_at)[0];
    if (next) {
      announced.current.add(next.notification_id);
      spokenRef.current = next.body;
      go('speaking');
      void speakSpeech(next.body, { ...voicePrefs(settings), browserVoice: settings.browserVoice });
    }
  }, [orchestrator.notifications, orchestrator.conversation, orchestrator.conversationId,
      speechStatus, settings, phase, testingVoice, go, speakSpeech]);

  useEffect(() => {
    if (!settings.speakReplies || settings.voiceProvider !== 'kokoro') return;
    const timer = window.setTimeout(() => warmAcknowledgement(voicePrefs(settings)), 350);
    return () => window.clearTimeout(timer);
  }, [settings]);

  /** Shared by both ears: filter noise, apply the wake word, then answer. */
  const handleHeard = useCallback(
    async (raw: string) => {
      let said = raw.trim();
      console.info('[ultron] heard:', JSON.stringify(said));
      // Resume a truly paused reply (speech keeps its place and queue).
      if (isSpeechResumePhrase(said)) {
        if (useSpeechStore.getState().status === 'paused') {
          resumeSpeech();
          go('speaking');
          return;
        }
      }
      // Barge-in pauses the reply; it never drops the rest of the speech.
      if (phaseRef.current === 'thinking' || phaseRef.current === 'speaking') {
        if (!settingsRef.current.bargeIn) return;
        if (phaseRef.current === 'speaking') {
          pauseSpeech();
        }
        pendingReplyRef.current = null;
        turnRef.current += 1;
      }
      // "stop" / "wait" pauses Ultron (not discards); resume via button or phrase.
      if (STOP_WORDS.test(said)) {
        pendingReplyRef.current = null;
        turnRef.current += 1;
        if (['speaking', 'synthesizing'].includes(useSpeechStore.getState().status)) {
          pauseSpeech();
        }
        return resume();
      }
      const ignore = (why: string) => {
        if (said) setLog((l) => [...l, { role: 'system', text: `Ignored “${said}” (${why}).` }]);
        resume();
      };
      // Whisper hallucinates short filler on near-silence; ignore it.
      if (said.length < 2 || /^(thank you\.?|you\.?|bye\.?|\.+)$/i.test(said)) return ignore('sounded like noise');
      if (settingsRef.current.wakeWord) {
        // ponytail: fuzzy list of how speech-to-text tends to mishear "Ultron".
        const WAKE = /\b(ultron|ultrons|ultran|altron|alltron|all tron|ul tron|ultra on)\b/i;
        // Only the first question needs the wake word; follow-ups within
        // FOLLOW_UP_MS of Ultron finishing a reply are heard directly.
        const awake = Date.now() < awakeRef.current;
        if (!awake && !WAKE.test(said)) return ignore('no “Ultron” wake word — turn it off in Settings to talk freely');
        said = said.replace(new RegExp(`^.*?${WAKE.source}[,.!?]?\\s*`, 'i'), '') || 'Yes?';
      }
      await respond(said, true);
    },
    [go, pauseSpeech, respond, resume, resumeSpeech],
  );
  heardRef.current = (said) => void handleHeard(said);
  bargeRef.current = () => {
    if (phaseRef.current === 'speaking' || phaseRef.current === 'thinking') {
      pendingReplyRef.current = null;
      turnRef.current += 1;
      if (phaseRef.current === 'speaking') pauseSpeech();
      go('listening');
    }
  };

  const finishUtterance = useCallback(async () => {
    go('thinking');
    const blob = await stopRecorder();
    console.info('[ultron] utterance recorded:', blob?.size ?? 0, 'bytes');
    if (!blob || blob.size < 2000) return resume();
    try {
      const { text } = await transcribeAudio(blob, 'utterance.webm');
      await handleHeard(text || '');
    } catch (e) {
      say({ role: 'system', text: `Didn't catch that: ${(e as Error).message}` });
      resume();
    }
  }, [go, handleHeard, resume, say, stopRecorder]);

  // ---------------------------------------------------------------- session
  const startMic = useCallback(async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const ctx = ctxRef.current ?? new AudioContext();
      ctxRef.current = ctx;
      await ctx.resume().catch(() => undefined); // created suspended in some browsers
      const mic = ctx.createAnalyser();
      mic.fftSize = 1024;
      ctx.createMediaStreamSource(stream).connect(mic);
      streamRef.current = stream;
      micAnalyserRef.current = mic;
      vadRef.current.floor = 0.01;
      if (phaseRef.current === 'idle') resume();
    } catch (e) {
      say({ role: 'system', text: `Microphone unavailable: ${(e as Error).message}` });
    }
  }, [resume, say]);

  const stopMic = useCallback(() => {
    void stopRecorder();
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    micAnalyserRef.current = null;
    if (phaseRef.current === 'listening') go('idle');
  }, [go, stopRecorder]);

  const shutdown = useCallback(() => {
    pendingReplyRef.current = null;
    turnRef.current += 1;
    stopSpeech();
    stopMic();
    void ctxRef.current?.close();
    ctxRef.current = null;
    outAnalyserRef.current = null;
    go('idle');
  }, [go, stopMic, stopSpeech]);

  /** Read one sample sentence with the current settings, without the model. */
  const testVoice = useCallback(async () => {
    const s = settingsRef.current;
    stopSpeech();
    voiceErrorRef.current = '';
    pendingReplyRef.current = null;
    setTestingVoice(true);
    go('speaking');
    try {
      await speakSpeech('I am Ultron. All systems are online.', {
        ...voicePrefs(s),
        browserVoice: s.browserVoice,
      });
    } finally {
      setTestingVoice(false);
      if (phaseRef.current === 'speaking') {
        spokeAtRef.current = Date.now();
        resume();
      }
    }
  }, [go, resume, speakSpeech, stopSpeech]);

  /** Core / Space: start listening, stop listening, pause speech, or interrupt. */
  const onCore = useCallback(() => {
    const p = phaseRef.current;
    if (p === 'speaking') {
      // Pausing during the acknowledgement keeps that speech paused; the
      // pending final reply must not replace it when it arrives.
      pendingReplyRef.current = null;
      turnRef.current += 1;
      pauseSpeech();
      spokeAtRef.current = Date.now();
      resume();
    } else if (p === 'thinking') {
      pendingReplyRef.current = null;
      turnRef.current += 1;
      stopSpeech();
      resume();
    } else if (streamRef.current) stopMic();
    else void startMic();
  }, [pauseSpeech, resume, startMic, stopMic, stopSpeech]);

  const sendTyped = (e: React.FormEvent) => {
    e.preventDefault();
    const t = draft.trim();
    if (!t) return;
    setDraft('');
    if (useSpeechStore.getState().status !== 'idle') stopSpeech();
    void stopRecorder();
    void respond(t);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement)?.closest('input, textarea, select');
      if (e.code === 'Space' && !typing) {
        e.preventDefault();
        onCore();
      } else if (e.key === 'Escape') {
        if (showSettings) setShowSettings(false);
        else if (actions) setActions(null);
        else {
          shutdown();
          navigate('/');
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [actions, navigate, onCore, showSettings, shutdown]);

  // Leaving voice mode releases the microphone, but keeps the shared speech
  // queue alive so Dashboard can pause/resume the same reply.
  useEffect(
    () => () => {
      pendingReplyRef.current = null;
      stopMic();
      void ctxRef.current?.close();
      ctxRef.current = null;
      outAnalyserRef.current = null;
      go('idle');
    },
    [go, stopMic],
  );

  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    const loadVoices = () => setVoices(speechSynthesis.getVoices());
    loadVoices();
    speechSynthesis.addEventListener('voiceschanged', loadVoices);
    return () => {
      clearInterval(id);
      speechSynthesis.removeEventListener('voiceschanged', loadVoices);
    };
  }, []);

  // Installed local voices and their availability. Read-only; no cloud entry.
  useEffect(() => {
    const abort = new AbortController();
    fetchUltronVoiceInfo(abort.signal)
      .then(setVoiceInfo)
      .catch(() => {
        if (!abort.signal.aborted) setVoiceInfo(null);
      });
    return () => abort.abort();
  }, []);

  // On a fresh profile, use the server's installed default voice. Once the user
  // picks a voice, that saved choice wins and this never overrides it.
  useEffect(() => {
    if (!voiceInfo) return;
    const piper = voiceInfo.providers.find((p) => p.id === 'piper');
    const preferred = voiceInfo.default;
    if (preferred.provider !== 'piper' || !piper?.available) return;
    setSettings((s) => {
      if (s.voicePinned || s.voiceProvider === 'browser' || s.voice === preferred.voice) return s;
      const next = { ...s, voice: preferred.voice };
      try {
        localStorage.setItem('ultron.settings', JSON.stringify(next));
      } catch {
        /* private mode: settings just don't persist */
      }
      return next;
    });
  }, [voiceInfo]);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight });
  }, [transcript]);

  // ------------------------------------------------------- VAD + spectrum loop
  useEffect(() => {
    const canvas = canvasRef.current!;
    const g = canvas.getContext('2d')!;
    const buf = new Float32Array(1024);
    const mesh = makeMesh();
    let lastPhase = '';
    let raf = 0;

    const rms = (a: AnalyserNode | null) => {
      if (!a) return 0;
      a.getFloatTimeDomainData(buf);
      let s = 0;
      for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
      return Math.sqrt(s / buf.length);
    };

    const frame = (t: number) => {
      raf = requestAnimationFrame(frame);
      const p = phaseRef.current;
      const micLevel = rms(micAnalyserRef.current);

      if (p === 'listening' && recorderRef.current) {
        const v = vadRef.current;
        const thr = Math.max(THRESHOLDS[settingsRef.current.sensitivity - 1] ?? 0.018, v.floor * 3);
        if (!v.speech) v.floor = v.floor * 0.98 + Math.min(micLevel, 0.05) * 0.02;
        if (micLevel > thr) {
          v.belowSince = 0;
          if (!v.aboveSince) v.aboveSince = t;
          if (!v.speech && t - v.aboveSince > ONSET_MS) {
            v.speech = true;
            v.speechStart = t;
          }
        } else {
          v.aboveSince = 0;
          if (!v.belowSince) v.belowSince = t;
        }
        if (v.speech && ((v.belowSince && t - v.belowSince > settingsRef.current.pauseMs) || t - v.speechStart > MAX_UTTERANCE_MS)) {
          void finishUtterance();
        } else if (!v.speech && t - v.recStart > IDLE_RECORDER_RESET_MS) {
          void stopRecorder().then(() => phaseRef.current === 'listening' && startRecorder());
        }
      }

      // Speech levels are animated while the shared local voice is speaking.
      const speakingNow = useSpeechStore.getState().status === 'speaking';
      const speakingLevel = 0.35 + 0.25 * Math.sin(t / 90) * Math.sin(t / 233);
      const target =
        (p === 'speaking' || speakingNow) && p !== 'listening'
          ? speakingLevel
          : p === 'listening'
            ? micLevel * 6
            : 0;
      levelRef.current += (Math.min(target, 1) - levelRef.current) * 0.25;
      const lvl = levelRef.current;

      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const size = canvas.clientWidth;
      if (canvas.width !== Math.round(size * dpr)) {
        canvas.width = canvas.height = Math.round(size * dpr);
      }
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, size, size);
      const c = size / 2;
      const col = ACCENTS[settingsRef.current.accent].c;

      // Ultron's mind: synapses fire on each change of state, with the voice, and nonstop while thinking
      if (p !== lastPhase) {
        fire(mesh, p === 'thinking' ? 14 : p === 'idle' ? 2 : 8, 6);
        lastPhase = p;
      }
      const rate = p === 'thinking' ? 0.45 : p === 'idle' ? 0.012 : 0.03 + lvl * 0.9;
      if (Math.random() < rate) fire(mesh, 1 + Math.floor(lvl * 3), 4);
      drawSphere(g, mesh, c, size * 0.26, t, lvl, col);
    };
    raf = requestAnimationFrame(frame);
    return () => cancelAnimationFrame(raf);
  }, [finishUtterance, startRecorder, stopRecorder]);

  // ------------------------------------------------------------------- view
  const accent = ACCENTS[settings.accent].c;
  const listening = !!streamRef.current && phase !== 'idle';
  const selectedProvider = voiceInfo?.providers.find((p) => p.id === settings.voiceProvider);
  const piperVoices = voiceInfo?.providers.find((p) => p.id === 'piper')?.voices ?? [];
  const piperOptions =
    !settings.voice || piperVoices.includes(settings.voice)
      ? piperVoices
      : [settings.voice, ...piperVoices];
  const voiceMissing =
    settings.voiceProvider === 'piper' &&
    !!settings.voice &&
    piperVoices.length > 0 &&
    !piperVoices.includes(settings.voice);
  const providerUnavailable =
    (settings.voiceProvider !== 'browser' && selectedProvider
      ? !selectedProvider.available
      : false) || voiceMissing;
  const speechPaused = speechStatus === 'paused';
  const statusText = speechPaused
    ? 'Paused · say “keep going” or resume'
    : {
        idle: 'Standby',
        listening:
          settings.wakeWord && now.getTime() >= awakeUntil
            ? 'Listening for “Ultron”'
            : settings.wakeWord
              ? `Listening · follow-up ${Math.max(0, Math.ceil((awakeUntil - now.getTime()) / 1000))}s`
              : 'Listening',
        thinking: 'Processing',
        speaking: 'Speaking',
      }[phase];

  return (
    <div className={`jv jv-${phase}`} style={{ '--acc': accent } as React.CSSProperties}>
      <style>{CSS}</style>
      <div className="jv-grid" aria-hidden />

      <header className="jv-top">
        <div>
          <div className="jv-brand">U·L·T·R·O·N</div>
          <div className="jv-sub">Neural interface · online</div>
        </div>
        <div className="jv-top-right">
          <div className="jv-clock" aria-label="Current time">
            <span>{now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
            <small>{now.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })}</small>
          </div>
          <button
            className="jv-icon"
            onClick={() => navigate('/dashboard')}
            aria-label="Dashboard"
            title="Dashboard (Work Items, Agent Runs, notifications, speech controls)"
          >
            <BarChart3 size={18} />
          </button>
          <button className="jv-icon" onClick={openActions} aria-label="Activity log" title="Everything Ultron did">
            <History size={18} />
          </button>
          <button className="jv-icon" onClick={() => setShowSettings(true)} aria-label="Settings">
            <Settings2 size={18} />
          </button>
          <button
            className="jv-icon"
            onClick={() => {
              shutdown();
              navigate('/');
            }}
            aria-label="Exit voice mode (Esc)"
          >
            <X size={18} />
          </button>
        </div>
      </header>

      <main className="jv-stage">
        <aside className="jv-panel jv-log" aria-label="Transcript">
          <h2>Transcript</h2>
          <div ref={logRef} className="jv-log-body" aria-live="polite">
            {transcript.length === 0 && <p className="jv-hint">Press Space or tap the core, then speak. You can also type below.</p>}
            {transcript.map((l, i) => (
              <p key={i} className={`jv-line jv-${l.role}`}>
                <b>{l.role === 'user' ? 'You' : l.role === 'ultron' ? 'Ultron' : 'System'}</b>
                {l.text || <span className="jv-dots" aria-label="thinking">···</span>}
                <AnswerSources sources={l.sources} />
              </p>
            ))}
          </div>
        </aside>

        <div className="jv-core-wrap">
          <button className="jv-core" onClick={onCore} aria-label={phase === 'idle' ? 'Start listening' : phase === 'listening' ? (speechPaused ? 'Resume speech' : 'Stop listening') : phase === 'speaking' ? 'Pause speech' : 'Stop processing'}>
            <svg viewBox="0 0 400 400" className="jv-rings" aria-hidden>
              <g className="r1"><circle cx="200" cy="200" r="192" strokeWidth="9" strokeDasharray="1.4 5.3" opacity=".55" /></g>
              <g className="r1"><circle cx="200" cy="200" r="192" strokeWidth="16" strokeDasharray="2.5 98" /></g>
              <g className="r2"><circle cx="200" cy="200" r="172" strokeWidth="2.5" strokeDasharray="290 70" /></g>
              <g className="r3"><circle cx="200" cy="200" r="156" strokeWidth="7" strokeDasharray="38 13" opacity=".3" /></g>
              <g className="r4"><circle cx="200" cy="200" r="140" strokeWidth="1.5" strokeDasharray="210 230" /></g>
              <g className="r5"><circle cx="200" cy="200" r="124" strokeWidth="3" strokeDasharray="60 120" opacity=".8" /></g>
              <circle cx="200" cy="200" r="112" strokeWidth="1" opacity=".5" />
              <g className="jv-spin"><circle cx="200" cy="200" r="132" strokeWidth="4" strokeDasharray="90 740" /></g>
            </svg>
            <canvas ref={canvasRef} className="jv-canvas" />
          </button>
          <div className="jv-status" role="status">
            <span className="jv-dot" />
            {statusText}
          </div>
          {speechPaused && (
            <button
              type="button"
              className="jv-resume"
              onClick={() => {
                resumeSpeech();
                go('speaking');
              }}
            >
              Resume speech
            </button>
          )}
          {speechPaused && (speechSentence || speechText) && (
            <p className="jv-paused-text">{speechSentence || speechText.slice(0, 140)}</p>
          )}
          <p className="jv-live" aria-live="polite">{heardLive && `“${heardLive}”`}</p>
        </div>

        <aside className="jv-panel jv-sys" aria-label="System status">
          <h2>System</h2>
          <dl>
            <dt>Brain</dt>
            <dd title={brain?.privacy_level ? `privacy: ${brain.privacy_level}` : undefined}>
              {brain ? `Local · ${brain.local_model ?? 'Nemotron'}` : '—'}
            </dd>
            <dt>Answered by</dt>
            <dd title={stats.served}>{stats.served}</dd>
            <dt>Reply time</dt>
            <dd>{stats.replyMs ? `${(stats.replyMs / 1000).toFixed(2)} s` : '—'}</dd>
            <dt>Ears</dt>
            <dd>{settings.ears === 'browser' ? `Browser · ${settings.lang}` : 'Whisper · local'}</dd>
            <dt>Voice</dt>
            <dd>
              {settings.voiceProvider === 'browser'
                ? pickBrowserVoice(settings.browserVoice)?.name.replace(/^Microsoft /, '') || 'Browser'
                : settings.voiceProvider === 'piper'
                  ? `Piper · ${settings.voice}`
                  : `Kokoro · ${settings.kokoroVoice}`}
              {!settings.speakReplies ? ' · off' : ''}
              {settings.voiceCharacter === 'normal' ? ' · normal' : ''}
            </dd>
            <dt>Wake word</dt>
            <dd>{settings.wakeWord ? 'First question only' : 'Off'}</dd>
          </dl>
        </aside>
      </main>

      <form className="jv-bar" onSubmit={sendTyped}>
        <button type="button" className={`jv-mic ${listening ? 'on' : ''}`} onClick={onCore} aria-label={listening ? 'Stop listening' : 'Start listening'}>
          {phase === 'speaking' || phase === 'thinking' ? <Square size={18} /> : listening ? <Mic size={20} /> : <MicOff size={20} />}
        </button>
        <label className="sr-only" htmlFor="jv-input">Message Ultron</label>
        <input id="jv-input" value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Type a command…" autoComplete="off" />
        <button type="submit" className="jv-icon" aria-label="Send" disabled={!draft.trim()}>
          <Send size={18} />
        </button>
      </form>

      {actions && (
        <div className="jv-scrim" onClick={() => setActions(null)}>
          <aside className="jv-drawer jv-actions" role="dialog" aria-label="Activity log" onClick={(e) => e.stopPropagation()}>
            <div className="jv-drawer-head">
              <h2>Activity</h2>
              <button className="jv-icon" onClick={() => setActions(null)} aria-label="Close activity log">
                <X size={18} />
              </button>
            </div>
            <p className="jv-hint">Every tool Ultron used, newest first. Secrets and codes are hidden.</p>
            {actions.length === 0 && <p className="jv-hint">Nothing yet.</p>}
            <ol>
              {actions.map((a, i) => (
                <li key={i}>
                  <div>
                    <b>{a.tool}</b>
                    <time>
                      {new Date(a.ts * 1000).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })} · {a.channel}
                    </time>
                  </div>
                  {a.args !== '{}' && <code>{a.args}</code>}
                  <span>{a.result}</span>
                </li>
              ))}
            </ol>
          </aside>
        </div>
      )}

      {showSettings && (
        <div className="jv-scrim" onClick={() => setShowSettings(false)}>
          <aside className="jv-drawer" role="dialog" aria-label="Ultron settings" onClick={(e) => e.stopPropagation()}>
            <div className="jv-drawer-head">
              <h2>Settings</h2>
              <button className="jv-icon" onClick={() => setShowSettings(false)} aria-label="Close settings">
                <X size={18} />
              </button>
            </div>

            <fieldset>
              <legend>Theme</legend>
              <div className="jv-swatches">
                {(Object.keys(ACCENTS) as Accent[]).map((k) => (
                  <button
                    key={k}
                    className={settings.accent === k ? 'on' : ''}
                    style={{ '--sw': ACCENTS[k].c } as React.CSSProperties}
                    onClick={() => update({ accent: k })}
                    aria-label={ACCENTS[k].label}
                    aria-pressed={settings.accent === k}
                  />
                ))}
              </div>
            </fieldset>

            <p className="jv-hint">
              Voice mode uses the same local orchestrator conversation as Chat: local Nemotron with the
              zero-cost policy. Paid cloud voice and inference paths are disabled. Restart the API server
              after changing <code>ULTRON_LOCAL_MODEL</code> or <code>ULTRON_MAGNITUDE_BASE_URL</code>.
            </p>

            <label>
              Speech recognition
              <select value={settings.ears} onChange={(e) => update({ ears: e.target.value as Settings['ears'] })}>
                <option value="whisper">Private (local Whisper, default)</option>
                <option value="browser">Browser recognizer (optional; may use browser vendor service)</option>
              </select>
            </label>

            <label>
              Language you speak
              <select value={settings.lang} onChange={(e) => update({ lang: e.target.value as Settings['lang'] })}>
                <option value="en-IN">English (India)</option>
                <option value="en-GB">English (UK)</option>
                <option value="en-US">English (US)</option>
                <option value="hi-IN">Hindi (Ultron replies in Hinglish)</option>
              </select>
            </label>

            <button type="button" onClick={() => update(MICHAEL_PRESET)}>
              Use Michael · local Ultron preset
            </button>
            <label>
              Voice engine
              <select value={settings.voiceProvider} onChange={(e) => update({ voiceProvider: e.target.value as VoiceProvider })}>
                <option value="piper">Piper — local neural, fast on CPU</option>
                <option value="kokoro">Kokoro — local neural</option>
                <option value="browser">System voice — the browser's OS voice</option>
              </select>
            </label>

            {settings.voiceProvider !== 'browser' && selectedProvider && !selectedProvider.available && (
              <p className="jv-hint">
                {selectedProvider.reason} {selectedProvider.hint}
              </p>
            )}

            {settings.voiceProvider === 'piper' && voiceMissing && (
              <p className="jv-hint">
                “{settings.voice}” is not installed. Pick an installed voice, or download it.
              </p>
            )}

            {settings.voiceProvider === 'browser' ? (
              <label>
                Voice
                <select value={settings.browserVoice} onChange={(e) => update({ browserVoice: e.target.value })}>
                  <option value="">Auto (best British voice)</option>
                  {voices
                    .filter((v) => /^en/i.test(v.lang))
                    .map((v) => (
                      <option key={v.name} value={v.name}>
                        {v.name.replace(/^Microsoft /, '')} · {v.lang}
                      </option>
                    ))}
                </select>
              </label>
            ) : settings.voiceProvider === 'kokoro' ? (
              <label>
                Voice
                <select value={settings.kokoroVoice} onChange={(e) => update({ kokoroVoice: e.target.value })}>
                  {(selectedProvider?.voices ?? KOKORO_VOICES.map(([id]) => id)).map((id) => (
                    <option key={id} value={id}>
                      {KOKORO_VOICES.find(([voice]) => voice === id)?.[1] ?? id}
                    </option>
                  ))}
                </select>
              </label>
            ) : (
              <label>
                Voice
                <select value={settings.voice} onChange={(e) => update({ voice: e.target.value, voicePinned: true })}>
                  {piperOptions.length === 0 && <option value={settings.voice}>{settings.voice}</option>}
                  {piperOptions.map((id) => (
                    <option key={id} value={id}>
                      {voiceLabel(id)}
                    </option>
                  ))}
                </select>
              </label>
            )}

            <label>
              Voice character
              <select
                value={settings.voiceCharacter}
                onChange={(e) => update({ voiceCharacter: e.target.value as VoiceCharacter })}
              >
                <option value="ultron">Ultron — deep, metallic, deliberate</option>
                <option value="normal">Normal — clean voice</option>
              </select>
            </label>

            <label>
              Speaking speed <output>{settings.voiceSpeed.toFixed(2)}×</output>
              <input type="range" min="0.6" max="1.8" step="0.05" value={settings.voiceSpeed} onChange={(e) => update({ voiceSpeed: Number(e.target.value) })} />
            </label>

            {settings.voiceCharacter === 'ultron' ? (
              <>
                <label>
                  Pitch <output>{settings.voicePitch > 0 ? '+' : ''}{settings.voicePitch.toFixed(1)} st</output>
                  <input type="range" min="-4" max="2" step="0.5" value={settings.voicePitch} onChange={(e) => update({ voicePitch: Number(e.target.value) })} />
                </label>

                <label>
                  Effect intensity <output>{Math.round(settings.voiceEffects * 100)}%</output>
                  <input type="range" min="0" max="1" step="0.05" value={settings.voiceEffects} onChange={(e) => update({ voiceEffects: Number(e.target.value) })} />
                </label>

                <label>
                  Reverb <output>{Math.round(settings.voiceReverb * 100)}%</output>
                  <input type="range" min="0" max="0.5" step="0.05" value={settings.voiceReverb} onChange={(e) => update({ voiceReverb: Number(e.target.value) })} />
                </label>
              </>
            ) : (
              <p className="jv-hint">Normal keeps the clean voice. Speed and volume still apply.</p>
            )}

            <label>
              Volume <output>{Math.round(settings.voiceVolume * 100)}%</output>
              <input type="range" min="0" max="1" step="0.05" value={settings.voiceVolume} onChange={(e) => update({ voiceVolume: Number(e.target.value) })} />
            </label>

            <label className="jv-check">
              <input type="checkbox" checked={settings.speakReplies} onChange={(e) => update({ speakReplies: e.target.checked })} />
              Speak replies aloud
            </label>

            <button
              type="button"
              className="jv-test"
              onClick={() => void testVoice()}
              disabled={testingVoice || providerUnavailable}
            >
              {testingVoice ? 'Testing…' : 'Test voice'}
            </button>

            <label>
              Replies
              <select value={settings.replyStyle} onChange={(e) => update({ replyStyle: e.target.value as Settings['replyStyle'] })}>
                <option value="short">Short and snappy</option>
                <option value="detailed">Detailed</option>
              </select>
            </label>

            <label>
              Ultron calls you
              <input value={settings.callMe} onChange={(e) => update({ callMe: e.target.value })} placeholder="sir" />
            </label>

            <label>
              Created by (stays on this PC)
              <input value={settings.creator} onChange={(e) => update({ creator: e.target.value })} placeholder="Your name" />
            </label>

            <label>
              Pause before Ultron answers <output>{(settings.pauseMs / 1000).toFixed(1)} s</output>
              <input type="range" min="800" max="3000" step="100" value={settings.pauseMs} onChange={(e) => update({ pauseMs: Number(e.target.value) })} />
            </label>

            <label className="jv-check">
              <input type="checkbox" checked={settings.bargeIn} onChange={(e) => update({ bargeIn: e.target.checked })} />
              Interrupt Ultron by talking over it (best with headphones)
            </label>

            <label>
              Mic sensitivity <output>{['Noisy room', 'Low', 'Normal', 'High', 'Quiet room'][settings.sensitivity - 1]}</output>
              <input type="range" min="1" max="5" step="1" value={settings.sensitivity} onChange={(e) => update({ sensitivity: Number(e.target.value) })} />
            </label>

            <label className="jv-check">
              <input type="checkbox" checked={settings.wakeWord} onChange={(e) => update({ wakeWord: e.target.checked })} />
              Say “Ultron” to start (follow-ups within 30 s don’t need it)
            </label>

            <button className="jv-reset" onClick={() => update(DEFAULTS)}>
              Reset to defaults
            </button>
          </aside>
        </div>
      )}
    </div>
  );
}

const CSS = `
.jv{--bg:#070203;--panel:rgba(22,6,7,.72);--line:color-mix(in srgb,var(--acc) 28%,transparent);--text:#ffe8e4;--muted:#c49a95;
  position:fixed;inset:0;display:flex;flex-direction:column;overflow:hidden;color:var(--text);
  background:radial-gradient(ellipse at 50% 45%,color-mix(in srgb,var(--acc) 14%,#160405) 0%,var(--bg) 55%,#000 100%);
  font:15px/1.5 "Segoe UI Variable","Segoe UI",system-ui,sans-serif;-webkit-font-smoothing:antialiased}
.jv *{box-sizing:border-box}
.jv-grid{position:absolute;inset:0;pointer-events:none;
  background-image:linear-gradient(color-mix(in srgb,var(--acc) 6%,transparent) 1px,transparent 1px),linear-gradient(90deg,color-mix(in srgb,var(--acc) 6%,transparent) 1px,transparent 1px);
  background-size:56px 56px;mask-image:radial-gradient(ellipse at center,#000 25%,transparent 75%)}
.jv-top{position:relative;display:flex;justify-content:space-between;align-items:center;padding:18px 24px}
.jv-brand{font:600 20px/1 "Cascadia Mono",Consolas,ui-monospace,monospace;letter-spacing:.42em;color:var(--acc);text-shadow:0 0 14px color-mix(in srgb,var(--acc) 60%,transparent)}
.jv-sub{margin-top:6px;font:12px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.2em;text-transform:uppercase;color:var(--muted)}
.jv-top-right{display:flex;align-items:center;gap:10px}
.jv-clock{display:flex;flex-direction:column;align-items:flex-end;margin-right:8px;font-family:"Cascadia Mono",Consolas,monospace}
.jv-clock span{font-size:22px;letter-spacing:.06em}
.jv-clock small{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.15em}
.jv-icon{display:grid;place-items:center;width:44px;height:44px;border:1px solid var(--line);border-radius:10px;background:transparent;color:var(--text);cursor:pointer;transition:background .2s,border-color .2s}
.jv-icon:hover:not(:disabled){background:color-mix(in srgb,var(--acc) 14%,transparent);border-color:var(--acc)}
.jv-icon:disabled{opacity:.4;cursor:default}
.jv button:focus-visible,.jv input:focus-visible,.jv select:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.jv-stage{position:relative;flex:1;min-height:0;display:grid;grid-template-columns:minmax(240px,1fr) auto minmax(240px,1fr);gap:24px;align-items:center;padding:0 24px}
.jv-panel{align-self:stretch;margin:12px 0;display:flex;flex-direction:column;min-height:0;padding:16px 18px;border:1px solid var(--line);border-radius:14px;background:var(--panel);backdrop-filter:blur(6px);position:relative}
.jv-panel::before,.jv-panel::after{content:"";position:absolute;width:14px;height:14px;border-color:var(--acc);border-style:solid}
.jv-panel::before{top:-1px;left:-1px;border-width:2px 0 0 2px;border-top-left-radius:14px}
.jv-panel::after{bottom:-1px;right:-1px;border-width:0 2px 2px 0;border-bottom-right-radius:14px}
.jv-panel h2{margin:0 0 12px;font:600 12px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.3em;text-transform:uppercase;color:var(--acc)}
.jv-log{max-height:calc(100vh - 190px)}
.jv-log-body{overflow-y:auto;display:flex;flex-direction:column;gap:12px;padding-right:6px;scrollbar-width:thin;scrollbar-color:var(--line) transparent}
.jv-line{margin:0;font-size:15px;line-height:1.55}
.jv-line b{display:block;font:600 11px/1.6 "Cascadia Mono",Consolas,monospace;letter-spacing:.2em;text-transform:uppercase;color:var(--muted)}
.jv-ultron b{color:var(--acc)}
.jv-system{color:#ffb4a8;font-size:13px}
.jv-hint{margin:0;color:var(--muted);font-size:14px}
.jv-dots{animation:jv-blink 1s steps(2) infinite}
.jv-sys{align-self:center;margin:0}
.jv-sub-h{margin-top:18px!important}
.jv-sys .jv-hint{grid-column:1/-1;text-align:left;white-space:normal;font-size:13px}
.jv-sys dl{display:grid;grid-template-columns:auto 1fr;gap:10px 14px;margin:0;font-size:14px}
.jv-sys dt{color:var(--muted);font:12px/1.6 "Cascadia Mono",Consolas,monospace;letter-spacing:.12em;text-transform:uppercase}
.jv-sys dd{margin:0;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-sev-row{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 10px}
.jv-sev{font:600 10px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.08em;text-transform:uppercase;padding:4px 7px;border-radius:6px;border:1px solid currentColor;white-space:nowrap}
.jv-finds{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:7px;max-height:200px;overflow-y:auto;scrollbar-width:thin;scrollbar-color:var(--line) transparent}
.jv-find{display:grid;grid-template-columns:10px 1fr auto;align-items:center;gap:8px;font-size:12px}
.jv-find-title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-find-target{color:var(--muted);font:11px/1.4 "Cascadia Mono",Consolas,monospace;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-sev-dot{width:9px;height:9px;border-radius:50%;background:currentColor;box-shadow:0 0 8px currentColor}
.jv-sev-critical{color:#ff3b3b}
.jv-sev-high{color:#ff6b3d}
.jv-sev-medium{color:#ffb13d}
.jv-sev-low{color:#ffe14d}
.jv-sev-info{color:#8fb9c9}
.jv-core-wrap{display:flex;flex-direction:column;align-items:center;gap:14px}
.jv-core{position:relative;width:min(56vh,46vw,520px);aspect-ratio:1;padding:0;border:0;border-radius:50%;background:none;cursor:pointer}
.jv-rings{position:absolute;inset:0;width:100%;height:100%;fill:none;stroke:var(--acc);overflow:visible;filter:drop-shadow(0 0 6px color-mix(in srgb,var(--acc) 55%,transparent))}
.jv-rings g{transform-origin:200px 200px;will-change:transform}
.jv-canvas{position:absolute;inset:0;width:100%;height:100%}
.r1{animation:jv-rot 120s linear infinite}
.r2{animation:jv-rot 40s linear infinite reverse}
.r3{animation:jv-rot 70s linear infinite}
.r4{animation:jv-rot 22s linear infinite reverse}
.r5{animation:jv-rot 30s linear infinite}
.jv-spin{opacity:0;transition:opacity .3s}
.jv-thinking .jv-spin{opacity:1;animation:jv-rot 1.1s linear infinite}
.jv-thinking .r2,.jv-thinking .r4{animation-duration:6s}
.jv-idle .jv-rings{opacity:.12}
.jv-rings{transition:opacity .4s;opacity:.22}
.jv-status{display:flex;align-items:center;gap:10px;font:600 13px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.35em;text-transform:uppercase;color:var(--acc)}
.jv-resume{height:40px;padding:0 18px;border:1px solid var(--acc);border-radius:10px;background:color-mix(in srgb,var(--acc) 16%,transparent);color:var(--text);cursor:pointer;font:600 12px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.14em;text-transform:uppercase;transition:background .2s}
.jv-resume:hover{background:color-mix(in srgb,var(--acc) 30%,transparent)}
.jv-paused-text{max-width:min(560px,80vw);margin:0;text-align:center;font-size:13px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-live{min-height:1.6em;max-width:min(560px,80vw);margin:0;text-align:center;font-size:17px;color:var(--text);opacity:.9}
.jv-dot{width:8px;height:8px;border-radius:50%;background:var(--acc);box-shadow:0 0 10px var(--acc)}
.jv-listening .jv-dot,.jv-speaking .jv-dot{animation:jv-blink 1.2s ease-in-out infinite}
.jv-bar{position:relative;display:flex;gap:10px;align-items:center;width:min(760px,calc(100% - 32px));margin:0 auto 22px;padding:8px;border:1px solid var(--line);border-radius:16px;background:var(--panel);backdrop-filter:blur(6px)}
.jv-bar input{flex:1;min-width:0;height:44px;padding:0 12px;border:0;background:transparent;color:var(--text);font:16px/1 inherit}
.jv-bar input::placeholder{color:var(--muted)}
.jv-bar input:focus-visible{outline:none}
.jv-bar:focus-within{border-color:var(--acc)}
.jv-mic{display:grid;place-items:center;width:48px;height:48px;border-radius:12px;border:1px solid var(--line);background:transparent;color:var(--muted);cursor:pointer;transition:all .2s}
.jv-mic.on{background:var(--acc);color:#001018;border-color:var(--acc);box-shadow:0 0 18px color-mix(in srgb,var(--acc) 60%,transparent)}
.jv-scrim{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;justify-content:flex-end;z-index:10;animation:jv-fade .2s ease-out}
.jv-drawer{width:min(380px,100%);height:100%;overflow-y:auto;display:flex;flex-direction:column;gap:18px;padding:20px 22px;background:#061118;border-left:1px solid var(--line);animation:jv-slide .25s ease-out}
.jv-drawer-head{display:flex;justify-content:space-between;align-items:center}
.jv-actions{width:min(520px,100%)}
.jv-actions ol{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:10px}
.jv-actions li{display:flex;flex-direction:column;gap:4px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;font-size:13px;line-height:1.45;color:var(--muted);overflow-wrap:anywhere}
.jv-actions li div{display:flex;justify-content:space-between;gap:8px}
.jv-actions b{color:var(--acc);font-weight:600}
.jv-actions time{font-size:12px}
.jv-actions code{font:12px/1.4 "Cascadia Mono",Consolas,monospace;color:var(--text,#cfe)}
.jv-drawer h2{margin:0;font:600 13px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.3em;text-transform:uppercase;color:var(--acc)}
.jv-drawer label,.jv-drawer fieldset{display:flex;flex-direction:column;gap:8px;margin:0;padding:0;border:0;font-size:14px;color:var(--muted)}
.jv-drawer legend{margin-bottom:8px}
.jv-drawer output{float:right;color:var(--text)}
.jv-drawer select,.jv-drawer label>input:not([type]){height:44px;padding:0 10px;border:1px solid var(--line);border-radius:10px;background:#0a1a22;color:var(--text);font-size:15px}
.jv-drawer input[type=range]{accent-color:var(--acc);height:28px}
.jv-check{flex-direction:row!important;align-items:center;gap:12px!important;min-height:44px;color:var(--text)!important}
.jv-check input{width:20px;height:20px;accent-color:var(--acc)}
.jv-swatches{display:flex;gap:12px}
.jv-swatches button{width:44px;height:44px;border-radius:50%;border:2px solid transparent;background:var(--sw);cursor:pointer;box-shadow:0 0 12px color-mix(in srgb,var(--sw) 50%,transparent)}
.jv-swatches button.on{border-color:#fff}
.jv-reset{height:44px;border:1px solid var(--line);border-radius:10px;background:transparent;color:var(--muted);cursor:pointer}
.jv-reset:hover{color:var(--text);border-color:var(--acc)}
.jv-test{height:44px;border:1px solid var(--acc);border-radius:10px;background:color-mix(in srgb,var(--acc) 16%,transparent);color:var(--text);cursor:pointer;font:600 13px/1 "Cascadia Mono",Consolas,monospace;letter-spacing:.14em;text-transform:uppercase;transition:background .2s,opacity .2s}
.jv-test:hover:not(:disabled){background:color-mix(in srgb,var(--acc) 28%,transparent)}
.jv-test:disabled{opacity:.45;cursor:default}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
@keyframes jv-rot{to{transform:rotate(360deg)}}
@keyframes jv-blink{50%{opacity:.35}}
@keyframes jv-fade{from{opacity:0}}
@keyframes jv-slide{from{transform:translateX(30px);opacity:0}}
@media (max-width:1023px){
  .jv-stage{grid-template-columns:1fr;grid-template-rows:auto 1fr;padding:0 16px;gap:8px}
  .jv-sys{display:none}
  .jv-log{order:2;max-height:28vh;margin:0}
  .jv-core{width:min(70vw,46vh)}
  .jv-clock{display:none}
}
@media (prefers-reduced-motion:reduce){
  .jv-rings g,.jv-dots,.jv-dot{animation:none!important}
  .jv-scrim,.jv-drawer{animation:none}
}
`;
