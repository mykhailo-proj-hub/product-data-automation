"""Stage reviewed AL30 estimate receipts from one exact local evidence packet."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from product_mvp.operator.al30_estimate_records import stage_reviewed_estimates
from product_mvp.operator.agent_import import _object


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packet', required=True, type=Path)
    parser.add_argument('--reviewed-sha256', required=True)
    parser.add_argument('--expected-revision', required=True)
    parser.add_argument('--apply', required=True, action='store_true')
    args = parser.parse_args(argv)
    packet_bytes = args.packet.read_bytes()
    packet_sha256 = sha256(packet_bytes).hexdigest()
    if packet_sha256 != args.reviewed_sha256:
        parser.error('Packet bytes differ from the reviewed SHA256')
    packet = _object(packet_bytes.decode('utf-8-sig'), 'Reviewed AL30 measurements')

    from product_mvp.config import get_settings
    from product_mvp.operator.postgres import PostgresOperatorStore

    settings = get_settings()
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    result = stage_reviewed_estimates(store, packet, packet_sha256=packet_sha256,
                                      expected_revision=args.expected_revision)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
