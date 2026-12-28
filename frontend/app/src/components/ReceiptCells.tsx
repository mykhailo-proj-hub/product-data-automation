import { displayCell, type Receipt } from '../screens/resultCommand';

/** What a person still has to look at after a write, wherever that receipt is shown. */
export function ReceiptCells({receipt}:{receipt:Receipt}) {
 const unconfirmed=receipt.status==='NOT_APPLIED'?[]:receipt.notWritten??[];
 return <>
  {receipt.conflicts.some(cell=>cell.code==='OWN_VALUE_REMOVED_FROM_FINAL')&&<p className="note note-error">Де погоджене значення порожнє, у таблиці лишився текст із попереднього запису системи. Приберіть його в таблиці вручну.</p>}
  {receipt.resolution&&<p className="note">{receipt.resolution.structureChanged?'Запис завершено після огляду. Структура таблиці змінилася, тому жодну клітинку не підтверджено. Перечитайте вхідні дані.':'Запис завершено після огляду. Підтверджено лише клітинки, що збіглися.'}</p>}
  {receipt.changedAfterWrite.length>0&&<section aria-label="Клітинки для повторної перевірки">
   <h3>Клітинки для повторної перевірки</h3><table className="settings-table"><thead><tr><th>Рядок</th><th>Колонка</th></tr></thead>
    <tbody>{receipt.changedAfterWrite.map((cell,index)=><tr key={`${cell.row}-${cell.column}-${index}`}><td>{cell.row}</td><td>{cell.column}</td></tr>)}</tbody></table>
  </section>}
  {unconfirmed.length>0&&<section aria-label="Клітинки без підтвердження">
   <h3>Не підтверджено, перевірте в таблиці</h3><table className="settings-table"><thead><tr><th>Рядок</th><th>Колонка</th><th>Погоджене значення</th></tr></thead>
    <tbody>{unconfirmed.map(cell=><tr key={`${cell.row}-${cell.column}`}><td>{cell.row}</td><td>{cell.column}</td><td>{displayCell(cell.planned)}</td></tr>)}</tbody></table>
  </section>}
 </>;
}
