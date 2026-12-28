"""Verify a reviewed omission of one exact row's unproved Description or Image."""
from product_mvp.fields.automatic import conflict_fields, vetoes
from product_mvp.operator.agent_datasheets import _page_urls
from product_mvp.operator.source_review import binding, source_options

FIELDS = frozenset({'Description', 'Image'})


def unresolved_image_rows(connection, report):
    """Rows whose photo request was sent, or may have been, with no known outcome.

    A later package lists such a photo only as "not retained", so the answer comes
    from the project's collection history. Only a photo of the same address stored
    for the same row settles it. Owner decision 23.12: an unknown outcome never proves absence.
    """
    ids = {(row.get('bridge') or {}).get('rowId'): row['rowId'] for row in report.get('rows', [])}
    ids.pop(None, None)
    if not ids:
        return []
    found = connection.execute('''SELECT DISTINCT b.row_id FROM m02_work_items w
        JOIN m02_http_work_bindings b ON b.project_id=w.project_id AND b.request_id=w.request_id
            AND b.request_version=w.request_version AND b.work_id=w.work_id
        WHERE w.project_id=%s AND b.row_id=ANY(%s) AND w.body->>'materialClass'='IMAGE'
            AND w.state IN ('RUNNING','RECONCILIATION_REQUIRED')
            AND NOT EXISTS (SELECT 1 FROM m02_work_items d JOIN m02_http_work_bindings e
                ON e.project_id=d.project_id AND e.request_id=d.request_id
                    AND e.request_version=d.request_version AND e.work_id=d.work_id
                WHERE d.project_id=w.project_id AND e.row_id=b.row_id AND d.state='SUCCEEDED'
                AND d.body->>'materialClass'='IMAGE'
                AND d.body->'addressRef'->>'exactSha256'=w.body->'addressRef'->>'exactSha256')''',
        (report['projectId'], list(ids))).fetchall()
    return sorted(ids[r[0]] for r in found)


def raised_required_fields(connection, report):
    """Columns the operator raised to REQUIRED: the same rule as the export contract."""
    record = connection.execute('SELECT schema_payload FROM input_snapshots WHERE id=%s',
                                (report['inputSnapshotId'],)).fetchone()
    bindings = ((record[0] if record else {}).get('m01') or {}).get('columnPolicy', {}).get('bindings', [])
    return sorted({b['canonicalField'] for b in bindings if b.get('canonicalField')
                   and b.get('effectiveRole') == 'REQUIRED' and b.get('baseRole') != 'REQUIRED'})


# Guard marker: task 1050, owner 21.12 «Лишати порожніми». Claude review pending.
def available(base, row, name):
    if (name not in FIELDS or base.get('currentAuthority') is False
            or row.get('identityStatus') != 'EXACT' or row.get('errorCode')
            or row.get('status') in {'HOLD', 'REJECTED', 'STOPPED'}
            or row.get('rowNotFound', {}).get('valid') or row.get('rowLeaveEmpty', {}).get('valid')):
        return False
    _, _, approvals, current = source_options(base, row)
    targets = base['reviewTargets']
    if (not current or len(_page_urls(base, row)) != 1
            or not any(targets[k]['kind'] == 'IDENTITY'
                       and targets[k].get('value') == row['partNumber'] for k in approvals)):
        return False
    blocked, stopped = vetoes(base, row)
    if stopped or name in blocked or name in conflict_fields(base, row):
        return False
    if (row.get('automaticFields', {}).get(name, {}).get('status') in {'ACCEPTED', 'HOLD'}
            or any(f.get('name') == name and (f.get('automaticAccepted') or f.get('status') == 'HOLD')
                   for f in row['fields'])):
        return False
    for key, event in base['currentDecisions'].items():
        target = targets.get(key, {})
        if (target.get('rowId') != row['rowId'] or target.get('canApprove') is not True
                or event.get('action') != 'APPROVE'
                or event.get('revisionSha256') != target.get('revisionSha256', base['reviewRevision'])):
            continue
        if (target.get('kind') in {'FIELD', 'SOURCE_FACT', 'SOURCE_FACT_SPAN', 'CORRECTION', 'PDF_CELL'}
                and target.get('label') == name):
            return False
        if name == 'Image' and target.get('kind') == 'ASSET':
            asset = target.get('value') or {}
            if asset.get('role', 'PRIMARY_IMAGE') == 'PRIMARY_IMAGE' and asset.get('mimeType', '').startswith('image/'):
                return False
    return True


def eligible(report, target, field, base):
    proof = field.get('finalProof') or {}
    name, rid = target.get('label'), target.get('rowId')
    if (name not in FIELDS or not base or report.get('sourceCurrent') is not True
            or report.get('currentAuthority') is False or report.get('projectId') != base.get('projectId')
            or target.get('canApprove') is not True or field.get('finalEligible') is not True
            or target.get('value') != '' or field.get('value') != '' or proof.get('method') != 'FINAL_EMPTY'
            or not (report.get('proposalSourceBinding') == report.get('sourceBinding')
                    == proof.get('sourceBinding') == binding(base))):
        return False
    rows = [r for r in base['rows'] if r['rowId'] == rid]
    choices = [c for c in report.get('proposal', {}).get('choices', ())
               if c.get('rowId') == rid and c.get('field') == name]
    if len(rows) != 1 or len(choices) != 1 or name in conflict_fields(report, rows[0]):
        return False
    # Checked per row at approval and export, never while FINAL is built: a changed
    # FINAL body would make the approvals of every other row stale.
    if name == 'Image' and rid in base.get('unresolvedImageRows', ()):
        return False
    reason = choices[0].get('reason')
    return (choices[0].get('kind') == 'EMPTY' and isinstance(reason, str) and bool(reason.strip())
            and proof.get('exception') == {'kind': 'CONDITIONAL_EMPTY', 'reason': reason}
            and available(base, rows[0], name))
