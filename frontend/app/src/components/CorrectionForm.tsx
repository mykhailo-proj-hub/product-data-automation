import { useId, useState } from 'react';
import type { CorrectionDraft, CorrectionInput, CorrectionSource } from '../review/types';
import { SourcePreview } from './SourcePreview';

export function CorrectionForm({ field, initial, sources, busy, onDraft, onSave, onCancel }: {
  field: string; initial: CorrectionDraft | null; sources: CorrectionSource[]; busy: boolean;
  onDraft: (value: CorrectionDraft) => void; onSave: (value: string, proof: CorrectionInput) => void; onCancel: () => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState(initial ?? {value: '', parameter: '', reference: ''});
  const {value, parameter, reference} = draft;
  const [confirmed, setConfirmed] = useState(false);
  function edit(field: keyof CorrectionDraft, value: string) {
    const next = {...draft, [field]: value};
    setDraft(next);
    onDraft(next);
    setConfirmed(false);
  }
  const evidence = sources.find(source => source.ref === reference);
  const specification = field === 'Specification';
  const ready = Boolean(evidence && confirmed && value.trim() && (!specification || parameter.trim()));
  return (
    <form className="edit" onSubmit={event => {
      event.preventDefault();
      if (!ready || busy || !evidence) return;
      onSave(value.trim(), { evidenceRef: evidence.ref, locator: evidence.locator,
        ...(specification ? { parameter: parameter.trim() } : {}) });
    }}>
      {specification && <>
        <label htmlFor={`${id}-parameter`}>Параметр специфікації</label>
        <input id={`${id}-parameter`} value={parameter} maxLength={200}
          onChange={event => edit('parameter', event.target.value)} />
      </>}
      <label htmlFor={`${id}-value`}>Пропоноване значення</label>
      <textarea id={`${id}-value`} rows={4} autoFocus value={value} maxLength={specification ? 4000 : 100000}
        onChange={event => edit('value', event.target.value)} />
      <label htmlFor={`${id}-source`}>Джерело, яке підтверджує виправлення</label>
      <select id={`${id}-source`} value={evidence ? reference : ''}
        onChange={event => edit('reference', event.target.value)}>
        <option value="">Оберіть збережене джерело</option>
        {sources.map((item, index) => (
          <option key={item.ref} value={item.ref}>{index + 1}. {item.source.label} · {item.locator.slice(0, 96)}</option>
        ))}
      </select>
      {evidence && <SourcePreview source={evidence.source} demo={false} />}
      <label><input type="checkbox" checked={confirmed} disabled={!evidence}
        onChange={event => setConfirmed(event.target.checked)} /> Я звірив значення з джерелом для точного артикула</label>
      <p className="note">Це пропозиція. Її потрібно погодити окремо.</p>
      <div className="actions">
        <button type="submit" className="btn btn-primary" disabled={!ready || busy}>Записати рішення</button>
        <button type="button" className="btn btn-ghost" disabled={busy} onClick={onCancel}>Скасувати</button>
      </div>
    </form>
  );
}
