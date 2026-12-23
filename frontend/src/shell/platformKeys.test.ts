// @vitest-environment node
import { describe, expect, it, vi } from 'vitest';
import { commandShortcutLabel } from './platformKeys';

describe('command modifier labels', () => {
  it.each([
    ['MacIntel', '⌘K'],
    ['MacARM', '⌘K'],
    ['iPhone', '⌘K'],
    ['iPad', '⌘K'],
    ['Win32', 'Ctrl+K'],
    ['Windows', 'Ctrl+K'],
    ['Linux x86_64', 'Ctrl+K'],
    ['FreeBSD amd64', 'Ctrl+K'],
  ])('names the modifier %s uses', (platform, label) => {
    expect(commandShortcutLabel('K', platform)).toBe(label);
  });

  it('carries the key through unchanged', () => {
    expect(commandShortcutLabel('↵', 'MacIntel')).toBe('⌘↵');
    expect(commandShortcutLabel('↵', 'Win32')).toBe('Ctrl+↵');
  });

  it('reads the user agent only when the browser names no platform', () => {
    const mac = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)';
    const shown = (platform: string, userAgent: string) => {
      vi.stubGlobal('navigator', { platform, userAgent });
      try { return commandShortcutLabel('K'); } finally { vi.unstubAllGlobals(); }
    };
    expect(shown('', mac)).toBe('⌘K');
    expect(shown('', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)')).toBe('Ctrl+K');
    expect(shown('Win32', mac)).toBe('Ctrl+K');
  });

  // A host that says nothing is not a Mac, and the shortcut still works there:
  // every handler accepts Meta or Ctrl, so Ctrl is the safe thing to advertise.
  it('falls back to Ctrl when the platform is unknown', () => {
    expect(commandShortcutLabel('K', '')).toBe('Ctrl+K');
  });
});
