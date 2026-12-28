import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test } from 'vitest';
import { DataTable } from '../components/DataTable';
import { SidePanel } from '../components/SidePanel';
import { StatePill, type CellState } from '../components/StatePill';
import { rowReasonLabel } from './rowReasons';
import type { TablePage, CellDetail, RowState } from './types';

test('persisted row reasons render human explanations without service codes or actions', () => {
  for (const code of ['DISCOVERY_INCOMPLETE', 'ROW_LEAVE_EMPTY_STALE', 'NOT_FOUND_WITHOUT_FALLBACK', 'IDENTITY_REVIEW',
    'BRIDGE_HOLD:BRIDGE_PART_BINDING_MISMATCH', 'BRIDGE_HOLD:EXACT_IDENTITY_REQUIRED']) {
    const label = rowReasonLabel(code);
    expect(label).not.toContain(code);
    const page = { projectName: 'Test', columns: ['Name'], rows: [{ rowId: 'r', part: 'P',
      rowState: 'needsDecision', rowReason: code, cells: [{ field: 'Name', state: 'empty', display: '', revision: 'v' }] }] } as TablePage;
    const html = renderToStaticMarkup(createElement(DataTable, { page, selected: null, focusSelected: false, onSelect: () => {} }));
    expect(html).toContain(label);
    const detail = { cell: { rowId: 'r', field: 'Name', part: 'P', sourceRow: 2, state: 'empty', display: '', revision: 'v' },
      rowState: 'needsDecision', rowReason: code, candidates: [], actions: [], details: [], note: null } as CellDetail;
    const panel = renderToStaticMarkup(createElement(SidePanel, { detail, loading: false, error: null, demo: false,
      busy: false, draft: null, onDraft: () => {}, onAction: () => {}, onClose: () => {} }));
    expect(panel).toContain(label);
    expect(panel).not.toContain('Погодити');
  }
});

test('unknown states and absent row reasons have safe generic labels', () => {
  expect(rowReasonLabel()).toBe('Потрібна перевірка');
  expect(rowReasonLabel('UNTRUSTED_FREEFORM')).toBe('Потрібна перевірка');
  for (const state of ['future', '__proto__', 'constructor', 'toString', 'hasOwnProperty']) {
    expect(renderToStaticMarkup(createElement(StatePill, { state: state as CellState }))).toContain('Стан невідомий');
  }
  const page = { projectName: 'Test', columns: [], rows: [{ rowId: 'r', part: 'P', rowState: 'future' as RowState, cells: [] }] } as unknown as TablePage;
  expect(renderToStaticMarkup(createElement(DataTable, { page, selected: null, focusSelected: false, onSelect: () => {} }))).toContain('Стан невідомий');
});
