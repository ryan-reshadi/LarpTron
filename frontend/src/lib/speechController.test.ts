import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./api', () => ({
  synthesizeUltronVoice: vi.fn(async () => new Blob(['RIFF'], { type: 'audio/wav' })),
}));

import { __resetSpeechForTests, useSpeechStore, warmAcknowledgement, type SpeechPrefs } from './speechController';
import { synthesizeUltronVoice } from './api';

const PREFS: SpeechPrefs = {
  provider: 'piper',
  voice: 'en_GB-northern_english_male-medium',
  kokoroVoice: '',
  character: 'ultron',
  speed: 1,
  pitch: -1.5,
  effects: 0.35,
  reverb: 0.12,
  volume: 1,
};

class FakeSource {
  buffer: unknown = null;
  onended: (() => void) | null = null;
  start = vi.fn();
  stop = vi.fn();
  connect = vi.fn();
}

class FakeGain {
  gain = { value: 1 };
  connect = vi.fn();
}

describe('speech controller pause during decode', () => {
  let sources: FakeSource[] = [];
  let decode: ((buffer: { duration: number }) => void) | null = null;

  beforeEach(() => {
    sources = [];
    decode = null;
    class FakeAudioContext {
      currentTime = 0;
      state = 'running';
      destination = {};
      resume = vi.fn(async () => undefined);
      createGain = () => new FakeGain();
      createBufferSource = () => {
        const source = new FakeSource();
        sources.push(source);
        return source;
      };
      decodeAudioData = () =>
        new Promise((resolve) => {
          decode = resolve;
        });
    }
    Object.defineProperty(globalThis, 'window', {
      configurable: true,
      writable: true,
      value: { AudioContext: FakeAudioContext },
    });
    __resetSpeechForTests();
  });

  it('does not start playback if pause happens while decoding', async () => {
    const speaking = useSpeechStore.getState().speak('One sentence only.', PREFS);
    await vi.waitFor(() => expect(decode).not.toBeNull());

    useSpeechStore.getState().pause();
    expect(useSpeechStore.getState().status).toBe('paused');

    decode?.({ duration: 2 });
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();

    expect(sources).toHaveLength(0);
    expect(useSpeechStore.getState().status).toBe('paused');

    useSpeechStore.getState().resume();
    expect(useSpeechStore.getState().status).toBe('speaking');
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0, 0);

    sources[0].onended?.();
    await speaking;
    expect(useSpeechStore.getState().status).toBe('idle');
  });

  it('reuses only the fixed acknowledgement and invalidates it for a different voice', () => {
    const prefs = { ...PREFS, provider: 'kokoro' as const, kokoroVoice: 'am_michael' };
    vi.mocked(synthesizeUltronVoice).mockClear();
    warmAcknowledgement(prefs);
    warmAcknowledgement(prefs);
    warmAcknowledgement({ ...prefs, kokoroVoice: 'am_fenrir' });
    expect(synthesizeUltronVoice).toHaveBeenCalledTimes(2);
  });
});
