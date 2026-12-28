import { readLocal, writeLocal } from '../storage';
import type { CellRef } from './navigation';
import type { Filter } from './types';
import type { CorrectionDraft } from './types';

// Where the operator was, the filter and unsaved corrections survive a reload (FR-010, M04 §7.2).
const filterKey = (projectId: string) => `cabinet.filter.${projectId}`;
const cellKey = (projectId: string) => `cabinet.cell.${projectId}`;
const draftKey = (projectId: string, ref: CellRef) => `cabinet.draft.${projectId}.${ref.rowId}.${ref.field}`;
const correctionKey = (scope: string, ref: CellRef) => 'cabinet.correction.' + JSON.stringify([scope, ref.rowId, ref.field]);
const queryKey = (scope: string) => `cabinet.query.${scope}`;

export function loadQuery(scope: string): {page: number; q: string} {
  try {
    const saved = JSON.parse(readLocal(queryKey(scope)) ?? 'null');
    if (Number.isSafeInteger(saved?.page) && saved.page > 0 && typeof saved.q === 'string' && saved.q.length <= 200)
      return saved;
  } catch { /* Ignore damaged preferences. */ }
  return {page: 1, q: ''};
}

export function saveQuery(scope: string, page: number, q: string): void {
  writeLocal(queryKey(scope), JSON.stringify({page, q}));
}

export function loadFilter(projectId: string): Filter {
  const saved = readLocal(filterKey(projectId));
  return saved === 'needsDecision' || saved === 'blocked' ? saved : 'all';
}

export function saveFilter(projectId: string, filter: Filter): void {
  writeLocal(filterKey(projectId), filter === 'all' ? null : filter);
}

export function loadCell(projectId: string): CellRef | null {
  const raw = readLocal(cellKey(projectId));
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<CellRef>;
    return typeof value.rowId === 'string' && typeof value.field === 'string' ? { rowId: value.rowId, field: value.field } : null;
  } catch {
    return null;
  }
}

export function saveCell(projectId: string, ref: CellRef | null): void {
  writeLocal(cellKey(projectId), ref ? JSON.stringify(ref) : null);
}

export function loadDraft(scope: string, ref: CellRef): CorrectionDraft | null {
  try {
    const draft = JSON.parse(readLocal(correctionKey(scope, ref)) ?? 'null');
    if (typeof draft?.value === 'string' && typeof draft.parameter === 'string' && typeof draft.reference === 'string')
      return draft;
  } catch { /* Older drafts contain only a value. */ }
  const value = readLocal(draftKey(scope, ref));
  return value === null ? null : {value, parameter: '', reference: ''};
}

export function saveDraft(scope: string, ref: CellRef, draft: CorrectionDraft | null): boolean {
  if (draft) return writeLocal(correctionKey(scope, ref), JSON.stringify(draft));
  const legacyRemoved = writeLocal(draftKey(scope, ref), null);
  return writeLocal(correctionKey(scope, ref), null) && legacyRemoved;
}
