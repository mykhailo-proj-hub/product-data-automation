"""Local-only two-pass import of an explicitly requested row omission."""
from copy import deepcopy
from pathlib import Path

from .actor import ReviewActor
from .agent_import import _object, _text
from .agent_row_review import attribution


def import_omission(store, reviews, *, authorized_project_id, command_id):
    from .row_leave_empty import _append
    reviews = deepcopy(reviews)
    audit = attribution(reviews, authorized_project_id)
    actor = ReviewActor(audit['actorKind'], audit['actorId'])
    pins = reviews[0]['target']
    body = dict(requestId=command_id, runtimeRunId=pins.get('runtimeRunId'),
                expectedRevision=pins.get('expectedRevision'))
    return _append(store, authorized_project_id, _text(pins, 'rowId'), body, actor.actor_id,
                   actor_kind=actor.kind, reviews=reviews)


def main(argv=None):
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evaluator', required=True, type=Path)
    parser.add_argument('--checker', required=True, type=Path)
    parser.add_argument('--authorized-project', required=True)
    parser.add_argument('--command-id', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    reviews = [_object(path.read_text(encoding='utf-8-sig'), 'Omission review')
               for path in (args.evaluator, args.checker)]
    if args.apply:
        from product_mvp.config import get_settings
        from .postgres import PostgresOperatorStore
        settings = get_settings()
        store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
        result = import_omission(store, reviews, authorized_project_id=args.authorized_project, command_id=args.command_id)
    else:
        result = dict(state='PASSES_MATCH', **attribution(reviews, args.authorized_project))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
