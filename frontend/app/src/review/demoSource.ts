import { ApiError } from '../api';
import { DEMO_PRODUCTS, type DemoProduct } from './demoData';
import { needsDecision } from './navigation';
import type {
  ActionInput, Candidate, Cell, CellAction, CellDetail, DecisionState, ReviewSource, Row, TablePage, TableQuery,
} from './types';

export const DEMO_PROJECT_ID = 'demo';
const PAGE_SIZE = 50;

// Customer columns of the 12-field slice (feature 001, Q1: B) and their keys in the demo data.
export const FIELDS: Array<[column: string, key: keyof DemoProduct]> = [
  ['Name', 'name'], ['Description', 'desc'], ['Manuf Link', 'link'], ['Unit of Measure', 'uom'],
  ['Weight', 'weight'], ['Length', 'length'], ['Width', 'width'], ['Height', 'height'],
  ['Image', 'image'], ['Images', 'images'], ['Datasheets', 'datasheets'], ['Specification', 'spec'],
];
const DRAFTED = new Set(['Name', 'Description']);

interface DemoCell {
  value: string;
  state: DecisionState;
  revision: number;
  candidates: Candidate[];
  note: string | null;
  rejected: boolean;
}

function textOf(product: DemoProduct, key: keyof DemoProduct): string {
  const raw = product[key];
  if (Array.isArray(raw)) return raw.join('\n');
  if (typeof raw === 'number') return raw > 0 ? String(raw) : '';
  return typeof raw === 'string' ? raw : '';
}

function display(field: string, value: string): { display: string; count?: number } {
  if (value === '') return { display: '—' };
  if (field === 'Images') {
    const count = value.split(',').filter(Boolean).length;
    return { display: `${count} фото`, count };
  }
  if (field === 'Datasheets') return { display: `${value} PDF`, count: Number(value) };
  if (field === 'Specification') return { display: value.split('\n').join('; ') };
  return { display: value };
}

function pageSource(product: DemoProduct, field: string, value: string): Candidate['source'] {
  const excerpt = DRAFTED.has(field) || field === 'Specification' ? value : `${field}: ${value}`;
  const start = excerpt.length - value.length;
  return {
    kind: 'page', label: 'Сторінка товару', url: product.link ?? '', excerpt,
    highlight: { start, end: excerpt.length },
  };
}

class DemoState {
  readonly cells = new Map<string, DemoCell>();
  readonly decisionsTotal: number;

  constructor(readonly products: DemoProduct[]) {
    for (const product of products) {
      if (product.notFound) continue;
      for (const [field, key] of FIELDS) {
        const value = textOf(product, key);
        const state = (product.status[key] ?? (value ? 'auto' : 'empty')) as DecisionState;
        this.cells.set(`${product.part}|${field}`, {
          value, state, revision: 1, rejected: false,
          candidates: this.candidatesFor(product, field, value, state),
          note: this.noteFor(field, value, state),
        });
      }
    }
    this.decisionsTotal = [...this.cells.values()].filter(cell => needsDecision(cell.state)).length;
  }

  private candidatesFor(product: DemoProduct, field: string, value: string, state: DecisionState): Candidate[] {
    if (state === 'conflict') {
      return [
        { candidateId: 'c1', value, unit: 'in', source: pageSource(product, field, `${value} in`) },
        {
          candidateId: 'c2', value: String(Math.trunc(Number(value))), unit: 'in',
          source: {
            kind: 'pdf', label: 'PDF Spec Sheet, с. 2', url: product.link ?? '', page: 2,
            excerpt: `${field} ${Math.trunc(Number(value))}"`, highlight: { start: field.length + 1, end: field.length + 4 },
          },
        },
      ];
    }
    if (value === '') return [];
    return [{ candidateId: 'c1', value, source: pageSource(product, field, value) }];
  }

  private noteFor(field: string, value: string, state: DecisionState): string | null {
    if (state === 'empty') return 'Даних на сайті виробника немає.';
    if (state === 'auto') return 'Прийнято автоматично: точний факт зі сторінки товару.';
    if (state === 'decide' && DRAFTED.has(field)) return 'Чернетку складено з фактів сторінки товару. Потрібне ваше погодження.';
    if (state === 'decide' && value === '') return 'На сторінці товару цих файлів не знайдено. Підтвердьте, що поле лишається порожнім.';
    if (state === 'conflict') return 'Сторінка товару і PDF дають різні значення. Оберіть правильне.';
    return null;
  }

  actionsFor(field: string, cell: DemoCell): CellAction[] {
    const expectedRevision = `v${cell.revision}`;
    const make = (actionType: CellAction['actionType'], label: string, candidateId?: string): CellAction =>
      ({ actionType, label, expectedRevision, ...(candidateId ? { candidateId } : {}) });
    switch (cell.state) {
      case 'conflict':
        return [
          ...cell.candidates.map(c => make('SELECT_CANDIDATE', 'Обрати це значення', c.candidateId)),
          make('MANUAL_VALUE', 'Виправити вручну'), make('DEFER', 'Відкласти'),
        ];
      case 'decide':
        if (cell.rejected) return [make('MANUAL_VALUE', 'Ввести вручну'), make('DEFER', 'Відкласти')];
        if (cell.value === '') return [make('APPROVE', 'Підтвердити порожнє'), make('MANUAL_VALUE', 'Додати вручну'), make('DEFER', 'Відкласти')];
        return [
          make('APPROVE', 'Погодити'), make('MANUAL_VALUE', 'Виправити вручну'),
          ...(DRAFTED.has(field) ? [make('REJECT', 'Відхилити')] : []),
        ];
      case 'done':
        return [make('MANUAL_VALUE', 'Змінити значення')];
      case 'empty':
        return [make('MANUAL_VALUE', 'Додати вручну')];
      case 'auto':
        return [];
    }
  }
}

