"""Closed reasons for the bounded passport slice; none proves absence."""
NO_CANDIDATE = frozenset({'TARGET_DOMAIN_NOT_APPROVED', 'NO_INSTALLED_PASSPORT', 'NO_PROVEN_ROUTE', 'UNSUPPORTED_PART', 'BLOCKED', 'POLICY_REVIEW', 'REVIEW_AMBIGUOUS'})
CANDIDATE_FAILURE = frozenset({'ADDRESS_NOT_FOUND', 'NOT_PRODUCT_PAGE', 'PART_MISMATCH', 'PART_NOT_CONFIRMED',
    'REVIEW_SEARCH_RESULT_MISSING', 'REVIEW_SEARCH_RESULT_AMBIGUOUS', 'REVIEW_SEARCH_RESULT_CONTEXT', 'REVIEW_SEARCH_REDIRECT',
    'REVIEW_HEADING_ONLY', 'REVIEW_PRODUCT_GROUP', 'REVIEW_LISTING', 'REVIEW_MULTIPLE_PRODUCTS',
    'FETCH_FAILED', 'EXTRACTION_INCOMPLETE', 'SOURCE_ACCESS_DENIED', 'SOURCE_ACCESS_REVOKED',
    'REQUEST_DEADLINE_EXCEEDED', 'LOGICAL_ATTEMPT_LIMIT', 'FAILED', 'STOPPED_LIMIT',
    'STOPPED_OPERATOR', 'RECONCILIATION_REQUIRED', 'ORIGIN_SUSPENDED', 'RATE_LIMITED'})


def reason(code):
    code = code.removeprefix('SEARCH_NOT_EXAMINED:') if isinstance(code, str) else None
    return 'SEARCH_NOT_EXAMINED:' + (code if code in NO_CANDIDATE | CANDIDATE_FAILURE else 'UNRESOLVED_CANDIDATE')


# Display-only causes. The V1 outcome, rowReason and decision basis stay intact.
DISPLAY_LABELS = {code: 'Перевірку товару не завершено. Потрібна перевірка оператором.'
    for code in NO_CANDIDATE | CANDIDATE_FAILURE | {'UNRESOLVED_CANDIDATE'}}
DISPLAY_LABELS.update({
    'ROW_MATERIAL_LIMIT': 'Перевірку зупинено: досягнуто ліміт матеріалів для рядка.',
    'CHALLENGE': 'Перевірку зупинено: сайт вимагає захисну перевірку.',
    'ROBOTS_UNAVAILABLE': 'Перевірку не виконано: правила доступу сайту недоступні.',
    'SITEMAP_INCOMPLETE': 'Перевірку не завершено: карту сайту прочитано не повністю.',
    'FALLBACK_NOT_EXAMINED': 'Резервний пошук не виконано. Відсутність товару не доведена.',
    'PART_MISMATCH': 'Сторінка стосується іншого артикулу. Цей товар не підтверджено.',
    'PART_NOT_CONFIRMED': 'На сторінці не підтверджено точний артикул товару.',
    'REVIEW_PRODUCT_GROUP': 'Знайдено сторінку родини товарів. Точний варіант потребує перевірки.',
    'REVIEW_LISTING': 'Знайдено перелік товарів. Точний товар потребує перевірки.',
    'REVIEW_HEADING_ONLY': 'Артикул є лише в заголовку. Потрібне підтвердження товару.',
    'REVIEW_MULTIPLE_STRUCTURED_SKUS': 'На сторінці кілька різних артикулів. Потрібна перевірка.',
    'ADDRESS_NOT_FOUND': 'Сторінка за адресою кандидата недоступна. Відсутність товару не доведена.',
    'SOURCE_ACCESS_DENIED': 'Перевірку не виконано: доступ до джерела не дозволено.',
    'SOURCE_ACCESS_REVOKED': 'Перевірку не завершено: доступ до джерела відкликано.',
    'UNSUPPORTED_PART': 'Перевірку не виконано: формат артикулу не підтримується маршрутом.',
    'NO_PROVEN_ROUTE': 'Перевірку не виконано: немає підтвердженого маршруту пошуку.',
    'NO_INSTALLED_PASSPORT': 'Перевірку не виконано: паспорт сайту не встановлено.',
    'RECONCILIATION_REQUIRED': 'Результат запиту невідомий. Потрібне узгодження журналу збору.',
    'ORIGIN_SUSPENDED': 'Перевірку заблоковано: доступ до сайту призупинено.',
    'RATE_LIMITED': 'Перевірку заблоковано: сайт обмежив частоту запитів.',
})


def public_display(value):
    """Only a closed code can select fixed UI text; source strings stay private."""
    code = value.get('code') if isinstance(value, dict) else None
    if not isinstance(code, str) or code not in DISPLAY_LABELS:
        return None
    result = {'code': code, 'label': DISPLAY_LABELS[code]}
    if (code in {'ORIGIN_SUSPENDED', 'RATE_LIMITED'} and value.get('status') == 'BLOCKED'
            and value.get('absencePower') == 'NONE'):
        result.update(status='BLOCKED', absencePower='NONE')
        remaining = value.get('retryAfterMilliseconds')
        if type(remaining) is int and 0 <= remaining <= 2**53 - 1:
            result['retryAfterMilliseconds'] = remaining
            if remaining > 0:
                result['label'] += f' За останнім заміром пауза: {(remaining + 59999) // 60000} хв.'
    return result


def examine(authority):
    """Read an already decoded, current row authority; never prove absence."""
    if (not isinstance(authority, dict)
            or any(authority.get(key) is not True for key in ('current', 'scopeVerified', 'authorityCurrent'))
            or authority.get('integrityReason')):
        return None
    state = authority.get('plan', {}).get('productDiscovery', {}).get(authority.get('m01RowId'), {})
    outcome = state.get('outcome')
    bridge = authority.get('bridge', {})
    if (state.get('format') != 'M02_PRODUCT_DISCOVERY_V1'
            or outcome not in {'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'}
            or bridge.get('format') != 'M02_BRIDGE_ROW_RESULT_V1' or bridge.get('outcome') != outcome):
        return None
    if outcome == 'NOT_FOUND_WITHOUT_FALLBACK':
        return public_display({'code': 'FALLBACK_NOT_EXAMINED'})
    stages = state.get('stages', [])
    failed = next((stage for stage in stages if isinstance(stage, dict) and stage.get('status') == 'FAILED'), {})
    code = failed.get('reason')
    code = code.removeprefix('SEARCH_NOT_EXAMINED:') if isinstance(code, str) else None
    if code == 'UNRESOLVED_CANDIDATE':
        candidates = failed.get('candidates', ())
        if candidates and all(isinstance(candidate, dict) and candidate.get('decision') == 'REJECTED'
                and candidate.get('reason') == 'REVIEW_MULTIPLE_STRUCTURED_SKUS' for candidate in candidates):
            code = 'REVIEW_MULTIPLE_STRUCTURED_SKUS'
    return public_display({'code': code if code in DISPLAY_LABELS else 'UNRESOLVED_CANDIDATE'})


def project(report, authorities):
    """Add display after guarded report construction, outside revision hashing."""
    for row in report.get('rows', []):
        row.pop('examination', None)
        authority = authorities.get(row['rowId']) if isinstance(authorities, dict) else None
        if (report.get('currentAuthority') is False or not isinstance(authority, dict)
                or report.get('adapterRunId') != authority.get('runtimeRunId')
                or row['rowId'] != authority.get('runtimeRowId')
                or row.get('bridge') != authority.get('bridge')):
            continue
        value = examine(authority)
        if value is not None:
            row['examination'] = value
