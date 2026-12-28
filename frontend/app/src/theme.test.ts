import { expect, test } from 'vitest';
import { parsePreference, resolveTheme } from './theme';

test('stored preference falls back to the system theme', () => {
  expect(parsePreference('dark')).toBe('dark');
  expect(parsePreference('light')).toBe('light');
  expect(parsePreference(null)).toBe('system');
  expect(parsePreference('blue')).toBe('system');
});

test('system preference follows the operating system', () => {
  expect(resolveTheme('system', true)).toBe('dark');
  expect(resolveTheme('system', false)).toBe('light');
  expect(resolveTheme('light', true)).toBe('light');
  expect(resolveTheme('dark', false)).toBe('dark');
});
