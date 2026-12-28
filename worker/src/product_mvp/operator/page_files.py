"""What the maker's page shows and the item did not get, in the operator's words (ADR 0069)."""
from .photo_look import placed

REASONS = {
    'NAMES_OTHER_DIFFERENCE': 'інший варіант серії', 'NAMES_OTHER_ITEM': 'названо інший артикул',
    'BOUND_TO_OTHER': 'виробник прив’язав до іншого артикула', 'OUTSIDE_GALLERY': 'стоїть у тексті, поза галереєю',
    'ONLY_IN_PAGE_DATA': 'є лише в даних сторінки', 'ADDRESS_NOT_READ': 'адресу картинки не прочитано',
    'OTHER_SITE': 'лежить на іншому сайті', 'SERVICE_NAME': 'назва як у службової картинки', 'SITE_BLOCK': 'стоїть у банері чи шапці',
    'OTHER_PRODUCTS_BLOCK': 'стоїть серед інших товарів',
    'OTHER_DOCUMENT': 'документ не названо як цю сторінку',
}


def _row(report, row_id):
    return (report.get('mediaCollectionCompleteness') or {}).get('rows', {}).get(row_id, {})


def page_files(report, row_id):
    return _row(report, row_id).get('pageFiles') or {}


def unexplained(report, row_id, field):
    """The page shows such files, here or on another site, and the item has none. A page of an older rule has no such report."""
    files, kind = page_files(report, row_id), 'DOCUMENT' if field == 'Datasheets' else 'IMAGE'
    return bool(files) and field in {'Image', 'Images', 'Datasheets'} and (
        field in files['unexplained'] or any(m['kind'] == kind for m in _row(report, row_id).get('offHostMedia', ())))


def agent_may_leave_empty(report, row_id, field):
    """Only a person may leave a file field empty while the page shows such files or a photo offered by its place waits."""
    if unexplained(report, row_id, field):
        return False
    decisions = report.get('currentDecisions', {})
    return field != 'Image' or not any(
        target.get('kind') == 'ASSET' and target.get('rowId') == row_id and placed((target.get('value') or {}).get('reviewReason'))
        and not (decisions.get(key, {}).get('action') == 'REJECT' and decisions[key].get('actorKind') != 'AI_AGENT')
        for key, target in report.get('reviewTargets', {}).items())


def final_notice(report, row):
    """For the person who confirms a final version: a file field is empty although the maker's page shows such files."""
    names = [field['name'] for field in row.get('fields', ()) if field['name'] in ('Image', 'Datasheets')
             and field.get('value') in (None, '') and unexplained(report, row['rowId'], field['name'])]
    return ' '.join(f"{name}: порожньо. " + (summary(report, row['rowId'], name)
                    or 'Виробник тримає такі файли на іншому сайті, система їх не збирала.') for name in names)


def summary(report, row_id, field):
    """One line for the cell details, or nothing when every file of the page was taken."""
    files = page_files(report, row_id)
    kind = 'DOCUMENT' if field == 'Datasheets' else 'IMAGE'
    left = [f for f in files.get('notTaken', ()) if f['kind'] == kind]
    if not left:
        return ''
    total = files['notTakenCount'][kind]
    names = '; '.join(f['file'] + ' — ' + REASONS.get(f['reason'], 'не взято') + (f": {f['detail']}" if f.get('detail') else '') for f in left[:12])
    more = f' та ще {total - 12}' if total > 12 else ''
    shown = f"На сторінці фото: {files['photosShown']}, запропоновано: {files['photosTaken']}. " if kind == 'IMAGE' else ''
    return shown + 'Не взято: ' + names + more + '.'
