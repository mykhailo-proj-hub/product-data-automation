"""Pure durable M01 workflow transitions; no transport, executor or approvals."""
from __future__ import annotations

import collections
import contextlib
import contextvars
import copy
import functools
import json
import threading
from dataclasses import replace
from typing import Any

from . import context_card as context
from . import marks
from .cells import CellSnapshot, classify_cell, read_part
from .duplicates import RULES_VERSION, IntakeRow, find_duplicate_groups
from .selection import SelectionState, remember_immutable, resolve_full_matches, reuse_selection
from .snapshot import _sha as digest


def snapshot_content_hash(snapshot):
    # Same canonical observation projection as raw store 017, kept transport-free.
    content = {key: value for key, value in snapshot.items() if key != 'capturedAt'}
    if isinstance(content.get('coherence'), dict):
        content['coherence'] = {key: value for key, value in content['coherence'].items() if key != 'attempts'}
    return digest(content)

SERIALIZATION = 'M01_WORKFLOW_V1'
# IN-Q09: duplicate marks live only in the cabinet; nothing is written to the
# source Google sheet, so handoff never waits for Comment receipts.
GOOGLE_COMMENT_MARKS = False
POLICY_FORMAT = 'M01_POSITIONAL_COLUMN_POLICY_V1'
RULE_MANIFEST = {'format': 'M01_RULE_REGISTRY_V1', 'comparisonVersion': RULES_VERSION,
                 'contextFormat': 'M01_CONTEXT_CARD_V1', 'policyFormat': POLICY_FORMAT,
                 'required': sorted(context.REQUIRED), 'optional': sorted(context.OPTIONAL),
                 'protected': sorted(context.PROTECTED), 'fields': sorted(context.FIELDS),
                 'workflowPolicy': 'm01-workflow-1'}
RULES_HASH = digest(RULE_MANIFEST)
EXPECTED_KEYS = frozenset({'workflowRevision', 'snapshotId', 'snapshotDigest', 'draftVersion',
    'appliedContextVersion', 'selectionVersion', 'selectionDigest', 'rulesHash', 'policyHash',
    'activeTaskId', 'producerGeneration', 'restoreGeneration', 'markRevision'})


class WorkflowError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422, **details: Any):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details

    def payload(self):
        return {'code': self.code, 'message': str(self), **self.details}


def fail(code, message, status=422, **details):
    raise WorkflowError(code, message, status, **details)


def policy_hash(draft):
    return digest({'format': POLICY_FORMAT, 'bindings': draft['columns'],
                   'boxQtyPermission': draft['fields']['boxQtyPermission']['value']})


def build_draft(project_id, snapshot, previous=None, changes=None, request_id=None):
    """Always scan the complete raw input when mappings/input change."""
    explicit = {}
    if previous:
        # Only manual decisions survive recheck. Snapshot-derived identity must
        # be observed anew, so changed manufacturer cells produce questions.
        explicit = {key: context.ContextValue.from_payload(previous['fields'][key])
                    for key in previous['manualFields']}
    explicit.update({key: context.provided_value(value, 'operator:' + request_id)
                     for key, value in (changes or {}).items()})
    result = context.build_manual_context_draft(project_id=project_id,
        input_basis=snapshot_content_hash(snapshot), rules_hash=RULES_HASH,
        columns=snapshot['columns'], rows=snapshot['rows'], explicit_context=explicit)
    if previous:
        result = replace(result, manual_fields=tuple(set(previous['manualFields']) | set(changes or {})),
            history=(*context.ContextCardDraft.from_payload(previous).history,
                     {'draftVersion': previous['draftVersion'], 'rebuildBasis': result.input_basis,
                      'changes': {key: {'before': previous['fields'][key],
                                       'after': result.fields[key].to_payload()}
                                  for key in (changes or {})}}), revision=previous['revision'] + 1)
    elif changes:
        result = replace(result, manual_fields=tuple(changes))
    return result


# One store request rebuilt the same projection up to six times (11 s each on a
# real 1 506 x 100 sheet). Within a request scope, equal inputs share one result.
_PROJECTIONS = contextvars.ContextVar('m01_projections', default=None)


@contextlib.contextmanager
def projection_scope():
    if _PROJECTIONS.get() is not None:
        yield
        return
    token = _PROJECTIONS.set({})
    try:
        yield
    finally:
        _PROJECTIONS.reset(token)


# Across requests, only immutable values derived from a stored snapshot whose
# content hash was verified on load are shared: the parsed snapshot and its
# projections. Callers only read them. Bounded: one P029-sized projection is
# ~160 MB of Python objects.
SHARED_ENTRIES = 4
_SHARED = collections.OrderedDict()
_SHARED_LOCK = threading.Lock()
_VERIFIED_DIGESTS = {}


