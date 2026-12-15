import { create } from 'zustand';
import { synthesizeUltronVoice } from './api';
import { buildVoiceRequest } from './voice';
import type { VoicePrefs } from './voice';
import type { UltronVoiceRequest } from './voice';

/**
 * One speech queue for the whole app (voice mode + Dashboard resume button).
 *
 * Pause is a true pause: the current audio buffer keeps its playback offset,
 * the remaining sentences stay queued, and the queue resumes from the exact
 * point. It never silently discards the rest of a reply.
 */

export type SpeechStatus = 'idle' | 'synthesizing' | 'speaking' | 'paused';

export type SpeechPrefs = VoicePrefs & { browserVoice?: string };

interface SpeechState {
  status: SpeechStatus;
  /** Text of the reply being spoken (or paused). */
  text: string;
  /** Sentence currently playing / waiting to resume. */
  sentence: string;
  error: string | null;
  speak: (text: string, prefs: SpeechPrefs) => Promise<void>;
  pause: () => void;
  resume: () => void;
  stop: () => void;
  clearError: () => void;
}

let generation = 0;
const ACK = "Working on it, I'll get back to you in a second.";
let acknowledgement: { key: string; audio: Promise<Blob> } | undefined;

function audioFor(sentence: string, request: UltronVoiceRequest, signal?: AbortSignal): Promise<Blob> {
  if (sentence !== ACK) return synthesizeUltronVoice(sentence, request, signal);
  const key = JSON.stringify(request);
  if (acknowledgement?.key === key) return acknowledgement.audio;
  const audio = synthesizeUltronVoice(sentence, request).catch((error) => {
    if (acknowledgement?.audio === audio) acknowledgement = undefined;
    throw error;
  });
  acknowledgement = { key, audio };
  return audio;
}

export function warmAcknowledgement(prefs: VoicePrefs): void {
  const request = buildVoiceRequest(prefs);
  if (request?.provider === 'kokoro') void audioFor(ACK, request).catch(() => {});
}
let sentences: string[] = [];
let fetchController: AbortController | null = null;
let prefsSnapshot: SpeechPrefs | null = null;
let paused = false;
let wakeWaiter: (() => void) | null = null;

let audioCtx: AudioContext | null = null;
let gainNode: GainNode | null = null;
let activeSource: AudioBufferSourceNode | null = null;
let activeBuffer: AudioBuffer | null = null;
let activeResolve: (() => void) | null = null;
let startedAt = 0;
let resumeOffset = 0;
let activeGen = 0;

function context(): AudioContext {
  if (!audioCtx) {
    const Ctor =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext })
        .webkitAudioContext;
    audioCtx = new Ctor();
  }
  if (!gainNode) {
    gainNode = audioCtx.createGain();
    gainNode.connect(audioCtx.destination);
  }
  return audioCtx;
}

function splitSentences(text: string): string[] {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (!clean) return [];
  const parts = clean.split(/(?<=[.!?…])\s+/);
  const out: string[] = [];
  for (const raw of parts) {
    let part = raw.trim();
    while (part.length > 900) {
      const cut = part.lastIndexOf(' ', 900);
      const at = cut > 200 ? cut : 900;
      out.push(part.slice(0, at).trim());
      part = part.slice(at).trim();
    }
    if (part) out.push(part);
  }
  return out;
}

function pickBrowserVoice(name: string): SpeechSynthesisVoice | undefined {
  const voices = window.speechSynthesis?.getVoices?.() ?? [];
  if (name) return voices.find((v) => v.name === name);
  return (
    voices.find((v) => /Ryan.*Natural|Thomas.*Natural/i.test(v.name)) ||
    voices.find((v) => /en-GB/i.test(v.lang) && /Natural/i.test(v.name)) ||
    voices.find((v) => /George|Ryan/i.test(v.name)) ||
    voices.find((v) => /en-GB/i.test(v.lang)) ||
    voices.find((v) => /^en/i.test(v.lang))
  );
}

function stopSource(): void {
  const src = activeSource;
  activeSource = null;
  if (src) {
    src.onended = null;
    try {
      src.stop();
    } catch {
      // already stopped
    }
  }
}

function waitIfPaused(): Promise<void> {
  if (!paused) return Promise.resolve();
  return new Promise<void>((resolve) => {
    wakeWaiter = resolve;
  });
}

