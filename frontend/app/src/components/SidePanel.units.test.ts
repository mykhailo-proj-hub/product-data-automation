import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import type { CellAction, CellDetail } from '../review/types';

const pending = vi.hoisted(() => ({ stateCalls: 0, action: null as CellAction | null }));

vi.mock('react', async (importOriginal) => {
  const react = await importOriginal<typeof import('react')>();
  return { ...react, useState: <T,>(initial: T | (() => T)) => {
    const selectedDecision = ++pending.stateCalls === 3 ? pending.action as T : initial;
    return react.useState(selectedDecision);
  } };
});

import { SidePanel } from './SidePanel';

it('shows the selected Weight value and unit inside the confirmation dialog', () => {
  const action: CellAction = { actionType: 'APPROVE', label: 'Погодити', candidateId: 'a', expectedRevision: 'v' };
  const source = { kind: 'page' as const, label: 'Product page', url: '', excerpt: '' };
  const detail: CellDetail = {
    cell: { rowId: 'r', part: 'SKU', sourceRow: 2, field: 'Weight', display: '', state: 'conflict', revision: 'v' },
    note: null,
    candidates: [{ candidateId: 'a', value: '5', unit: 'lb', source }, { candidateId: 'b', value: '2', unit: 'kg', source }],
    actions: [action], details: [],
  };
  pending.stateCalls = 0;
  pending.action = action;
  const html = renderToStaticMarkup(createElement(SidePanel, {
    detail, loading: false, error: null, demo: false, busy: false, draft: null,
    onDraft: () => {}, onAction: () => {}, onClose: () => {},
  }));
  expect(html).toContain('>5 lb</span>');
  const dialog = html.match(/<dialog[^>]*>[\s\S]*?<\/dialog>/)?.[0];
  expect(dialog).toContain('Погодити значення');
  expect(dialog).toContain('<p class="valtext">5 lb</p>');
});
