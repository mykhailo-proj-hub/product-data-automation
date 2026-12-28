import { beforeEach, describe, expect, test } from 'vitest';
import { DemoReviewSource, DEMO_PROJECT_ID } from './demoSource';
import { adjacentDecision, firstDecision, needsDecision } from './navigation';
import type { CellAction, TableQuery } from './types';

const ALL: TableQuery = { page: 1, filter: 'all', q: '' };
let source: DemoReviewSource;
beforeEach(() => { source = new DemoReviewSource(); });

const run = (rowId: string, field: string, action: CellAction, manualValue?: string) =>
  source.run(DEMO_PROJECT_ID, rowId, field, { action, manualValue, idempotencyKey: crypto.randomUUID() });

describe('demo read model follows the contract', () => {
  test('table has the 12-field slice, counts decisions and blocks the result', async () => {
    const page = await source.table(DEMO_PROJECT_ID, ALL);
    expect(page.columns).toHaveLength(12);
    expect(page.rows).toHaveLength(11);
    expect(page.decisionsLeft).toBe(18);
    expect(page.decisionsTotal).toBe(18);
    expect(page.result).toEqual({ canCreate: false, reason: 'Лишилось рішень: 18' });
    expect(page.rows.find(row => row.part === 'DH9999X')).toMatchObject({ rowState: 'notFound', cells: [] });
  });

  test('filter keeps only rows with decisions; search matches Part #', async () => {
    const decisions = await source.table(DEMO_PROJECT_ID, { ...ALL, filter: 'needsDecision' });
    expect(decisions.rows.every(row => row.cells.some(cell => needsDecision(cell.state)))).toBe(true);
    expect(decisions.decisionsLeft).toBe(18);
    const search = await source.table(DEMO_PROJECT_ID, { ...ALL, q: 'c7502' });
    expect(search.rows.map(row => row.part)).toEqual(['C7502']);
  });

  test('conflict offers both sources and selecting one resolves it', async () => {
    const detail = await source.cell(DEMO_PROJECT_ID, 'C7502', 'Length');
    expect(detail.cell.state).toBe('conflict');
    expect(detail.candidates.map(c => [c.value, c.source.label])).toEqual([['56.5', 'Сторінка товару'], ['56', 'PDF Spec Sheet, с. 2']]);
    const pick = detail.actions.find(a => a.actionType === 'SELECT_CANDIDATE' && a.candidateId === 'c2')!;
    await run('C7502', 'Length', pick);
    const after = await source.cell(DEMO_PROJECT_ID, 'C7502', 'Length');
    expect(after.cell).toMatchObject({ state: 'done', display: '56' });
    expect((await source.table(DEMO_PROJECT_ID, ALL)).decisionsLeft).toBe(17);
  });

  test('a stale action is refused instead of applied twice', async () => {
    const { actions } = await source.cell(DEMO_PROJECT_ID, 'C7502', 'Name');
    const approve = actions.find(a => a.actionType === 'APPROVE')!;
    await run('C7502', 'Name', approve);
    await expect(run('C7502', 'Name', approve)).rejects.toMatchObject({ status: 409, code: 'REVISION_CHANGED' });
  });

  test('automatic cells offer no actions; rejected drafts ask for a manual value', async () => {
    expect((await source.cell(DEMO_PROJECT_ID, 'DH7503D', 'Weight')).actions).toEqual([]);
    const { actions } = await source.cell(DEMO_PROJECT_ID, 'C7503', 'Description');
    await run('C7503', 'Description', actions.find(a => a.actionType === 'REJECT')!);
    const after = await source.cell(DEMO_PROJECT_ID, 'C7503', 'Description');
    expect(after.cell.state).toBe('decide');
    expect(after.actions.map(a => a.actionType)).toEqual(['MANUAL_VALUE', 'DEFER']);
    await expect(run('C7503', 'Description', after.actions[0]!, '  ')).rejects.toMatchObject({ code: 'VALUE_REQUIRED' });
    await run('C7503', 'Description', after.actions[0]!, 'Hydrant, 3 ft');
    expect((await source.cell(DEMO_PROJECT_ID, 'C7503', 'Description')).cell.state).toBe('done');
  });
});

describe('next decision (J/K)', () => {
  test('moves in reading order, wraps, and continues from a resolved cell', async () => {
    const page = await source.table(DEMO_PROJECT_ID, ALL);
    const first = firstDecision(page)!;
    expect(first).toEqual({ rowId: 'C7502', field: 'Name' });
    expect(adjacentDecision(page, first, 1)).toEqual({ rowId: 'C7502', field: 'Description' });
    expect(adjacentDecision(page, first, -1)).toEqual({ rowId: 'C7510', field: 'Description' });

    const { actions } = await source.cell(DEMO_PROJECT_ID, 'C7502', 'Name');
    await run('C7502', 'Name', actions.find(a => a.actionType === 'APPROVE')!);
    const updated = await source.table(DEMO_PROJECT_ID, ALL);
    expect(adjacentDecision(updated, first, 1)).toEqual({ rowId: 'C7502', field: 'Description' });
  });

  test('no open decisions gives null', async () => {
    const page = await source.table(DEMO_PROJECT_ID, ALL);
    const done = { ...page, rows: page.rows.map(row => ({ ...row, cells: row.cells.map(cell => ({ ...cell, state: 'done' as const })) })) };
    expect(firstDecision(done)).toBeNull();
  });
});
