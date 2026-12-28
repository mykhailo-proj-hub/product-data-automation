"""Read-only cabinet projections over the existing M04 review report."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from html.parser import HTMLParser
from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from product_mvp.operator.row_leave_empty import human_reason as human_leave_empty_reason
from product_mvp.operator.row_state import FIELDS, columns, text, targets_for, project_cell as _project_cell


class _SpecificationText(HTMLParser):
    """Read visible table text for the cabinet; never render source markup."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'template', 'noscript'}:
            self.hidden.append(tag)
        elif not self.hidden and tag in {'br', 'tr', 'p', 'li'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]: self.hidden.pop()
        elif tag in {'td', 'th'}:
            self.parts.append(': ')
        elif tag in {'tr', 'p', 'li'}:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden: self.parts.append(data)


def _specification_display(value):
    if isinstance(value, dict) and 'parameter' in value and 'value' in value:
        return f"{text(value['parameter'])}: {text(value['value'])}"
    if isinstance(value, list):
        return '\n'.join(_specification_display(item) for item in value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return _specification_display(parsed)
        if '<' in value:
            parser = _SpecificationText()
            parser.feed(value)
            parser.close()
            return '\n'.join(line.strip().removesuffix(':') for line in
                ''.join(parser.parts).splitlines() if line.strip())
    return text(value)


def project_cell(report, row, field, *, questions=None):
    targets = targets_for(report, row, field)
    cell = _project_cell(report, row, field, targets=targets)
    if (report.get('currentAuthority') is not False and report.get('sourceCurrent') is True
            and len(targets) == 1 and targets[0][1].get('valueNotConfirmed') and cell['state'] != 'conflict'):
        cell.pop('count', None)
        if report.get('currentDecisions', {}).get(targets[0][0]):
            cell.update(display='Рішення оператора блокує пропуск поля.', state='conflict')
            return cell
        cell.update(display='Значення не підтверджено. ' + targets[0][1]['reasonText'],
                    state='empty', valueNotConfirmed=True)
        return cell
    omission = row.get('optionalOmissions', {}).get(field, {})
    automatic = row.get('automaticFields', {}).get(field, {})
    if report.get('currentAuthority') is not False and (
            (omission.get('status') == 'OMITTED' and omission.get('value') == '')
            or (automatic.get('status') == 'ACCEPTED' and automatic.get('value') == ''
                and automatic.get('reason') == 'VALID_OPTIONAL_ABSENCE')):
        cell.update(display='', optionalOmission=True)
        cell.pop('emptySourceReason', None)
        cell.pop('emptySourceNotices', None)
        cell.pop('count', None)
        return cell
    if questions and cell['state'] in {'decide', 'conflict'}:
        states = {questions.get(key, {}).get('state') for key, _ in targets}
        if 'ACTIVE' in states:
            cell['questionState'] = 'ACTIVE'
            if 'DEFERRED' in states:
                cell['hasDeferredQuestion'] = True
        elif 'DEFERRED' in states:
            cell['questionState'] = 'DEFERRED'
    if field == 'Specification':
        if cell['state'] == 'conflict':
            cell['display'] = ' / '.join(dict.fromkeys(_specification_display(f.get('value'))
                for f in row.get('fields', []) if f.get('name') == field))
        else:
            cell['display'] = _specification_display(cell['display'])
    return cell


def project_row(report, row, *, questions=None):
    cells = [project_cell(report, row, field, questions=questions) for field in columns(report)]
    bridge = row.get('bridge', {})
    bridge_row = bridge.get('format') == 'M02_BRIDGE_ROW_RESULT_V1'
    cell_decisions = any(c['state'] in {'decide', 'conflict'} for c in cells)
    resolution = row.get('rowNotFound', {})
    left_empty = row.get('rowLeaveEmpty', {})
    stale_pending = (left_empty.get('stalePending') is True and not resolution.get('valid')
        and row['rowId'] not in report.get('_leftEmptyStaleResolvedRowIds', []))
    if left_empty.get('valid') is True: state = 'leftEmpty'
    elif stale_pending: state = 'needsDecision'
    elif resolution.get('valid') is True: state = 'notFound'
    elif resolution.get('events'): state = 'needsDecision'
    elif row.get('excludedCopy') or row.get('status') == 'EXCLUDED_COPY': state = 'excludedCopy'
    elif bridge_row and bridge.get('outcome') == 'RUNNING': state = 'collecting'
    elif bridge_row and (bridge.get('status') in {'HOLD', 'NEEDS_OPERATOR'}
            or bridge.get('outcome') in {'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'}
            or row.get('identityStatus') != 'EXACT'): state = 'needsDecision'
    elif row.get('identityStatus') in {'NOT_FOUND', 'NO_MATCH', 'NO_SOURCE'} or row.get('status') == 'NOT_FOUND': state = 'notFound'
    elif row.get('rowRunStatus') in {'PENDING', 'RUNNING'}: state = 'collecting'
    elif cell_decisions: state = 'needsDecision'
    elif row.get('identityStatus') == 'REVIEW' or not any(c['state'] in {'auto', 'done'} for c in cells): state = 'needsDecision'
    else: state = 'ready'
    result = {'rowId': row['rowId'], 'sourceRow': row.get('sourceRow', 0), 'part': row.get('partNumber', ''),
            'rowState': state, 'cells': [] if state in {'notFound', 'leftEmpty', 'excludedCopy'} else cells,
            'runtimeRunId': report.get('adapterRunId'),
            'canMarkNotFound': resolution.get('canMarkNotFound') is True,
            'notFoundRevision': resolution.get('notFoundRevision'),
            'canLeaveEmpty': left_empty.get('canLeaveEmpty') is True,
            'leaveEmptyRevision': left_empty.get('leaveEmptyRevision')}
    from product_mvp.collection.search.examination import public_display
    examination = public_display(row.get('examination'))
    if examination is not None:
        result['examination'] = examination
    if state not in {'notFound', 'leftEmpty', 'excludedCopy'}:
        if any(c['state'] == 'conflict' for c in cells) or 'UNRESOLVED_EVIDENCE_CONFLICT' in row.get('holdReasons', []):
            result['blocker'] = 'EVIDENCE_CONFLICT'
        elif (examination or {}).get('status') == 'BLOCKED' or row.get('status') == 'HOLD' or bridge.get('status') == 'HOLD':
            result['blocker'] = 'ROW_BLOCKED'
    if (report.get('currentAuthority') is True and bridge.get('outcome') == 'FOUND'
            and row.get('identityStatus') == 'EXACT'
            and state not in {'leftEmpty', 'notFound', 'excludedCopy'} and 'documentCoverageStatus' in row):
        result['documentCoverageStatus'] = row['documentCoverageStatus']
    if left_empty.get('valid'):
        result.update(rowReason=left_empty.get('reasonCode'), reason=human_leave_empty_reason(left_empty.get('reasonCode'), left_empty.get('actorKind')))
        return result
    if stale_pending:
        result['rowReason']='ROW_LEAVE_EMPTY_STALE'
        return result
    if resolution.get('events') and not resolution.get('valid'):
        result['rowReason'] = resolution.get('reason') or 'ROW_NOT_FOUND_STALE'
        return result
    if state == 'needsDecision' and bridge_row and not cell_decisions:
        outcome = bridge.get('outcome')
        if outcome == 'INCOMPLETE': result['rowReason'] = 'DISCOVERY_INCOMPLETE'
        elif outcome == 'NOT_FOUND_WITHOUT_FALLBACK': result['rowReason'] = 'NOT_FOUND_WITHOUT_FALLBACK'
        elif isinstance(bridge.get('reasonCode'), str) and bridge['reasonCode']:
            result['rowReason'] = 'BRIDGE_HOLD:' + bridge['reasonCode']
    elif state == 'needsDecision' and not cell_decisions:
        stored_status = (row.get('officialDiscovery', {}).get('identityStatus')
            if 'officialDiscovery' in row else row.get('identityStatus'))
        if stored_status in {'REVIEW', 'AMBIGUOUS'}:
            result['rowReason'] = 'IDENTITY_' + stored_status
    return result


def table_projection(report, *, result):
    """Build the complete display DTO once, before presentation selectors."""
    questions = {q['targetKey']: q for q in report.get('reviewQueue', {}).get('questions', [])}
    if report.get('currentAuthority') is False:
        questions = {}
    rows = [project_row(report, r, questions=questions) for r in report['rows']]
    copies=report.get('_excludedCopyRows',[])
    if copies:
        runtime_rows={row['rowId']:row for row in rows}
        copy_ids={row['rowId'] for row in copies}
        if (set(runtime_rows)&copy_ids or len(copy_ids)!=len(copies)
                or any(row.get('rowState')!='excludedCopy' or row.get('cells')!=[]
                    or row.get('canMarkNotFound') is not False or row.get('canLeaveEmpty') is not False
                    or row.get('copyOfRowId') not in runtime_rows
                    or runtime_rows[row['copyOfRowId']]['rowState']=='excludedCopy'
                    or row.get('copyOfSourceRow')!=runtime_rows[row['copyOfRowId']]['sourceRow'] for row in copies)):
            raise HTTPException(503,{'code':'EXCLUDED_COPY_PROJECTION_INVALID'})
        rows=sorted([*rows,*copies],key=lambda row:row['sourceRow'])
        # Hints address the complete same-part display, independent of q/filter.
        # Build detached DTOs: the private projection and raw report stay intact.
        pages={row['rowId']:index//50+1 for index,row in enumerate(rows)}
        rows=[{**row,'copyOfPage':pages[row['copyOfRowId']]} if row['rowId'] in copy_ids
              else row for row in rows]
    cells = [c for r in rows for c in r['cells']]
    left = sum(c['state'] in {'decide', 'conflict'} for c in cells)
    row_decisions = sum(r['rowState'] == 'needsDecision'
        and not any(c['state'] in {'decide', 'conflict'} for c in r['cells']) for r in rows)
    left += row_decisions
    total_decisions = sum(c['state'] in {'decide', 'conflict', 'done'} for c in cells)
    total_decisions += row_decisions
    if row_decisions:
        result = {**result, 'canCreate': False, 'reason': 'ROW_REVIEW_REQUIRED'}
    elif any(r['rowState']=='collecting' for r in rows):
        result = {**result, 'canCreate': False, 'reason': 'COLLECTION_RUNNING'}
    if not result.get('canCreate'):
        result = {k: v for k, v in result.items() if k != 'package'}  # It says that Google may be written.
    payload = {'projectId': report['projectId'], 'projectName': report.get('projectName') or report['projectId'],
        'columns': columns(report), 'decisionsLeft': left, 'decisionsTotal': total_decisions,
        'rows': rows, 'result': result}
    if report.get('selection'): payload['selection'] = report['selection']
    return payload


def render_table_projection(payload, *, page, filter, q, as_of):
    """Render detached page rows; blockers in the complete DTO stay intact."""
    from copy import deepcopy
    visible = [r for r in payload['rows'] if (filter != 'needsDecision' or r['rowState'] == 'needsDecision')
               and (filter != 'blocked' or 'blocker' in r)
               and q.casefold() in r['part'].casefold()]
    page_rows = deepcopy(visible[(page-1)*50:page*50])
    if filter != 'blocked':
        for row in page_rows:
            row.pop('blocker', None)
    result = {'projectId': payload['projectId'], 'projectName': payload['projectName'],
        'asOf': as_of, 'columns': deepcopy(payload['columns']),
        'decisionsLeft': payload['decisionsLeft'], 'decisionsTotal': payload['decisionsTotal'],
        'page': page, 'pageSize': 50, 'total': len(visible), 'rows': page_rows,
        'result': deepcopy(payload['result'])}
    if payload.get('selection'): result['selection'] = deepcopy(payload['selection'])
    return result


def table_page(report, *, page, filter, q, result, as_of=None):
    return render_table_projection(table_projection(report, result=result), page=page,
        filter=filter, q=q, as_of=as_of if as_of is not None else datetime.now(timezone.utc).isoformat())


def _agent_cell_details(report, row_id, targets, questions):
    """Display metadata only after joining the exact current cell target."""
    if report.get('currentAuthority') is False:
        return []
    approvals, reviews = [], []
    latest = report.get('latestDecisionIds', {})
    for key, target in targets:
        revision = target.get('revisionSha256', report['reviewRevision'])
        event = report.get('currentDecisions', {}).get(key, {})
        value = text(target.get('value'))
        if (event.get('action') == 'APPROVE' and event.get('actorKind') == 'AI_AGENT'
                and isinstance(event.get('actorId'), str) and event['actorId'].strip()
                and target.get('canApprove') and event.get('current') is True
                and event.get('state') == 'CURRENT' and event.get('runId') == report['runId']
                and event.get('targetKey') == key and event.get('revisionSha256') == revision
                and type(event.get('decisionId')) is int and event['decisionId'] > 0
                and latest.get(key) == event['decisionId']):
            approvals.append((value + ' — ' if value else '') + 'схвалено агентом · ' + event['actorId'])
        question = questions.get(key, {})
        hint = question.get('agentReview')
        if (question.get('rowId') == row_id and question.get('expectedRevision') == revision
                and question.get('expectedDecisionId') == latest.get(key)
                and isinstance(hint, dict) and hint.get('verdict') in ('HOLD', 'REVIEW')
                and isinstance(hint.get('reasonUk'), str) and hint['reasonUk'].strip()
                and isinstance(hint.get('actorId'), str) and hint['actorId'].strip()):
            verdict = 'Призупинено' if hint['verdict'] == 'HOLD' else 'Потрібна перевірка'
            reviews.append((value + ' — ' if value else '') + verdict + ' · ' + hint['actorId'] + '\n' + hint['reasonUk'])
    return ([['Погодження агента', '\n'.join(approvals)]] if approvals else []) + (
        [['Огляд агентом', '\n'.join(reviews)]] if reviews else [])


def _name_dependency_note(report, row, cell):
    """Explain a projected question. Keep decisions and eligibility in the review model."""
    if (cell['state'] != 'decide' or report.get('currentAuthority') is not True
            or report.get('automaticContextCurrent') is not True or report.get('sourceCurrent') is False):
        return None
    field = cell['field']
    automatic = row.get('automaticFields', {}).get(field, {})
    cause = automatic.get('status'), automatic.get('reason')
    if field == 'Unit of Measure' and cause == ('HOLD', 'SALE_UNIT_EVIDENCE_REJECTED'):
        subject = 'одиницю продажу'
    elif cause == ('REVIEW', 'PHYSICAL_INPUT_REJECTED'):
        subject = {'Weight': 'вагу', 'Length': 'довжину', 'Width': 'ширину', 'Height': 'висоту'}.get(field)
    else:
        return None

    from product_mvp.fields.automatic import vetoes
    if not subject or vetoes(report, row) != ({'Name'}, False):
        return None
    return ('Після рішення щодо назви (Name) потрібна повторна перевірка. '
            f'Звірте {subject} з джерелом для цього артикула.')


def cell_detail(report, row_id, field):
    row = next((r for r in report['rows'] if r['rowId'] == row_id), None)
    if row is None or field not in columns(report) or project_row(report, row)['rowState'] in {'notFound', 'leftEmpty', 'excludedCopy'}:
        raise HTTPException(404, {'code': 'CELL_NOT_FOUND'})
    cell = project_cell(report, row, field)
    targets = targets_for(report, row, field)
    candidates, actions = [], []
    policy = report.get('automaticFieldPolicies', {}).get(field, {})
    interactive = (cell['state'] != 'auto' and field not in row.get('optionalOmissions', {})
                   and not cell.get('optionalOmission') and not cell.get('valueNotConfirmed'))
    questions = {q['targetKey']: q for q in report.get('reviewQueue', {}).get('questions', [])}

    def action(kind, key, target, label, **extra):
        question = questions.get(key, {})
        return {'actionType': kind, 'label': label, 'expectedRevision': target.get('revisionSha256', report['reviewRevision']),
                'runId': report['runId'], 'targetKey': key,
                'expectedDecisionId': report.get('latestDecisionIds', {}).get(key),
                'expectedQueueEventId': question.get('queueEventId'), **extra}

    represented = {t.get('parentTargetKey') for _, t in targets if t.get('kind') in {'SOURCE_FACT', 'CORRECTION'}}
    active = [(k, t) for k, t in targets if k not in represented]
    if cell.get('optionalOmission') or cell.get('valueNotConfirmed'):
        active = []
    excluded_photos = []
    projected = project_row(report, row)
    if field in {'Image', 'Images'} and report.get('photoSelection', {}).get('excludedTargetKeys'):
        excluded = set(report['photoSelection']['excludedTargetKeys'])
        excluded_photos = [(k, t) for k, t in targets_for(report, row, field, include_excluded_photos=True)
                           if k in excluded and t.get('photoSelection', {}).get('state') == 'EXCLUDED']
    rejections = []
    for key, target in [*active, *excluded_photos]:
        fact = target.get('fact') or (row.get('fields', [])[target['position']]
                if target.get('kind') == 'FIELD' and target.get('position', -1) in range(len(row.get('fields', []))) else target)
        if target.get('kind') == 'ASSET': fact = target.get('value') or {}
        if target.get('kind') == 'CORRECTION':
            fact = next((source for source in target.get('sources', []) if isinstance(source, dict)), {})
        source = {'kind': 'pdf' if fact.get('mimeType') == 'application/pdf' or fact.get('page') or '.pdf' in str(fact.get('sourceUrl', '')).lower() else 'page',
                  'label': 'Збережене джерело', 'url': fact.get('sourceUrl', ''), 'excerpt': fact.get('excerpt', '')}
        if fact.get('page') is not None: source['page'] = fact['page']
        highlight = fact.get('highlight')
        if (isinstance(highlight, dict) and type(highlight.get('start')) is int
                and type(highlight.get('end')) is int and isinstance(source['excerpt'], str)
                and 0 <= highlight['start'] < highlight['end'] <= len(source['excerpt'])):
            source['highlight'] = {'start': highlight['start'], 'end': highlight['end']}
        if target.get('evidenceRef'): source['evidenceRef'] = target['evidenceRef']
        value = fact.get('filename') if target.get('kind') == 'ASSET' else target.get('value')
        candidate = {'candidateId': key, 'value': _specification_display(value) if field == 'Specification' else text(value), 'source': source}
        if target.get('kind') == 'ASSET' and fact.get('mimeType') == 'application/pdf':
            candidate['archivedDocument'] = {'runId': report['runId'], 'reviewRevision': report['reviewRevision']}
        photo = target.get('photoSelection') if target.get('canExcludePhoto') is True else None
        excluded_photo = photo is not None and photo['state'] == 'EXCLUDED'
        if photo:
            candidate['photo'] = {'state': photo['state'], 'canRestore': photo['canRestore'],
                                  'runId': report['runId'], 'reviewRevision': report['reviewRevision']}
            if not excluded_photo or photo['canRestore']:
                actions.append(action('RESTORE' if excluded_photo else 'EXCLUDE', key, target,
                                      'Повернути до вибору' if excluded_photo else 'Не включати у фінальну версію',
                                      candidateId=key, expectedRevision=photo['expectedRevision'],
                                      expectedQueueEventId=photo['queueEventId']))
        if fact.get('unit'): candidate['unit'] = fact['unit']
        proposal = target.get('kind') == 'CORRECTION'
        if proposal:
            original = target.get('oldValue')
            candidate['correction'] = {'originalValue': _specification_display(original) if field == 'Specification' else text(original)}
        decision = report.get('currentDecisions', {}).get(key, {})
        if (not excluded_photo and report.get('currentAuthority') is not False and decision.get('current') is True
                and decision.get('action') in {'APPROVE', 'REJECT'}):
            candidate['decision'] = decision['action']
        candidates.append(candidate)
        if interactive and not excluded_photo and target.get('canApprove'):
            actions.append(action('SELECT_CANDIDATE' if len(active) > 1 else 'APPROVE', key, target,
                                  'Перевірити й погодити виправлення' if proposal else
                                  'Обрати це значення' if len(active) > 1 else 'Погодити',
                                  candidateId=key))
        if interactive and proposal:
            actions.append(action('REJECT', key, target, 'Відхилити виправлення', candidateId=key))
        if (interactive and not excluded_photo and not proposal
                and (key == active[0][0] or not projected.get('blocker'))):
            rejections.append(action('REJECT', key, target, 'Відхилити', candidateId=key))
    correction_sources = []
    if interactive:
        correct = next(((k, t) for k, t in targets if t.get('canCorrect')), None)
        if correct:
            actions.append(action('MANUAL_VALUE', *correct, 'Запропонувати виправлення'))
            from product_mvp.operator.corrections import TEXT_FIELDS
            if (report.get('currentAuthority') is not False and field in TEXT_FIELDS
                    and correct[1].get('kind') == 'FIELD' and not correct[1].get('correctionBlockReason')):
                for evidence in report.get('correctionEvidenceOptions', {}).get(row_id, []):
                    excerpt = evidence.get('excerpt') or ''
                    locator = (excerpt if len(excerpt.strip()) >= 8 else evidence.get('method') or '')[:2000].strip()
                    if len(locator) >= 8:
                        correction_sources.append({'ref': evidence['ref'], 'locator': locator, 'source': {
                            'kind': 'pdf' if '.pdf' in (evidence.get('sourceUrl') or '').lower() else 'page',
                            'label': evidence.get('name') or 'Збережене джерело',
                            'url': evidence.get('sourceUrl') or '', 'excerpt': excerpt or locator,
                        }})
        actions.extend(rejections)
        open_question = next(((k, t) for k, t in active
                              if k in questions and questions[k].get('state') != 'DEFERRED'), None)
        if open_question:
            actions.append(action('DEFER', *open_question, 'Відкласти'))
        deferred_question = next(((k, t) for k, t in active
                                  if questions.get(k, {}).get('state') == 'DEFERRED'), None)
        if deferred_question:
            actions.append(action('RESUME', *deferred_question, 'Повернути питання'))
    row_level = projected['rowState'] == 'needsDecision' and not any(
        c['state'] in {'decide', 'conflict'} for c in projected['cells'])
    from product_mvp.operator.empty_source import reason_label, notice_label
    from product_mvp.operator.page_files import summary as page_summary
    from product_mvp.operator.photo_look import doubt as photo_doubt
    from product_mvp.operator.retained_document_coverage import DOCUMENT_FIELDS
    return {'cell': {**cell, 'rowId': row_id, 'part': row.get('partNumber', ''), 'sourceRow': row.get('sourceRow', 0)},
            **({'rowReason': projected['rowReason']} if 'rowReason' in projected else {}),
            **({'examination': projected['examination']} if 'examination' in projected else {}),
            **({'blocker': projected['blocker']} if 'blocker' in projected else {}),
            **({'documentCoverageStatus': projected['documentCoverageStatus']}
               if field in DOCUMENT_FIELDS and 'documentCoverageStatus' in projected else {}),
            **({'rowState': projected['rowState']} if row_level else {}),
            'note': ('Не підтверджено джерелом: ' + reason_label(cell['emptySourceReason']) + ' ' + ' '.join(notice_label(n) for n in cell.get('emptySourceNotices', []))) if cell.get('emptySourceReason') else _name_dependency_note(report, row, cell),
            'candidates': candidates, 'actions': [] if report.get('currentAuthority') is False else actions,
            **({'correctionSources': correction_sources} if correction_sources else {}),
            'details': [['Клас поля', policy.get('automation', '')], ['Версія', cell['revision']]] + [
                ['Додатковий збережений доказ', text(source.get('sourceUrl')) + '\n' + text(source.get('excerpt'))]
                for _, target in active if target.get('kind') == 'CORRECTION'
                for source in target.get('sources', [])[1:] if isinstance(source, dict)]
                + [['Що перевірити на фото', f"{target['value'].get('filename', '')}: {seen}"] for _, target in active
                   if target.get('kind') == 'ASSET' and (seen := photo_doubt((target.get('value') or {}).get('reviewReason')))]
                + ([['Файли сторінки', left]] if field in {'Image', 'Images', 'Datasheets'} and (left := page_summary(report, row_id, field)) else [])
                + _agent_cell_details(report, row_id, active, questions)}


def cell_payload(report, row_id, field):
    detail = cell_detail(report, row_id, field)
    if report.get('selection'):
        detail['selection'] = report['selection']
    return detail


def _legacy_collection_completion(connection, project_id):
    """Retain historical disabled/synthetic aggregate semantics separately."""
    return connection.execute("""SELECT count(rows.row_id),
                count(rows.row_id) FILTER (WHERE EXISTS (
                    SELECT 1 FROM m02_work_items work WHERE work.project_id=head.project_id
                    AND work.request_id=head.active_request_id AND work.request_version=head.active_request_version
                    AND work.row_id=rows.row_id) AND NOT EXISTS (
                    SELECT 1 FROM m02_work_items work WHERE work.project_id=head.project_id
                    AND work.request_id=head.active_request_id AND work.request_version=head.active_request_version
                    AND work.row_id=rows.row_id AND work.state NOT IN ('SUCCEEDED','FIXTURE_COMPLETED'))),
                count(rows.row_id)=0 OR EXISTS (
                    SELECT 1 FROM m02_collection_rows pending WHERE pending.project_id=head.project_id
                    AND pending.request_id=head.active_request_id AND pending.request_version=head.active_request_version
                    AND NOT EXISTS (SELECT 1 FROM m02_work_items work WHERE work.project_id=pending.project_id
                        AND work.request_id=pending.request_id AND work.request_version=pending.request_version
                        AND work.row_id=pending.row_id)) OR EXISTS (
                    SELECT 1 FROM m02_work_items work WHERE work.project_id=head.project_id
                    AND work.request_id=head.active_request_id AND work.request_version=head.active_request_version
                    AND work.state IN ('WAITING_DEPENDENCY','QUEUED','RUNNING','WAITING_RETRY','RECONCILIATION_REQUIRED'))
                FROM m02_collection_heads head LEFT JOIN m02_collection_rows rows
                ON rows.project_id=head.project_id AND rows.request_id=head.active_request_id
                AND rows.request_version=head.active_request_version
                WHERE head.project_id=%s AND head.active_request_id IS NOT NULL
                GROUP BY head.project_id,head.active_request_id,head.active_request_version""", (project_id,)).fetchone()


def _retained_collection_complete(connection, settings, project_id, request, *, _plan_scope=None,
                                  _catalogue_read=False):
    from product_mvp.collection.retained_successor_metadata import BridgePackageRead, current_metadata
    from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection

    # Only catalogue routes share this package within their read-only RR transaction.
    package = BridgePackageRead() if _catalogue_read else None
    options = {'bridge_package': package} if package is not None else {}
    selection = resolve_current_bridge_selection(connection, project_id, settings=settings, **options)
    member = selection['selected']
    multiple = member is None and selection.get('reason') == 'BRIDGE_PART_SELECTION_REQUIRED'
    members = selection['catalogue']['parts'] if multiple else (member,)
    if not members or any(not item or item['status'] not in {'SUCCEEDED', 'WAITING_FOR_APPROVAL'} for item in members):
        return False
    # Completion is for the whole request. current_metadata checks every
    # predecessor/successor pair before this anchor can represent the cohort.
    member = members[0]
    # A legacy JSON revision can be text. Only reuse a canonical SQL-bound package.
    if package is not None and (package.binding is None or type(package.body.get('revision')) is not int):
        options.clear()
    if _plan_scope is not None:
        options['material_inputs'] = True
    inputs = current_metadata(connection, project_id, request, member['adapterRunId'], member['frozenBridge'],
                              **options)
    if not inputs:
        return False
    expected = {(row['rowId'], 'SUCCEEDED') for row in request['rows']}
    if not expected or len(expected) != len(request['rows']):
        return False
    ids = [part['adapterRunId'] for part in members]
    selector = '=ANY(%s)' if multiple else '=%s'
    actual = connection.execute(f"""/* COLLECTION_COMPLETION_RETAINED_ROWS */
        SELECT p.input_snapshot->'m01'->>'rowId', rr.status
        FROM adapter_row_runs rr JOIN product_rows p ON p.id=rr.product_row_id
        WHERE rr.adapter_run_id{selector} AND p.project_id=%s
    """, (ids if multiple else ids[0], project_id)).fetchall()
    complete = len(actual) == len(expected) and set(actual) == expected
    if complete and not multiple and _plan_scope is not None:
        _plan_scope.capture_retained(connection, project_id, request, selection, inputs)
    return complete


def _read_collection_completion(connection, project_id, *, _plan_scope=None, settings_provider=None,
                                _retained_scope=None, include_error_count=False):
    """Bounded metadata SELECTs in the caller's existing read-only snapshot.

    None means no active head. Corrupt/missing active metadata always blocks;
    SQL failures propagate to the route's existing unavailable response.
    """
    from product_mvp.collection.contracts import digest
    from product_mvp.collection.completion import classify_work_completion
    from product_mvp.collection.retained_successor_metadata import MODE as RETAINED_PROCESSING_MODE
    from uuid import UUID

    if _plan_scope is not None:
        _plan_scope.reset()
    head=connection.execute("""/* COLLECTION_COMPLETION_HEAD */
        SELECT h.active_request_id,h.active_request_version,r.body,r.fingerprint
        FROM m02_collection_heads h LEFT JOIN m02_collection_requests r
          ON r.project_id=h.project_id AND r.request_id=h.active_request_id
         AND r.request_version=h.active_request_version
        WHERE h.project_id=%s AND h.active_request_id IS NOT NULL""", (project_id,)).fetchone()
    if head is None:
        return None
    total=0
    try:
        request_id,version,request,fingerprint=head
        # psycopg returns PostgreSQL uuid columns as UUID, while JSON retains
        # canonical text. Normalize only this typed boundary, never arbitrary IDs.
        if isinstance(request_id,UUID):
            request_id=str(request_id)
        elif type(request_id) is not str or str(UUID(request_id)) != request_id:
            return (0,0,True)
        if (not isinstance(request,dict) or not isinstance(request_id,str) or not request_id
                or type(version) is not int or version < 1
                or request.get('projectId') != project_id or request.get('requestId') != request_id
                or type(request.get('requestVersion')) is not int or request['requestVersion'] != version
                or request.get('fingerprint') != fingerprint
                or digest({key:value for key,value in request.items() if key != 'fingerprint'}) != fingerprint):
            return (0,0,True)
        rows=request.get('rows')
        if not isinstance(rows,list):
            return (0,0,True)
        total=len(rows)
        mode=request.get('executionMode')
        if mode in {'DISABLED','SYNTHETIC_TEST_ONLY'}:
            historical=_legacy_collection_completion(connection,project_id)
            return historical if historical is not None else (total,0,True)
        if mode == RETAINED_PROCESSING_MODE:
            complete = settings_provider is not None and _retained_collection_complete(
                connection, settings_provider(), project_id, request, _plan_scope=_plan_scope or _retained_scope,
                _catalogue_read=_retained_scope is not None and _plan_scope is None)
            return total, total if complete else 0, not complete
        if mode not in {'HTTP_HTML_V1','HTTP_DOCUMENT_V2'}:
            return (total,0,True)
        params=(project_id,request_id,version)
        stored_rows=connection.execute("""/* COLLECTION_COMPLETION_ROWS */
            SELECT row_id,ordinal,body,body_sha256 FROM m02_collection_rows
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY ordinal""",params).fetchall()
        if len(stored_rows) != total:
            return (total,0,True)
        for ordinal,(row_id,stored_ordinal,body,sha) in enumerate(stored_rows):
            if (not isinstance(rows[ordinal],dict) or type(stored_ordinal) is not int or stored_ordinal != ordinal
                    or body != rows[ordinal] or row_id != body.get('rowId')
                    or body.get('ordinal') != ordinal or type(body.get('ordinal')) is not int or digest(body) != sha):
                return (total,0,True)
        latest=connection.execute("""/* COLLECTION_COMPLETION_PLAN */
            SELECT plan_revision,body,body_sha256 FROM m02_plan_versions
            WHERE project_id=%s AND request_id=%s AND request_version=%s
            ORDER BY plan_revision DESC LIMIT 1""",params).fetchone()
        def valid_plan(revision,body,sha):
            return (type(revision) is int and revision >= 1 and isinstance(body,dict)
                and type(body.get('planRevision')) is int and body['planRevision'] == revision
                and body.get('requestFingerprint') == fingerprint and digest(body) == sha
                and body.get('compatibilityDigest') == digest({k:v for k,v in body.items() if k != 'compatibilityDigest'})
                and isinstance(body.get('rowIds'),list) and len(body['rowIds']) == total
                and set(body['rowIds']) == {r['rowId'] for r in rows})
        if latest is None or not valid_plan(*latest):
            return (total,0,True)
        revision,plan,_=latest
        records=connection.execute("""/* COLLECTION_COMPLETION_WORK */
            SELECT w.work_id,w.row_id,w.body,w.state,w.reason,
                w.attempt_count,w.assignment_generation,w.plan_revision
            FROM m02_work_items w
            WHERE w.project_id=%s AND w.request_id=%s AND w.request_version=%s ORDER BY w.work_id""",params).fetchall()
        # Fetch each referenced immutable plan once, in this same snapshot. Work
        # rows carry only their revision rather than repeating the full plan body.
        plan_records=connection.execute("""/* COLLECTION_COMPLETION_DISTINCT_PLANS */
            SELECT p.plan_revision,p.body,p.body_sha256
            FROM m02_plan_versions p JOIN (
                SELECT DISTINCT project_id,request_id,request_version,plan_revision
                FROM m02_work_items
                WHERE project_id=%s AND request_id=%s AND request_version=%s
            ) AS used USING (project_id,request_id,request_version,plan_revision)
            WHERE p.plan_revision<>%s
            ORDER BY p.plan_revision""",(*params,revision)).fetchall()
        plan_by_revision={rev:(origin,origin_sha) for rev,origin,origin_sha in plan_records}
        if revision in plan_by_revision or len(plan_by_revision) != len(plan_records):
            return (total,0,True)
        # This exact (project,request,version,revision) PK is append-only
        # (020_m02_collection_admission.sql). Both callers use REPEATABLE READ,
        # READ ONLY, so reuse the latest body already validated in this snapshot.
        plan_by_revision[revision]=(plan,latest[2])
        work=[];origins={}
        for work_id,row_id,body,state,reason,attempt,generation,origin_revision in records:
            if (type(origin_revision) is not int or origin_revision > revision
                    or not isinstance(body,dict) or body.get('workId') != work_id or body.get('rowId') != row_id):
                return (total,0,True)
            if origin_revision not in origins:
                origin,origin_sha=plan_by_revision.get(origin_revision,(None,None))
                valid=origin_revision == revision or valid_plan(origin_revision,origin,origin_sha)
                if not valid or not isinstance(origin.get('work'),list):
                    return (total,0,True)
                definitions={item['workId']:item for item in origin['work']}
                if len(definitions) != len(origin['work']):
                    return (total,0,True)
                origins[origin_revision]=definitions
            if origins[origin_revision].get(work_id) != body:
                return (total,0,True)
            work.append({'workId':work_id,'rowId':row_id,'body':body,'state':state,'reason':reason,
                'attemptCount':attempt,'assignmentGeneration':generation,'planRevision':origin_revision})
        binding_rows=connection.execute("""/* COLLECTION_COMPLETION_BINDINGS */
            SELECT work_id,row_id FROM m02_http_work_bindings
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id,row_id""",params).fetchall()
        completion=classify_work_completion(request,plan,work,
            [{'workId':work_id,'rowId':row_id} for work_id,row_id in binding_rows])
        if _plan_scope is not None and completion.valid and completion.complete:
            _plan_scope.capture(connection,params,plan_by_revision,{row[7] for row in records})
        progress = (total, len(completion.settled_row_ids), not completion.valid or not completion.complete)
        return (*progress, len(completion.failed_row_ids)) if include_error_count else progress
    except (KeyError,TypeError,ValueError,OverflowError,RecursionError):
        return (total,0,True)


def _read_stale_resolved_rows(connection, store, report):
    """Discharge stale row hints only with the current FINAL in this snapshot."""
    candidates = [row for row in report['rows']
        if row.get('rowLeaveEmpty', {}).get('stalePending') is True
        and row.get('rowNotFound', {}).get('valid') is not True]
    final_id = report.get('_readCurrentHead')
    if not candidates or final_id is None:
        return []
    from product_mvp.operator.review import decorate
    from product_mvp.operator.final_values import current_final_version
    from product_mvp.operator.row_leave_empty import current_value_transition
    try:
        final = decorate(store._envelope(connection, final_id), store._events(connection, final_id))
        final['_currentFinalHeadVerified'] = (
            current_final_version(connection, report['projectId'], report['adapterRunId']) == final_id)
        return [row['rowId'] for row in candidates if current_value_transition(report, row, final)]
    except Exception:
        # An unavailable FINAL cannot discharge a stale row, as with a failed
        # export check. Keep the existing pending row and closed navigation.
        return []


def _check_reader(request: Request) -> None:
    # Only synchronous GET handlers call this, between complete read stages.
    if from_thread.run(request.is_disconnected):
        raise HTTPException(499, {'code': 'CLIENT_DISCONNECTED'})


def _create_operator_report_reader(settings_provider, store_provider):
    from contextlib import nullcontext

    def read(project_id,runtime_run_id=None, *, readiness='export', _plan_scope=None, _connection=None,
             _projection_build=True, _check_reader=None):
        store = store_provider()
        with (nullcontext(_connection) if _connection is not None else store.connect()) as connection:
            if _connection is None:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            project = connection.execute('''SELECT name,
                EXISTS(SELECT 1 FROM m01_workflow_heads WHERE project_id=projects.id)
                OR EXISTS(SELECT 1 FROM m01_prepared_tasks WHERE project_id=projects.id)
                OR EXISTS(SELECT 1 FROM m01_intake_snapshots WHERE project_id=projects.id)
                FROM projects WHERE id=%s''', (project_id,)).fetchone()
            if project is None: raise HTTPException(404, {'code': 'PROJECT_NOT_FOUND'})
            # Current collection work precedes any older adapter report. Do not use
            # collection.read_project here: that command-oriented store takes locks.
            collection = _read_collection_completion(connection, project_id,_plan_scope=_plan_scope,
                                                     settings_provider=settings_provider)
            if collection is not None and collection[2]:
                raise HTTPException(409, {'code': 'PROJECT_NOT_READY', 'progress': {
                    'collected': collection[1], 'total': collection[0]}})
            if project[1]:
                from product_mvp.runtime.bridge_part_scope import require_member,BridgePartError
                settings = settings_provider()
                retained = (_plan_scope.retained_for(connection, settings, project_id, runtime_run_id=runtime_run_id)
                            if _plan_scope is not None else None)
                try:
                    current = (retained[0]['selected'] if retained is not None else
                               require_member(connection, settings, project_id, runtime_run_id=runtime_run_id))
                except BridgePartError as error:
                    if str(error)!='BRIDGE_PENDING':raise HTTPException(409,{'code':str(error)}) from None
                    raise HTTPException(409, {'code':'PROJECT_NOT_READY','progress':{
                        'collected':collection[1] if collection else 0,'total':collection[0] if collection else 0,
                        'bridgeState':'PENDING'}}) from None
                latest = (current['adapterRunId'],current['status'],current['rowCount'],current['completedRowCount'])
            else:
                latest = connection.execute("""SELECT run.id,run.status,count(rr.id),
                    count(rr.id) FILTER (WHERE rr.status IN ('SUCCEEDED','FAILED'))
                    FROM adapter_runs run LEFT JOIN adapter_row_runs rr ON rr.adapter_run_id=run.id
                    WHERE run.project_id=%s GROUP BY run.id,run.status ORDER BY run.id DESC LIMIT 1""",
                    (project_id,)).fetchone()
            if latest is not None and latest[1] not in {'QUEUED', 'PENDING', 'RUNNING'}:
                if _check_reader is not None:
                    _check_reader()
                report = dict(store._read_run(connection, f'{project_id}-runtime-{latest[0]}',_plan_scope=_plan_scope))
                if report.get('projectId') != project_id: raise HTTPException(404, {'code': 'PROJECT_NOT_FOUND'})
                if report.get('currentAuthority') is False:
                    raise HTTPException(409,{'code':report.get('currentAuthorityReason','AUTHORITY_NOT_CURRENT')})
                report['projectName'] = project[0]
                if project[1]:
                    from product_mvp.operator.final_values import current_final_version
                    from product_mvp.operator.source_review import binding
                    report['selection']=current['selection']
                    report['_readCurrentHead']=current_final_version(connection,project_id,current['adapterRunId'])
                    report['_readSourceBinding']=binding(report)
                    from product_mvp.web.operator.excluded_copies import read_excluded_copy_rows
                    # Display-only rows are attached after the original source binding.
                    # They never enter report['rows'], source targets or final/export.
                    report['_excludedCopyRows']=read_excluded_copy_rows(connection,project_id,current)
                    if readiness == 'none':
                        report['_leftEmptyStaleResolvedRowIds'] = _read_stale_resolved_rows(connection, store, report)
                return report
        if _connection is not None and _projection_build:
            raise HTTPException(409, {'code': 'PROJECT_NOT_READY'})
        if latest is not None:
            summary = {'runId': f'{project_id}-runtime-{latest[0]}'}
            if latest[1] in {'QUEUED', 'PENDING', 'RUNNING'}:
                raise HTTPException(409, {'code': 'PROJECT_NOT_READY', 'progress': {
                    'collected': latest[3], 'total': latest[2]}})
        else:
            summaries = [s for s in store.list_runs() if s.get('projectId') == project_id and '-release-' not in s.get('runId', '')]
            if not summaries:
                raise HTTPException(409, {'code': 'PROJECT_NOT_READY', 'progress': {'collected': 0, 'total': 0}})
            summary = max(summaries, key=lambda s: (s.get('createdAt') or '', s['runId']))
        report = dict(store.read_run(summary['runId']))
        if report.get('projectId') != project_id: raise HTTPException(404, {'code': 'PROJECT_NOT_FOUND'})
        report['projectName'] = project[0]
        return report

    def guarded(project_id, runtime_run_id=None, *, readiness='export', table_only=False, connection=None,
                projection_build=True, check_reader=None):
        from product_mvp.operator.postgres import omit_media_proposals
        from product_mvp.operator.collection_plan_reads import CompletionPlanReadScope
        try:
            media_scope = omit_media_proposals() if table_only else nullcontext()
            with media_scope, CompletionPlanReadScope() as plan_scope:
                return read(project_id,runtime_run_id,readiness=readiness,_plan_scope=plan_scope,
                    _connection=connection,_projection_build=projection_build,_check_reader=check_reader)
        except HTTPException as error:
            error.headers={**(error.headers or {}),'Cache-Control':'no-store'}
            raise
        except Exception: raise HTTPException(503, {'code': 'READ_MODEL_UNAVAILABLE'}) from None

    return guarded


def create_table_projection_stock_reader(settings_provider, store_provider):
    """Build through the normal data guards in the background worker's RR."""
    guarded = _create_operator_report_reader(settings_provider, store_provider)

    def build(connection, scope):
        return guarded(scope.project_id, scope.requested_runtime_id, readiness='none',
                       table_only=True, connection=connection)

    return build


def read_bridge_parts(connection, settings, store, project_id, *, plan_scope, check_reader, _loaded=None):
    """Full readiness on the caller's snapshot; the background Result build uses the same code."""
    project=connection.execute("SELECT EXISTS(SELECT 1 FROM projects WHERE id=%s), "
        "EXISTS(SELECT 1 FROM m01_workflow_heads WHERE project_id=%s) "
        "OR EXISTS(SELECT 1 FROM m01_prepared_tasks WHERE project_id=%s) "
        "OR EXISTS(SELECT 1 FROM m01_intake_snapshots WHERE project_id=%s)",
        (project_id,project_id,project_id,project_id)).fetchone()
    if not any(project):raise HTTPException(404,{'code':'PROJECT_NOT_FOUND'})
    if not project[1]:raise HTTPException(409,{'code':'M01_PROJECT_REQUIRED'})
    completion=_read_collection_completion(connection,project_id,settings_provider=lambda: settings,
                                           _retained_scope=plan_scope,include_error_count=True)
    error_count = completion[3] if completion and len(completion) == 4 else 0
    errors = {'finishedWithError': error_count} if error_count else {}
    if completion is None or completion[2]:
        raise HTTPException(409,{'code':'PROJECT_NOT_READY','progress':{
            'collected':completion[1] if completion else 0,'total':completion[0] if completion else 0,**errors}})
    from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection
    retained = plan_scope.retained_for(connection, settings, project_id)
    selected = (retained[0] if retained is not None else
                resolve_current_bridge_selection(connection, project_id, settings=settings))
    catalogue=selected['catalogue']
    if catalogue is None:
        if selected['reason']=='BRIDGE_PENDING':
            raise HTTPException(409,{'code':'PROJECT_NOT_READY','progress':{'collected':completion[1],'total':completion[0],'bridgeState':'PENDING',**errors}})
        raise HTTPException(409,{'code':selected['reason'] or 'BRIDGE_PART_CATALOGUE_INVALID'})
    from product_mvp.web.operator.bridge_parts import project_catalogue
    view = project_catalogue(connection,settings,store,project_id,catalogue,
                             check_reader=check_reader,plan_scope=plan_scope,_loaded=_loaded)
    return {**view, **errors}


def export_result(report, settings, load_plan, recheck=None):
    """May a package be created from this report? Marks the stale rows its FINAL resolved."""
    from product_mvp.export.local import package_entries, CsvCellBlocked, ExportBlocked
    try:
        target_run = report['runId']
        from product_mvp.operator.final_values import is_m01_report, current_final_version
        if is_m01_report(report):
            target_run = report['_readCurrentHead']
            if target_run is None:
                raise ExportBlocked('FINAL_VERSION_REQUIRED')
        plan = load_plan(target_run)
        report['_leftEmptyStaleResolvedRowIds'] = plan.get('staleResolvedRowIds', [])
        csv_only = None
        if plan.get('status') == 'ELIGIBLE':
            try:
                package_entries(plan, settings.storage_root)
            except CsvCellBlocked as error:  # The ZIP stays closed; Google receives typed text, never a formula.
                csv_only = {'reason': str(error), 'cells': list(error.cells)}
        result = {'canCreate': plan.get('status') == 'ELIGIBLE', 'reason': None if plan.get('status') == 'ELIGIBLE' else 'FINAL_REVIEW_REQUIRED'}
        if csv_only:
            result['package'] = csv_only
        if plan.get('information'):
            result['information'] = plan['information']
        if is_m01_report(report) and recheck is not None:
            rechecked = recheck()
            if (rechecked.get('selection')!=report['selection'] or rechecked.get('_readCurrentHead')!=target_run
                    or rechecked.get('_readSourceBinding')!=report.get('_readSourceBinding')):
                result={'canCreate':False,'reason':'SOURCE_REVIEW_CHANGED'}

    except ExportBlocked as error:
        result = {'canCreate': False, 'reason': str(error)}
    except Exception:
        result = {'canCreate': False, 'reason': 'EXPORT_CHECK_UNAVAILABLE'}
    return result


def create_operator_read_models_router(settings_provider, store_provider, *, security,
                                       table_projection=None):
    router = APIRouter()
    guarded = _create_operator_report_reader(settings_provider, store_provider)

    @router.get('/v1/operator/projects/{project_id}/bridge-selection', dependencies=[Depends(security.require_csrf_read)])
    def bridge_selection(project_id: str, response: Response, runtimeRunId: str | None = Query(None)):
        response.headers['Cache-Control'] = 'no-store'
        from product_mvp.operator.collection_plan_reads import CompletionPlanReadScope
        from product_mvp.runtime.bridge_part_scope import BridgePartError
        from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection
        from product_mvp.web.operator.bridge_parts import selection_for

        settings = settings_provider()
        try:
            with store_provider().connect() as connection, CompletionPlanReadScope() as plan_scope:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                exists, prepared = connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM projects WHERE id=%s), "
                    "EXISTS(SELECT 1 FROM m01_workflow_heads WHERE project_id=%s) "
                    "OR EXISTS(SELECT 1 FROM m01_prepared_tasks WHERE project_id=%s) "
                    "OR EXISTS(SELECT 1 FROM m01_intake_snapshots WHERE project_id=%s)",
                    (project_id, project_id, project_id, project_id)).fetchone()
                if not (exists or prepared):
                    raise HTTPException(404, {'code': 'PROJECT_NOT_FOUND'})
                if not prepared:
                    raise HTTPException(409, {'code': 'M01_PROJECT_REQUIRED'})
                completion = _read_collection_completion(connection, project_id, settings_provider=settings_provider,
                                                         _retained_scope=plan_scope)
                if completion is None or completion[2]:
                    raise HTTPException(409, {'code': 'PROJECT_NOT_READY', 'progress': {
                        'collected': completion[1] if completion else 0, 'total': completion[0] if completion else 0}})
                retained = plan_scope.retained_for(connection, settings, project_id)
                current = (retained[0] if retained is not None else
                           resolve_current_bridge_selection(connection, project_id, settings=settings))
                catalogue = current['catalogue']
                if catalogue is None:
                    if current['reason'] == 'BRIDGE_PENDING':
                        raise HTTPException(409, {'code': 'PROJECT_NOT_READY', 'progress': {
                            'collected': completion[1], 'total': completion[0], 'bridgeState': 'PENDING'}})
                    raise HTTPException(409, {'code': current['reason'] or 'BRIDGE_PART_CATALOGUE_INVALID'})
                parts = [selection_for(project_id, catalogue, part) for part in catalogue['parts']]
                if runtimeRunId is not None and not any(part['runtimeRunId'] == runtimeRunId for part in parts):
                    raise HTTPException(409, {'code': 'BRIDGE_PART_NOT_CURRENT'})
                return {'projectId': project_id, 'parts': parts}
        except HTTPException as error:
            error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
            raise
        except BridgePartError as error:
            raise HTTPException(409, {'code': str(error)}, headers={'Cache-Control': 'no-store'}) from None
        except Exception:
            raise HTTPException(503, {'code': 'BRIDGE_PART_CATALOGUE_UNAVAILABLE'},
                                headers={'Cache-Control': 'no-store'}) from None

    @router.get('/v1/operator/projects/{project_id}/bridge-parts', dependencies=[Depends(security.require_csrf_read)])
    def bridge_parts(project_id: str, response: Response, request: Request):
        response.headers['Cache-Control']='no-store'
        from product_mvp.operator.collection_plan_reads import CompletionPlanReadScope
        settings=settings_provider()
        if table_projection is not None:
            from product_mvp.operator.table_projection_contract import ResultSelector
            hit = table_projection.answer(settings, project_id, None, ResultSelector('parts'),
                                          check=lambda: _check_reader(request))
            if hit is not None:
                return hit
        store=store_provider()
        try:
            with store.connect() as connection, CompletionPlanReadScope() as plan_scope:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                return read_bridge_parts(connection, settings, store, project_id, plan_scope=plan_scope,
                                         check_reader=lambda: _check_reader(request))
        except HTTPException as error:
            error.headers={**(error.headers or {}),'Cache-Control':'no-store'}
            raise
        except Exception as error:
            from product_mvp.runtime.bridge_part_scope import BridgePartError
            if isinstance(error,BridgePartError):raise HTTPException(409,{'code':str(error)},headers={'Cache-Control':'no-store'}) from None
            raise HTTPException(503,{'code':'BRIDGE_PART_CATALOGUE_UNAVAILABLE'},headers={'Cache-Control':'no-store'}) from None

    @router.get('/v1/operator/projects/{project_id}/table', dependencies=[Depends(security.require_csrf_read)])
    def table(project_id: str, response: Response, page: int = Query(1, ge=1),
              filter: str = Query('all', pattern='^(all|needsDecision|blocked)$'), q: str = Query('', max_length=200),
              runtimeRunId: str | None = Query(None),
              readiness: str = Query('export', pattern='^(none|export)$'), request: Request = None):
        response.headers['Cache-Control'] = 'no-store'
        if readiness == 'none':
            def stock(connection=None):
                options = {'connection': connection, 'projection_build': False} if connection is not None else {}
                report = guarded(project_id, runtimeRunId, readiness='none', table_only=True, **options)
                # Navigation hints never stand in for Result/export authority.
                return table_page(report, page=page, filter=filter, q=q.strip(),
                    result={'canCreate': False, 'reason': 'READINESS_NOT_REQUESTED'})

            if table_projection is not None:
                from product_mvp.operator.table_projection_contract import ProjectionScope, TableSelector

                scope = ProjectionScope(project_id, runtimeRunId)
                stock_started = False
                try:
                    if getattr(settings_provider(), 'p1_table_projection_enabled', False) is True:
                        for capture, again in table_projection.captures(scope, check=lambda: _check_reader(request)):
                            with table_projection.connect() as connection:
                                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                                hit = table_projection.read(connection, capture, scope,
                                    TableSelector(page, filter, q.strip()),
                                    as_of=datetime.now(timezone.utc).isoformat())
                                if hit is not None:
                                    return hit
                                if again:
                                    continue
                                stock_started = True
                                return stock(connection)
                except HTTPException:
                    raise
                except Exception:
                    if stock_started:
                        raise
            return stock()
        if table_projection is not None:
            from product_mvp.operator.table_projection_contract import ResultSelector, TableSelector
            hit = table_projection.answer(settings_provider(), project_id, runtimeRunId,
                ResultSelector('table', TableSelector(page, filter, q.strip())),
                check=lambda: _check_reader(request))
            if hit is not None:
                return hit
        report = guarded(project_id, runtimeRunId, readiness=readiness, table_only=True)
        from product_mvp.export.local import load_state
        result = export_result(report, settings_provider(),
            lambda target_run: load_state(settings_provider(), target_run, _reuse_base=True),
            lambda: guarded(project_id, report['selection']['runtimeRunId'], table_only=True))
        if report.get('currentAuthority') is False:result={'canCreate':False,'reason':report.get('currentAuthorityReason','BRIDGE_PART_NOT_CURRENT')}
        payload=table_page(report, page=page, filter=filter, q=q.strip(), result=result)
        if report.get('selection'):payload['selection']=report['selection']
        return payload

    @router.get('/v1/operator/projects/{project_id}/cells/{row_id}/{field}', dependencies=[Depends(security.require_csrf_read)])
    def cell(project_id: str, row_id: str, field: str, response: Response, request: Request,
             expectedRevision: str | None = Query(None, max_length=100), runtimeRunId: str | None = Query(None)):
        response.headers['Cache-Control'] = 'no-store'

        def stock(connection=None):
            options = {'connection': connection, 'projection_build': False} if connection is not None else {}
            report = guarded(project_id, runtimeRunId, table_only=True,
                             check_reader=lambda: _check_reader(request), **options)
            return cell_payload(report, row_id, field)

        detail = None
        stock_started = False
        if table_projection is not None:
            from product_mvp.operator.table_projection_contract import CellSelector, ProjectionScope

            scope = ProjectionScope(project_id, runtimeRunId)
            try:
                if getattr(settings_provider(), 'p1_table_projection_enabled', False) is True:
                    for capture, again in table_projection.captures(scope, check=lambda: _check_reader(request)):
                        with table_projection.connect() as connection:
                            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                            detail = table_projection.read(connection, capture, scope,
                                CellSelector(row_id, field), as_of=None)
                            if detail is None and again:
                                continue
                            if detail is None:
                                stock_started = True
                                detail = stock(connection)
                            break
            except HTTPException:
                raise
            except Exception:
                if stock_started:
                    raise
                detail = None
        if detail is None:
            detail = stock()
        elif not stock_started:
            _check_reader(request)
        if expectedRevision is not None and expectedRevision != detail['cell']['revision']:
            raise HTTPException(409, {'code': 'REVISION_CHANGED', 'cell': detail})
        return detail

    return router
