"""Local installation-owner command to resume an exact HTTPS origin."""
import argparse
import json

import psycopg

from .origin_circuit import resume
from .production import host_clock_sample


def main(argv=None):
    parser = argparse.ArgumentParser(description='Owner-only M02 origin resume')
    parser.add_argument('--database-url', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--expected-revision', type=int, required=True)
    parser.add_argument('--command-id', required=True)
    parser.add_argument('--evidence-ref', required=True)
    options = parser.parse_args(argv)
    with psycopg.connect(options.database_url, connect_timeout=5) as connection:
        receipt = resume(connection, options.origin, options.expected_revision, options.command_id,
                         options.evidence_ref, clock=host_clock_sample())
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == '__main__':
    main()
