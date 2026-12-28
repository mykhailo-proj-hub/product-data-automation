import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import type { Receipt } from './resultCommand';

const fixture = vi.hoisted(() => ({ commandReceipt: null as Receipt | null }));

vi.mock('../components/ProjectParts', async (importOriginal) => ({
  ...await importOriginal<typeof import('../components/ProjectParts')>(),
  useProjectParts: () => ({
    legacy: true,
    command: { receipt: fixture.commandReceipt, hasCommand: true, pending: false, blockedReason: () => null },
  }),
}));

vi.mock('../components/CabinetData', async (importOriginal) => ({
  ...await importOriginal<typeof import('../components/CabinetData')>(),
  useLoad: (path: string) => ({
    data: path.endsWith('/runs') ? [{ runId: 'legacy-final', projectId: 'P' }] : null,
    error: null,
    reload: vi.fn(),
  }),
}));

vi.mock('./ExportReadiness', () => ({
  ExportReadiness: () => createElement('button', { 'data-export-readiness': true }, 'Створити ZIP'),
}));

import { ResultScreen } from './Result';

const unknown: Receipt = {
  status: 'UNKNOWN', written: 0, conflicts: [], blocked: null, changedAfterWrite: [], receiptRef: 'receipt',
};

it.each(['initialReceipt', 'command'] as const)('pauses legacy ZIP for UNKNOWN from %s', (source) => {
  fixture.commandReceipt = source === 'command' ? unknown : null;
  const html = renderToStaticMarkup(createElement(ResultScreen, {
    projectId: 'P', initialReceipt: source === 'initialReceipt' ? unknown : null,
  }));
  expect(html).toContain('Створення ZIP призупинено, доки не підтверджено попередній запис.');
  expect(html).not.toContain('data-export-readiness');
  expect(html).not.toContain('>Створити ZIP<');
});

it('keeps the legacy ZIP flow available without an UNKNOWN receipt', () => {
  fixture.commandReceipt = null;
  const html = renderToStaticMarkup(createElement(ResultScreen, { projectId: 'P' }));
  expect(html).toContain('data-export-readiness');
});
