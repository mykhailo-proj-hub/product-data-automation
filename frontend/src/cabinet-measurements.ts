/** Read-only presentation of the recorded measurement preview. No selection or arithmetic. */
function measurementRecord(value: unknown): DiagnosticRecord {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as DiagnosticRecord : {};
}

function measurementItems(value: unknown): DiagnosticRecord[] {
  return Array.isArray(value) ? value.filter(v => v !== null && typeof v === 'object' && !Array.isArray(v)).map(measurementRecord) : [];
}

function measurementText(value: unknown, fallback = 'Не зазначено'): string {
  return typeof value === 'string' && value.length ? value : typeof value === 'number' ? String(value) : fallback;
}

function measurementStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];
}

function measurementLabel(value: unknown): string {
  const labels: Record<string, string> = {
    PRODUCT: 'Товар', PACKAGE: 'Пакування / відправлення', COMPONENT_OR_INSTALLATION: 'Компонент або монтажний розмір', UNKNOWN: 'Об’єкт не визначено',
    EXACT_VARIANT: 'Саме цей варіант товару', FAMILY_SERIES: 'Серія товарів; застосовність до цього варіанта не підтверджена',
    OBSERVED: 'Значення з джерела', SOURCE_DECLARED: 'Вага, заявлена у джерелі', DERIVED_BY_RULE: 'Розраховано за правилом; не незалежний вимір',
    DERIVED_NET: 'Розраховано з відомих вхідних даних', ENGINEERING_ESTIMATE: 'Інженерна оцінка; не вимір виробника',
    EXPLICIT_NET: 'Явно вказана вага без пакування', DECLARED_UNQUALIFIED: 'Не уточнено, чи входить пакування', GROSS: 'Вага з пакуванням',
    NET: 'Вага без пакування', PLAIN: 'Тип ваги не уточнено', TARE: 'Вага тари', CASE: 'Вага коробки з кількома одиницями',
    SOLD_SET: 'Вага набору як одиниці продажу', SET: 'Вага набору', BILLABLE: 'Розрахункова вага перевізника', QUALIFIED: 'Вага з уточненням у джерелі',
    AUTO_PROPOSED: 'Сформовано пропозицію для перевірки', REVIEW: 'Потрібна перевірка', HOLD: 'Є блокування або суперечність', NOT_NEEDED: 'Додатковий розрахунок не потрібен',
    SOURCE_APPROVAL_REQUIRED: 'Джерело потребує погодження', EXACT_APPLICABILITY_REQUIRED: 'Потрібно підтвердити саме цей варіант товару',
    PRODUCT_VS_PACKAGE_OR_COMPONENT_UNVERIFIED: 'Не підтверджено, що це вимір товару без пакування',
    NOT_AN_EXTERNAL_AXIS_OR_NET_WEIGHT: 'Не є зовнішнім габаритом або підтвердженою вагою товару',
    NUMBER_OR_UNIT_UNVERIFIED: 'Число або одиницю не підтверджено', PROVENANCE_REQUIRED: 'Бракує підтвердженого походження',
    AI_MAPPING_APPROVAL_REQUIRED: 'Зіставлення, запропоноване AI, потребує погодження',
    DECLARED_WEIGHT_ACCEPTED: 'Алгоритм використав заявлену у джерелі вагу', FINAL_APPROVAL_REQUIRED: 'Потрібне остаточне погодження',
    PRODUCT_TYPE_AND_AXIS_RULE: 'Пропозицію побудовано за типом товару й правилом повторення габариту',
    THREE_AXES_PRESENT: 'У джерелах уже є три габарити', EXACTLY_TWO_AXES_REQUIRED: 'Для правила потрібні рівно два габарити',
    TWO_EXACT_PRODUCT_DIMENSIONS_REQUIRED: 'Потрібні два габарити саме цього товару', EXACT_PRODUCT_TYPE_REQUIRED: 'Тип саме цього товару не підтверджено',
    EXACT_IDENTITY_REQUIRED: 'Точну ідентичність товару не підтверджено', SOURCE_CONFLICT: 'Джерела суперечать одне одному',
    WEIGHT_SOURCE_CONFLICT: 'Джерела ваги суперечать одне одному', WEIGHT_BASIS_UNVERIFIED: 'Не визначено, до чого належить вага',
    TWO_DIMENSIONS_NEED_APPLICABLE_SHAPE_RULE: 'Двох габаритів недостатньо без застосовного правила форми',
    AXIS_MAPPING_REQUIRES_REVIEW: 'Зіставлення осей потребує перевірки', PRODUCT_TYPE_BUSINESS_ESTIMATE: 'Припущення за типом товару',
    GEOMETRIC_RULE: 'Геометричне правило', length: 'Довжина', width: 'Ширина', height: 'Висота', depth: 'Глибина', diameter: 'Діаметр', thickness: 'Товщина',
    DIRECT_NET: 'Явно зазначена вага без пакування', DIRECT_DECLARED: 'Заявлена вага без уточнення пакування', MISSING: 'Даних недостатньо',
    GROSS_MINUS_ESTIMATED_PACKAGING_V1: 'Віднімання оціненої ваги пакування',
    SLENDER_HYDRANT_TRANSVERSE_V1: 'Повторення поперечного габариту видовженого гідранта',
    SLENDER_ROD_TRANSVERSE_V1: 'Повторення поперечного габариту видовженої деталі',
    SQUARE_SECTION_TRANSVERSE_V1: 'Повторення габариту квадратного перерізу',
    ROUND_DISC_DIAMETER_V1: 'Повторення діаметра круглого диска',
    CYLINDER_ENVELOPE_V1: 'Габарити циліндричного товару', SQUARE_PRISM_ENVELOPE_V1: 'Габарити квадратної призми',
    'Packaging component quantities/masses describe the whole gross unit.': 'Кількість і маса компонентів пакування описують усю одиницю, для якої вказано вагу з пакуванням.',
    'Supplied material area and ancillary mass cover all packaging.': 'Зазначена площа матеріалу й маса допоміжних елементів охоплюють усе пакування.',
    'Package dimensions are used as an approximate carton envelope.': 'Габарити пакування використано як приблизні зовнішні габарити коробки.',
    'Carton envelope assumed: each product axis plus 2 in total clearance.': 'Припущено габарити коробки: до кожного габариту товару додано 2 in загального запасу.',
    'Corrugated carton assumed; actual packaging type is not confirmed.': 'Припущено коробку з гофрокартону; фактичний тип пакування не підтверджено.',
    'Carton mass scaled by envelope surface area; board grade is a model assumption.': 'Вагу коробки масштабовано за площею її поверхні; марка картону є припущенням моделі.',
    'Ancillary packaging assumed at 10% of carton mass (scenario 0–30%).': 'Допоміжне пакування прийнято як 10% ваги коробки; сценарні межі — 0–30%.',
    'Carton variation scenario ±25%; bounds are not a statistical confidence interval.': 'Сценарне відхилення ваги коробки — ±25%; ці межі не є статистичним довірчим інтервалом.',
    Each: 'Одна штука', Set: 'Набір', Kit: 'Комплект', Pair: 'Пара'
  };
  const text = measurementText(value);
  const derivedAssumption = /^One product axis is derived by (.+); not a measured axis\.$/.exec(text);
  if (derivedAssumption) return 'Один габарит товару розраховано за правилом ' + derivedAssumption[1] + '; це не виміряний габарит.';
  return Object.prototype.hasOwnProperty.call(labels, text) ? labels[text] : text;
}

