"""Owner-only access-grant and source-role commands; existing admin library owns all mutations."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID

import psycopg

from .admin import read_receipt, require_administrator, set_access_grant, set_source_decision
from .contracts import CollectionError, digest, fail, project, sha256, strict_integer
from .sources import text, validate_grant, validate_source_decision

MAX_GRANT_BYTES = 32_000
RECEIPT_FIELDS = ('format', 'commandId', 'projectId', 'kind', 'grantId', 'version',
    'sha256', 'grantRevision', 'restoreGeneration', 'producerGeneration')


class CliError(ValueError):
    def __init__(self, code):
        self.code = code


class CodeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's usual message may echo a supplied value or pathname.
        raise CliError('INVALID_ARGUMENTS')


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--database-url-env', required=True, metavar='ENV_NAME')
    common.add_argument('--project', required=True)
    common.add_argument('--command-id', required=True)
    result = CodeParser(description=__doc__)
    commands = result.add_subparsers(dest='action', required=True, parser_class=CodeParser)
    grant = commands.add_parser('grant', parents=[common], help='Record an explicitly supplied grant version')
    grant.add_argument('--grant-file', required=True, type=Path)
    grant.add_argument('--expected-revision', required=True, type=int)
    revoke = commands.add_parser('revoke', parents=[common], help='Revoke the next version of one exact immutable grant')
    revoke.add_argument('--grant-id', required=True)
    revoke.add_argument('--expected-version', required=True, type=int)
    revoke.add_argument('--expected-revision', required=True, type=int)
    source = commands.add_parser('source', parents=[common], help='Record who the owner says this site is, e.g. MANUFACTURER')
    source.add_argument('--decision-file', required=True, type=Path)
    source.add_argument('--expected-revision', required=True, type=int)
    commands.add_parser('receipt', parents=[common], help='Inspect a historical access-grant or source-role receipt')
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CliError('INVALID_JSON')
        result[key] = value
    return result


def _nonfinite(value):
    raise CliError('INVALID_JSON')


def grant_file(path, validate=validate_grant):
    try:
        if not path.is_file():
            raise CliError('GRANT_FILE_UNAVAILABLE')
        with path.open('rb') as stream:
            raw = stream.read(MAX_GRANT_BYTES + 1)
    except OSError:
        raise CliError('GRANT_FILE_UNAVAILABLE') from None
    if len(raw) > MAX_GRANT_BYTES:
        raise CliError('INVALID_JSON')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_nonfinite)
    except (UnicodeError, ValueError, RecursionError):
        raise CliError('INVALID_JSON') from None
    body = validate(value)
    # A grant is withdrawn by its own command; a source role by its next version.
    if validate is validate_grant and body['revoked'] is not False:
        raise CliError('INVALID_GRANT_OPERATION')
    return body


def revoked_body(connection, project_id, grant_id, expected_version):
    # Select the explicit immutable predecessor, never whichever head is current
    # on a retry. set_access_grant still enforces current CAS/next-version rules.
    row = connection.execute("""SELECT body,body_sha256 FROM m02_http_access_versions
        WHERE project_id=%s AND grant_id=%s AND version=%s""",
        (project_id, grant_id, expected_version)).fetchone()
    if row is None:
        fail('GRANT_VERSION_NOT_FOUND', 'Exact immutable grant version required.', 404)
    if digest(row[0]) != row[1]:
        fail('CORRUPT_SOURCE_AUTHORITY', 'Immutable grant integrity failed.', 503)
    body = validate_grant(row[0])
    if body['grantId'] != grant_id or body['version'] != expected_version:
        fail('CORRUPT_SOURCE_AUTHORITY', 'Immutable grant identity failed.', 503)
    if body['revoked']:
        fail('GRANT_ALREADY_REVOKED', 'The specified immutable version is revoked.', 409)
    return {**body, 'version': expected_version + 1, 'revoked': True}


def receipt_view(body, project_id, command_id):
    kinds = {'ACCESS_GRANT': 'grantId', 'SOURCE_DECISION': 'sourceId'}
    identity = kinds.get(body.get('kind')) if isinstance(body, dict) else None
    fields = tuple(identity if key == 'grantId' else key for key in RECEIPT_FIELDS)
    if (identity is None or not set(fields) <= set(body)
            or body['format'] != 'M02_SOURCE_AUTHORITY_RECEIPT_V1'
            or body['projectId'] != project_id or body['commandId'] != command_id
            or not text(body[identity]) or not sha256(body['sha256'])
            or not strict_integer(body['version'], 1) or not strict_integer(body['grantRevision'], 1)
            or not strict_integer(body['producerGeneration'], 1) or not text(body['restoreGeneration'])):
        fail('INVALID_ACCESS_GRANT_RECEIPT', 'Verified access-grant receipt required.', 503)
    return {key: body[key] for key in fields}


def execute(args):
    project(args.project)
    try:
        command_id = str(UUID(args.command_id))
    except (ValueError, TypeError, AttributeError):
        raise CliError('INVALID_ARGUMENTS') from None
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', args.database_url_env):
        raise CliError('INVALID_DATABASE_ENV_NAME')
    database_url = os.environ.get(args.database_url_env)
    if not database_url or not database_url.strip():
        raise CliError('DATABASE_ENV_REQUIRED')
    if args.action != 'receipt' and not strict_integer(args.expected_revision):
        raise CliError('INVALID_ARGUMENTS')
    if args.action == 'revoke' and (not text(args.grant_id)
            or not strict_integer(args.expected_version, 1, 2**63 - 2)):
        raise CliError('INVALID_ARGUMENTS')
    supplied = (grant_file(args.grant_file) if args.action == 'grant' else
                grant_file(args.decision_file, validate_source_decision) if args.action == 'source' else None)
    # No Settings/.env fallback, authority provisioning, or automatic retries.
    with psycopg.connect(database_url, connect_timeout=5) as connection:
        if args.action == 'receipt':
            connection.execute('SET TRANSACTION READ ONLY')
        require_administrator(connection)
        if args.action == 'receipt':
            saved = read_receipt(connection, args.project, command_id)
            result = {'historical': True, 'receipt': receipt_view(saved['receipt'], args.project, command_id)}
        else:
            body = supplied if supplied is not None else revoked_body(
                connection, args.project, args.grant_id, args.expected_version)
            record = set_source_decision if args.action == 'source' else set_access_grant
            receipt = record(connection, args.project, body,
                expected_revision=args.expected_revision, command_id=command_id)
            result = {'receipt': receipt_view(receipt, args.project, command_id)}
    return result


def main(argv=None):
    try:
        result = execute(parser().parse_args(argv))
    except (CliError, CollectionError) as error:
        code = error.code if re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', error.code) else 'ADMINISTRATION_UNAVAILABLE'
        print(json.dumps({'code': code}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(json.dumps({'code': 'INTERRUPTED'}), file=sys.stderr)
        return 130
    except Exception:
        # Connection errors can contain credentials. A failed response does not
        # establish whether a commit happened; reconcile the same command ID.
        print(json.dumps({'code': 'ADMINISTRATION_UNAVAILABLE'}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
