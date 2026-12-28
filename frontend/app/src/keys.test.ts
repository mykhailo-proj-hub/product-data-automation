import { expect, test } from 'vitest';
import { isLetterKey, shortcutFor } from './keys';

type Mod = 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey' | 'isComposing';
const press = (code: string, mods: Partial<Record<Mod, boolean>> = {}) =>
  shortcutFor({ code, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, isComposing: false, ...mods });

test('physical J/K keys navigate on any keyboard layout', () => {
  expect(press('KeyJ')).toBe('j');
  expect(press('KeyK')).toBe('k');
  expect(press('Escape')).toBe('Escape');
  expect(press('Slash')).toBe('/');
});

test('browser and system shortcuts are left alone', () => {
  expect(press('KeyJ', { ctrlKey: true })).toBeNull();
  expect(press('KeyK', { metaKey: true })).toBeNull();
  expect(press('KeyX')).toBeNull();
  expect(press('KeyJ', { shiftKey: true })).toBeNull();
  expect(press('Slash', { shiftKey: true })).toBeNull();
  expect(press('KeyK', { isComposing: true })).toBeNull();
});

test('only single-character shortcuts can be turned off', () => {
  expect((['j', 'k', '/', 'Escape', 'F6'] as const).filter(isLetterKey)).toEqual(['j', 'k', '/']);
});