def shared(key, factory):
    with _SHARED_LOCK:
        if key in _SHARED:
            _SHARED.move_to_end(key)
            return _SHARED[key]
    value = factory()
    with _SHARED_LOCK:
        value = _SHARED.setdefault(key, value)
        _SHARED.move_to_end(key)
        if isinstance(value, VerifiedSnapshot):
            _VERIFIED_DIGESTS[id(value.snapshot)] = (value.snapshot, value.digest)
        while len(_SHARED) > SHARED_ENTRIES:
            _, evicted = _SHARED.popitem(last=False)
            if isinstance(evicted, VerifiedSnapshot):
                _VERIFIED_DIGESTS.pop(id(evicted.snapshot), None)
    return value


class VerifiedSnapshot:
    """A stored snapshot whose content hash matched its saved digest on load."""
    __slots__ = ('snapshot', 'digest')

    def __init__(self, snapshot, digest_value):
        self.snapshot, self.digest = snapshot, digest_value


def verified_digest(snapshot):
    # The registry holds the object itself, so an id is never matched to a
    # different, later object.
    entry = _VERIFIED_DIGESTS.get(id(snapshot))
    return entry[1] if entry is not None and entry[0] is snapshot else None


def scoped(key, factory):
    """Reuse one verified immutable value per request scope (e.g. a snapshot load)."""
    cache = _PROJECTIONS.get()
    if cache is None:
        return factory()
    if key not in cache:
        cache[key] = factory()
    return cache[key]


def with_projection_scope(method):
    @functools.wraps(method)
    def scoped(*args, **kwargs):
        with projection_scope():
            return method(*args, **kwargs)
    return scoped


def selection_snapshot(snapshot, draft, trusted_projection=None):
    """Apply positional mappings to the whole input, retaining raw cell values.

    Inside a projection scope the result is shared between callers with the
    same snapshot object, Part column and mapped set; callers only read it.
    """
    columns = draft['columns']
    parts = [c['columnIndex'] for c in columns if c['canonicalField'] == 'Part #']
    part_index = parts[0] if len(parts) == 1 else None
    mapped = {c['columnIndex'] for c in columns if c['canonicalField']}
    if trusted_projection is None and verified_digest(snapshot) is not None:
        projection = shared(('projection', verified_digest(snapshot), part_index, frozenset(mapped)),
                            lambda: _project(snapshot, part_index, mapped, None))
        remember_immutable(projection)
        return projection
    cache = _PROJECTIONS.get() if trusted_projection is None else None
    key = (id(snapshot), part_index, frozenset(mapped))
    if cache is not None and key in cache and cache[key][0] is snapshot:
        return cache[key][1]
    result = _project(snapshot, part_index, mapped, trusted_projection)
    if cache is not None:
        cache[key] = (snapshot, result)  # holding the snapshot keeps its id unique
    return result


def _project(snapshot, part_index, mapped, trusted_projection):
    # Snapshots are JSON data; a JSON round trip is an exact detached copy and
    # several times faster than deepcopy on a real 1 500 x 100 sheet.
    result = json.loads(json.dumps(snapshot, ensure_ascii=False))
    mapping_issues = {'PART_COLUMN_MAPPING_REQUIRED', 'HEADER_REQUIRES_MAPPING', 'BLANK_HEADER'}
    result['issues'] = [i for i in result.get('issues', []) if i.get('severity') != 'ROW_BLOCKER'
                        and not (i.get('code') in mapping_issues
                                 and (part_index if i['code'] == 'PART_COLUMN_MAPPING_REQUIRED'
                                      else i.get('columnIndex') in mapped))]
    duplicate_rows = []
    comparison = {r['rowId']: r for r in marks.comparison_rows(snapshot, trusted_projection)} if trusted_projection else {}
    for row in result['rows']:
        cells = tuple(CellSnapshot.detached(c['rowNumber'], c['columnIndex'], c['cell']) for c in row['cells'])
        assessments = []
        for cell in cells:
            assessment = read_part(cell) if cell.column_index == part_index else classify_cell(cell)
            assessments.append({'columnIndex': cell.column_index, **assessment.to_payload()})
            result['issues'].extend({**i.to_payload(), 'severity': 'ROW_BLOCKER', 'rowId': row['rowId']}
                                    for i in assessment.issues)
        row['assessments'] = assessments
        row['part'] = next((a for a in assessments if a['columnIndex'] == part_index), None)
        if part_index:
            comparison_cells = tuple(CellSnapshot(c['rowNumber'], c['columnIndex'], c['cell'])
                for c in comparison[row['rowId']]['cells']) if comparison else cells
            duplicate_rows.append(IntakeRow(row['rowId'], row['sourceRow'], comparison_cells, part_index,
                                           fingerprint_cells=comparison_cells if comparison else None))
    result['duplicates'] = [g.to_payload() for g in find_duplicate_groups(duplicate_rows)]
    result['structuralReady'] = bool(part_index) and not any(i['severity'] == 'BLOCKER' for i in result['issues'])
    return result


def new_workflow(project_id, snapshot):
    draft = build_draft(project_id, snapshot).to_payload()
    return {'format': SERIALIZATION, 'snapshotId': snapshot['snapshotId'],
            'snapshotDigest': verified_digest(snapshot) or snapshot_content_hash(snapshot), 'contextDraft': draft,
            'appliedContext': None, 'contextApplicationReceipt': None,
            'selection': resolve_full_matches(SelectionState.create(selection_snapshot(snapshot, draft))).to_payload(),
            'reuse': None}


