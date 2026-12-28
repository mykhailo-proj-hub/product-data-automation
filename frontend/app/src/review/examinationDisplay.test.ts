import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test } from 'vitest';
import { DataTable } from '../components/DataTable';
import { SidePanel } from '../components/SidePanel';
import type { TablePage, CellDetail } from './types';

test('closed examination text is additive in table and panel without new actions', () => {
  const examination = { code: 'ROW_MATERIAL_LIMIT', label: 'Перевірку зупинено: досягнуто ліміт матеріалів для рядка.' };
  const page = { projectName: 'Test', columns: ['Name'], rows: [{ rowId: 'r', part: 'P', rowState: 'needsDecision',
    rowReason: 'DISCOVERY_INCOMPLETE', examination, cells: [{ field: 'Name', state: 'empty', display: '', revision: 'v' }] }] } as TablePage;
  const html = renderToStaticMarkup(createElement(DataTable, { page, selected: null, focusSelected: false, onSelect: () => {} }));
  expect(html).toContain(examination.label);
  expect(html).not.toContain(examination.code);
  expect(html).not.toContain('Лишити рядок порожнім');
  const detail = { cell: { rowId: 'r', field: 'Name', part: 'P', sourceRow: 2, state: 'empty', display: '', revision: 'v' },
    rowState: 'needsDecision', rowReason: 'DISCOVERY_INCOMPLETE', examination, candidates: [], actions: [], details: [], note: null } as CellDetail;
  const panel = renderToStaticMarkup(createElement(SidePanel, { detail, loading: false, error: null, demo: false,
    busy: false, draft: null, onDraft: () => {}, onAction: () => {}, onClose: () => {} }));
  expect(panel).toContain(examination.label);
  expect(panel).not.toContain(examination.code);
  expect(panel).not.toContain('Погодити');
});

test('a FOUND row and its field panel display the PDF coverage status without enabling decisions', () => {
  const documentCoverageStatus = {
    code: 'RETAINED_COMMAND_OUTCOME_UNKNOWN',
    label: 'Неповне покриття PDF: результат читання не підтверджено.',
    documents: [{ captureId: 'pdf', code: 'RETAINED_COMMAND_OUTCOME_UNKNOWN' }]
  };
  const cell = { rowId: 'r', field: 'Weight', part: 'P', sourceRow: 2, state: 'empty', display: '', revision: 'v' } as const;
  const page: TablePage = { projectId: 'p', projectName: 'Test', asOf: '2026-12-02T00:00:00Z',
    columns: ['Weight'], decisionsLeft: 0, decisionsTotal: 0, page: 1, pageSize: 50, total: 1,
    result: { canCreate: false, reason: null }, rows: [{ rowId: 'r', part: 'P', sourceRow: 2, rowState: 'ready',
      documentCoverageStatus, cells: [cell] }] };
  const html = renderToStaticMarkup(createElement(DataTable, { page, selected: null, focusSelected: false, onSelect: () => {} }));
  expect(html).toContain(documentCoverageStatus.label);
  expect(html).not.toContain('Лишити рядок порожнім');
  const detail: CellDetail = { cell, documentCoverageStatus, candidates: [], actions: [], details: [], note: null };
  const panel = renderToStaticMarkup(createElement(SidePanel, { detail, loading: false, error: null, demo: false,
    busy: false, draft: null, onDraft: () => {}, onAction: () => {}, onClose: () => {} }));
  expect(panel).toContain(documentCoverageStatus.label);
  expect(panel).not.toContain('Погодити');
});
