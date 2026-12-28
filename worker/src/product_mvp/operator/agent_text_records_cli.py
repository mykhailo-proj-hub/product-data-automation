"""Stage independently reviewed text locally for one current source revision."""
from pathlib import Path

from product_mvp.operator.agent_text import digest
from product_mvp.operator.agent_text_records import reviewed_text_attestation, stage_reviewed_text


def main(argv=None):
    import argparse
    import json

    from product_mvp.operator.agent_import import _object

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload', required=True, type=Path)
    for label in ('run-id', 'authorized-project', 'expected-revision', 'reviewed-sha256', 'skill-version', 'model'):
        parser.add_argument('--' + label, required=True)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--attest-only', action='store_true', help='Bind the digest supplied by the independent checker')
    operation.add_argument('--apply', action='store_true', help='Stage a text record in the local review store')
    parser.add_argument('--attestation-sha256')
    args = vars(parser.parse_args(argv))
    payload = _object(args.pop('payload').read_text(encoding='utf-8-sig'), 'Reviewed text')
    args.pop('apply')
    if args.pop('attest_only'):
        if args.pop('attestation_sha256') is not None or digest(payload) != args['reviewed_sha256']:
            parser.error('The payload must match the independent review digest')
        result = {'attestationSha256': reviewed_text_attestation(
            run_id=args['run_id'], project_id=args['authorized_project'], review_revision=args['expected_revision'],
            reviewed_sha256=args['reviewed_sha256'], skill_version=args['skill_version'], model=args['model'],
        )}
    else:
        if args['attestation_sha256'] is None:
            parser.error('--apply requires --attestation-sha256 from the independent reviewer')
        from product_mvp.config import get_settings
        from product_mvp.operator.postgres import PostgresOperatorStore

        settings = get_settings()
        store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
        result = stage_reviewed_text(store, payload=payload, **args)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