def edit_workflow(project_id, payload, snapshot, changes, request_id, trusted_projection=None):
    if not isinstance(changes, dict) or not changes or not set(changes) <= context.FIELDS:
        fail('INVALID_CONTEXT_CHANGES', 'Supply nonempty allowlisted context fields.')
    result = copy.deepcopy(payload)
    old_draft = context.ContextCardDraft.from_payload(payload['contextDraft'])
    supplied = {key: context.provided_value(value, 'operator:' + request_id) for key, value in changes.items()}
    if 'columnMappings' in changes and supplied['columnMappings'].value != old_draft.fields['columnMappings'].value:
        draft = build_draft(project_id, snapshot, payload['contextDraft'], changes, request_id)
    else:
        draft = context.edit_context_draft(old_draft, supplied)
    old_selection = SelectionState.from_payload(payload['selection'],
        snapshot=selection_snapshot(snapshot, payload['contextDraft'], trusted_projection))
    result['contextDraft'] = draft.to_payload()
    result['selection'] = resolve_full_matches(reuse_selection(old_selection, selection_snapshot(snapshot, result['contextDraft'], trusted_projection))).to_payload()
    return result


def apply_context(payload, request_id):
    result = copy.deepcopy(payload)
    draft = context.ContextCardDraft.from_payload(payload['contextDraft'])
    result['appliedContext'] = context.apply_context_draft(draft, expected_draft_version=draft.draft_version,
        expected_input_basis=payload['snapshotDigest'], expected_rules_hash=RULES_HASH).to_payload()
    result['contextApplicationReceipt'] = request_id
    return result


def recheck(project_id, payload, old_snapshot, snapshot, trusted_projections=None):
    result = copy.deepcopy(payload)
    draft = build_draft(project_id, snapshot, payload['contextDraft'])
    old_projection, new_projection = trusted_projections or (None, None)
    old_selection = SelectionState.from_payload(payload['selection'],
        snapshot=selection_snapshot(old_snapshot, payload['contextDraft'], old_projection))
    projected = selection_snapshot(snapshot, draft.to_payload(), new_projection)
    comparison = None
    old_rows, new_rows = old_snapshot['rows'], snapshot['rows']
    if trusted_projections:
        old_copy, new_copy = copy.deepcopy(old_snapshot), copy.deepcopy(snapshot)
        old_copy['rows'] = marks.comparison_rows(old_snapshot, old_projection)
        new_copy['rows'] = marks.comparison_rows(snapshot, new_projection)
        old_cmp = selection_snapshot(old_copy, payload['contextDraft'])
        new_cmp = selection_snapshot(new_copy, draft.to_payload())
        old_rows, new_rows = old_cmp['rows'], new_cmp['rows']
        comparison = marks.VerifiedComparison.of({'oldSnapshotId': old_snapshot['snapshotId'],
            'newSnapshotId': snapshot['snapshotId'], 'oldRows': old_rows, 'newRows': new_rows,
            'oldGroups': old_cmp['duplicates'], 'newGroups': new_cmp['duplicates']})
    # Raw acquisition identifies physical coordinates, not business continuity.
    # Insertion/reorder cannot inherit decisions without demonstrated stable IDs.
    stable_membership = (old_rows == new_rows and marks.structure_signature(old_snapshot) == marks.structure_signature(snapshot))
    result.update(snapshotId=snapshot['snapshotId'], snapshotDigest=snapshot_content_hash(snapshot),
                  contextDraft=draft.to_payload(), selection=resolve_full_matches(reuse_selection(old_selection, projected, verified_comparison=comparison)
                    if stable_membership else SelectionState.create(projected)).to_payload())
    reusable = payload['appliedContext'] is not None and context.context_reuse_check(
        context.AppliedContextCard.from_payload(payload['appliedContext']), input_basis=result['snapshotDigest'],
        rules_hash=RULES_HASH, candidate=draft)
    result['reuse'] = {'oldSnapshotDigest': payload['snapshotDigest'], 'newSnapshotDigest': result['snapshotDigest'],
        'oldSelectionDigest': payload['selection']['selectionDigest'],
        'newSelectionDigest': result['selection']['selectionDigest'], 'contextReusable': reusable,
        'stableIdentityContinuity': stable_membership,
        'receiptReferences': [r['receipt'].get('reusedFrom') for r in result['selection']['history']]}
    # Reusable settings still need an explicit application of the new source.
    return result


def selection_command(payload, body):
    command = body.get('command')
    if not isinstance(command, dict) or set(command) - {'action', 'scopeRowIds', 'keepRowIds', 'groupFingerprint'}:
        fail('INVALID_COMMAND', 'Selection accepts only action and explicit scope/keep/group fields.')
    result = {**command, 'requestKey': body['requestId'],
        'expectedSelectionVersion': payload['selection']['selectionVersion'],
        'expectedSnapshotId': payload['snapshotId'], 'expectedRulesVersion': RULES_VERSION}
    if result.get('action') == 'INPUT_EXCLUDE':
        result['reason'] = 'operator_input_exclusion'
    return result


