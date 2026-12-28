"""Stage the reviewed retained SOURCE_AL packet in the local AL30 database."""

import argparse
import json
from pathlib import Path

from product_mvp.operator.al30_source_records import stage_sources


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proof', required=True, type=Path)
    parser.add_argument('--expected-revision', required=True)
    parser.add_argument('--apply', required=True, action='store_true')
    args = parser.parse_args(argv)

    from product_mvp.config import get_settings
    from product_mvp.operator.postgres import PostgresOperatorStore
    settings = get_settings()
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    print(json.dumps(stage_sources(store, args.proof.read_bytes(), args.expected_revision)))


if __name__ == '__main__':
    main()
