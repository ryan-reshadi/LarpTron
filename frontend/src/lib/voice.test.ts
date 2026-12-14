import { describe, expect, it } from 'vitest';

import {
  VOICE_DEFAULTS,
  buildVoiceRequest,
  isAbortError,
  normalizeVoicePrefs,
  voiceLabel,
} from './voice';

describe('voice preferences', () => {
  it('defaults to the local Piper profile', () => {
    expect(VOICE_DEFAULTS.provider).toBe('piper');
    expect(VOICE_DEFAULTS.pitch).toBeLessThan(0);
    expect(VOICE_DEFAULTS.effects).toBeGreaterThan(0);
  });

  it('migrates the old online Ultron engine to local Piper', () => {
    expect(normalizeVoicePrefs({ engine: 'ultron' }).provider).toBe('piper');
  });

  it('keeps a saved normal character', () => {
    expect(normalizeVoicePrefs({ voiceCharacter: 'normal' }).character).toBe('normal');
  });

  it('keeps an explicit browser choice', () => {
    expect(normalizeVoicePrefs({ engine: 'browser' }).provider).toBe('browser');
  });

  it('keeps an explicit Kokoro choice and its voice', () => {
    const prefs = normalizeVoicePrefs({ engine: 'kokoro', kokoroVoice: 'bf_emma' });
    expect(prefs.provider).toBe('kokoro');
    expect(prefs.kokoroVoice).toBe('bf_emma');
  });

  it('clamps out-of-range values instead of trusting storage', () => {
    const prefs = normalizeVoicePrefs({
      voiceSpeed: 9,
      voicePitch: -99,
      voiceEffects: 4,
      voiceReverb: -1,
      voiceVolume: 3,
    });
    expect(prefs.speed).toBe(1.8);
    expect(prefs.pitch).toBe(-6);
    expect(prefs.effects).toBe(1);
    expect(prefs.reverb).toBe(0);
    expect(prefs.volume).toBe(1);
  });

  it('builds a local request for Piper', () => {
    const request = buildVoiceRequest({
      ...VOICE_DEFAULTS,
      voice: 'en_GB-alan-medium',
      speed: 1.1,
      pitch: -2,
    });
    expect(request).toEqual({
      provider: 'piper',
      voice: 'en_GB-alan-medium',
      speed: 1.1,
      pitch: -2,
      effects: VOICE_DEFAULTS.effects,
      reverb: VOICE_DEFAULTS.reverb,
    });
  });

  it('sends a dry profile when the normal character is chosen', () => {
    const request = buildVoiceRequest({ ...VOICE_DEFAULTS, character: 'normal' });
    expect(request?.pitch).toBe(0);
    expect(request?.effects).toBe(0);
    expect(request?.reverb).toBe(0);
    expect(request?.speed).toBe(VOICE_DEFAULTS.speed);
  });

  it('treats an AbortError as a cancellation, not a failure', () => {
    expect(isAbortError({ name: 'AbortError' })).toBe(true);
    expect(isAbortError(new Error('voice unavailable'))).toBe(false);
    expect(isAbortError(null)).toBe(false);
  });

  it('uses the Kokoro voice for a Kokoro request', () => {
    expect(buildVoiceRequest({ ...VOICE_DEFAULTS, provider: 'kokoro' })?.voice).toBe(
      VOICE_DEFAULTS.kokoroVoice,
    );
  });

  it('sends nothing to the server for the browser voice', () => {
    expect(buildVoiceRequest({ ...VOICE_DEFAULTS, provider: 'browser' })).toBeNull();
  });

  it('labels a Piper voice readably', () => {
    expect(voiceLabel('en_GB-northern_english_male-medium')).toBe(
      'en_GB · northern english male · medium',
    );
  });
});
