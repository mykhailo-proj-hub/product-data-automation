import { expect, test } from 'vitest';
import { arrowCell, tabStopCell } from './navigation';
import type { Row } from './types';

const row = (rowId: string, rowState = 'ready') => ({
  rowId, rowState, cells: ['Name', 'Weight'].map(field => ({ field, state: 'auto' })),
}) as unknown as Row;
const rows = [row('a'), row('b', 'notFound'), row('c')];

test('arrows move by one cell, pass over rows without cells and stop at the edges', () => {
  const name = { rowId: 'a', field: 'Name' };
  expect(arrowCell(rows, name, 'ArrowRight')).toEqual({ rowId: 'a', field: 'Weight' });
  expect(arrowCell(rows, name, 'ArrowDown')).toEqual({ rowId: 'c', field: 'Name' });
  expect(arrowCell(rows, { rowId: 'c', field: 'Name' }, 'ArrowUp')).toEqual(name);
  expect(arrowCell(rows, name, 'ArrowLeft')).toBeNull();
  expect(arrowCell(rows, name, 'ArrowUp')).toBeNull();
  expect(arrowCell(rows, { rowId: 'c', field: 'Weight' }, 'ArrowRight')).toBeNull();
  expect(arrowCell(rows, name, 'Enter')).toBeNull();
});

test('the table always has one Tab stop: focused, then selected, then first cell', () => {
  const focused = { rowId: 'c', field: 'Name' }, selected = { rowId: 'a', field: 'Weight' };
  expect(tabStopCell(rows, focused, selected)).toEqual(focused);
  expect(tabStopCell(rows, { rowId: 'gone', field: 'Name' }, selected)).toEqual(selected);
  expect(tabStopCell(rows, null, { rowId: 'b', field: 'Name' })).toEqual({ rowId: 'a', field: 'Name' });
  expect(tabStopCell([row('b', 'notFound')], null, null)).toBeNull();
});
