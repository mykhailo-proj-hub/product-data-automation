"""Local CLI for reviewed, signed-off measurement packets."""
from pathlib import Path
import json

from .agent_measurement_records import stage


def main(argv=None):
    import argparse
    from product_mvp.config import get_settings
    from .postgres import PostgresOperatorStore

    p = argparse.ArgumentParser(description='Stage a reviewed measurement record on a local worker.')
    p.add_argument('--record', type=Path, required=True)
    p.add_argument('--authorized-project', required=True)
    p.add_argument('--approved-order-sha256')
    p.add_argument('--apply', action='store_true')
    args = p.parse_args(argv)
    cfg = get_settings()
    store = PostgresOperatorStore(cfg.storage_root, cfg.database_url.get_secret_value(), settings=cfg)
    print(json.dumps(stage(store, json.loads(args.record.read_bytes()), authorized_project=args.authorized_project,
                           approved_order_sha256=args.approved_order_sha256, apply=args.apply)))


if __name__ == '__main__':
    main()