function measurementQuantity(value: unknown): string {
  const q = measurementRecord(value);
  if (q.value === null || q.value === undefined) return 'Значення не сформовано';
  return measurementText(q.value) + (typeof q.unit === 'string' && q.unit ? ' ' + q.unit : ' · одиницю не зазначено');
}

function measurementLine(container: HTMLElement, label: string, value: unknown): void {
  container.append(node('p', label + ': ' + measurementText(value), 'field-value'));
}

function renderMeasurementDetails(container: HTMLElement, row: CabinetRow, name: string, data: SpecialistEvidence): void {
  const root = node('div', undefined, 'stack top-gap');
  root.dataset.measurementDetails = name;
  const bundle = measurementRecord(data.bundle);
  const sources = measurementItems(bundle.sources);
  const byId = new Map(sources.map(s => [measurementText(s.evidenceId, ''), s]));
  const weight = name === 'Weight';
  const decision = measurementRecord(weight ? data.weightDecision : data.autoDimensionDecision);
  const derivation = measurementRecord(weight ? decision.derivation : data.derivation || decision.derivation);
  const current = measurementRecord(data.values?.[name]);
  const proposed = weight ? measurementRecord(decision.value) : measurementRecord(measurementRecord(decision.proposedDimensions)[name]);
  const chosenIds = new Set(measurementStrings(decision.inputEvidenceIds).concat(measurementStrings(derivation.inputEvidenceIds)));
  const section = (title: string) => {
    const block = node('section', undefined, 'stack');
    block.append(node('h4', title));
    root.append(block);
    return block;
  };
  const link = (parent: HTMLElement, source: DiagnosticRecord) => {
    const url = measurementText(source.sourceUrl, '');
    const a = url ? sourceLink(url) : null;
    parent.append(a || node('p', url ? 'Посилання джерела недоступне для безпечного відкриття.' : 'Посилання джерела не зазначено.', 'tiny muted'));
  };
  const result = section('Що сформовано для цього поля');
  measurementLine(result, 'Поточне значення', measurementQuantity(current));
  if (current.method) measurementLine(result, 'Походження значення', measurementLabel(current.method));
  if (Object.keys(proposed).length) {
    measurementLine(result, 'Пропозиція алгоритму', measurementQuantity(proposed));
    measurementLine(result, 'Походження пропозиції', measurementLabel(proposed.method || decision.method));
  } else result.append(node('p', 'Окрему пропозицію алгоритму не сформовано.', 'tiny muted'));
  if (weight && (current.netVerified === false || proposed.netVerified === false || decision.netVerified === false)) result.append(notice('Вага без пакування не підтверджена. Наявне число не доводить, що пакування виключено.', 'warn'));
  if (current.basis || proposed.basis) measurementLine(result, 'Тип ваги', measurementLabel(current.basis || proposed.basis));
  if (decision.status) measurementLine(result, 'Стан пропозиції', measurementLabel(decision.status));
  measurementLine(result, 'Підстава рішення алгоритму', measurementLabel(decision.reason));
  measurementLine(result, 'Погодження вхідних джерел', decision.allSourcesApproved === true ? 'Усі вхідні джерела погоджені; остаточне рішення щодо поля перевіряйте окремо.' : decision.allSourcesApproved === false ? 'Погодження всіх джерел цієї пропозиції не підтверджено.' : 'Стан не зазначено.');
  const soldUnit = measurementRecord(data.unitOfMeasure || bundle.unitOfMeasure);
  if (soldUnit.value) measurementLine(result, 'Одиниця продажу', measurementLabel(soldUnit.value));
  const candidates = section('Кандидати з джерел');
  // Keep installation/package evidence visible as context for dimensions. Do not infer axes from labels.
  const all = Array.isArray(data.candidates) ? measurementItems(data.candidates) : measurementItems(bundle.candidates);
  const relevant = all.filter(c => weight ? c.axis === 'weight' || typeof c.weightBasis === 'string' : c.axis !== 'weight' && !c.weightBasis);
  if (!relevant.length) candidates.append(node('p', 'Кандидатів для цього поля немає.', 'tiny muted'));
  for (const [index, c] of relevant.entries()) {
    const card = node('article', undefined, 'source-pane stack');
    card.dataset.measurementCandidate = String(index);
    const source = byId.get(measurementText(c.evidenceId, '')) || {};
    card.append(node('h4', measurementText(c.originalLabel, 'Кандидат ' + (index + 1))));
    const raw = measurementText(c.rawValue);
    measurementLine(card, 'У джерелі', raw + (c.sourceUnit && /^\s*[\d.,]+\s*$/.test(raw) ? ' ' + measurementText(c.sourceUnit) : ''));
    if (Object.keys(measurementRecord(c.quantity)).length) measurementLine(card, 'Нормалізоване значення', measurementQuantity(c.quantity));
    measurementLine(card, 'До чого належить', measurementLabel(c.objectKind));
    measurementLine(card, 'Застосовність', measurementLabel(source.claimScope));
    if (c.weightBasis) measurementLine(card, 'Тип ваги', measurementLabel(c.weightBasis));
    if (chosenIds.has(measurementText(c.evidenceId, ''))) card.append(node('p', 'Використано як вхід пропозиції алгоритму. Це не остаточне погодження поля.', 'tiny'));
    const reasons = measurementStrings(c.reasons);
    if (reasons.length) {
      card.append(node('p', 'Що потребує перевірки:', 'tiny'));
      const list = node('ul');
      for (const reason of reasons) list.append(node('li', measurementLabel(reason)));
      card.append(list);
    } else card.append(node('p', 'Окремих перешкод для кандидата не записано. Причину вибору або відхилення перевіряйте за рішенням алгоритму вище.', 'tiny muted'));
    link(card, source);
    const quote = measurementText(c.quote || source.excerpt, '');
    if (quote) {
      const excerpt = node('details');
      excerpt.append(node('summary', 'Уривок джерела'), node('p', quote, 'field-value'));
      card.append(excerpt);
    }
    candidates.append(card);
  }
  const calc = section('Розрахунок і припущення');
  const details = measurementRecord(decision.calculation);
  if (weight) {
    if (decision.route) measurementLine(calc, 'Шлях отримання ваги', measurementLabel(decision.route));
    if (decision.profileId) measurementLine(calc, 'Модель розрахунку', measurementLabel(decision.profileId));
    if (details.formula) measurementLine(calc, 'Формула з розрахунку', details.formula);
    else calc.append(node('p', decision.method === 'SOURCE_DECLARED' ? 'Використано заявлену у джерелі вагу. Формулу оцінки ваги не застосовано.' : 'Формулу розрахунку не записано.', 'field-value'));
    // Known scalar outputs retain original precision and units. Unknown extensions stay in diagnostics.
    const scalars: Array<[string, string, string]> = [
      ['grossLb', 'Вага з пакуванням', ' lb'], ['soldUnitCount', 'Кількість одиниць продажу', ''],
      ['estimatedTareLb', 'Оцінена вага пакування', ' lb'], ['coefficient', 'Коефіцієнт', ''],
      ['surfaceAreaRatio', 'Відношення площі пакування до еталона', ''], ['interceptLb', 'Вільний член моделі', ' lb'],
      ['slopeLbPerIn', 'Вага на одиницю довжини моделі', ' lb/in'], ['fitCount', 'Зразків для побудови моделі', ''],
      ['validationCount', 'Зразків для перевірки моделі', ''], ['maxValidationErrorLb', 'Максимальна помилка перевірки', ' lb']
    ];
    for (const [key, label, unit] of scalars) if (details[key] !== undefined && details[key] !== null) measurementLine(calc, label, measurementText(details[key]) + unit);
    if (details.packagingModel) measurementLine(calc, 'Модель пакування', details.packagingModel);
    if (Array.isArray(details.envelopeIn)) measurementLine(calc, 'Габарити пакування', details.envelopeIn.map(v => measurementText(v)).join(' × ') + ' in');
    const reference = measurementRecord(details.reference);
    if (Object.keys(reference).length) {
      if (reference.massLb) measurementLine(calc, 'Вага еталонної тари', measurementText(reference.massLb) + ' lb');
      if (Array.isArray(reference.dimensionsIn)) measurementLine(calc, 'Габарити еталонної тари', reference.dimensionsIn.map(v => measurementText(v)).join(' × ') + ' in');
      link(calc, reference);
    }
    const interval = measurementRecord(proposed.interval || current.interval);
    if (interval.min !== undefined || interval.max !== undefined) measurementLine(calc, 'Межі оцінки', measurementText(interval.min) + ' – ' + measurementText(interval.max) + ' ' + measurementText(interval.unit, 'lb'));
    const tare = measurementRecord(details.tareIntervalLb);
    if (tare.min !== undefined || tare.max !== undefined) measurementLine(calc, 'Межі оцінки ваги пакування', measurementText(tare.min) + ' – ' + measurementText(tare.max) + ' lb');
    if (proposed.intervalKind || current.intervalKind || details.intervalKind) calc.append(node('p', 'Межі відображають сценарії або похибки моделі; це не статистичний довірчий інтервал.', 'tiny muted'));
  } else if (Object.keys(derivation).length) {
    measurementLine(calc, 'Правило', measurementLabel(derivation.ruleId));
    measurementLine(calc, 'Підстава', measurementLabel(derivation.basis));
    measurementLine(calc, 'Повторений габарит', measurementLabel(derivation.repeatedAxis));
    for (const [axis, value] of Object.entries(measurementRecord(derivation.inputValues))) measurementLine(calc, 'Вхід · ' + measurementLabel(axis), measurementQuantity(value));
    calc.append(notice('Третій габарит отримано повторенням зазначеного габариту за правилом. Це не незалежний вимір виробника.', 'warn'));
  } else calc.append(node('p', 'Розрахунку третього габариту немає або його підстави не записані.', 'tiny muted'));
  const inputIds = [...chosenIds];
  if (inputIds.length) {
    calc.append(node('h4', 'Джерела вхідних даних'));
    for (const id of inputIds) {
      const source = byId.get(id);
      if (!source) { calc.append(node('p', 'Опис одного з вхідних джерел відсутній.', 'tiny muted')); continue; }
      const v = measurementRecord(source.value);
      measurementLine(calc, measurementText(v.parameter || source.name, 'Вхід'), measurementText(v.value ?? source.value));
      link(calc, source);
    }
  }
  const typeIds = measurementStrings(derivation.typeEvidenceIds);
  if (typeIds.length) {
    calc.append(node('h4', 'На чому ґрунтується визначення типу товару'));
    for (const id of typeIds) {
      const source = byId.get(id);
      if (!source) { calc.append(node('p', 'Опис джерела типу товару відсутній.', 'tiny muted')); continue; }
      measurementLine(calc, 'Дані джерела', source.value);
      measurementLine(calc, 'Застосовність', measurementLabel(source.claimScope));
      link(calc, source);
    }
  }
  const assumptions = measurementStrings(details.assumptions);
  calc.append(node('h4', 'Припущення'));
  if (assumptions.length) {
    const list = node('ul');
    for (const assumption of assumptions) list.append(node('li', measurementLabel(assumption)));
    calc.append(list);
  } else if (!weight && derivation.measuredThirdAxis === false) calc.append(node('p', 'Окремий третій габарит не виміряно; застосовано правило повторення габариту.', 'field-value'));
  else calc.append(node('p', 'Окремого переліку припущень не записано.', 'tiny muted'));
  const issues = measurementStrings(data.conflicts).concat(measurementItems(data.issues).map(i => measurementText(i.reason || i.code, '')).filter(Boolean));
  if (issues.length) {
    const block = section('Невирішені питання');
    for (const issue of issues) block.append(notice(measurementLabel(issue), 'warn'));
  }
  root.append(diagnostic('Технічні дані вимірів (JSON)', {rowId: row.rowId, field: name, value: data.values?.[name], physicalMeasurements: data}));
  container.append(root);
}
