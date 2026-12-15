import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

describe('Settings zero-cost policy', () => {
  it('removes paid cloud key and Ollama provider controls', async () => {
    vi.stubGlobal('localStorage', { getItem: () => null });
    vi.stubGlobal('window', { __TAURI_INTERNALS__: {} });
    const { SettingsPage } = await import('./SettingsPage');
    const html = renderToStaticMarkup(<SettingsPage />);

    expect(html).toContain('Zero-cost policy');
    expect(html).toContain('Local Nemotron interpreter');
    expect(html).toContain('Speech (local only)');
    expect(html).not.toContain('Atlas Cloud');
    expect(html).not.toContain('OPENAI_API_KEY');
    expect(html).not.toContain('Local models (Ollama)');
    expect(html).not.toContain('API Keys');
    vi.unstubAllGlobals();
  });
});
