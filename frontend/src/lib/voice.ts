/**
 * Voice preferences shared by the HUD and the local voice endpoint.
 *
 * The first version of the HUD stored a voice "engine" (ultron/browser/kokoro).
 * "ultron" meant the cloud Edge voice, so saved settings are migrated to the
 * local Piper profile instead of being carried over.
 */

export type VoiceProvider = 'piper' | 'kokoro' | 'browser';
export type VoiceCharacter = 'ultron' | 'normal';

export interface VoicePrefs {
  provider: VoiceProvider;
  /** Ultron adds pitch and effects; normal sends the clean voice. */
  character: VoiceCharacter;
  /** Piper voice id, e.g. en_GB-northern_english_male-medium. */
  voice: string;
  /** Kokoro voice id, used only when provider is kokoro. */
  kokoroVoice: string;
  speed: number;
  /** Semitones; negative is deeper. */
  pitch: number;
  /** 0 = dry, 1 = heavy. */
  effects: number;
  /** 0 = dry, 1 = very wet. */
  reverb: number;
  /** Playback gain, 0..1. Applied in the browser, not baked into the WAV. */
  volume: number;
}

export interface UltronVoiceRequest {
  provider: 'piper' | 'kokoro';
  voice: string;
  speed: number;
  pitch: number;
  effects: number;
  reverb: number;
}

export const VOICE_DEFAULTS: VoicePrefs = {
  provider: 'piper',
  character: 'ultron',
  voice: 'en_GB-northern_english_male-medium',
  kokoroVoice: 'bm_george',
  speed: 1.0,
  pitch: -1.5,
  effects: 0.35,
  reverb: 0.12,
  volume: 1.0,
};

const PROVIDERS: VoiceProvider[] = ['piper', 'kokoro', 'browser'];

export const MICHAEL_PRESET = {
  voiceProvider: 'kokoro',
  kokoroVoice: 'am_michael',
  voiceCharacter: 'ultron',
  voiceSpeed: 1,
  voicePitch: -0.75,
  voiceEffects: 0.16,
  voiceReverb: 0.025,
  ears: 'whisper',
} as const;

function numberIn(value: unknown, low: number, high: number, fallback: number): number {
  const n = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(low, Math.min(high, n));
}

function providerFrom(raw: Record<string, unknown>): VoiceProvider {
  const stored = raw.provider;
  if (typeof stored === 'string' && (PROVIDERS as string[]).includes(stored)) {
    return stored as VoiceProvider;
  }
  // Migration: "ultron" was the online Edge voice. It becomes local Piper.
  if (raw.engine === 'browser') return 'browser';
  if (raw.engine === 'kokoro') return 'kokoro';
  return 'piper';
}

/** Clamp and migrate a saved settings object. Never throws. */
export function normalizeVoicePrefs(
  raw: Record<string, unknown> | null | undefined,
): VoicePrefs {
  const saved = raw ?? {};
  const provider = providerFrom(saved);
  const voice =
    typeof saved.voice === 'string' && saved.voice.trim()
      ? saved.voice.trim()
      : VOICE_DEFAULTS.voice;
  const kokoroVoice =
    typeof saved.kokoroVoice === 'string' && saved.kokoroVoice.trim()
      ? saved.kokoroVoice.trim()
      : VOICE_DEFAULTS.kokoroVoice;
  return {
    provider,
    character: saved.voiceCharacter === 'normal' ? 'normal' : 'ultron',
    voice,
    kokoroVoice,
    speed: numberIn(saved.voiceSpeed, 0.6, 1.8, VOICE_DEFAULTS.speed),
    pitch: numberIn(saved.voicePitch, -6, 6, VOICE_DEFAULTS.pitch),
    effects: numberIn(saved.voiceEffects, 0, 1, VOICE_DEFAULTS.effects),
    reverb: numberIn(saved.voiceReverb, 0, 1, VOICE_DEFAULTS.reverb),
    volume: numberIn(saved.voiceVolume, 0, 1, VOICE_DEFAULTS.volume),
  };
}

/** Null means "play the operating-system voice in the browser". */
export function buildVoiceRequest(prefs: VoicePrefs): UltronVoiceRequest | null {
  if (prefs.provider === 'browser') return null;
  const dry = prefs.character === 'normal';
  return {
    provider: prefs.provider,
    voice: prefs.provider === 'kokoro' ? prefs.kokoroVoice : prefs.voice,
    speed: prefs.speed,
    pitch: dry ? 0 : prefs.pitch,
    effects: dry ? 0 : prefs.effects,
    reverb: dry ? 0 : prefs.reverb,
  };
}

/** A fetch or playback cancelled by the user is not an error to report. */
export function isAbortError(err: unknown): boolean {
  return (
    typeof err === 'object' &&
    err !== null &&
    (err as { name?: unknown }).name === 'AbortError'
  );
}

/** Human label for a Piper voice id. */
export function voiceLabel(id: string): string {
  const [locale, ...rest] = id.split('-');
  if (rest.length === 0) return id;
  const quality = rest.pop();
  const name = rest.join('-').replace(/_/g, ' ');
  return `${locale} · ${name}${quality ? ` · ${quality}` : ''}`;
}
