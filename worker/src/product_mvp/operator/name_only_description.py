"""Derive a reviewed Description solely from the current approved FINAL Name."""
from html import escape

from product_mvp.fields.automatic import conflict_fields
from product_mvp.fields.text.policy import visible_text
from product_mvp.operator.agent_field_empty import available
from product_mvp.operator.source_binding import binding, digest

KIND = 'NAME_ONLY_DESCRIPTION'
METHOD = 'FINAL_' + KIND
REASON = 'DESCRIPTION_IS_NAME_ONLY'


def _pending_substantive_candidate(base, row):
    decisions = base['currentDecisions']
    targets = base['reviewTargets']
    for key, target in targets.items():
        value = target.get('value')
        if (target.get('rowId') != row['rowId'] or target.get('label') != 'Description'
                or target.get('kind') not in {'SOURCE_FACT', 'SOURCE_FACT_SPAN'}
                or target.get('canApprove') is not True
                or not isinstance(value, str) or not visible_text(value)):
            continue
        decision = decisions.get(key, {})
        if decision and decision.get('revisionSha256') == target.get('revisionSha256'):
            continue
        parent_key = target.get('sourceTargetKey')
        parent = targets.get(parent_key, {})
        approval = decisions.get(parent_key, {})
        if (parent.get('kind') == 'SOURCE_APPLICABILITY' and parent.get('rowId') == row['rowId']
                and parent.get('canApprove') is True and approval.get('action') == 'APPROVE'
                and approval.get('decisionId') == target.get('sourceApprovalId')
                and approval.get('revisionSha256') == parent.get('revisionSha256')):
            return True
    return False


def scope(base, row, choice):
    return (set(choice) == {'rowId', 'field', 'kind', 'expectedNameSha256', 'reason'}
            and choice['field'] == 'Description' and choice['kind'] == KIND
            and isinstance(choice['reason'], str) and bool(choice['reason'].strip())
            and available(base, row, 'Description')
            and not _pending_substantive_candidate(base, row))


def derive(row, choice):
    names = [field for field in row['fields'] if field['name'] == 'Name']
    if len(names) != 1:
        return None
    name, = names
    value = name.get('value')
    if (name.get('finalEligible') is not True or not isinstance(value, str) or not value.strip()
            or digest(value) != choice.get('expectedNameSha256')):
        return None
    return ('<p><strong>' + escape(value, quote=False) + '</strong></p>',
            {'nameValueSha256': digest(value), 'nameProofSha256': digest(name['finalProof']),
             'sources': name['finalProof'].get('sources', [])})


def approved_name(report, target, field, base):
    """Replay both the fallback scope and its current FINAL approval dependency."""
    rid = target.get('rowId')
    proof = field.get('finalProof') or {}
    if (not base or report.get('projectId') != base.get('projectId') or report.get('sourceCurrent') is not True
            or report.get('currentAuthority') is False or target.get('kind') != 'FINAL_FIELD'
            or target.get('label') != 'Description' or target.get('canApprove') is not True
            or field.get('finalEligible') is not True or proof.get('method') != METHOD
            or not (report.get('proposalSourceBinding') == report.get('sourceBinding')
                    == proof.get('sourceBinding') == binding(base))):
        return None
    base_rows = [r for r in base['rows'] if r['rowId'] == rid]
    rows = [r for r in report['rows'] if r['rowId'] == rid]
    choices = [c for c in report.get('proposal', {}).get('choices', ())
               if c.get('rowId') == rid and c.get('field') == 'Description']
    if (len(base_rows) != 1 or len(rows) != 1 or len(choices) != 1 or not scope(base, base_rows[0], choices[0])
            or {'Name', 'Description'} & conflict_fields(report, rows[0])):
        return None
    expected = derive(rows[0], choices[0])
    if (expected is None or expected[0] != field.get('value') or expected[0] != target.get('value')
            or any(proof.get(k) != v for k, v in expected[1].items())
            or proof.get('reasonCode') != REASON or proof.get('reason') != choices[0]['reason']):
        return None
    names = [(key, name) for key, name in report['reviewTargets'].items()
             if name.get('rowId') == rid and name.get('kind') == 'FINAL_FIELD' and name.get('label') == 'Name']
    if len(names) != 1:
        return None
    key, name_target = names[0]
    event = report['currentDecisions'].get(key, {})
    decision_id = event.get('decisionId')
    if (name_target.get('canApprove') is True and digest(name_target.get('value')) == proof['nameValueSha256']
            and event.get('action') == 'APPROVE' and type(decision_id) is int and decision_id > 0
            and report['latestDecisionIds'].get(key) == decision_id
            and event.get('revisionSha256') == report.get('reviewRevision')):
        return decision_id
    return None
