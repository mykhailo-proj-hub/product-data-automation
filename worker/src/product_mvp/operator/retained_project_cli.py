"""Local console for the installation owner's sealed-project workflow."""
import json
import re
import sys

import psycopg

from product_mvp.collection.blobs import BlobStore
from product_mvp.collection.contracts import digest
from product_mvp.collection.grant_cli import CodeParser
from product_mvp.collection import project_retention, retained_processing_core
from product_mvp.collection.project_retention import _require as require_approval
from product_mvp.collection.retained_processing_core import _authorization_ref, _read_receipt, valid_until
from product_mvp.config import Settings
from product_mvp.evidence.archive import SourceArchive
from product_mvp.evidence.retained import ARCHIVE_STORES
from . import retained_project

# Both kinds of 30-day approval: how each names its receipts and how it is renewed.
OWNERS = {
    project_retention.FORMAT: (project_retention._key, project_retention.renew),
    retained_processing_core.FORMAT: (
        lambda project, receipt: lambda purpose: retained_processing_core._receipt_id(project, receipt['manifestSha256'], purpose),
        retained_processing_core.renew),
}


def parser():
    cli = CodeParser(description=__doc__, allow_abbrev=False)
    actions = cli.add_subparsers(dest='action', required=True)
    for name in ('manifest', 'authorize', 'advance'):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument('--project', required=True)
        action.add_argument('--predecessor-run-id', required=True, type=int)
        if name == 'authorize':
            action.add_argument('--manifest-sha256', required=True)
            action.add_argument('--request-id', required=True)
            action.add_argument('--request-version', required=True, type=int)
            action.add_argument('--decision-ref', required=True)
            action.add_argument('--owner-words', required=True)
            action.add_argument('--confirm', action='store_true')
        elif name == 'advance':
            action.add_argument('--authorization-id', required=True)
            action.add_argument('--authorization-sha256', required=True)
    for name in ('approvals', 'renew'):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument('--project', required=True)
        if name == 'renew':
            action.add_argument('--authorization-id', required=True)
            action.add_argument('--authorization-sha256', required=True)
            action.add_argument('--number', required=True, type=int)
            action.add_argument('--decision-ref', required=True)
            action.add_argument('--owner-words', required=True)
            action.add_argument('--confirm', action='store_true')
    return cli


def approvals(db, project):
    """Every re-read approval of one project with its real end, renewals included."""
    now = db.execute('SELECT clock_timestamp()').fetchone()[0]
    result = []
    for receipt, in db.execute('''SELECT body FROM m02_http_admin_receipts WHERE project_id=%s
            AND body->>'format'=ANY(%s) ORDER BY body->>'installedAt',command_id''', (project, list(OWNERS))).fetchall():
        until, number = valid_until(db, project, receipt, OWNERS[receipt['format']][0](project, receipt))
        revoked = _read_receipt(db, project, OWNERS[receipt['format']][0](project, receipt)('revoke')) is not None
        result.append({**_authorization_ref(receipt), 'format': receipt['format'], 'validUntil': until.isoformat(),
                       'daysLeft': (until - now).days, 'revoked': revoked, 'nextRenewalNumber': number})
    return result


def execute(args):
    settings = Settings()
    with psycopg.connect(settings.database_url.get_secret_value()) as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
        if args.action == 'approvals':
            return {'approvals': approvals(db, args.project)}
        if args.action == 'renew':
            reference = {'authorizationId': args.authorization_id, 'sha256': args.authorization_sha256}
            known = [a for a in approvals(db, args.project) if {k: a[k] for k in reference} == reference]
            require_approval(len(known) == 1)
            decision = {'actorKind': 'HUMAN', 'purpose': 'RETAINED_PROCESSING_RENEWAL', 'projectId': args.project,
                        'authorizationRef': reference, 'number': args.number,
                        'decisionRef': args.decision_ref, 'ownerWords': args.owner_words}
            print(json.dumps({'renewal': decision, 'current': known[0]}), flush=True)
            require_approval(args.confirm)
            return {'renewal': OWNERS[known[0]['format']][1](db, args.project, reference, decision)}
        options = dict(settings=settings, project=args.project, predecessor_run_id=args.predecessor_run_id,
                       blobs=BlobStore(settings.collection_storage_root),
                       archive=SourceArchive(settings.storage_root / ARCHIVE_STORES[0]))
        if args.action == 'advance':
            ref = {'authorizationId': args.authorization_id, 'sha256': args.authorization_sha256}
            runs = retained_project.advance(db, **options, authorization_ref=ref)
            return {'successorRunIds': runs}
        manifest = retained_project.manifest(db, **options)
        sha = digest(manifest)
        if args.action == 'manifest':
            return {'manifest': manifest, 'manifestSha256': sha}
        request = manifest['requestRef']
        require_approval((manifest['projectId'], request['requestId'], request['requestVersion'], sha)
                         == (args.project, args.request_id, args.request_version, args.manifest_sha256))
        decision = {'projectId': args.project, 'manifestSha256': args.manifest_sha256,
                    'decisionRef': args.decision_ref, 'ownerWords': args.owner_words,
                    'actorKind': 'HUMAN', 'purpose': 'RETAINED_PROCESSING'}
        print(json.dumps({'approval': {**decision, 'requestRef': request, 'rowCount': manifest['rowCount'],
                                      'parts': manifest['parts'], 'restoreGeneration': manifest['restoreGeneration']}}),
              flush=True)
        require_approval(args.confirm)
        return {'authorizationRef': retained_project.authorize(db, **options, decision=decision)}


def main(argv=None):
    try:
        result = execute(parser().parse_args(argv))
    except KeyboardInterrupt:
        print(json.dumps({'code': 'INTERRUPTED'}), file=sys.stderr)
        return 130
    except Exception as error:
        code = getattr(error, 'code', None)
        if code is None and type(error) is ValueError:
            code = str(error)
        if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', code):
            code = 'ADMINISTRATION_UNAVAILABLE'
        print(json.dumps({'code': code}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0
