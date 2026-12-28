import { useEffect, useRef, useState } from 'react';
import { arrowCell, knownRowState, sameCell, tabStopCell, type CellRef } from '../review/navigation';
import { canMarkNotFound, hasPendingNotFound } from '../review/notFoundCommand';
import { canLeaveEmpty, hasPendingLeaveEmpty } from '../review/leaveEmptyCommand';
import type { Row, TablePage } from '../review/types';
import { Icon, type IconName } from './Icon';
import { OPTIONAL_OMISSION_LABEL, STATE_LABELS, StatePill, cellStateLabel } from './StatePill';
import { rowReasonLabel } from '../review/rowReasons';

const WIDTHS: Record<string, number> = {
  Name: 240, Description: 260, 'Manuf Link': 170, 'Unit of Measure': 96, Weight: 76, Length: 76, Width: 76,
  Height: 76, Image: 120, Images: 84, Datasheets: 96, Specification: 240,
};
const CELL_ICON: Partial<Record<string, IconName>> = { decide: 'decide', conflict: 'conflict', done: 'check' };

export function copyOriginalTarget(row: Row): { rowId: string; page: number } | null {
  if (row.rowState !== 'excludedCopy' || !row.copyOfRowId || row.copyOfRowId === row.rowId
      || typeof row.copyOfPage !== 'number' || !Number.isSafeInteger(row.copyOfPage) || row.copyOfPage < 1
      || typeof row.copyOfSourceRow !== 'number' || !Number.isSafeInteger(row.copyOfSourceRow) || row.copyOfSourceRow < 1) return null;
  return { rowId: row.copyOfRowId, page: row.copyOfPage };
}

interface Props {
  page: TablePage;
  selected: CellRef | null;
  focusSelected: boolean;
  onSelect: (cell: CellRef) => void;
  onNotFound?: (row:Row)=>void;
  notFoundBusy?: string | null;
  onLeaveEmpty?: (row:Row)=>void;
  leaveEmptyBusy?: string | null;
  onCopyOriginal?: (row: Row) => void;
  rowActionsLocked?: boolean;
  pendingCellCommand?: boolean;
}