def selection_preview(payload, snapshot, body, trusted_projection=None):
    applied = payload['appliedContext']
    if applied and (applied['draft']['inputBasis'] != payload['snapshotDigest']
                    or policy_hash(applied['draft']) != policy_hash(payload['contextDraft'])):
        fail('APPLIED_CONTEXT_REQUIRED', 'Apply the candidate source and column policy before changing selection.', 409)
    state = SelectionState.from_payload(payload['selection'], snapshot=selection_snapshot(snapshot, payload['contextDraft'], trusted_projection))
    preview = state.preview(selection_command(payload, body)).to_payload()
    return {'previewDigest': digest({'format': 'M01_SELECTION_PREVIEW_V1', 'expected': body['expected'],
                                     'preview': preview}), 'preview': preview}


def apply_selection(payload, snapshot, body, trusted_projection=None):
    preview = selection_preview(payload, snapshot, body, trusted_projection)
    if body.get('previewDigest') != preview['previewDigest']:
        fail('PREVIEW_CHANGED', 'Selection preview changed; preview again.', 409)
    state = SelectionState.from_payload(payload['selection'], snapshot=selection_snapshot(snapshot, payload['contextDraft'], trusted_projection))
    state, _ = state.apply(selection_command(payload, body))
    return {**payload, 'selection': state.to_payload()}


def mark_requirements(payload, snapshot, projected=None, trusted_mark_state=None, *, google_marks=None):
    if trusted_mark_state is not None:
        return {key: value for key, value in trusted_mark_state.items() if key != 'goals'}
    if not (GOOGLE_COMMENT_MARKS if google_marks is None else google_marks):
        return {'state': 'NOT_REQUIRED', 'requirements': []}
    projected = projected or selection_snapshot(snapshot, payload['contextDraft'])
    by_id = {r['rowId']: r for r in projected['rows']}
    required = {identity for group in projected['duplicates'] for identity in group['rowIds']}
    if not required:
        return {'state': 'NOT_REQUIRED', 'requirements': []}
    comment = [c['columnIndex'] for c in payload['contextDraft']['columns'] if c['canonicalField'] == 'Comment']
    requirements = []
    for identity in sorted(required):
        cell = next((c for c in by_id[identity]['cells'] if comment and c['columnIndex'] == comment[0]), None)
        code = ('COMMENT_COLUMN_REQUIRED' if len(comment) != 1 else
                'COMMENT_FORMULA_PROTECTED' if cell and 'formulaValue' in cell['cell'].get('userEnteredValue', {})
                else 'COMMENT_WRITER_UNAVAILABLE')
        requirements.append({'rowId': identity, 'state': 'ERROR' if code != 'COMMENT_WRITER_UNAVAILABLE' else 'PENDING',
                             'code': code, 'receipt': None})
    return {'state': 'ERROR' if any(r['state'] == 'ERROR' for r in requirements) else 'PENDING',
            'requirements': requirements}


def context_matches(payload):
    applied = payload['appliedContext']
    return bool(applied and applied['draft']['draftVersion'] == payload['contextDraft']['draftVersion']
                and applied['draft']['inputBasis'] == payload['snapshotDigest']
                and applied['draft']['rulesHash'] == RULES_HASH)


def adopt_reusable_context(payload, request_id):
    """Explicit activation can adopt an unchanged context onto a new source.

    This stages data only; the store must fence the adopted basis in the same
    transaction. It never treats an edited or stale reuse flag as permission.
    """
    if context_matches(payload) or not (payload.get('reuse') or {}).get('contextReusable') or not payload['appliedContext']:
        return payload
    previous = context.AppliedContextCard.from_payload(payload['appliedContext'])
    candidate = context.ContextCardDraft.from_payload(payload['contextDraft'])
    if not context.context_reuse_check(previous, input_basis=payload['snapshotDigest'], rules_hash=RULES_HASH,
                                        candidate=candidate):
        return payload
    result = apply_context(payload, request_id)
    result['reuse'] = {**result['reuse'], 'adoptedFromContextVersion': previous.applied_version,
                      'adoptedFromApplicationReceipt': payload['contextApplicationReceipt']}
    return result


def applied_basis(payload):
    """Store applied components separately from mutable candidate and readyTask."""
    return {'snapshotId': payload['snapshotId'], 'snapshotDigest': payload['snapshotDigest'],
            'contextVersion': payload['appliedContext']['appliedVersion'] if payload['appliedContext'] else None,
            'context': payload['appliedContext'], 'selection': payload['selection'],
            'policyHash': policy_hash(payload['contextDraft']), 'rulesHash': RULES_HASH,
            'columns': payload['contextDraft']['columns']}


def basis_matches(payload, basis):
    return context_matches(payload) and basis == applied_basis(payload)


