import { ActionBar } from '../components/ActionBar';
import { Details } from '../components/Details';
import { EmptyState } from '../components/EmptyState';
import { KeyHints } from '../components/KeyHints';
import { STATE_LABELS, StatePill, type CellState } from '../components/StatePill';
import { useToast } from '../components/Toast';

// Internal sample of shared components (#/kit) for design review and theme screenshots; not in navigation.
export function KitScreen() {
  const toast = useToast();
  return (
    <div className="page">
      <h1>Зразок компонентів</h1>

      <section className="kit-section" aria-labelledby="kit-states">
        <h2 id="kit-states">Стани клітинок</h2>
        <div className="kit-row">
          {(Object.keys(STATE_LABELS) as CellState[]).map(state => <StatePill key={state} state={state} />)}
        </div>
      </section>

      <section className="kit-section" aria-labelledby="kit-actions">
        <h2 id="kit-actions">Дії</h2>
        <ActionBar actions={[
          { label: 'Обрати це значення', kind: 'primary', onRun: () => toast('Погоджено: Length = 56 in') },
          { label: 'Виправити вручну', onRun: () => toast('Відкрито виправлення') },
          { label: 'Відкласти', kind: 'ghost', onRun: () => toast('Відкладено') },
        ]} />
        <ActionBar actions={[
          { label: 'Створити результат', kind: 'primary', onRun: () => {}, blockedReason: 'Лишилось рішень: 14' },
        ]} />
      </section>

      <section className="kit-section" aria-labelledby="kit-text">
        <h2 id="kit-text">Текст і числа</h2>
        <p style={{ margin: 0 }}>
          <span className="mono">C7502</span> · Відкидна поїлка для худоби, 2 клапани ·{' '}
          <span className="num">56.5 in · 14,2 кг · 1 234</span>
        </p>
        <KeyHints hints={[[['J'], 'наступне рішення'], [['K'], 'попереднє'], [['/'], 'пошук Part #'], [['Esc'], 'закрити панель']]} />
        <Details items={[['Клас поля', 'S'], ['Правило одиниць', 'in → дюйми, без перерахунку'], ['Доказ', 'ev-2f81…']]} />
      </section>

      <EmptyState title="Порожній стан" action={<button type="button" className="btn btn-secondary">Дія</button>}>
        Короткий пояснювальний текст, що тут з'явиться і що зробити.
      </EmptyState>
    </div>
  );
}