function startBufferFrom(offset: number, gen: number): void {
  if (!activeBuffer || !prefsSnapshot) return;
  if (gen !== generation) return;
  const ctx = context();
  const src = ctx.createBufferSource();
  src.buffer = activeBuffer;
  src.connect(gainNode!);
  if (gainNode) {
    gainNode.gain.value = Math.max(0, Math.min(1, prefsSnapshot.volume));
  }
  activeSource = src;
  activeGen = gen;
  startedAt = ctx.currentTime;
  resumeOffset = Math.max(0, Math.min(offset, activeBuffer.duration));
  // Keep the resolver in a local closure so pause/resume can keep using the
  // same play promise while the source is stopped and restarted.
  const resolveNow = activeResolve;
  src.onended = () => {
    if (activeSource !== src) return;
    activeSource = null;
    activeBuffer = null;
    activeResolve = null;
    resumeOffset = 0;
    resolveNow?.();
  };
  src.start(0, resumeOffset);
  useSpeechStore.setState({ status: 'speaking' });
}

function playBufferBlob(blob: Blob, gen: number): Promise<void> {
  return new Promise<void>((resolve) => {
    void (async () => {
      try {
        const ctx = context();
        const data = await blob.arrayBuffer();
        const buffer = await ctx.decodeAudioData(data);
        if (gen !== generation) {
          resolve();
          return;
        }
        activeBuffer = buffer;
        activeResolve = resolve;
        activeGen = gen;
        resumeOffset = 0;
        if (paused) {
          // Paused while decoding: keep the buffer ready and start from 0 on
          // resume instead of playing a sentence the user already paused.
          useSpeechStore.setState({ status: 'paused' });
        } else {
          startBufferFrom(0, gen);
        }
      } catch (err) {
        if (gen === generation) {
          useSpeechStore.setState({
            error: err instanceof Error ? err.message : 'Could not play voice audio',
          });
        }
        resolve();
      }
    })();
  });
}

function playBrowserSentence(text: string, gen: number): Promise<void> {
  return new Promise<void>((resolve) => {
    if (gen !== generation || !prefsSnapshot || !('speechSynthesis' in window)) {
      resolve();
      return;
    }
    const prefs = prefsSnapshot;
    const utterance = new SpeechSynthesisUtterance(text);
    const voice = pickBrowserVoice(prefs.browserVoice || '');
    if (voice) utterance.voice = voice;
    utterance.rate = prefs.speed;
    utterance.pitch = Math.max(
      0,
      Math.min(
        2,
        2 ** ((prefs.character === 'normal' ? 0 : prefs.pitch) / 12),
      ),
    );
    utterance.volume = Math.max(0, Math.min(1, prefs.volume));
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      resolve();
    };
    utterance.onend = done;
    utterance.onerror = (event) => {
      if (gen === generation && event.error !== 'interrupted' && event.error !== 'canceled') {
        useSpeechStore.setState({ error: `Browser voice: ${event.error}` });
      }
      done();
    };
    window.speechSynthesis.speak(utterance);
    useSpeechStore.setState({ status: 'speaking' });
    if (paused) window.speechSynthesis.pause();
  });
}

async function runQueue(gen: number): Promise<void> {
  const prefs = prefsSnapshot;
  if (!prefs) return;
  const signal = fetchController?.signal;
  let nextAudio: Promise<Blob> | undefined;
  for (let index = 0; index < sentences.length; index++) {
    if (gen !== generation) return;
    const sentence = sentences[index];
    useSpeechStore.setState({ sentence });
    await waitIfPaused();
    if (gen !== generation) return;

    if (prefs.provider === 'browser') {
      await waitIfPaused();
      if (gen !== generation) return;
      await playBrowserSentence(sentence, gen);
      continue;
    }

    useSpeechStore.setState({ status: paused ? 'paused' : 'synthesizing' });
    let blob: Blob;
    try {
      const request = buildVoiceRequest(prefs);
      if (!request) throw new Error('Only local Piper/Kokoro or browser voice are supported');
      blob = await (nextAudio ?? audioFor(sentence, request, signal));
      nextAudio = undefined;
      if (gen === generation && index + 1 < sentences.length) {
        nextAudio = audioFor(sentences[index + 1], request, signal);
        // Playback can outlast a failed fetch. The next iteration reports it.
        void nextAudio.catch(() => {});
      }
    } catch (err) {
      if (gen !== generation) return;
      useSpeechStore.setState({
        status: paused ? 'paused' : 'idle',
        error: err instanceof Error ? err.message : String(err),
      });
      return;
    }
    if (gen !== generation) return;
    await waitIfPaused();
    if (gen !== generation) return;
    await playBufferBlob(blob, gen);
  }
  if (gen === generation) {
    useSpeechStore.setState({ status: 'idle', sentence: '' });
    activeBuffer = null;
    activeSource = null;
    resumeOffset = 0;
  }
}