def blockers(payload, snapshot, basis, projected=None, trusted_mark_state=None):
    selected = payload['selection']['keptRowIds']
    result = []
    def add(code, rows=(), message=None):
        result.append({'code': code, 'rowIds': list(rows), 'message': message or code})
    if snapshot.get('coherence', {}).get('verified') is not True:
        add('COHERENT_CAPTURE_REQUIRED')
    for question in payload['contextDraft']['questions']:
        add(question)
    if not context_matches(payload):
        add('APPLIED_CONTEXT_REQUIRED')
    if not basis_matches(payload, basis):
        add('APPLIED_BASIS_REQUIRED')
    for item in payload['selection']['structuralBlockers']:
        add(item['code'])
    for item in payload['selection']['rowBlockers']:
        add(item['code'], [item['rowId']])
    for item in payload['selection']['unresolvedGroups']:
        add('DUPLICATE_DECISION_REQUIRED', item['rowIds'])
    mark_state = mark_requirements(payload, snapshot, projected, trusted_mark_state)
    for requirement in mark_state['requirements']:
        if requirement['state'] != 'VERIFIED':
            add(requirement['code'], [requirement['rowId']])
    if selected and not payload['selection']['inputSelectionReady'] and not result:
        add('SELECTION_NOT_READY', selected)
    return result


def expected(payload, revision, head, guard):
    return {'workflowRevision': revision, 'snapshotId': payload['snapshotId'],
        'snapshotDigest': payload['snapshotDigest'], 'draftVersion': payload['contextDraft']['draftVersion'],
        'appliedContextVersion': payload['appliedContext']['appliedVersion'] if payload['appliedContext'] else None,
        'selectionVersion': payload['selection']['selectionVersion'],
        'selectionDigest': payload['selection']['selectionDigest'], 'rulesHash': RULES_HASH,
        'policyHash': policy_hash(payload['contextDraft']), 'activeTaskId': head['activeTaskId'],
        'producerGeneration': head['producerGeneration'], 'restoreGeneration': guard['restoreGeneration'],
        'markRevision': head.get('markRevision', 0)}


def check_expected(supplied, current):
    if not isinstance(supplied, dict) or set(supplied) != EXPECTED_KEYS:
        fail('EXPECTED_BASIS_REQUIRED', 'Echo all thirteen expected basis fields from GET.')
    if supplied != current or any(type(supplied[k]) is not type(current[k]) for k in EXPECTED_KEYS):
        fail('STALE_BASIS', 'Workflow basis changed; reload and review before resubmitting.', 409, currentExpected=current)


def active_summary(active):
    """The cabinet reads validity, not the manifest (56 MB on a 1 506-row sheet).

    The full manifest stays in the database for M02 and is paged on /active.
    """
    if not active:
        return active
    return {key: value for key, value in active.items() if key != 'manifest'}


def view(project_id, revision, payload, snapshot, head, guard, active=None, trusted_mark_state=None, trusted_projection=None):
    projected = selection_snapshot(snapshot, payload['contextDraft'], trusted_projection)
    blocked = blockers(payload, snapshot, head['appliedBasis'], projected, trusted_mark_state)
    if guard['status'] != 'READY':
        blocked.append({'code': 'RESTORE_NOT_READY', 'rowIds': [], 'message': 'Restore reconciliation required.'})
    count = len(payload['selection']['keptRowIds'])
    state = ('NO_ROWS' if not count else 'ACTIVE' if active and active.get('admissible') and not blocked
             else 'BLOCKED' if blocked else 'PREPARED')
    activation_candidate = adopt_reusable_context(payload, 'read-only-activation-preview')
    will_reuse = activation_candidate is not payload
    activation_blockers = blockers(activation_candidate, snapshot,
        applied_basis(activation_candidate) if will_reuse else head['appliedBasis'], projected, trusted_mark_state)
    if guard['status'] != 'READY':
        activation_blockers.append({'code': 'RESTORE_NOT_READY', 'rowIds': [],
                                    'message': 'Restore reconciliation required.'})
    row_issues = {}
    for issue in projected['issues']:
        if issue.get('rowId'):
            row_issues.setdefault(issue['rowId'], []).append(issue)
    return {'projectId': project_id, 'workflowRevision': revision,
        'expected': expected(payload, revision, head, guard), 'contextDraft': payload['contextDraft'],
        'appliedContext': payload['appliedContext'], 'selection': payload['selection'],
        'marks': mark_requirements(payload, snapshot, projected, trusted_mark_state),
        'activation': {'canPrepare': bool(count) and not activation_blockers,
                       'blockers': activation_blockers, 'willReuseContext': will_reuse},
        'handoff': {'state': state, 'blockers': blocked, 'selectedCount': count}, 'activeTask': active_summary(active),
        'rows': [{'rowId': r['rowId'], 'sourceRow': r['sourceRow'],
                  'partText': r['part'].get('value') if r.get('part') else None,
                  'issues': row_issues.get(r['rowId'], [])} for r in projected['rows']],
        'groups': [{**{key: g.get(key) for key in ('fingerprint', 'kind', 'rowIds', 'exactSubgroups')},
                    'rows': [{key: r.get(key) for key in ('sourceId', 'rowNumber', 'partText', 'comparisonReasons')}
                             for r in g['rows']],
                    'differingColumns': [{'columnIndex': c['columnIndex'],
                        'rawHeader': next((col['rawHeader'] for col in snapshot['columns']
                                           if col['columnIndex'] == c['columnIndex']), '')}
                                         for c in g.get('differences', [])]} for g in projected['duplicates']]}


