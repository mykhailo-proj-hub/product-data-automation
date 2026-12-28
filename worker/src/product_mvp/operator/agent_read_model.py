"""Export a local read-only snapshot for product-approver passes."""
import argparse
import json
from pathlib import Path

from product_mvp.operator.source_binding import binding


def prepare_agent_read_model(report):
    if report.get('decisionBackend') != 'POSTGRESQL' or report.get('currentAuthority') is False:
        raise ValueError('A current DB-backed review model is required')
    if report.get('reportKind') == 'FINAL_REVIEW':
        return report
    return {**report, 'agentBaseBinding': binding(report)}


def main(argv=None):
    from product_mvp.config import get_settings
    from product_mvp.operator.postgres import PostgresOperatorStore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    settings = get_settings()
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    report = prepare_agent_read_model(store.read_run(args.run_id))
    with args.out.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, sort_keys=True, allow_nan=False)


if __name__ == '__main__':
    main()
