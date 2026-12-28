"""Read a versioned local product-approver batch without touching the review store."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

from .agent_import_format import IMPORT_RECEIPT


FORMAT = 'PRODUCT_APPROVER_IMPORT_V1'
SHA256 = re.compile(r'[0-9a-f]{64}')
VERDICTS = ('APPROVE', 'REJECT', 'REVIEW', 'HOLD')


@dataclass(frozen=True)
class ApprovalBatch:
    project_id: str
    run_id: str
    run_revision: str
    report_sha256: str
    actor_id: str
    digest: str
    verdicts: tuple[dict, ...]


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'Duplicate JSON property: {key}')
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError(f'Non-JSON constant: {value}')


def _object(raw, label):
    value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be a JSON object')
    return value


def _text(record, key, limit=120):
    value = record.get(key)
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError(f'Invalid {key}')
    return value


def _digest_field(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not SHA256.fullmatch(value):
        raise ValueError(f'Invalid {key}')
    return value


def _read_verdict(raw, report_sha256):
    item = _object(raw, 'Verdict')
    if item.get('actor') != 'AI_AGENT' or item.get('agent') != 'product-approver':
        raise ValueError('Unexpected verdict attribution')
    if any(key in item for key in ('actorKind', 'actorId', 'actor_kind', 'actor_id', 'reviewer')):
        raise ValueError('Verdict cannot override the CLI principal')
    if item.get('verdict') not in VERDICTS:
        raise ValueError('Unexpected verdict')
    if item['verdict'] == 'APPROVE' and item.get('checker') != 'AGREE':
        raise ValueError('Approver approval requires agreement of both passes')
    if _digest_field(item, 'reportSha256') != report_sha256:
        raise ValueError('Verdict belongs to a different read model')
    _digest_field(item, 'targetKey')
    _digest_field(item, 'expectedRevision')
    if 'expectedDecisionId' not in item:
        raise ValueError('The previous decision ID must be explicit')
    for key in ('expectedDecisionId', 'expectedSourceDecisionId'):
        previous = item.get(key)
        if previous is not None and (type(previous) is not int or previous <= 0):
            raise ValueError(f'Invalid {key}')
    for key in ('rowId', 'kind', 'label', 'reasonCode'):
        _text(item, key, limit=512)
    _text(item, 'reasonUk', limit=2000)
    if 'passReasonCodes' in item:
        codes = item['passReasonCodes']
        if (not isinstance(codes, list) or len(codes) != 2
                or any(not isinstance(code, str) or not code.strip() or len(code) > 512 for code in codes)):
            raise ValueError('Invalid passReasonCodes')
    from .photo_look import FLAW_ANSWERS, valid, valid_flaws
    if any(key in item and not valid(item[key]) for key in ('photoLook', 'checkerPhotoLook')):
        raise ValueError('Invalid photoLook')
    if any(key in item and not valid_flaws(item[key]) for key in FLAW_ANSWERS):
        raise ValueError('Invalid photoFlaws')
    version = _text(item, 'skillVersion')
    model = _text(item, 'model')
    if '/' in version:
        raise ValueError('Invalid skillVersion')
    return item, f'product-approver@{version}/{model}'


def read_approval_batch(manifest_path: Path, verdicts_path: Path) -> ApprovalBatch:
    """Validate the offline file shape before looking up any current authorities.

    A second transaction-scoped check must match the current run, row, target,
    prior decision ID, and evidence. Reading a batch never records a decision.
    """
    manifest_bytes = manifest_path.read_bytes()
    verdict_bytes = verdicts_path.read_bytes()
    manifest = _object(manifest_bytes.decode('utf-8-sig'), 'Manifest')
    if manifest.get('format') != FORMAT:
        raise ValueError('An explicit approver import manifest is required')
    questions = manifest.get('questions')
    if type(questions) is not int or questions <= 0:
        raise ValueError('Manifest requires at least one verdict')
    project_id = _text(manifest, 'projectId')
    from product_mvp.runtime.report_store import MAX_RELEASE_REFERENCE, parse_release_reference
    run_id = _text(manifest, 'runId', limit=MAX_RELEASE_REFERENCE)
    if len(run_id) > 120 and parse_release_reference(run_id) is None:
        raise ValueError('Invalid runId')
    run_revision = _digest_field(manifest, 'reviewRevision')
    report_sha256 = _digest_field(manifest, 'reportSha256')
    lines = [line for line in verdict_bytes.decode('utf-8-sig').splitlines() if line.strip()]
    if len(lines) != questions:
        raise ValueError('Verdict count differs from the manifest')

    records = [_read_verdict(line, report_sha256) for line in lines]
    principals = {actor for _, actor in records}
    if len(principals) != 1:
        raise ValueError('One import requires one agent, version and model')
    items = tuple(item for item, _ in records)
    if len({item['targetKey'] for item in items}) != len(items):
        raise ValueError('Duplicate verdict target')
    digest = sha256(sha256(manifest_bytes).digest() + sha256(verdict_bytes).digest()).hexdigest()
    return ApprovalBatch(project_id, run_id, run_revision, report_sha256, principals.pop(), digest, items)

@dataclass(frozen=True)
class SourceFactGroup:
    row_id: str
    source_target_key: str
    source_sha256: str
    expected_source_decision_id: int | None
    source_approval: dict | None
    facts: tuple[dict, ...]


@dataclass(frozen=True)
class ApprovalPlan:
    source_groups: tuple[SourceFactGroup, ...]
    decisions: tuple[dict, ...]
    annotations: tuple[dict, ...]


def _visible_description_sentence(target):
    return (target.get('kind') == 'SOURCE_FACT'
            and 'sentenceOffsets' in target.get('fact', {}).get('descriptionNode', {}))


def _resolve_batch_targets(batch, report, authorized_project_id, policy_evidence):
    from product_mvp.operator.agent_policy import permits_agent_approval

    if not authorized_project_id or batch.project_id != authorized_project_id:
        raise ValueError('Approver import is outside the configured project')
    if (report.get('projectId') != batch.project_id or report.get('runId') != batch.run_id
            or report.get('reviewRevision') != batch.run_revision):
        raise ValueError('Approver import run or review revision changed')
    targets = report['reviewTargets']
    latest = report['latestDecisionIds']
    decisions, annotations = {}, []
    for item in batch.verdicts:
        key = item['targetKey']
        target = targets.get(key)
        if target is None or any(item[field] != target.get(field) for field in ('rowId', 'kind', 'label')):
            raise ValueError('Approver verdict target is not current for the row')
        if (item['expectedRevision'] != target.get('revisionSha256', batch.run_revision)
                or item['expectedDecisionId'] != latest.get(key)):
            raise ValueError('Approver verdict revision or previous decision changed')
        if item['verdict'] in ('REVIEW', 'HOLD'):
            annotations.append(item)
            continue
        if (policy_evidence.get(key, {}).get('verified_datasheets') is True
                and item.get('checker') != 'AGREE'):
            raise ValueError('Datasheets approval requires agreement of both passes')
        if (policy_evidence.get(key, {}).get('verified_field_empty') is True
                and item.get('checker') != 'AGREE'):
            raise ValueError('Field omission approval requires agreement of both passes')
        sentence = _visible_description_sentence(target)
        if sentence or target.get('nameOnlyDescription'):
            previous = report.get('currentDecisions', {}).get(key, {})
            if previous.get('action') == 'REJECT' and previous.get('actorKind', 'HUMAN') == 'HUMAN':
                raise ValueError('HUMAN_VETO: only a human can reconsider this Description')
        if item['verdict'] == 'APPROVE' and sentence and item.get('checker') != 'AGREE':
            raise ValueError('Visible Description sentence requires agreement of both passes')
        if policy_evidence.get(key, {}).get('verified_name_only_description') is True:
            from .name_only_description import REASON
            if item.get('checker') != 'AGREE':
                raise ValueError('Name-only Description requires agreement of both passes')
            if item.get('reasonCode') != REASON:
                raise ValueError('Name-only Description requires the scoped reason code')
        if not permits_agent_approval(batch.project_id, authorized_project_id, item['verdict'], target,
                                      **policy_evidence.get(key, {}), actor_id=batch.actor_id, source_report=report):
            raise ValueError('Agent verdict is outside the allowed target policy')
        decisions[key] = item
    return targets, decisions, tuple(annotations)


def _make_source_group(source_key, facts, targets, decisions, report):
    source = targets.get(source_key)
    if not source or source.get('kind') != 'SOURCE_APPLICABILITY':
        raise ValueError('Source fact has no current source target')
    if any(fact['rowId'] != source['rowId'] for fact in facts):
        raise ValueError('Source fact and source belong to different rows')
    source_sha256 = _digest_field(source, 'sourceSha256')
    if any(targets[fact['targetKey']].get('sourceSha256', source_sha256) != source_sha256 for fact in facts):
        raise ValueError('Source fact and source refer to different captures')
    source_verdict = decisions.get(source_key)
    prior_id = report['latestDecisionIds'].get(source_key)
    has_approvals = any(fact['verdict'] == 'APPROVE' for fact in facts)
    if source_verdict:
        if source_verdict['verdict'] != 'APPROVE' and has_approvals:
            raise ValueError('A rejected source cannot authorize fact approval')
        if any('expectedSourceDecisionId' in fact and fact['expectedSourceDecisionId'] != prior_id for fact in facts):
            raise ValueError('Pinned source decision changed')
    elif has_approvals:
        current = report['currentDecisions'].get(source_key)
        if (not current or current['action'] != 'APPROVE' or current['decisionId'] != prior_id
                or any(fact.get('expectedSourceDecisionId') != prior_id for fact in facts
                       if fact['verdict'] == 'APPROVE')):
            raise ValueError('Source fact must pin an explicit or current source approval')
    return SourceFactGroup(source['rowId'], source_key, source_sha256, prior_id, source_verdict, tuple(facts))


def plan_approval_batch(batch, report, *, authorized_project_id, policy_evidence=None, document_storage_root=None):
    """Preflight the entire file against one locked current review snapshot.

    The caller derives protected image and FINAL proof inputs from current
    server state, then executes each group with the existing review guards.
    """
    targets, decisions, annotations = _resolve_batch_targets(
        batch, report, authorized_project_id, policy_evidence or {},
    )
    sentence_rows = {item['rowId'] for key, item in decisions.items()
                     if item['verdict'] == 'APPROVE' and _visible_description_sentence(targets[key])}
    if sentence_rows:
        from .source_conflicts import source_conflicts
        from product_mvp.fields.automatic import conflict_fields
        notes = [note for note in annotations if note['rowId'] in sentence_rows
                 and note['verdict'] == 'HOLD' and note['reasonCode'] == 'SOURCE_CONFLICT']
        proposed = {'sourceConflicts': source_conflicts(report, notes)}
        for row_id in sorted(sentence_rows):
            row = {'rowId': row_id}
            if 'Description' in conflict_fields(report, row) | conflict_fields(proposed, row):
                raise ValueError('SOURCE_CONFLICT: visible Description sentence requires human review')
    source_facts = {}
    singles = []
    for key, item in decisions.items():
        kind = item['kind']
        if kind == 'SOURCE_FACT_SPAN':
            if document_storage_root is None:
                raise ValueError('Span approval requires retained source storage')
            from product_mvp.operator.description_spans import project as span_project
            current = span_project(report, [targets[key]['spanRecord']], document_storage_root)
            if current.get(key) != targets[key]:
                raise ValueError('SPAN_PARENT_NOT_CURRENT')
        if kind == 'SOURCE_FACT':
            source_key = targets[key].get('sourceTargetKey')
            source_facts.setdefault(source_key, []).append(item)
        elif kind == 'SOURCE_APPLICABILITY':
            source_facts.setdefault(key, [])
        else:
            if kind == 'ASSET' and item['verdict'] == 'APPROVE':
                asset = targets[key]['value']
                if asset.get('mimeType') == 'application/pdf':
                    from product_mvp.operator.agent_datasheets import require_asset_applicability
                    if document_storage_root is None:
                        raise ValueError('PDF approval requires retained media storage')
                    require_asset_applicability(document_storage_root, report, targets[key])
            singles.append(item)
    groups = tuple(_make_source_group(key, facts, targets, decisions, report)
                   for key, facts in source_facts.items())
    return ApprovalPlan(groups, tuple(singles), annotations)


def _receipt_key(command_id):
    if not isinstance(command_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', command_id):
        raise ValueError('A valid local import command ID is required')
    return 'ai-batch-' + sha256(command_id.encode()).hexdigest()[:54]


def _child_key(receipt_key, target_key):
    return 'ai-' + sha256(f'{receipt_key}/{target_key}'.encode()).hexdigest()[:57]


def _source_group_request(group, batch, receipt_key):
    from product_mvp.operator.store import OperatorStoreError

    approval = group.source_approval
    applicability = None
    if approval and approval['verdict'] == 'APPROVE':
        proof = approval.get('sourceApplicability')
        if (not isinstance(proof, dict) or proof.get('exact_item_confirmed') is not True
                or not isinstance(proof.get('locator'), str)
                or not isinstance(proof.get('explanation'), str)):
            raise OperatorStoreError('Agent source approval requires explicit exact-item evidence')
        applicability = {
            'target_key': group.source_target_key,
            'expected_decision_id': group.expected_source_decision_id,
            'exact_item_confirmed': True,
            'locator': proof['locator'],
            'explanation': proof['explanation'],
        }
    reason = approval['reasonUk'] if approval else group.facts[0]['reasonUk']
    return {
        'mode': 'SOURCE_FACTS',
        'row_id': group.row_id,
        'expected_revision': batch.run_revision,
        'source_sha256': group.source_sha256,
        'applicability': applicability,
        'agent_source_decision': approval,
        'agent_expected_source_id': group.expected_source_decision_id,
        'items': [{
            'target_key': fact['targetKey'],
            'expected_revision': fact['expectedRevision'],
            'expected_decision_id': fact['expectedDecisionId'],
            'pdf_mapping': None,
            'action': fact['verdict'],
            'reason': fact['reasonUk'],
            'agent_reason_code': fact['reasonCode'],
        } for fact in group.facts],
        'reviewer': batch.actor_id,
        'reason': reason,
        'idempotency_key': _child_key(receipt_key, group.source_target_key),
        'agent_approval_project': batch.project_id,
    }


def _decision_request(item, batch, receipt_key):
    from .photo_look import MARK, marked
    return {
        'action': item['verdict'],
        'target_key': item['targetKey'],
        'expected_revision': item['expectedRevision'],
        'expected_decision_id': item['expectedDecisionId'],
        'reviewer': batch.actor_id,
        'reason': item['reasonUk'] + (' ' + MARK if item['verdict'] == 'APPROVE' and marked(item) else ''),
        'agent_reason_code': item['reasonCode'],
        'idempotency_key': _child_key(receipt_key, item['targetKey']),
        'agent_approval_project': batch.project_id,
    }


def _policy_evidence(store, connection, report, verdicts, *, envelope=None):
    from product_mvp.operator.agent_policy import final_decision_evidence, primary_image_sha256
    from product_mvp.operator.final_values import RELEASE
    from product_mvp.operator.review import decorate

    base = report
    spec_pairs = None
    if report.get('reportKind') == 'FINAL_REVIEW':
        release = RELEASE.fullmatch(report['runId'])
        if release is None or report.get('sourceCurrent') is not True:
            return {}
        envelope = store._envelope(connection, release[1])
        base = decorate(envelope, store._events(connection, release[1]))
        from product_mvp.inputs.al30_scope import PROJECT, RUN, is_729_handoff
        if (((base.get('projectId'), base.get('runId')) == (PROJECT, RUN) or is_729_handoff(base))
                and any((item['kind'], item['label']) == ('FINAL_FIELD', 'Specification') for item in verdicts)):
            from product_mvp.operator.al30_spec_pairs import load_pair_authority
            spec_pairs = load_pair_authority(connection, base, store.reports.root.parent,
                report.get('proposal', {}).get('choices', ()))
    from .photo_look import flaws_answered, looks_of, placed, refusal
    from .photo_work import load as load_photo_work, refusal as photo_work_refusal
    photo_work = None  # Read once for the whole file.
    evidence = {}
    originals = set()
    product_media = set()
    for item in verdicts:
        target = report['reviewTargets'].get(item['targetKey'], {})
        if target.get('kind') == 'ASSET':
            evidence[item['targetKey']] = {'primary_image_sha256': primary_image_sha256(base, target.get('rowId'))}
            if item['verdict'] in ('APPROVE', 'REJECT') and placed(target['value'].get('reviewReason')):  # ADR 0069
                code = 'PHOTO_PLACE_NEEDS_A_PERSON' if item['verdict'] == 'REJECT' else refusal(
                    looks_of(item), target['value']['reviewReason'], target['value'].get('role')) or (
                    None if flaws_answered(item) else 'PHOTO_FLAWS_REQUIRED')
                if code:
                    raise ValueError(code)
            if (item['verdict'] == 'APPROVE' and item.get('skillVersion') == '3.6'
                    and target['value'].get('role') == 'PRIMARY_IMAGE'):
                from .agent_primary import model_original
                original = model_original(item, target, base, gallery_fallback=True)
                if original:
                    originals.add(item['targetKey'])
                if original == 'PRODUCT_MEDIA':
                    product_media.add(item['targetKey'])
            if item['verdict'] == 'APPROVE' and target['value'].get('role') == 'GALLERY_IMAGE':
                from product_mvp.operator.agent_gallery import gallery_sha
                selected = gallery_sha(base, target)
                if selected:
                    evidence[item['targetKey']]['selected_image_sha256'] = selected
                    originals.add(item['targetKey'])
        if target.get('kind') == 'FINAL_FIELD':
            proof = final_decision_evidence(report, target, base=base, spec_pair_authority=spec_pairs)
            if (item['verdict'] == 'APPROVE' and proof.get('verified_datasheets') is True
                    and proof['final_proof']['method'] == 'FINAL_MEDIA'):
                from product_mvp.operator.agent_datasheets import require_attachments
                require_attachments(store.reports.root.parent, base, target, proof['final_proof'])
            if item['verdict'] == 'APPROVE' and target.get('label') in ('Image', 'Images') and proof.get('final_proof'):
                photo_work = photo_work or load_photo_work(connection, base['projectId'])
                if code := photo_work_refusal(photo_work, report, target):
                    raise ValueError(code)
            if target.get('label') == 'Image':
                proof['primary_image_sha256'] = primary_image_sha256(base, target.get('rowId'))
            evidence[item['targetKey']] = proof
            if item['verdict'] == 'APPROVE':
                originals.update(proof.get('verified_gallery_refs', ()))
    if originals:
        from product_mvp.operator.agent_gallery_retained import require_originals
        rows = {base['reviewTargets'][key]['rowId'] for key in originals}
        for item in verdicts:
            if item['rowId'] not in rows or item['verdict'] not in ('APPROVE', 'REJECT'):
                continue
            if (item['kind'] in ('IDENTITY', 'SOURCE_APPLICABILITY')
                    or (item['kind'] == 'ASSET' and item['verdict'] == 'REJECT'
                        and base['reviewTargets'][item['targetKey']]['value'].get('role') == 'PRIMARY_IMAGE')):
                raise ValueError('GALLERY_PREREQUISITES_MUST_BE_CURRENT')
        replay = (envelope or {}).get('_galleryReplay')
        require_originals(store, connection, base, sorted(originals), replay=replay,
                          **({'product_media': product_media} if product_media else {}))
    return evidence


def import_approval_batch(store, batch, *, authorized_project_id, command_id, resolve_policy_evidence=None):
    """Persist one current batch using the same transaction as every child decision.

    Only the local worker command calls this method. The optional resolver is
    server code that resolves FINAL and primary image input on this connection.
    """
    from psycopg.types.json import Jsonb

    from product_mvp.operator.actor import ReviewActor, bind_actor
    from product_mvp.operator.review import decorate
    from product_mvp.operator.store import OperatorConflictError, _review_run_id
    from product_mvp.operator.workflow import group_locked, lock

    if not authorized_project_id or batch.project_id != authorized_project_id:
        raise ValueError('Approver import is outside the configured project')
    _review_run_id(batch.run_id, 'run_id')
    actor = ReviewActor('AI_AGENT', batch.actor_id)
    key = _receipt_key(command_id)
    identity = {'format': IMPORT_RECEIPT, 'batchSha256': batch.digest,
                'projectId': batch.project_id, 'actorKind': actor.kind, 'actorId': actor.actor_id}
    with store.connect() as connection:
        repeatable = lock(connection, batch.run_id)
        prior = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (batch.run_id, key),
        ).fetchone()
        if prior:
            if prior[0] != identity:
                raise OperatorConflictError('Approver command ID already used for a different batch')
            return {**prior[1], 'idempotentReplay': True}

        guard = store._final_base_guard(connection, batch.run_id) if repeatable else None
        envelope = store._envelope(connection, batch.run_id,
                                  **({'_base_guard': guard} if guard is not None else {}))
        store._require_current_member(connection, batch.run_id, envelope, head=True, _base_guard=guard)
        report = decorate(envelope, store._events(connection, batch.run_id))
        if resolve_policy_evidence is None:
            evidence = _policy_evidence(store, connection, report, batch.verdicts, envelope=envelope)
        else:
            evidence = resolve_policy_evidence(connection, report)
        plan = plan_approval_batch(batch, report, authorized_project_id=authorized_project_id,
                                   policy_evidence=evidence, document_storage_root=store.reports.root.parent)
        # This scope contains only independent decisions on an already validated FINAL.
        # Each append still checks the live latest decision and seals the same evidence.
        final_only = (repeatable and report.get('reportKind') == 'FINAL_REVIEW'
                      and report.get('sourceCurrent') is True and not plan.source_groups
                      and bool(plan.decisions) and all(item['kind'] == 'FINAL_FIELD' for item in batch.verdicts))
        group_commands = [_source_group_request(group, batch, key) for group in plan.source_groups]
        decision_ids = []
        for command in group_commands:
            child = group_locked(store, connection, batch.run_id, bind_actor(command, actor), repeatable=repeatable)
            decision_ids.extend(child['decisionIds'])
        for item in plan.decisions:
            prepared = _decision_request(item, batch, key)
            primary = (evidence or {}).get(item['targetKey'], {}).get('primary_image_sha256')
            if primary is not None:
                prepared['agent_primary_image_sha256'] = primary
            command = bind_actor(prepared, actor)
            child = store._append_decision_locked(connection, batch.run_id, command, repeatable=repeatable,
                **({'_final_batch_envelope': envelope} if final_only else {}))
            decision_ids.append(child['decisionId'])

        annotations = [{field: item[field] for field in (
            'targetKey', 'rowId', 'verdict', 'reasonCode', 'reasonUk', 'expectedRevision', 'expectedDecisionId',
            'passReasonCodes',
        ) if field in item} for item in plan.annotations]
        if final_only:
            guard = store._final_base_guard(connection, batch.run_id)
            fresh = store._envelope(connection, batch.run_id, _base_guard=guard)
            store._require_current_member(connection, batch.run_id, fresh, head=True, _base_guard=guard)
            events = store._events(connection, batch.run_id)
            projected = decorate(fresh, events)
            if (fresh['revisionSha256'] != batch.run_revision or projected.get('sourceCurrent') is not True
                    or projected.get('sourceBinding') != report.get('sourceBinding')):
                raise OperatorConflictError('FINAL evidence or source binding changed during approver import')
            fresh_evidence = (_policy_evidence(store, connection, projected, batch.verdicts)
                              if resolve_policy_evidence is None else resolve_policy_evidence(connection, projected))
            if fresh_evidence != evidence or any(
                projected['currentDecisions'].get(item['targetKey'], {}).get('decisionId') != decision_id
                for item, decision_id in zip(plan.decisions, decision_ids, strict=True)
            ):
                raise OperatorConflictError('FINAL decision state changed during approver import')
        elif annotations and decision_ids:
            projected = decorate(envelope, store._events(connection, batch.run_id))
            for note in annotations:
                target = projected['reviewTargets'].get(note['targetKey'])
                if (target and target.get('kind') == 'SOURCE_FACT'
                        and target.get('sourceApprovalId') in decision_ids):
                    note['projectedRevision'] = target['revisionSha256']
        from .photo_work import flaws_of
        # Also from the lines left to a person: a wrong size on the photo is exactly such a line.
        parts = {row['rowId']: row['partNumber'] for row in report['rows']}
        flaws = [found for item in batch.verdicts
                 if (found := flaws_of(item, report['reviewTargets'][item['targetKey']], parts.get(item['rowId']))) is not None]
        receipt = {**identity, 'runId': batch.run_id, 'reviewRevision': batch.run_revision,
                   'commandId': command_id, 'decisionIds': decision_ids, 'annotations': annotations,
                   **({'photoFlaws': flaws} if flaws else {}), 'idempotentReplay': False}
        connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
            VALUES (%s,%s,%s,%s)''', (batch.run_id, key, Jsonb(identity), Jsonb(receipt)))
        return receipt


def project_review_annotations(connection, report):
    # Attach a stored reason only to its unchanged question.
    questions = {q['targetKey']: q for q in report.get('reviewQueue', {}).get('questions', ())}
    if not questions or report.get('currentAuthority') is False:
        return
    receipts = connection.execute(
        '''SELECT request_payload,receipt FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s AND receipt->'annotations'<>'[]'::jsonb
           ORDER BY id''',
        (report['runId'], IMPORT_RECEIPT),
    )
    for request, receipt in receipts:
        if (request.get('format') != IMPORT_RECEIPT or request.get('projectId') != report['projectId']
                or request.get('actorKind') != 'AI_AGENT'
                or any(receipt.get(key) != request.get(key) for key in ('projectId', 'actorKind', 'actorId'))):
            continue
        for item in receipt.get('annotations', ()):
            question = questions.get(item['targetKey'])
            if (question is not None and question['rowId'] == item['rowId']
                    and question['expectedDecisionId'] == item['expectedDecisionId']
                    and question['expectedRevision'] == item.get('projectedRevision', item['expectedRevision'])):
                question['agentReview'] = {key: item[key] for key in ('verdict', 'reasonCode', 'reasonUk')}
                question['agentReview']['actorId'] = receipt['actorId']