def affected_scope(old, new, old_snapshot, snapshot):
    """Semantic producer dependencies; global generation only orders events."""
    old_ids = set(old['selection']['keptRowIds']) if old else set()
    new_ids = set(new['selection']['keptRowIds'])
    ids = old_ids | new_ids
    scopes = {}
    def add(rows, operation, fields=('*',)):
        for identity in rows:
            scopes.setdefault((identity, operation), set()).update(fields)
    if not old:
        for operation in ('identity', 'collection', 'facts', 'projection', 'variants'):
            add(ids, operation)
    else:
        # Row identity and group membership depend on the applied positional
        # Part binding, not only on unchanged raw cells or capture duplicates.
        old_projected = selection_snapshot(old_snapshot, {'columns': old['columns']})
        new_projected = selection_snapshot(snapshot, {'columns': new['columns']})
        changed_members = old_ids ^ new_ids
        for operation in ('identity', 'collection', 'facts', 'projection', 'variants'):
            add(changed_members, operation)
        old_fields = old['context']['draft']['fields'] if old['context'] else {}
        new_fields = new['context']['draft']['fields'] if new['context'] else {}
        changed = {k for k in set(old_fields) | set(new_fields)
                   if old_fields.get(k, {}).get('value') != new_fields.get(k, {}).get('value')}
        for field in changed:
            if field in {'manufacturer', 'manufacturerResolution', 'brands'}:
                for operation in ('identity', 'collection', 'facts', 'projection', 'variants'):
                    add(ids, operation)
            elif field in {'sourceUrls', 'searchHints', 'sourceSearchAllowed'}:
                add(ids, 'collection'); add(ids, 'facts', ('source-dependent',))
            elif field in {'targetMarket', 'marketHint'}:
                add(ids, 'facts', ('market', 'Accessories')); add(ids, 'projection', ('market', 'Accessories'))
            elif field in {'sourceUnits', 'targetUnits'}:
                fields = {c['canonicalField'] for c in new['columns'] if c['canonicalField'] in
                          {'Weight', 'Length', 'Width', 'Height'}}
                if field == 'sourceUnits':
                    for row in snapshot['rows']:
                        if row['rowId'] not in ids:
                            continue
                        present = {c['canonicalField'] for c in new['columns'] if c['canonicalField'] in fields
                            and any(a['columnIndex'] == c['columnIndex'] and a.get('value') is not None
                                    for a in row['assessments'])}
                        add([row['rowId']], 'facts', present)
                else:
                    add(ids, 'projection', fields)
            elif field == 'boxQtyPermission':
                add(ids, 'facts', ('Box Qty',)); add(ids, 'projection', ('Box Qty',))
            elif field == 'requirements':
                before, after = old_fields.get(field, {}).get('value', {}), new_fields[field]['value']
                keys = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
                if keys <= {'outputLanguage', 'outputFormats', 'textRequirements'}:
                    add(ids, 'projection', ('text',))
                elif keys <= {'taxonomy', 'category'}:
                    add(ids, 'facts', ('category',)); add(ids, 'projection', ('category',))
                else:
                    for operation in ('collection', 'facts', 'projection'):
                        add(ids, operation)
        if old['columns'] != new['columns'] or old['rulesHash'] != new['rulesHash']:
            old_columns = {c['columnIndex']: c for c in old['columns']}
            new_columns = {c['columnIndex']: c for c in new['columns']}
            touched = {i for i in set(old_columns) | set(new_columns)
                       if old_columns.get(i) != new_columns.get(i) or old['rulesHash'] != new['rulesHash']}
            fields = {c['canonicalField'] or 'column:' + str(c['columnIndex'])
                      for c in [*old['columns'], *new['columns']] if c['columnIndex'] in touched}
            for operation in ('collection', 'facts', 'projection'):
                add(ids, operation, fields)
        before_rows = {r['rowId']: r for r in old_projected['rows']}
        after_rows = {r['rowId']: r for r in new_projected['rows']}
        for identity in old_ids & new_ids:
            if before_rows.get(identity) != after_rows.get(identity):
                for operation in ('identity', 'collection', 'facts', 'projection', 'variants'):
                    add([identity], operation)
        if any(old['selection'].get(k) != new['selection'].get(k)
               for k in ('keptRowIds', 'excludedRowIds', 'decisions')):
            previous_decisions = {digest(d): d for d in old['selection']['decisions']}
            current_decisions = {digest(d): d for d in new['selection']['decisions']}
            changed_groups = {d['groupFingerprint'] for key, d in
                {**previous_decisions, **current_decisions}.items()
                if key in set(previous_decisions) ^ set(current_decisions) and d.get('groupFingerprint')}
            for group in [*old_projected['duplicates'], *new_projected['duplicates']]:
                if group['fingerprint'] in changed_groups or set(group['rowIds']) & changed_members:
                    add(set(group['rowIds']) & ids, 'variants')
    return [{'rowId': identity, 'operation': operation, 'fields': sorted(fields)}
            for (identity, operation), fields in sorted(scopes.items()) if fields]