// Products × fields, like the customer's sheet (FR-001). Sticky header and Part # column; long text is one line.
export function DataTable({ page, selected, focusSelected, onSelect, onNotFound, notFoundBusy, onLeaveEmpty, leaveEmptyBusy, onCopyOriginal, rowActionsLocked, pendingCellCommand }: Props) {
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const key = (ref: CellRef) => `${ref.rowId}|${ref.field}`;
  const [focused, setFocused] = useState<CellRef | null>(null);
  const tabStop = tabStopCell(page.rows, focused, selected);

  useEffect(() => {
    if (!selected) return;
    const button = buttons.current.get(key(selected));
    if (!button) return;
    button.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (focusSelected) button.focus({ preventScroll: true });
  }, [selected, focusSelected]);

  const originalNote = (row: Row) => {
    const target = copyOriginalTarget(row);
    const visible = target && page.rows.some(original => original.rowId === target.rowId && original.rowState !== 'excludedCopy');
    const label = row.copyOfSourceRow !== undefined ? `рядка ${row.copyOfSourceRow}` : 'іншого рядка';
    return <>повна копія {target && (onCopyOriginal || visible)
      ? <a href={`#product-row-${encodeURIComponent(target.rowId)}`} onClick={event => {
          event.preventDefault();
          if (onCopyOriginal) { onCopyOriginal(row); return; }
          const original = document.getElementById(`product-row-${encodeURIComponent(target.rowId)}`);
          original?.scrollIntoView({ block: 'nearest' });
          original?.focus({ preventScroll: true });
        }}>{label}</a> : label} · не обробляється</>;
  };

  return (
    <table className="grid">
      <caption className="vh">Товари й поля проєкту {page.projectName}</caption>
      <thead>
        <tr>
          <th scope="col" className="pin">Part #</th>
          {page.columns.map(column => <th key={column} scope="col" style={{ minWidth: WIDTHS[column] ?? 140 }}>{column}</th>)}
        </tr>
      </thead>
      <tbody>
        {page.rows.map(row => (
          <tr key={row.rowId} id={`product-row-${encodeURIComponent(row.rowId)}`} tabIndex={-1}>
            <th scope="row" className="pin mono">{row.part}
              {(row.blocker === 'EVIDENCE_CONFLICT' || row.cells.some(cell => cell.state === 'conflict'))
                ? <span className="note">Суперечливі докази</span>
                : row.blocker === 'ROW_BLOCKED' && !row.examination && <span className="note">Перевірку заблоковано</span>}
              {row.rowState === 'needsDecision' && !row.cells.some(c => c.state === 'decide' || c.state === 'conflict') &&
                <span className="note">{rowReasonLabel(row.rowReason)}</span>}
              {!knownRowState(row) &&
                <span className="note">Стан невідомий</span>}
              {knownRowState(row) && row.rowState !== 'excludedCopy' && onNotFound && (canMarkNotFound(row) || Boolean(hasPendingNotFound(page.projectId,row.rowId))) &&
                <button type="button" disabled={pendingCellCommand || notFoundBusy===row.rowId || (rowActionsLocked && !hasPendingNotFound(page.projectId,row.rowId))} onClick={()=>onNotFound(row)}>
                  {hasPendingNotFound(page.projectId,row.rowId)?'Повторити збережене рішення':'Не знайдено на сайті виробника'}
                </button>}
              {knownRowState(row) && row.rowState !== 'excludedCopy' && onLeaveEmpty && (canLeaveEmpty(row) || hasPendingLeaveEmpty(page.projectId,row.rowId)) &&
                <button type="button" className="btn btn-sm btn-secondary" disabled={pendingCellCommand || leaveEmptyBusy===row.rowId || notFoundBusy===row.rowId || (rowActionsLocked && !hasPendingLeaveEmpty(page.projectId,row.rowId))}
                  onClick={()=>onLeaveEmpty(row)}>
                  {hasPendingLeaveEmpty(page.projectId,row.rowId)?'Перевірити збережене рішення':'Лишити рядок порожнім'}
                </button>}
              {row.examination && (row.rowState === 'needsDecision' || row.examination.status === 'BLOCKED') && <span className="note">{row.examination.label}</span>}
              {row.documentCoverageStatus && <span className="note">{row.documentCoverageStatus.label}</span>}
              {row.rowState === 'collecting' && row.examination?.status !== 'BLOCKED' && <span className="note">Збір триває</span>}
            </th>
            {row.rowState === 'notFound' || row.rowState === 'excludedCopy' || row.rowState === 'leftEmpty' ? (
              <td colSpan={page.columns.length} className="row-note">
                <StatePill state={row.rowState} />{' '}
                {row.rowState === 'leftEmpty' ? rowReasonLabel(row.rowReason) : row.rowState === 'notFound'
                  ? 'на сайті виробника · примітка в Comment'
                  : originalNote(row)}
              </td>
            ) : row.cells.map(cell => {
              const ref = { rowId: row.rowId, field: cell.field };
              const icon = CELL_ICON[cell.state];
              const isSelected = sameCell(ref, selected);
              return (
                <td key={cell.field} className={`cell cell-${cell.state}`}>
                  <button type="button" className={isSelected ? 'selected' : undefined}
                    tabIndex={sameCell(ref, tabStop) ? 0 : -1}
                    aria-current={isSelected || undefined}
                    aria-label={cell.optionalOmission ? `${row.part}, ${cell.field}: ${OPTIONAL_OMISSION_LABEL}`
                      : `${row.part}, ${cell.field}: ${cell.display}. ${STATE_LABELS[cell.state]}`}
                    ref={node => { if (node) buttons.current.set(key(ref), node); else buttons.current.delete(key(ref)); }}
                    onFocus={() => setFocused(ref)}
                    onKeyDown={event => {
                      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
                      const next = arrowCell(page.rows, ref, event.key);
                      if (!next) return;
                      event.preventDefault();
                      buttons.current.get(key(next))?.focus();
                    }}
                    onClick={() => onSelect(ref)}>
                    {icon && <Icon name={icon} size={12} />}
                    <span className="cell-content">
                      <span className="v">{cell.optionalOmission ? OPTIONAL_OMISSION_LABEL : cell.display}</span>
                      {!cell.optionalOmission && <span className="cell-status">{cellStateLabel(cell.state)}</span>}
                    </span>
                  </button>
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
