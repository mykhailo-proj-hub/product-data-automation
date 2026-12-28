"""Local worker entry point for ADR 0051. The default is a read-only plan."""
import argparse
import json

from .carry_publication import publish


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorized-project', required=True)
    parser.add_argument('--predecessor', required=True)
    parser.add_argument('--successor', required=True)
    parser.add_argument('--command-id', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    from product_mvp.config import get_settings
    from .postgres import PostgresOperatorStore
    s = get_settings()
    store = PostgresOperatorStore(s.storage_root, s.database_url.get_secret_value(), settings=s)
    result = publish(store, args.authorized_project, args.predecessor, args.successor,
                     args.command_id, apply=args.apply)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