def task_admissibility(manifest, events, guard, current_basis=None, trusted_mark_state=None):
    restore_ok = guard['status'] == 'READY' and manifest['restoreGeneration'] == guard['restoreGeneration']
    rows = []
    # Index scopes by row once (same order as event/scope iteration); the
    # former per-row scan was quadratic for whole-task events.
    scopes_by_row = {}
    for event in events:
        for scope in event['affectedScope']:
            scopes_by_row.setdefault(scope['rowId'], []).append(scope)
    for row in manifest['rows']:
        blocked = list(scopes_by_row.get(row['rowId'], ()))
        fields_by_op = {}
        for s in blocked:
            fields_by_op.setdefault(s['operation'], set()).update(s['fields'])
        rows.append({'rowId': row['rowId'], 'admissible': restore_ok and not blocked,
            'blockedScopes': blocked,
            'operations': {op: {'admissible': restore_ok and op not in fields_by_op,
                               'blockedFields': sorted(fields_by_op.get(op, ()))}
                           for op in ('identity', 'collection', 'facts', 'projection', 'variants')}})
    membership_current = current_basis is None or [r['rowId'] for r in manifest['rows']] == current_basis['selection']['keptRowIds']
    basis_current = current_basis is None or (membership_current
        and manifest['snapshot']['id'] == current_basis['snapshotId']
        and manifest['snapshot']['hash'] == current_basis['snapshotDigest']
        and manifest['appliedContext']['version'] == current_basis['contextVersion']
        and manifest['columnPolicy']['hash'] == current_basis['policyHash']
        and manifest['rules']['hash'] == current_basis['rulesHash']
        and manifest['selection']['selectionDigest'] == current_basis['selection']['selectionDigest'])
    required_marks = bool(manifest.get('markReceipts')) or any(
        set(g['rowIds']) & {r['rowId'] for r in manifest['rows']} for g in
        manifest.get('markRequiredGroups', []))
    binding = manifest.get('markBinding')
    mark_current = (not required_marks and binding is None) if trusted_mark_state is None else bool(
        trusted_mark_state['complete'] and binding == trusted_mark_state['binding'])
    if required_marks and not mark_current:
        affected = {r['rowId'] for r in (trusted_mark_state or {}).get('requirements', []) if r['state'] != 'VERIFIED'}
        previous = {r['rowId']: r for r in manifest.get('markReceipts', [])}
        current = {r['rowId']: r for r in ((trusted_mark_state or {}).get('binding') or {}).get('receipts', [])}
        affected.update(rid for rid in previous.keys() | current.keys() if previous.get(rid) != current.get(rid))
        if not affected:
            affected = {rid for g in manifest.get('markRequiredGroups', []) for rid in g['rowIds']}
        for group in manifest.get('markRequiredGroups', []):
            if affected & set(group['rowIds']):
                affected.update(group['rowIds'])
        for row in rows:
            if row['rowId'] in affected:
                row['admissible'] = False
                row['blockedScopes'].append({'rowId': row['rowId'], 'operation': 'marks', 'fields': ['*']})
                for operation in row['operations'].values():
                    operation['admissible'] = False
    return {'admissible': restore_ok and basis_current and mark_current and all(r['admissible'] for r in rows), 'rows': rows,
            'basisCurrent': basis_current, 'membershipCurrent': membership_current,
            'marksVerified': mark_current,
            'restoreState': guard['status'], 'restoreGeneration': guard['restoreGeneration']}


def prepared_source_policy(payload, rows):
    # Read only the already classified Comment cell from the selected snapshot.
    # Explicit project context wins; comments never broaden its domain scope.
    import re
    from product_mvp.collection.discovery import product_source_policy
    columns = payload['contextDraft']['columns']
    comment_columns = {c['columnIndex'] for c in columns if c['canonicalField'] == 'Comment'}
    comments = {}
    for row in rows:
        urls = []
        for cell in row['cellRefs']:
            if cell['columnIndex'] not in comment_columns:
                continue
            classified = classify_cell(CellSnapshot.detached(cell['rowNumber'], cell['columnIndex'], cell['cell']))
            value = classified.value if classified.readable else None
            if isinstance(value, str):
                urls.extend(re.findall(r'https?://[^\s<>"\\]+', value))
        comments[row['rowId']] = urls
    policy = {k: copy.deepcopy(payload['contextDraft']['fields'][k]) for k in
              ('sourceUrls', 'searchHints', 'sourceSearchAllowed')}
    return product_source_policy(policy, comments)


