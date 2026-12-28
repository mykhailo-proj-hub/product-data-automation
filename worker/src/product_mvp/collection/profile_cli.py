"""Write the collection settings file of this installation for the owner to read. Installs and grants nothing.

The file goes to product-mvp-collection-admin, which checks it again and activates it.
"""
import argparse
import json
from pathlib import Path
import re
import sys

from .contracts import CollectionError, digest


def parser():
    result = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    result.add_argument('--output', required=True, type=Path, help='New file; an existing one is never replaced')
    result.add_argument('--catalog', action='store_true', help='Allow catalog JSON pages')
    result.add_argument('--item-data', type=Path, metavar='FILE',
                        help='Reviewed description of a site that gives item specifications only on POST')
    result.add_argument('--limit', action='append', default=[], metavar='NAME=NUMBER',
                        help='Lower one resource limit, e.g. requestRequestsCap=40; never above the ceiling')
    return result


def build(args, *, storage_root_id, composition):
    from .html_causal_policy import VERSION
    from .profiles import http_mvp_profiles, validate_profiles

    profiles = http_mvp_profiles(code_sha256=composition.code_sha256, dependencies_sha256=composition.dependencies_sha256,
                                 storage_root_id=storage_root_id, causal_policy=VERSION, catalog=args.catalog,
                                 item_data=args.item_data and json.loads(args.item_data.read_text(encoding='utf-8')))
    profiles['RESOURCE']['originStartIntervalMilliseconds'] = 5050  # The slowest pause the sites have needed so far.
    for item in args.limit:
        name, separator, number = item.partition('=')
        current = profiles['RESOURCE'].get(name)
        if not separator or type(current) is not int or not number.isdecimal():
            raise ValueError('UNKNOWN_RESOURCE_LIMIT')
        if name == 'originStartIntervalMilliseconds':
            if int(number) < current:
                raise ValueError('PAUSE_CANNOT_BE_SHORTER')
        elif int(number) > current:
            raise ValueError('LIMIT_ABOVE_CEILING')
        profiles['RESOURCE'][name] = int(number)
    return validate_profiles(profiles)


def main(argv=None):
    args = parser().parse_args(argv)
    from product_mvp.config import Settings
    from .composition import inspect_composition
    try:
        profiles = build(args, storage_root_id=Settings().collection_storage_root_id, composition=inspect_composition())
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(profiles, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
    except (CollectionError, ValueError, OSError) as error:
        code = getattr(error, 'code', None) or ('OUTPUT_FILE_UNAVAILABLE' if isinstance(error, OSError) else str(error))
        if not re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', str(code)):
            code = 'SETTINGS_UNAVAILABLE'  # A settings error can quote addresses and passwords.
        print(json.dumps({'code': code}), file=sys.stderr)
        return 2
    print(json.dumps({'output': str(args.output), 'sha256': digest(profiles), 'installed': False,
                      'limits': {key: value for key, value in profiles['RESOURCE'].items() if type(value) is int}}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
