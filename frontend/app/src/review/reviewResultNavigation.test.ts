import { describe, expect, test } from 'vitest';
import { knownRowState, resultNavigationBlockedReason } from './navigation';
import type { Row } from './types';

const page = (reason: string | null, decisionsLeft = 0) => ({
  decisionsLeft, result: { canCreate: false, reason },
});

describe('Review navigation keeps cheap blockers without requiring export readiness', () => {
  test.each([
    ['ROW_REVIEW_REQUIRED', 'Є рядки, що потребують рішення'],
    ['COLLECTION_RUNNING', 'Збір ще триває'],
  ])('%s blocks even with zero remaining decisions', (code, text) => {
    expect(resultNavigationBlockedReason(page(code))).toBe(text);
    expect(resultNavigationBlockedReason(page(code, 2))).toBe(text);
  });

  test('unrequested export readiness does not prevent navigation after decisions', () => {
    expect(resultNavigationBlockedReason(page('READINESS_NOT_REQUESTED'))).toBeUndefined();
    expect(resultNavigationBlockedReason(page(null))).toBeUndefined();
  });

  test('remaining decisions still prevent navigation', () => {
    expect(resultNavigationBlockedReason(page('READINESS_NOT_REQUESTED', 1))).toBe('Лишилось рішень: 1');
  });
});

test('C-16: unknown result reason closes navigation', () => {
  expect(resultNavigationBlockedReason(page('FUTURE_REASON'))).toBeDefined();
});

test('C-16: every server reason code keeps a finished project reachable', () => {
  const row = (rowState: string, rowReason?: string | null) => ({ rowId: 'r', part: 'P', rowState, rowReason, cells: [] }) as unknown as Row;
  for (const reason of [undefined, null, 'NOT_EXAMINED', 'DISCOVERY_INCOMPLETE', 'BRIDGE_HOLD:EXACT_IDENTITY_REQUIRED', 'BRIDGE_HOLD:NEW_CODE'])
    expect(resultNavigationBlockedReason({ ...page('READINESS_NOT_REQUESTED'), rows: [row('leftEmpty', reason)] })).toBeUndefined();
  expect(knownRowState(row('futureState'))).toBe(false);
  expect(knownRowState(row('leftEmpty', 'free text from nowhere'))).toBe(false);
});