def prepared_manifest(project_id, task_id, revision, payload, snapshot, head, guard,
                      trusted_mark_state=None, trusted_projection=None, *, trusted_owned_scope=None,
                      cell_scope_format=None):
    if cell_scope_format not in {None, 'M01_CELL_SCOPE_V1'}:
        fail('M01_CELL_SCOPE_INVALID', 'Unknown frozen cell scope format.', 503)
    if trusted_owned_scope is not None and cell_scope_format != 'M01_CELL_SCOPE_V1':
        fail('M01_CELL_SCOPE_INVALID', 'OWN authority requires frozen cell scope.', 503)
    selected = set(payload['selection']['keptRowIds'])
    columns = payload['contextDraft']['columns']
    rows = []
    selection_projection = selection_snapshot(snapshot, payload['contextDraft'], trusted_projection)
    projected_rows = {r['rowId']: r for r in selection_projection['rows']}
    owned = None
    owned_goals = {}
    if trusted_owned_scope is not None:
        from .owned_scope import VerifiedOwnedScope, reconstruct_owned_scope, require
        require(isinstance(trusted_owned_scope, VerifiedOwnedScope))
        owned = trusted_owned_scope.scope
        rebuilt = reconstruct_owned_scope(project_id, payload, snapshot, owned['policyBasis'],
            [p['receiptProof'] for p in owned['proofs']])
        require(rebuilt.scope == owned)
        owned_goals = {(p['rowId'], p['columnIndex']): p for p in owned['proofs'] if p['canUpdate']}

    def preserved(column):
        return (column['canonicalField'] in context.PROTECTED or column['effectiveRole'] == 'PRESERVE_ONLY'
                or (column['canonicalField'] == 'Box Qty'
                    and payload['contextDraft']['fields']['boxQtyPermission']['value'] != 'FILL'))
    preserved_positions = {c['columnIndex'] for c in columns if preserved(c)}
    for row in snapshot['rows']:
        if row['rowId'] not in selected:
            continue
        projected = projected_rows[row['rowId']]
        assessments = {a['columnIndex']: a for a in projected['assessments']}
        rows.append({'rowId': row['rowId'], 'sourceRow': row['sourceRow'],
            'source': {k: snapshot['source'].get(k) for k in ('spreadsheetId', 'sheetId')},
            'partText': projected['part']['value'], 'cellRefs': row['cells'],
            'contextVersion': payload['appliedContext']['appliedVersion'],
            'protectedValues': [cell for cell in row['cells'] if assessments[cell['columnIndex']]['occupied']
                or cell['columnIndex'] in preserved_positions],
            'allowedOperationGoals': [{'field': c['canonicalField'], 'columnIndex': c['columnIndex'],
                                      'role': c['effectiveRole'], 'operation': 'FILL_EMPTY'}
                if assessments[c['columnIndex']]['canFill'] else {
                    'field': c['canonicalField'], 'columnIndex': c['columnIndex'], 'role': c['effectiveRole'],
                    'operation': 'UPDATE_OWN_UNCHANGED',
                    'ownedProofSha256': owned_goals[(row['rowId'], c['columnIndex'])]['sha256']}
                for c in columns if c['columnIndex'] not in preserved_positions
                and (assessments[c['columnIndex']]['canFill'] or (row['rowId'], c['columnIndex']) in owned_goals)]})
    manifest = {'format': 'M01_PREPARED_TASK_V2', 'projectId': project_id, 'taskId': task_id,
        'taskRevision': 1, 'workflowRevision': revision,
        'snapshot': {'id': payload['snapshotId'], 'version': snapshot['source'].get('revision'), 'hash': payload['snapshotDigest']},
        'appliedContext': {'version': payload['appliedContext']['appliedVersion'],
                           'applicationReceipt': payload['contextApplicationReceipt'], 'payload': payload['appliedContext']},
        'rules': {'hash': RULES_HASH, 'manifest': RULE_MANIFEST},
        'columnPolicy': {'hash': policy_hash(payload['contextDraft']), 'bindings': columns},
        'selection': payload['selection'], 'rows': rows, 'exclusions': payload['selection']['exclusionReasons'],
        'markReceipts': trusted_mark_state['binding']['receipts'] if trusted_mark_state and trusted_mark_state['binding'] else [],
        'markBinding': trusted_mark_state['binding'] if trusted_mark_state else None,
        'markRequiredGroups': [{key: g[key] for key in ('fingerprint', 'rowIds')} for g in selection_projection['duplicates']]
            if (trusted_mark_state['requirements'] if trusted_mark_state is not None else GOOGLE_COMMENT_MARKS) else [],
        'contextReuse': payload.get('reuse'),
        'sourcePolicy': prepared_source_policy(payload, rows), 'provenanceMode': 'MANUAL_EXPLICIT_INPUT_CONTEXT',
        'dependencyGeneration': head['producerGeneration'],
        'dependencyScope': [{'rowId': r['rowId'], 'operations': ['identity', 'collection', 'facts', 'projection', 'variants']} for r in rows],
        'restoreGeneration': guard['restoreGeneration'], 'dispatchAuthorized': False, 'productApproved': False}
    if owned is not None:
        manifest['ownedCellScope'] = copy.deepcopy(owned)
    if cell_scope_format is not None:
        manifest['cellScopeFormat'] = cell_scope_format
    return manifest
