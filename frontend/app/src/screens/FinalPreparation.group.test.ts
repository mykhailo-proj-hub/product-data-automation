import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';

vi.mock('../components/CabinetData', async () => {
  const actual = await vi.importActual<typeof import('../components/CabinetData')>('../components/CabinetData');
  const field = { kind: 'FINAL_FIELD', rowId: 'row-1', canApprove: true };
  return { ...actual, useLoad: (url: string) => ({ data: url.endsWith('/final') ? {
    projectId: 'P', runId: 'final', reportKind: 'FINAL_REVIEW', reviewRevision: 'a'.repeat(64),
    rows: [{ rowId: 'row-1', partNumber: 'PART-1' }],
    reviewTargets: {
      ['1'.repeat(64)]: { ...field, label: 'Name', value: 'Reviewed name' },
      ['2'.repeat(64)]: { ...field, label: 'Description', value: 'Reviewed description' },
      ['3'.repeat(64)]: { ...field, label: 'Images', value: '', optionalOmission: true },
      ['4'.repeat(64)]: { ...field, label: 'Weight', value: '10', automaticAccepted: true },
      ['5'.repeat(64)]: { ...field, label: 'Datasheets', value: '', valueNotConfirmed: true,
        reasonText: 'Перелік документів неповний.', actorKind: 'SYSTEM' },
      ['6'.repeat(64)]: { ...field, label: 'Unit of Measure', value: '', valueNotConfirmed: true,
        reasonText: 'Одиницю продажу не підтверджено.', actorKind: 'SYSTEM', canApprove: false },
    },
    currentDecisions: { ['6'.repeat(64)]: { action: 'STOP', actorKind: 'HUMAN' } },
  } : {
    projectId: 'P', runId: 'runtime', rows: [], reviewTargets: {},
  }, error: '', reload: vi.fn() }) };
});

import { FinalPreparation } from './FinalPreparation';

it('shows the saved review version and only lets the operator mark eligible fields', () => {
  const html = renderToStaticMarkup(createElement(FinalPreparation, {
    projectId: 'P', preparation: { runtimeRunId: 'runtime', finalVersionRef: 'final' }, onChange: () => {},
  }));
  expect(html).toContain('Версію для перевірки збережено');
  expect(html).toContain('Погодити позначені кінцеві значення');
  expect(html).toContain('PART-1');
  expect(html).toContain('Рішення оператора блокує пропуск поля.');
  expect(html).not.toContain('Одиницю продажу не підтверджено.');
  expect(html).toContain('Значення не підтверджено. Перелік документів неповний. Система залишить клітинку без змін.');
  expect(html.match(/type="checkbox"/g)).toHaveLength(2);
  expect(html).not.toContain('checked=""');
  expect(html).not.toContain('Погодити це значення');
});
