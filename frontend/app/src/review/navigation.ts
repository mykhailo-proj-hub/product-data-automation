import type { Row, TablePage } from './types';

// Cell address inside a project: row and customer column name.
export interface CellRef {
  rowId: string;
  field: string;
}

export const sameCell = (a: CellRef | null, b: CellRef | null) =>
  a !== null && b !== null && a.rowId === b.rowId && a.field === b.field;

export const needsDecision = (state: string) => state === 'decide' || state === 'conflict';

function positions(rows: Row[], questionsOnly: boolean): Array<CellRef & { open: boolean }> {
  return rows.flatMap(row => row.cells.map(cell => ({
    rowId: row.rowId, field: cell.field,
    open: questionsOnly ? cell.questionState === 'ACTIVE' : needsDecision(cell.state) && cell.questionState !== 'DEFERRED',
  })));
}

// Next/previous open decision in reading order (row by row, columns left to right), wrapping around (FR-005).
// Works when the current cell was just resolved: the search starts from its position, not from its state.
export function adjacentDecision(page: TablePage, current: CellRef | null, direction: 1 | -1, questionsOnly = false): CellRef | null {
  const all = positions(page.rows, questionsOnly);
  if (!all.some(p => p.open)) return null;
  const start = current ? all.findIndex(p => sameCell(p, current)) : -1;
  for (let step = 1; step <= all.length; step++) {
    const index = start < 0
      ? (direction === 1 ? step - 1 : all.length - step)
      : (start + direction * step + all.length * step) % all.length;
    const candidate = all[index];
    if (candidate?.open) return { rowId: candidate.rowId, field: candidate.field };
  }
  return null;
}

const ARROWS: Record<string, [row: number, column: number]> = {
  ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1],
};

// Arrow keys inside the table. Rows without cells (not found, copy, left empty) are passed over; edges do not wrap.
export function arrowCell(rows: Row[], current: CellRef, key: string): CellRef | null {
  const step = ARROWS[key];
  const usable = rows.filter(hasCells);
  const at = usable.findIndex(row => row.rowId === current.rowId);
  const row = usable[at];
  if (!step || !row) return null;
  const next = step[0] ? usable[at + step[0]]?.cells.find(cell => cell.field === current.field)
    : row.cells[row.cells.findIndex(cell => cell.field === current.field) + step[1]];
  return next ? { rowId: (step[0] ? usable[at + step[0]]! : row).rowId, field: next.field } : null;
}

export const hasCells = (row: Row): boolean =>
  !['notFound', 'excludedCopy', 'leftEmpty'].includes(row.rowState) && row.cells.length > 0;

// The table is one Tab stop: the focused cell, else the selected one, else the first (WCAG 2.4.3).
export function tabStopCell(rows: Row[], focused: CellRef | null, selected: CellRef | null): CellRef | null {
  const usable = rows.filter(hasCells);
  const present = (ref: CellRef | null) => ref !== null
    && usable.some(row => row.rowId === ref.rowId && row.cells.some(cell => cell.field === ref.field));
  if (present(focused)) return focused;
  if (present(selected)) return selected;
  const first = usable[0];
  return first ? { rowId: first.rowId, field: first.cells[0]!.field } : null;
}

export function firstDecision(page: TablePage): CellRef | null {
  return adjacentDecision(page, null, 1);
}

const ROW_STATES = new Set(['ready', 'needsDecision', 'notFound', 'excludedCopy', 'collecting', 'leftEmpty']);
// The server adds reason codes (every BRIDGE_HOLD:<code>, every left-empty reason), so a closed list
// here would lock a finished project. Only a value that is not a code at all is unknown.
const ROW_REASON = /^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)?$/;

export function knownRowState(row: Row): boolean {
  return ROW_STATES.has(row.rowState) && (row.rowReason == null || ROW_REASON.test(row.rowReason));
}

export function unknownResultState(page: Pick<TablePage, 'result'> & {rows?: Row[]}): string | undefined {
  if (page.rows?.some(row => !knownRowState(row))) return 'Стан рядка невідомий. Оновіть таблицю.';
  if (page.result?.reason !== null
      && !['READINESS_NOT_REQUESTED', 'ROW_REVIEW_REQUIRED', 'COLLECTION_RUNNING'].includes(page.result?.reason))
    return 'Стан результату невідомий. Оновіть таблицю.';
}

// Export readiness is computed on Result; cheap Review blockers still apply.
export function resultNavigationBlockedReason(page: Pick<TablePage, 'decisionsLeft' | 'result'> & {rows?: Row[]}): string | undefined {
  if (page.result.reason === 'ROW_REVIEW_REQUIRED') return 'Є рядки, що потребують рішення';
  if (page.result.reason === 'COLLECTION_RUNNING') return 'Збір ще триває';
  if (page.decisionsLeft !== 0) return `Лишилось рішень: ${page.decisionsLeft}`;
  return unknownResultState(page);
}
