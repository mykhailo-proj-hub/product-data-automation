"""Attest or stage one independently checked AL30 specification row locally."""
import argparse
import json
from pathlib import Path

from product_mvp.operator.agent_import import _object
from product_mvp.operator.al30_spec_pairs import attestation, stage_pairs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload', required=True, type=Path)
    parser.add_argument('--reviewed-sha256', required=True)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--attest-only', action='store_true')
    operation.add_argument('--apply', action='store_true')
    parser.add_argument('--attestation-sha256')
    args = parser.parse_args(argv)
    payload = _object(args.payload.read_text(encoding='utf-8-sig'), 'Reviewed AL30 specification row')
    if args.attest_only:
        result = {'attestationSha256': attestation(payload, args.reviewed_sha256)}
    else:
        if not args.attestation_sha256:
            parser.error('--apply requires the independent review attestation')
        from product_mvp.config import get_settings
        from product_mvp.operator.postgres import PostgresOperatorStore
        settings = get_settings()
        store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
        result = stage_pairs(store, payload, args.reviewed_sha256, args.attestation_sha256)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
