"""Loss-aware Comment intent and verified comparison evidence.

No network or persistence lives here. Raw snapshots are never rewritten. The
frozen records below are internal values; public JSON is never a trust source.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

from .snapshot import _sha as digest

FORMAT = 'M01_MARK_V1'
STATES = frozenset({'PLANNED', 'SENT', 'UNKNOWN', 'VERIFIED', 'STALE'})
TRANSITIONS = {'PLANNED': {'SENT', 'STALE'}, 'SENT': {'UNKNOWN', 'VERIFIED', 'STALE'},
               'UNKNOWN': {'VERIFIED', 'STALE'}, 'VERIFIED': {'STALE'}, 'STALE': set()}


class MarkError(ValueError):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True, slots=True)
class FrozenRecord:
    _json: str

    @classmethod
    def of(cls, value):
        return cls(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False))

    def to_payload(self):
        return json.loads(self._json)


class MarkDescriptor(FrozenRecord):
    pass


@dataclass(frozen=True, slots=True)
class MarkGoal(FrozenRecord):
    descriptors: tuple[MarkDescriptor, ...] = ()

    @classmethod
    def of(cls, value, *, descriptors=()):
        return cls(FrozenRecord.of(value)._json, tuple(descriptors))


@dataclass(frozen=True, slots=True)
class MarkPlan(FrozenRecord):
    descriptors: tuple[MarkDescriptor, ...] = ()

    @classmethod
    def of(cls, value, *, descriptors=()):
        return cls(FrozenRecord.of(value)._json, tuple(descriptors))

    def descriptor(self, reference):
        for descriptor in self.descriptors:
            value = descriptor.to_payload()
            if value['descriptorId'] == reference['descriptorId'] and value['descriptorHash'] == reference['descriptorHash']:
                return value
        raise MarkError('MARK_DESCRIPTOR_UNAVAILABLE', 'Conditional predicate descriptor is missing.', 503)


class VerifiedProjection(FrozenRecord):
    """Created by the ledger from validated chains, never from HTTP data."""


class VerifiedComparison(FrozenRecord):
    """Internal pair of fully rebuilt comparison rows and group fingerprints."""


def column_binding(columns):
    # columnId is capture-specific; every original header representation stays.
    return [{key: value for key, value in column.items() if key != 'columnId'} for column in columns]


def source_identity(snapshot):
    return {key: snapshot['source'].get(key) for key in ('spreadsheetId', 'sheetId', 'headerRow')}


def structure_signature(snapshot, comment_index=None):
    return digest({'source': source_identity(snapshot), 'columns': column_binding(snapshot['columns']),
                   'rows': [(r['rowId'], r['sourceRow'], digest([c for c in r['cells']
                        if c['columnIndex'] != comment_index]) if comment_index is not None else None)
                            for r in snapshot['rows']],
                   'blankRowRanges': snapshot.get('blankRowRanges', []), 'counts': snapshot['counts']})


def snapshot_hash(snapshot):
    value = {key: item for key, item in snapshot.items() if key != 'capturedAt'}
    if isinstance(value.get('coherence'), dict):
        value['coherence'] = {key: item for key, item in value['coherence'].items() if key != 'attempts'}
    return digest(value)


def descriptor(value):
    value = copy.deepcopy(value)
    value['descriptorHash'] = digest(value)
    value['descriptorId'] = 'mark-descriptor-' + value['descriptorHash']
    return MarkDescriptor.of(value)


def descriptor_ref(value):
    payload = value.to_payload()
    return {key: payload[key] for key in ('descriptorId', 'descriptorHash')}


def comment_text(cell):
    if not isinstance(cell, dict):
        raise MarkError('COMMENT_REPRESENTATION_UNSUPPORTED', 'Comment representation cannot be preserved.')
    if 'textFormatRuns' in cell or 'chipRuns' in cell or 'hyperlink' in cell:
        raise MarkError('COMMENT_RICH_TEXT_UNSUPPORTED', 'Rich Comment text requires a preservation adapter.')
    entered = cell.get('userEnteredValue')
    if isinstance(entered, dict) and 'formulaValue' in entered:
        raise MarkError('COMMENT_FORMULA_PROTECTED', 'Comment formula is protected.')
    if entered not in (None, {}) and (not isinstance(entered, dict) or set(entered) != {'stringValue'}
                                        or not isinstance(entered['stringValue'], str)):
        raise MarkError('COMMENT_TYPE_UNSUPPORTED', 'Comment must be blank or ordinary text.')
    text = entered.get('stringValue', '') if entered else ''
    effective = cell.get('effectiveValue')
    if effective not in (None, {}) and effective != {'stringValue': text}:
        raise MarkError('COMMENT_REPRESENTATION_UNSUPPORTED', 'Comment effective value cannot be preserved.')
    if 'formattedValue' in cell and cell['formattedValue'] != text:
        raise MarkError('COMMENT_REPRESENTATION_UNSUPPORTED', 'Comment display cannot be preserved.')
    return text


def build_mark_goals(workflow, raw_snapshot, projected=None, *, project_id=None, rules_hash=None, policy_hash=None,
                     trusted_projection=None):
    """One semantic aggregate per duplicate row, including excluded copies."""
    projected = projected or raw_snapshot
    if not projected['duplicates']:
        return ()
    project_id = project_id or workflow.get('projectId', '')
    columns = workflow['contextDraft']['columns']
    comments = [c['columnIndex'] for c in columns if c['canonicalField'] == 'Comment']
    selection = workflow['selection']
    excluded = set(selection['excludedRowIds'])
    groups_by_row = {}
    rows = {r['rowId']: r for r in projected['rows']}
    comparison = {r['rowId']: r for r in comparison_rows(raw_snapshot, trusted_projection)} if trusted_projection else rows
    raw_rows = {r['rowId']: r for r in raw_snapshot['rows']}
    comment_index = comments[0] if len(comments) == 1 else None
    columns_hash = digest(column_binding(columns))
    # Shared once for the whole goal set. Complete full-width row signatures
    # are retained in this descriptor, rather than copied into each plan.
    source_descriptor = descriptor({'format': 'M01_MARK_SOURCE_DESCRIPTOR_V1',
        'source': source_identity(raw_snapshot), 'snapshotId': raw_snapshot['snapshotId'],
        'snapshotHash': snapshot_hash(raw_snapshot), 'columns': column_binding(columns),
        'columnBindingHash': columns_hash, 'commentColumn': comment_index,
        'structureSignature': structure_signature(raw_snapshot, comment_index),
        'rows': [{'rowId': r['rowId'], 'sourceRow': r['sourceRow'],
                  'cellsHash': digest(r['cells']), 'identityHash': digest([c for c in r['cells']
                     if c['columnIndex'] != comment_index])} for r in raw_snapshot['rows']]})
    source_payload = source_descriptor.to_payload()
    source_reference = {key: source_payload[key] for key in ('descriptorId', 'descriptorHash')}
    group_descriptors = {}
    for group in projected['duplicates']:
        decisions = [d for d in selection['decisions'] if d.get('groupFingerprint') == group['fingerprint']]
        relations = {'groupFingerprint': group['fingerprint'], 'kind': group['kind'],
            'ruleVersion': group['ruleVersion'], 'members': [
                {'rowId': rid, 'sourceRow': rows[rid]['sourceRow'],
                 'state': 'EXCLUDED' if rid in excluded else 'SELECTED'} for rid in group['rowIds']],
            'actions': [{'action': d['action'], 'scopeRowIds': d['scopeRowIds'], 'keepRowIds': d.get('keepRowIds', [])}
                        for d in decisions],
            'decisionRefs': [{'commandDigest': (r['receipt'].get('reusedFrom') or r['receipt'])['commandDigest']}
                for r in selection['history'] if r['command'].get('groupFingerprint') == group['fingerprint']],
            'state': 'UNRESOLVED' if any(g['groupFingerprint'] == group['fingerprint']
                        for g in selection['unresolvedGroups']) else 'RESOLVED'}
        # Full related content is hash-bound to the immutable captured snapshot;
        # server/provider resolve the saved descriptor before conditional CAS.
        relations['format'] = 'M01_MARK_GROUP_DESCRIPTOR_V1'
        relations['memberRowsHash'] = digest([{k: comparison[rid][k] for k in ('rowId', 'sourceRow', 'cells')}
            for rid in group['rowIds']])
        group_descriptor = descriptor(relations)
        group_descriptors[group_descriptor.to_payload()['descriptorId']] = group_descriptor
        reference = {**descriptor_ref(group_descriptor), 'groupFingerprint': group['fingerprint'],
            'kind': group['kind'], 'memberCount': len(group['rowIds']),
            'displayRows': [rows[rid]['sourceRow'] for rid in group['rowIds'][:12]],
            'state': relations['state'], 'actions': sorted({d['action'] for d in decisions})}
        for rid in group['rowIds']:
            groups_by_row.setdefault(rid, []).append(reference)
    result = []
    for rid, groups in sorted(groups_by_row.items()):
        row = rows[rid]
        index = comments[0] if len(comments) == 1 else None
        lineage = {'format': FORMAT, 'projectId': project_id, 'source': source_identity(raw_snapshot),
            'rowId': rid, 'sourceRow': row['sourceRow'], 'columnBindingHash': columns_hash,
            'identityCellsHash': digest([c for c in row['cells'] if c['columnIndex'] != index]), 'commentColumn': index}
        goal = {'format': FORMAT, 'projectId': project_id, 'source': source_identity(raw_snapshot),
            'rowId': rid, 'sourceRow': row['sourceRow'], 'columnIndex': index,
            'columnBindingHash': columns_hash, 'lineageHash': digest(lineage),
            'markerId': digest(lineage)[:32], 'groups': groups, 'rowState': 'EXCLUDED' if rid in excluded else 'SELECTED',
            'rulesHash': rules_hash or workflow['contextDraft']['rulesHash'], 'policyHash': policy_hash}
        code = None
        if len(comments) != 1:
            code = 'COMMENT_COLUMN_REQUIRED'
        else:
            try:
                comment_text(next(c['cell'] for c in row['cells'] if c['columnIndex'] == index))
            except MarkError as error:
                code = error.code
        goal['preservationBlocker'] = code
        # sourceDescriptor is a plan predicate dependency, not a semantic goal
        # dependency: own-only rereads must retain the same decision goal hash.
        goal['goalHash'] = digest(goal)
        goal['sourceDescriptor'] = source_reference
        goal['sourceStructureSignature'] = source_payload['structureSignature']
        goal['sourceSnapshotHash'] = source_payload['snapshotHash']
        result.append(MarkGoal.of(goal, descriptors=(source_descriptor,
            *(group_descriptors[g['descriptorId']] for g in groups))))
    return tuple(result)


def render_block(goal, version):
    g = goal.to_payload() if isinstance(goal, MarkGoal) else goal
    lines = []
    for group in g['groups']:
        members = ','.join(str(number) for number in group['displayRows'])
        actions = ','.join(group['actions']) or 'UNRESOLVED'
        lines.append(f"{group['kind']}; rows={members}; count={group['memberCount']}; action={actions}; state={group['state']}")
    return f"[M01:{g['markerId']}:v{version}] " + ' | '.join(lines) + f" [/M01:{g['markerId']}]"


def build_mark_plan(goal, basis, predecessor=None, *, marker_version=1):
    g = goal.to_payload()
    if g['preservationBlocker']:
        raise MarkError(g['preservationBlocker'], 'Comment target cannot be safely preserved.')
    snapshot = basis['snapshot']
    if snapshot.get('coherence', {}).get('verified') is not True:
        raise MarkError('COHERENT_CAPTURE_REQUIRED', 'A coherent source capture is required.')
    row = next(r for r in snapshot['rows'] if r['rowId'] == g['rowId'])
    before = next(c['cell'] for c in row['cells'] if c['columnIndex'] == g['columnIndex'])
    text = comment_text(before)
    block = render_block(g, marker_version)
    previous_range = None
    previous = None
    if predecessor:
        prior = predecessor['plan']
        if (prior['lineageHash'] != g['lineageHash'] or before != prior['postimage']
                or predecessor['state'] != 'VERIFIED'):
            raise MarkError('PREDECESSOR_CHANGED', 'Verified predecessor no longer matches the complete Comment.')
        start, end = prior['ownedRange']
        if text[start:end] != prior['ownedBlock']:
            raise MarkError('CORRUPT_MARK_CHAIN', 'Recorded marker splice is invalid.', 503)
        result_text = text[:start] + block + text[end:]
        previous_range, previous = [start, end], predecessor['receiptRef']
    else:
        start = len(text) + (1 if text else 0)
        result_text = text + ('\n' if text else '') + block
    postimage = copy.deepcopy(before)
    postimage['userEnteredValue'] = {'stringValue': result_text}
    # These are the exact derived fields expected from the coherent readback;
    # the provider patch itself changes only userEnteredValue.stringValue.
    postimage['effectiveValue'] = {'stringValue': result_text}
    postimage['formattedValue'] = result_text
    plan = {'format': 'M01_MARK_PLAN_V1', **g, 'markerVersion': marker_version,
        'workflowRevision': basis['revision'], 'snapshotId': snapshot['snapshotId'],
        'snapshotHash': g['sourceSnapshotHash'], 'selectionVersion': basis['payload']['selection']['selectionVersion'],
        'selectionDigest': basis['payload']['selection']['selectionDigest'],
        'contextVersion': (basis['payload'].get('appliedContext') or {}).get('appliedVersion'),
        'producerGeneration': basis['head']['producerGeneration'], 'restoreGeneration': basis['guard']['restoreGeneration'],
        'authorityScope': 'LOCAL_OPERATOR', 'sourceRevision': snapshot['source']['revision'],
        'coherence': snapshot['coherence'], 'structureSignature': g['sourceStructureSignature'],
        'preimageRow': row, 'preimage': before, 'postimage': postimage,
        'fieldMask': 'userEnteredValue.stringValue', 'ownedBlock': block, 'ownedRange': [start, start + len(block)],
        'previousOwnedRange': previous_range, 'predecessor': previous, 'rendererVersion': 'M01_MARK_RENDERER_V1',
        # FULL_ROW_AND_STRUCTURE covers every ordered row identity cell and
        # positional column/header, plus complete related-member preimages.
        # An audited provider may recognize only its own operation-bound exact
        # postimages as an equivalent member preimage; foreign edits never do.
        # The captured source revision remains evidence, not an accidental
        # global version dependency between independent own Comment writes.
        'conditionalPredicate': {'mode': 'FULL_ROW_AND_STRUCTURE',
            'structureSignature': g['sourceStructureSignature'],
            'rowHash': digest(row), 'cellHash': digest(before), 'columnBindingHash': g['columnBindingHash'],
            'sourceDescriptor': g['sourceDescriptor'],
            'groupDescriptors': [{k: group[k] for k in ('descriptorId', 'descriptorHash')} for group in g['groups']]}}
    plan['planHash'] = digest(plan)
    plan['planId'] = 'mark-plan-' + plan['planHash']
    return MarkPlan.of(plan, descriptors=goal.descriptors)


def validate_write_and_readback(plan, outcome, observation, capability, *, operation_key, execution_fence):
    p = plan.to_payload() if isinstance(plan, MarkPlan) else plan
    required = {'atomicSourceCAS', 'narrowTypedPatch', 'stableOperationLookup', 'coherentReadback',
                'authorizationValidation', 'externalRestoreFence'}
    if not capability or not required <= set(capability.get('guarantees', [])):
        raise MarkError('CAPABILITY_UNAVAILABLE', 'Conditional Comment writer is unavailable.')
    expected_evidence = {'operationKey': operation_key, 'planHash': p['planHash'],
        'executionFence': execution_fence, 'providerId': capability['providerId'],
        'capabilityId': capability['capabilityId'], 'predicateHash': digest(p['conditionalPredicate'])}
    if not isinstance(outcome, dict) or outcome.get('state') != 'COMMITTED' or any(
            outcome.get(k) != v for k, v in expected_evidence.items()) or not outcome.get('commitRevision'):
        raise MarkError('UNVERIFIED_COMMIT', 'Authoritative conditional commit evidence is missing.')
    if not isinstance(observation, dict) or observation.get('revision') != outcome['commitRevision'] or any(
            observation.get(k) != v for k, v in expected_evidence.items()):
        raise MarkError('READBACK_UNCERTAIN', 'Coherent operation-bound readback is missing.')
    expected_row = copy.deepcopy(p['preimageRow'])
    next(c for c in expected_row['cells'] if c['columnIndex'] == p['columnIndex'])['cell'] = p['postimage']
    # Raw derived assessments need rebuilding on capture, so provider evidence
    # carries the exact source cells/coordinates, rather than stale assessments.
    row = observation.get('row', {})
    if (observation.get('source') != p['source'] or observation.get('structureSignature') != p['structureSignature']
            or digest({k: row.get(k) for k in ('rowId', 'sourceRow', 'cells')}) !=
               digest({k: expected_row[k] for k in ('rowId', 'sourceRow', 'cells')})):
        raise MarkError('READBACK_MISMATCH', 'Readback did not preserve the exact source row and Comment.')
    return {'format': 'M01_VERIFIED_MARK_EVIDENCE_V1', 'planHash': p['planHash'],
            'capability': capability, 'commit': outcome, 'readback': observation}


def project_verified_marks(raw_snapshot, trusted_chains, *, restore_generation):
    """Normalize proven full-cell postimages to their continuous predecessor."""
    rows = copy.deepcopy(raw_snapshot['rows'])
    by_id = {r['rowId']: r for r in rows}
    transformations = []
    structure_signatures = {}
    for chain in trusted_chains:
        if not chain:
            continue
        newest = chain[0]['plan']
        row = by_id.get(newest['rowId'])
        index = newest['columnIndex']
        if index not in structure_signatures:
            structure_signatures[index] = structure_signature(raw_snapshot, index)
        if (not row or source_identity(raw_snapshot) != newest['source']
                or structure_signatures[index] != newest['structureSignature']):
            continue
        cell = next((c for c in row['cells'] if c['columnIndex'] == newest['columnIndex']), None)
        if not cell:
            continue
        current = cell['cell']
        # An immutable saved capture can precede a later verified replacement.
        # Select its exact historical postimage within the continuous verified
        # chain; otherwise adding a new receipt would invalidate its old source
        # comparison. Never step past a revoked/unknown/broken newer link.
        observed_chain = None
        for position, link in enumerate(chain):
            p = link['plan']
            if (link['state'] != 'VERIFIED' or p['restoreGeneration'] != restore_generation
                    or p['lineageHash'] != newest['lineageHash']
                    or digest([c for c in row['cells'] if c['columnIndex'] != p['columnIndex']]) !=
                       digest([c for c in p['preimageRow']['cells'] if c['columnIndex'] != p['columnIndex']])):
                break
            if digest(current) == digest(p['postimage']):
                observed_chain = chain[position:]
                break
            if (position + 1 >= len(chain) or p['predecessor'] != chain[position + 1]['receiptRef']
                    or digest(p['preimage']) != digest(chain[position + 1]['plan']['postimage'])):
                break
        if observed_chain is None:
            continue
        observed_plan = observed_chain[0]['plan']
        refs = []
        valid = True
        for index, link in enumerate(observed_chain):
            p = link['plan']
            if (link['state'] != 'VERIFIED' or p['restoreGeneration'] != restore_generation
                    or p['lineageHash'] != newest['lineageHash'] or digest(current) != digest(p['postimage'])
                    or (index + 1 < len(observed_chain) and p['predecessor'] != observed_chain[index + 1]['receiptRef'])):
                valid = False
                break
            if ([c for c in row['cells'] if c['columnIndex'] != p['columnIndex']] !=
                    [c for c in p['preimageRow']['cells'] if c['columnIndex'] != p['columnIndex']]):
                valid = False
                break
            current = p['preimage']
            refs.append(link['receiptRef'])
        if not valid or observed_chain[-1]['plan']['predecessor'] is not None:
            continue
        cell['cell'] = copy.deepcopy(current)
        transformations.append({'rowId': row['rowId'], 'columnIndex': newest['columnIndex'], 'receipts': refs,
            'beforeHash': digest(observed_plan['postimage']), 'afterHash': digest(current)})
    return VerifiedProjection.of({'format': 'M01_VERIFIED_PROJECTION_V1', 'snapshotId': raw_snapshot['snapshotId'],
        'rawSnapshotHash': snapshot_hash(raw_snapshot), 'restoreGeneration': restore_generation,
        'rows': rows, 'transformations': transformations})


def comparison_rows(snapshot, projection):
    if not isinstance(projection, VerifiedProjection):
        raise MarkError('UNTRUSTED_PROJECTION', 'Only the server ledger can supply comparison evidence.')
    value = projection.to_payload()
    if value['snapshotId'] != snapshot['snapshotId'] or value['rawSnapshotHash'] != snapshot_hash(snapshot):
        raise MarkError('STALE_PROJECTION', 'Comparison evidence belongs to another raw snapshot.')
    return value['rows']