function finishPauseCurrent(): void {
  if (!activeSource || !audioCtx || !activeBuffer) return;
  const elapsed = Math.max(0, audioCtx.currentTime - startedAt);
  resumeOffset = Math.min(activeBuffer.duration, resumeOffset + elapsed);
  const src = activeSource;
  activeSource = null;
  src.onended = null;
  try {
    src.stop();
  } catch {
    // already stopped
  }
}

export const useSpeechStore = create<SpeechState>((set, get) => ({
  status: 'idle',
  text: '',
  sentence: '',
  error: null,

  speak: async (text: string, prefs: SpeechPrefs) => {
    const parts = splitSentences(text);
    if (!parts.length) return;
    // A new reply replaces any old speech (including paused speech).
    generation += 1;
    const gen = generation;
    fetchController?.abort();
    fetchController = new AbortController();
    paused = false;
    wakeWaiter?.();
    wakeWaiter = null;
    stopSource();
    activeBuffer = null;
    activeResolve?.();
    activeResolve = null;
    resumeOffset = 0;
    if ('speechSynthesis' in window) window.speechSynthesis.cancel();
    sentences = parts;
    prefsSnapshot = prefs;
    activeGen = gen;
    set({
      status: prefs.provider === 'browser' ? 'speaking' : 'synthesizing',
      text,
      sentence: parts[0],
      error: null,
    });
    // Browsers can start a suspended AudioContext only after a user gesture;
    // voice mode and the speak button both run inside one.
    try {
      if (prefs.provider !== 'browser') {
        const ctx = context();
        if (ctx.state === 'suspended') await ctx.resume();
      }
    } catch {
      // playBufferBlob reports the real playback error
    }
    if (gen !== generation) return;
    await runQueue(gen);
  },

  pause: () => {
    if (get().status === 'idle' || paused) return;
    paused = true;
    if ('speechSynthesis' in window && window.speechSynthesis.speaking) {
      window.speechSynthesis.pause();
    }
    finishPauseCurrent();
    set({ status: 'paused' });
  },

  resume: () => {
    if (!paused) return;
    paused = false;
    if ('speechSynthesis' in window) window.speechSynthesis.resume();
    const waiter = wakeWaiter;
    wakeWaiter = null;
    if (activeBuffer && activeResolve) {
      startBufferFrom(resumeOffset, activeGen);
    } else {
      set({ status: 'speaking' });
    }
    waiter?.();
  },

  stop: () => {
    generation += 1;
    fetchController?.abort();
    paused = false;
    wakeWaiter?.();
    wakeWaiter = null;
    sentences = [];
    stopSource();
    activeBuffer = null;
    activeResolve?.();
    activeResolve = null;
    resumeOffset = 0;
    if ('speechSynthesis' in window) window.speechSynthesis.cancel();
    set({ status: 'idle', sentence: '', error: null });
  },

  clearError: () => set({ error: null }),
}));

/** Test seam: reset module-level playback handles between cases. */
export function __resetSpeechForTests(): void {
  generation += 1;
  paused = false;
  wakeWaiter = null;
  sentences = [];
  stopSource();
  activeBuffer = null;
  activeResolve = null;
  resumeOffset = 0;
  if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
    window.speechSynthesis.cancel();
  }
  useSpeechStore.setState({
    status: 'idle',
    text: '',
    sentence: '',
    error: null,
  });
}

export const SPEECH_RESUME_PHRASES =
  /^\s*(please\s+)?(keep going|continue|go on)( with (your|the) explanation| your explanation| explaining)?\s*[.!?]*\s*$/i;

export function isSpeechResumePhrase(text: string): boolean {
  return SPEECH_RESUME_PHRASES.test(text);
}
