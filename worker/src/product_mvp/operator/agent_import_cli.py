"""Import a fresh product-approver batch on the local worker."""
import json
from pathlib import Path

from product_mvp.operator.agent_import import _receipt_key, import_approval_batch, read_approval_batch


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description='Import a fresh product-approver batch on the local worker.')
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--verdicts', required=True, type=Path)
    parser.add_argument('--authorized-project', required=True)
    parser.add_argument('--command-id', required=True)
    parser.add_argument('--apply', action='store_true',
                        help='Record this batch in the configured local review store')
    args = parser.parse_args(argv)
    batch = read_approval_batch(args.manifest, args.verdicts)
    if batch.project_id != args.authorized_project:
        raise ValueError('Approver import is outside the configured project')
    _receipt_key(args.command_id)
    if not args.apply:
        result = {'state': 'FILE_VALIDATED', 'runId': batch.run_id, 'projectId': batch.project_id,
                  'batchSha256': batch.digest, 'questions': len(batch.verdicts)}
    else:
        from product_mvp.config import get_settings
        from product_mvp.operator.postgres import PostgresOperatorStore

        settings = get_settings()
        store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
        result = import_approval_batch(store, batch, authorized_project_id=args.authorized_project,
                                       command_id=args.command_id)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
