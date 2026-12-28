// Row-level explanations carry no approval or command capability.
export function rowReasonLabel(reason?: string): string {
  if (reason === 'ROW_LEAVE_EMPTY_STALE') return 'Дані рядка змінилися. Потрібне нове рішення людини.';
  if (reason === 'DISCOVERY_INCOMPLETE') return 'Пошук завершився не повністю. Потрібна перевірка.';
  if (reason === 'NOT_FOUND_WITHOUT_FALLBACK') return 'Товар не знайдено в перевірених джерелах. Потрібне рішення оператора.';
  if (reason === 'IDENTITY_REVIEW') return 'Відповідність товару потребує перевірки.';
  if (reason === 'IDENTITY_AMBIGUOUS') return 'Знайдено кілька можливих товарів. Потрібна перевірка.';
  if (reason === 'BRIDGE_HOLD:BRIDGE_PART_BINDING_MISMATCH') return 'Артикул у зібраних даних не збігається з вхідним рядком.';
  if (reason?.startsWith('BRIDGE_HOLD:')) return 'Зібрані дані потребують перевірки відповідності товару.';
  return 'Потрібна перевірка';
}
