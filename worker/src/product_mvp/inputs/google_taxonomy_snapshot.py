"""Validate a retained Google taxonomy and write an immutable runtime snapshot."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import re


SOURCE = 'https://www.google.com/basepages/producttype/taxonomy.en-US.txt'
FIELD = 'Google Product Category'
VERSION_LINE = '# Google_Product_Taxonomy_Version:'
# The installed JSON contains the raw UTF-8 and the normalized paths.
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024


def taxonomy_document(raw):
    if not 0 < len(raw) <= 4 * 1024 * 1024:
        raise ValueError('Taxonomy is empty or exceeds the raw size limit')
    lines = raw.decode('utf-8-sig').splitlines()
    version = 'UNKNOWN'
    if lines and lines[0].startswith(VERSION_LINE):
        token = lines.pop(0).removeprefix(VERSION_LINE).strip()
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', token):
            version = token
        elif token:
            raise ValueError('Unsafe taxonomy version')
    if not lines:
        raise ValueError('Taxonomy contains no paths')
    observed = set()
    for path in lines:
        segments = path.split(' > ')
        if any(not segment or segment != segment.strip() or {'<', '>'} & set(segment)
               or any(ord(char) < 32 for char in segment) for segment in segments):
            raise ValueError('Invalid or empty taxonomy path segment')
        if path in observed:
            raise ValueError('Duplicate taxonomy path')
        observed.add(path)
    if any(' > ' in path and path.rsplit(' > ', 1)[0] not in observed for path in observed):
        raise ValueError('Taxonomy parent path is absent from the retained data')
    return {'field': FIELD, 'version': version, 'sourceUrl': SOURCE, 'paths': lines}


def _verified_document(raw, receipt):
    raw_sha = sha256(raw).hexdigest()
    expected = f'200|text/plain|{SOURCE}|0'
    if (not isinstance(receipt, dict) or type(receipt.get('curlExit')) is not int
            or receipt['curlExit'] != 0 or str(receipt.get('result', '')).lower() != expected.lower()
            or receipt.get('sha256') != raw_sha or not receipt.get('receivedAt')):
        raise ValueError('Retained response does not bind a successful exact source fetch')
    return taxonomy_document(raw)


def installed_document(snapshot, catalog_id):
    raw = snapshot.get('raw')
    if not isinstance(raw, str):
        raise ValueError('Verified taxonomy import receipt required')
    document = _verified_document(raw.encode('utf-8'), snapshot.get('receipt'))
    if (any(snapshot.get(key) != value for key, value in document.items())
            or catalog_id != f'gpc-en-us-{document["version"]}'):
        raise ValueError('Taxonomy snapshot differs from the verified import')
    return document


def build(raw, receipt, root):
    document = _verified_document(raw, receipt)
    catalog_id = f'gpc-en-us-{document["version"]}'
    directory = root / 'config' / 'taxonomies'
    directory.mkdir(parents=True, exist_ok=True)
    location = directory / f'{catalog_id}.json'
    snapshot = {**document, 'raw': raw.decode('utf-8'),
                'receipt': {key: receipt[key] for key in ('curlExit', 'result', 'sha256', 'receivedAt')}}
    encoded = (json.dumps(snapshot, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    with location.open('xb') as stream:
        stream.write(encoded)
    return {'catalogId': catalog_id, 'path': str(location), 'version': document['version'],
            'paths': len(document['paths']), 'receivedAt': receipt['receivedAt'], 'sourceUrl': SOURCE,
            'rawSha256': receipt['sha256'], 'snapshotSha256': sha256(encoded).hexdigest(), 'active': False}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('raw', type=Path)
    parser.add_argument('receipt', type=Path)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_text(encoding='utf-8-sig'))
    print(json.dumps(build(args.raw.read_bytes(), receipt, args.root), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
