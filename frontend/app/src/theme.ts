import { useEffect, useState } from 'react';
import { readLocal, writeLocal } from './storage';

export type ThemePreference = 'light' | 'dark' | 'system';
export type Theme = 'light' | 'dark';

const KEY = 'cabinet.theme';
const DARK_QUERY = '(prefers-color-scheme: dark)';

export function parsePreference(value: string | null): ThemePreference {
  return value === 'light' || value === 'dark' ? value : 'system';
}

export function resolveTheme(preference: ThemePreference, systemDark: boolean): Theme {
  if (preference === 'system') return systemDark ? 'dark' : 'light';
  return preference;
}

function systemDark(): boolean {
  return window.matchMedia(DARK_QUERY).matches;
}

function apply(preference: ThemePreference): void {
  document.documentElement.dataset.theme = resolveTheme(preference, systemDark());
}

// Theme switch state for AppShell (FR-014): remembered per operator, defaults to the system theme.
export function useTheme(): [ThemePreference, (next: ThemePreference) => void] {
  const [preference, setPreference] = useState<ThemePreference>(() => parsePreference(readLocal(KEY)));

  useEffect(() => {
    apply(preference);
    if (preference !== 'system') return;
    const media = window.matchMedia(DARK_QUERY);
    const follow = () => apply('system');
    media.addEventListener('change', follow);
    return () => media.removeEventListener('change', follow);
  }, [preference]);

  const choose = (next: ThemePreference) => {
    writeLocal(KEY, next === 'system' ? null : next);
    setPreference(next);
  };
  return [preference, choose];
}
