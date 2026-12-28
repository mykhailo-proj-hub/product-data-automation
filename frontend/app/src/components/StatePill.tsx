import { Icon, type IconName } from './Icon';

// Cell and row states from data-model.md; short labels and icons from contracts/ui-tokens.md.
export type CellState = 'auto' | 'decide' | 'done' | 'empty' | 'conflict' | 'notFound' | 'excludedCopy';
export type PillState = CellState | 'leftEmpty';

export const OPTIONAL_OMISSION_LABEL = 'Залишено порожнім';

export const STATE_LABELS: Record<PillState, string> = {
  auto: 'Прийнято автоматично',
  decide: 'Потрібне рішення',
  conflict: 'Джерела різні',
  done: 'Погоджено',
  empty: 'Даних немає',
  notFound: 'Не знайдено',
  excludedCopy: 'Повна копія',
  leftEmpty: 'Лишено порожнім',
};

// Narrow numeric columns cannot hold the full wording; the panel and the accessible name keep it.
export const cellStateLabel = (state: string): string => state === 'auto' ? 'Авто'
  : Object.hasOwn(STATE_LABELS, state) ? STATE_LABELS[state as PillState] : 'Стан невідомий';

const ICONS: Partial<Record<PillState, IconName>> = {
  decide: 'decide',
  conflict: 'conflict',
  done: 'check',
  notFound: 'search',
  excludedCopy: 'copy',
};

export function StatePill({ state, label }: { state: PillState; label?: string }) {
  const known = Object.hasOwn(STATE_LABELS, state);
  const icon = known && Object.hasOwn(ICONS, state) ? ICONS[state] : undefined;
  return (
    <span className={`pill pill-${state==='leftEmpty'?'empty':state}`}>
      {icon && <Icon name={icon} size={12} />}
      {label ?? (known ? STATE_LABELS[state] : 'Стан невідомий')}
    </span>
  );
}
