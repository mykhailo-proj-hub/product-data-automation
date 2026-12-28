"""Pure collection-phase completion metadata, never source or review authority."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json


@dataclass(frozen=True)
class WorkCompletion:
    valid: bool
    complete: bool
    settled_row_ids: frozenset[str] = frozenset()
    deferred_work_ids: frozenset[str] = frozenset()
    failed_row_ids: frozenset[str] = frozenset()


def _digest(value):
    # M02_CANONICAL_JSON_V1; deliberately no producer/store imports.
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _ids(values):
    if (not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values)
            or len(values) != len(set(values))):
        raise ValueError('Invalid identities')
    return set(values)


def _records(values, key):
    if not isinstance(values, list) or any(not isinstance(item, dict) for item in values):
        raise ValueError('Invalid records')
    _ids([item.get(key) for item in values])
    return {item[key]: item for item in values}


def _consumers(plan, definitions, rows):
    """One additive-binding normalization for raw SQL and effective producer bodies."""
    expected={}
    for work_id, definition in definitions.items():
        original=_ids(definition.get('rowIds'))
        if (not original or not original <= rows or definition.get('rowId') not in original):
            raise ValueError('Invalid original consumers')
        expected[work_id]=original
    for name in ('bindingsByProposalId', 'dependencyBindingsByWorkId', 'documentBindingsByWorkId'):
        attachments=plan.get(name, {})
        if not isinstance(attachments, dict):
            raise ValueError('Invalid attachments')
        for key, attachment in attachments.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(attachment, dict):
                raise ValueError('Invalid attachment')
            if name == 'bindingsByProposalId':
                ref=attachment.get('workRef')
                if not isinstance(ref, dict):
                    raise ValueError('Missing attachment work')
                work_id=ref.get('workId')
            else:
                work_id=key
            attached=_ids(attachment.get('rowIds'))
            if not isinstance(work_id, str) or work_id not in expected or not attached or not attached <= rows:
                raise ValueError('Foreign attachment')
            expected[work_id].update(attached)
    return expected


def _placeholder(row, definition, physical, consumers):
    kind=definition.get('materialClass'); row_id=row['rowId']
    if kind not in {'DOCUMENT', 'IMAGE'} or consumers != {row_id}:
        return False
    if not any(kind in goal['materialClasses'] for goal in row['goals']):
        return False
    canonical={'workId':_digest({'rowId':row_id,'material':kind,'stage':'UNAVAILABLE'}),
        'rowId':row_id,'rowIds':[row_id],'materialClass':kind,'stage':'UNAVAILABLE',
        'parents':[],'operation':'collection','reason':'MATERIAL_READER_PENDING'}
    return (definition == canonical and physical.get('state') == 'WAITING_DEPENDENCY'
        and physical.get('reason') == 'MATERIAL_READER_PENDING'
        and all(type(physical.get(key)) is int and physical[key] == value
            for key, value in (('attemptCount',0),('assignmentGeneration',0),('planRevision',1))))


def classify_work_completion(request, plan, work, bindings) -> WorkCompletion:
    """Classify a complete current metadata scope; malformed input fails closed.

    Raw immutable bodies must equal the latest retained original definition.
    Producer-effective bodies additionally supply its exact hash and full current
    consumer rowIds. Neither shape is mutated or persisted here.
    """
    invalid=WorkCompletion(False, False)
    try:
        if (not isinstance(request, dict) or not isinstance(plan, dict)
                or request.get('executionMode') not in {'HTTP_HTML_V1','HTTP_DOCUMENT_V2'}):
            return invalid
        row_map=_records(request.get('rows'), 'rowId'); rows=set(row_map)
        if not rows or _ids(plan.get('rowIds')) != rows:
            return invalid
        for row in row_map.values():
            goals=row.get('goals')
            if (not isinstance(goals, list) or any(not isinstance(goal, dict)
                    or not isinstance(goal.get('materialClasses'),list)
                    or any(not isinstance(kind,str) or not kind.strip() for kind in goal['materialClasses'])
                    for goal in goals)):
                return invalid
        definitions=_records(plan.get('work'), 'workId'); physical=_records(work, 'workId')
        if set(definitions) != set(physical):
            return invalid
        expected=_consumers(plan, definitions, rows)
        if not isinstance(bindings, list):
            return invalid
        pairs=set(); actual={key:set() for key in definitions}
        for binding in bindings:
            if not isinstance(binding, dict):
                return invalid
            work_id=binding.get('workId'); row_id=binding.get('rowId')
            if (not isinstance(work_id,str) or not isinstance(row_id,str)
                    or work_id not in actual or row_id not in rows or (work_id,row_id) in pairs):
                return invalid
            pairs.add((work_id,row_id)); actual[work_id].add(row_id)
        if actual != expected:
            return invalid
        settled=set(); deferred=set(); associated={row:set() for row in rows}
        for work_id, definition in definitions.items():
            item=physical[work_id]; body=item.get('body')
            if not isinstance(body,dict) or body.get('workId') != work_id:
                return invalid
            normalized=dict(body)
            if 'workDefinitionSha256' in normalized:
                if normalized.pop('workDefinitionSha256') != _digest(definition) or _ids(body.get('rowIds')) != actual[work_id]:
                    return invalid
                normalized['rowIds']=definition['rowIds']
            if normalized != definition:
                return invalid
            for row_id in actual[work_id]:
                associated[row_id].add(work_id)
            if item.get('state') in {'SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR'}:
                settled.add(work_id)
            elif _placeholder(row_map[definition['rowId']], definition, item, actual[work_id]):
                settled.add(work_id); deferred.add(work_id)
        settled_rows=frozenset(row for row, ids in associated.items() if ids and ids <= settled)
        failed_rows = frozenset(row for row in settled_rows
                                if any(physical[work_id]['state'] == 'FAILED' for work_id in associated[row]))
        return WorkCompletion(True, bool(physical) and settled_rows == rows, settled_rows, frozenset(deferred), failed_rows)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return invalid
