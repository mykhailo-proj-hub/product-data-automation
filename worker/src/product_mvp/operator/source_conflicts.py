"""Current source-conflict annotations are negative evidence, never approvals."""
import re

from product_mvp.fields.automatic import FIELDS, conflict_fields, digest
from product_mvp.fields.measurements.labels import normalize_label, weight_kind
from product_mvp.fields.measurements.physical import AXES
from product_mvp.fields.unit_of_measure import LABELS as UOM_LABELS

from .agent_import_format import IMPORT_RECEIPT
from .source_applicability import FACT_VERSION


def conflict_notes(connection, report, revision):
    """Read the receipts even for automatic targets hidden by the review queue."""
    records = connection.execute(
        "SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND request_payload->>'format'=%s ORDER BY id",
        (report['runId'], IMPORT_RECEIPT)).fetchall()
    return tuple(item for request, receipt in records
        if request.get('format') == IMPORT_RECEIPT and request.get('projectId') == report['projectId']
        and request.get('actorKind') == 'AI_AGENT' and request.get('actorId')
        and request.get('batchSha256') and all(receipt.get(k) == v for k, v in request.items())
        and receipt.get('runId') == report['runId'] and receipt.get('reviewRevision') == revision
        for item in receipt.get('annotations', ())
        if item.get('verdict') == 'HOLD' and item.get('reasonCode') == 'SOURCE_CONFLICT')


def _same_evidence(report, key, target, note):
    if target['rowId'] != note['rowId']:
        return False
    prior = note['expectedDecisionId']
    if report['latestDecisionIds'].get(key) != prior:
        if prior is not None and not any(e['targetKey'] == key and e['decisionId'] == prior
                                         for e in report['decisions']):
            return False
        current = report['currentDecisions'].get(key, {})
        # The event projection omits actorKind for legacy human approvals.
        if current.get('action') == 'APPROVE' and current.get('actorKind', 'HUMAN') == 'HUMAN':
            return False
    revision = note.get('projectedRevision', note['expectedRevision'])
    if revision == target.get('revisionSha256', report['reviewRevision']):
        return True
    if target['kind'] != 'SOURCE_FACT':
        return False
    # Source approval alone changes the derived revision, not the raw fact.
    # Reconstruct only revisions possible for this exact key on this BASE.
    dependencies = [None] + [e['decisionId'] for e in report['decisions']
        if e['targetKey'] == target['sourceTargetKey'] and e['action'] == 'APPROVE'
        and e['revisionSha256'] == target['sourceRevisionSha256']]
    return any(revision == digest([FACT_VERSION, report['reviewRevision'], key, dep]) for dep in dependencies)


def _fields(target):
    name = target['label']
    fields = {name}
    value = target.get('value')
    if name == 'Specification' and isinstance(value, dict):
        # Mirror the bridge's derived fields without inferring from free text.
        parameter = normalize_label(value.get('parameter', '')).rstrip(':')
        fields.update(f for f in FIELDS if f.casefold() == parameter)
        if weight_kind(parameter) in {'NET', 'PLAIN'}:
            fields.add('Weight')
        if parameter in UOM_LABELS | {'unit', 'package quantity'}:
            fields.add('Unit of Measure')
        if (AXES.get(parameter) in {'length', 'width', 'height', 'diameter', 'thickness'}
                or re.match(r'^(?:overall |product )?dimensions\b', parameter)):
            # The physical resolver may sort or repeat axes.
            fields.update(('Length', 'Width', 'Height'))
    return sorted(fields)


def source_conflicts(report, notes):
    conflicts = {}
    for note in notes:
        key = note['targetKey']
        target = report['reviewTargets'].get(key)
        if (target and target['kind'] in {'FIELD', 'SOURCE_FACT', 'SOURCE_FACT_SPAN', 'CORRECTION', 'FINAL_FIELD'}
                and _same_evidence(report, key, target, note)):
            conflicts.setdefault(target['rowId'], {})[key] = _fields(target)
    return conflicts


def veto_final_fields(report, row, *, covered=frozenset()):
    # Only regenerated FINAL cells under letters 906/907 may supersede a
    # specific BASE veto. A later veto on the FINAL always wins.
    conflicts = conflict_fields(report, row) - covered
    if not conflicts:
        return
    for field in [*row['fields'], *row.get('inheritedMediaFields', [])]:
        if field['name'] in conflicts:
            field.update(value='', status='HOLD', automaticAccepted=False, finalEligible=False,
                         reviewRequired=True, reviewReason='SOURCE_CONFLICT', finalProof={},
                         sourceUrl=None, excerpt='{}', optionalOmission=False, emptySource=False)
            row['status'] = 'HOLD'