export class DemoReviewSource implements ReviewSource {
  readonly demo = true;
  private state = new DemoState(DEMO_PRODUCTS);

  reset(): void {
    this.state = new DemoState(DEMO_PRODUCTS);
  }

  private find(rowId: string, field: string): [DemoProduct, DemoCell] {
    const product = this.state.products.find(p => p.part === rowId);
    const cell = this.state.cells.get(`${rowId}|${field}`);
    if (!product || !cell) throw new ApiError(404, 'CELL_NOT_FOUND', null, 'Клітинку не знайдено.');
    return [product, cell];
  }

  private rows(): Row[] {
    return this.state.products.map((product, index) => {
      const cells: Cell[] = product.notFound ? [] : FIELDS.map(([field]) => {
        const cell = this.state.cells.get(`${product.part}|${field}`)!;
        return { field, state: cell.state, revision: `v${cell.revision}`, ...display(field, cell.value) };
      });
      const rowState = product.notFound ? 'notFound' : cells.some(c => needsDecision(c.state)) ? 'needsDecision' : 'ready';
      return { rowId: product.part, sourceRow: index + 2, part: product.part, rowState, cells,
        ...(cells.some(cell => cell.state === 'conflict') ? { blocker: 'EVIDENCE_CONFLICT' as const } : {}) };
    });
  }

  async table(projectId: string, query: TableQuery): Promise<TablePage> {
    if (projectId !== DEMO_PROJECT_ID) throw new ApiError(404, 'PROJECT_NOT_FOUND', null, 'Проєкт не знайдено.');
    const all = this.rows();
    const q = query.q.trim().toLowerCase();
    const filtered = all.filter(row =>
      (query.filter !== 'needsDecision' || row.rowState === 'needsDecision')
      && (query.filter !== 'blocked' || row.blocker) && (q === '' || row.part.toLowerCase().includes(q)));
    const decisionsLeft = all.flatMap(row => row.cells).filter(cell => needsDecision(cell.state)).length;
    const start = (query.page - 1) * PAGE_SIZE;
    return {
      projectId, projectName: 'Merrill · таблиця 28.09', asOf: new Date().toISOString(),
      columns: FIELDS.map(([field]) => field), decisionsLeft, decisionsTotal: this.state.decisionsTotal,
      page: query.page, pageSize: PAGE_SIZE, total: filtered.length, rows: filtered.slice(start, start + PAGE_SIZE),
      result: { canCreate: decisionsLeft === 0, reason: decisionsLeft === 0 ? null : `Лишилось рішень: ${decisionsLeft}` },
    };
  }

  async cell(_projectId: string, rowId: string, field: string): Promise<CellDetail> {
    const [product, cell] = this.find(rowId, field);
    const index = this.state.products.indexOf(product);
    return {
      cell: { rowId, part: product.part, sourceRow: index + 2, field, state: cell.state, revision: `v${cell.revision}`, ...display(field, cell.value) },
      note: cell.note,
      candidates: cell.candidates,
      actions: this.state.actionsFor(field, cell),
      details: [
        ['Клас поля', DRAFTED.has(field) ? 'S — потрібне погодження' : 'A — точний факт'],
        ['Рядок у таблиці замовника', String(index + 2)],
        ['Дані', 'демонстраційні'],
      ],
    };
  }

  async leaveEmpty():Promise<never> {
    throw new ApiError(409,'ROW_LEAVE_EMPTY_NOT_ALLOWED',null,'Ця дія потребує перевіреного виробничого runtime.');
  }

  async markNotFound():Promise<never> {
    throw new ApiError(409,'ROW_NOT_FOUND_NOT_ALLOWED',null,'Ця дія потребує перевіреного виробничого runtime.');
  }

  async run(_projectId: string, rowId: string, field: string, input: ActionInput): Promise<void> {
    const [, cell] = this.find(rowId, field);
    if (input.action.expectedRevision !== `v${cell.revision}`) {
      throw new ApiError(409, 'REVISION_CHANGED', null, 'Клітинку вже змінено. Показую актуальний стан.');
    }
    switch (input.action.actionType) {
      case 'APPROVE':
        cell.state = 'done';
        break;
      case 'SELECT_CANDIDATE': {
        const chosen = cell.candidates.find(c => c.candidateId === input.action.candidateId);
        if (!chosen) throw new ApiError(422, 'CANDIDATE_NOT_FOUND', null, 'Варіант не знайдено.');
        cell.value = chosen.value;
        cell.state = 'done';
        break;
      }
      case 'MANUAL_VALUE': {
        const value = input.manualValue?.trim() ?? '';
        if (value === '') throw new ApiError(422, 'VALUE_REQUIRED', null, 'Введіть значення.');
        cell.value = value;
        cell.state = 'done';
        cell.candidates = [];
        cell.note = 'Значення введено вручну.';
        break;
      }
      case 'REJECT':
        cell.rejected = true;
        cell.candidates = [];
        cell.note = 'Чернетку відхилено. Введіть значення вручну.';
        break;
      case 'DEFER':
      case 'RESUME':
        return;
    }
    if (cell.state === 'done' && input.action.actionType !== 'MANUAL_VALUE') cell.note = 'Погоджено.';
    cell.revision += 1;
  }
}
