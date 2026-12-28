import { useEffect, useRef } from 'react';
import { readLocal, writeLocal } from './storage';

// Single-letter shortcuts (FR-005): J/K move between decisions. They never fire while the operator types.
export type KeyHandlers = Partial<Record<'j' | 'k' | 'Escape' | '/' | 'F6', () => void>>;

export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName);
}

// Physical keys (event.code), so J/K also work on the Ukrainian layout where they type «о»/«л».
export function shortcutFor(
  event: Pick<KeyboardEvent, 'code' | 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey' | 'isComposing'>,
): keyof KeyHandlers | null {
  if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.isComposing) return null;
  switch (event.code) {
    case 'KeyJ': return 'j';
    case 'KeyK': return 'k';
    case 'Escape': return 'Escape';
    case 'Slash': return '/';
    case 'F6': return 'F6';
    default: return null;
  }
}

const LETTERS_KEY = 'cabinet.letterKeys';

// J, K and / can be turned off (WCAG 2.1.4); Escape and F6 always work.
export const letterKeysEnabled = (): boolean => readLocal(LETTERS_KEY) !== 'off';
export const saveLetterKeys = (enabled: boolean): void => { writeLocal(LETTERS_KEY, enabled ? null : 'off'); };
export const isLetterKey = (shortcut: keyof KeyHandlers): boolean => shortcut === 'j' || shortcut === 'k' || shortcut === '/';

export function useShortcuts(handlers: KeyHandlers): void {
  const latest = useRef(handlers);
  latest.current = handlers;
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const shortcut = shortcutFor(event);
      if (shortcut === null) return;
      if (isLetterKey(shortcut) && !letterKeysEnabled()) return;
      if (shortcut !== 'Escape' && isTypingTarget(event.target)) return;
      if (event.target instanceof HTMLElement && event.target.closest('dialog,[role="dialog"],[aria-modal="true"]')) return;
      const handler = latest.current[shortcut];
      if (!handler) return;
      event.preventDefault();
      handler();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);
}
