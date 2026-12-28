"""Photos with flaws: what the looks found, the packet for the chat, and the copy that comes back (ADR 0071).

Owner 27.12.2026: «всі фото з такими вадами мають передаватись в ші, який буде це виконувати», «Так, будуй».
Local worker commands only: no network, no paid call, and no approval. A copy reaches the customer after a person
approves the Image or Images cell of a FINAL that names this copy.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from product_mvp.evidence.images import ImageProcessingError
from product_mvp.evidence.photo_copy import (MAX_COPY, MIME, checked_changes, make_copy, photo_pixels, png,
                                             starting_picture, store_copy)
from product_mvp.fields.value_format import ExportBlocked
from product_mvp.operator.photo_work import FORMAT, answer_for, flaws_on, load, open_flaws
from product_mvp.operator.source_binding import digest
from product_mvp.operator.store import OperatorConflictError, OperatorStoreError

PACKET = 'PHOTO_RETOUCH_PACKET_V1'


def _file(folder, name):
    return (folder / name).with_suffix('.json')


def _photos(report):
    """Every photo of the current items by content, with the items it belongs to."""
    from product_mvp.operator.photo_selection import excluded
    position = {(t['rowId'], t['position']): key for key, t in report['reviewTargets'].items() if t['kind'] == 'ASSET'}
    photos = {}
    for row in report['rows']:
        name = next((f.get('value') for f in row.get('fields', ()) if f.get('name') == 'Name'), None)
        for index, asset in enumerate(row.get('assets', ())):
            key = position.get((row['rowId'], index))
            if not str(asset.get('mimeType', '')).startswith('image/') or key is None or excluded(report, key):
                continue
            photo = photos.setdefault(asset['sha256'], {'asset': asset, 'items': []})
            photo['items'].append({'partNumber': row['partNumber'], 'name': name, 'role': asset.get('role'),
                                   'decision': report.get('currentDecisions', {}).get(key, {}).get('action')})
    return photos


def _original(storage_root, asset):
    from product_mvp.evidence.media import asset_body
    return asset_body(storage_root, {**asset, 'kind': 'image'})


def export_packet(report, work, storage_root, out, also=(), unasked=False):
    """Write the photos which wait for retouching: the picture, the items, the flaws and the program's own hints.

    ``unasked`` adds the photos nobody was asked about: approved by a person or before this question existed.
    """
    from product_mvp.evidence.images import photo_hints
    photos, waiting, never, unreadable = _photos(report), [], [], []
    if unknown := sorted(set(also) - set(photos)):
        raise OperatorStoreError('PHOTO_NOT_IN_THIS_RUN: ' + ', '.join(unknown))
    out.mkdir(parents=True)
    for sha, photo in photos.items():
        items = []
        for item in photo['items']:
            part = item['partNumber']
            silent = item['decision'] != 'REJECT' and (part, sha) not in work['asked'] and not flaws_on(work, part, sha) \
                and answer_for(work, part, sha) is None
            if silent:
                never.append({'sha256': sha, 'partNumber': part, 'filename': photo['asset']['filename']})
            if sha in also or silent and unasked or item['decision'] != 'REJECT' and open_flaws(work, part, sha):
                items.append({**item, 'flaws': flaws_on(work, part, sha)})
        if not items:
            continue
        listed = {item['partNumber'] for item in items}
        try:
            picture = photo_pixels(_original(storage_root, photo['asset']), photo['asset']['mimeType'])
            body = png(picture)
            if len(body) > MAX_COPY:
                raise ImageProcessingError('PHOTO_COPY_TOO_LARGE')
        except (ImageProcessingError, ExportBlocked, OSError) as error:
            # One photo the program cannot open must not keep the others from being corrected.
            unreadable.append({'sha256': sha, 'partNumbers': sorted(listed), 'reason': str(error)})
            continue
        name = f'{len(waiting) + 1:03}.png'
        (out / name).write_bytes(body)
        waiting.append({'sha256': sha, 'picture': name, 'size': list(picture.size), 'items': items,
                        'alsoOn': sorted({item['partNumber'] for item in photo['items']} - listed),
                        'hints': photo_hints(picture), 'filename': photo['asset']['filename'],
                        'sourceUrl': photo['asset'].get('sourceUrl')})
    packet = {'format': PACKET, 'projectId': report['projectId'], 'runId': report['runId'],
              'rules': 'rules/PHOTOS.md', 'photos': waiting, 'neverAsked': never, 'unreadable': unreadable}
    _file(out, 'packet').write_text(json.dumps(packet, ensure_ascii=False, indent=1), encoding='utf-8')
    return packet


def read_results(report, storage_root, folder):
    """Check every returned picture against its original. One bad picture stops the whole file."""
    packet = json.loads(_file(folder, 'packet').read_text(encoding='utf-8'))
    if packet.get('format') != PACKET or (packet['projectId'], packet['runId']) != (report['projectId'], report['runId']):
        raise OperatorConflictError('PHOTO_PACKET_OF_ANOTHER_RUN')
    offered = {photo['sha256']: photo for photo in packet['photos']}
    photos, ready, taken = _photos(report), [], set()
    for item in json.loads(_file(folder, 'result').read_text(encoding='utf-8')):
        if set(item) - {'sha256', 'parts', 'changes', 'file', 'note', 'useOriginal'} or item.get('sha256') not in offered.keys() & photos.keys():
            raise OperatorStoreError('PHOTO_RESULT_INVALID')
        photo, asked = photos[item['sha256']], offered[item['sha256']]
        # An answer speaks only for the items the packet asked about, never for others with the same picture.
        flaws = {entry['partNumber']: entry['flaws'] for entry in asked['items']}
        parts = item.get('parts', sorted(flaws))
        if (not isinstance(parts, list) or not parts or set(parts) - flaws.keys()
                or set(parts) - {i['partNumber'] for i in photo['items']}
                or not isinstance(item.get('note'), str) or not 8 <= len(item['note'].strip()) <= 1000):
            raise OperatorStoreError('PHOTO_RESULT_INVALID')
        for part in parts:
            if (part, item['sha256']) in taken:
                raise OperatorStoreError('PHOTO_RESULT_REPEATED')
            taken.add((part, item['sha256']))
        record = {'sha256': item['sha256'], 'answered': {part: flaws[part] for part in sorted(parts)}, 'note': item['note'].strip()}
        original = _original(storage_root, photo['asset'])
        if item.get('useOriginal') is True and 'changes' not in item and 'file' not in item:
            ready.append((record, None, original, photo['asset'], asked['picture']))
            continue
        edited = None
        if item.get('file') is not None:
            path = (folder / str(item['file'])).resolve()
            if path.parent != folder.resolve() or path.stat().st_size > 50 * 1024 * 1024:
                raise OperatorStoreError('PHOTO_RESULT_INVALID')
            edited = path.read_bytes()
        named = [flaw['kind'] for part in parts for flaw in flaws[part]]
        if (item.get('changes') or {}).get('shade') and named and 'DRAWING' not in named:
            raise ImageProcessingError('PHOTO_COPY_SHADES_ONLY_A_LINE_DRAWING')
        body, share = make_copy(original, photo['asset']['mimeType'], item.get('changes'), edited)
        ready.append(({**record, 'changes': checked_changes(item['changes']), 'changedShare': share}, body, original,
                      photo['asset'], asked['picture']))
    if not ready:
        raise OperatorStoreError('PHOTO_RESULT_EMPTY')
    return ready


def before_after(original, mime, copy):
    """Both pictures as the customer would get them, side by side."""
    import io
    from PIL import Image
    from product_mvp.evidence.images import prepare_image
    sheet = Image.new('RGB', (1020, 500), (200, 200, 200))
    for x, body, kind in ((0, original, mime), (520, copy, MIME)):
        sha = sha256(body).hexdigest()
        ready, _ = prepare_image(body, filename=sha + '.jpg', expected_sha256=sha,
                                 applicability_approved=True, source_mime=kind)
        sheet.paste(Image.open(io.BytesIO(ready)), (x, 0))
    return png(sheet)


def import_results(store, run_id, authorized_project, folder, *, tool, apply=False):
    """Record verified copies for later FINAL versions; an approved FINAL keeps what it was approved with."""
    from psycopg.types.json import Jsonb
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock
    if not isinstance(tool, str) or not 3 <= len(tool.strip()) <= 120 or not tool.isprintable():
        raise OperatorStoreError('PHOTO_RETOUCH_TOOL_REQUIRED')
    root = store.reports.root.parent
    with store.connect() as connection:
        repeatable = lock(connection, run_id)
        guard = store._final_base_guard(connection, run_id) if repeatable else None
        envelope = store._envelope(connection, run_id, **({'_base_guard': guard} if guard is not None else {}))
        store._require_current_member(connection, run_id, envelope, head=True, _base_guard=guard)
        report = decorate(envelope, store._events(connection, run_id))
        if report['projectId'] != authorized_project or report.get('reportKind') == 'FINAL_REVIEW':
            raise OperatorConflictError('PHOTO_PACKET_OF_ANOTHER_RUN')
        records, sheets = [], Counter()
        ready = read_results(report, root, folder)
        for old in folder.glob('before-after-*.png'):
            old.unlink()  # Pairs of an earlier import would be shown for the wrong picture.
        for record, body, original, asset, picture in ready:
            if body is None:
                record['copySha256'] = None
            else:
                sheets[picture] += 1  # Named after the picture of the packet; its second answer gets a number.
                sheet = f"before-after-{Path(picture).stem}{f'-{sheets[picture]}' if sheets[picture] > 1 else ''}.png"
                (folder / sheet).write_bytes(before_after(original, asset['mimeType'], body))
                record['copySha256'] = store_copy(root, body, record['sha256']) if apply else sha256(body).hexdigest()
            record['tool'] = tool.strip()
            record['recordId'] = digest(record)
            records.append(record)
        summary = {'projectId': report['projectId'], 'runId': run_id, 'copies': len(records), 'applied': False,
                   'next': 'A new FINAL version uses these answers; a person approves its photos.',
                   'records': [{key: r.get(key) for key in ('sha256', 'copySha256', 'changedShare')} | {'partNumbers': list(r['answered'])} for r in records]}
        if not apply:
            return summary
        identity = {'format': FORMAT, 'projectId': report['projectId'], 'copiesSha256': digest(records)}
        # The same picture may be chosen again after another one: the previous receipt is a part of the key.
        last = connection.execute('''SELECT max(id) FROM operator_review_groups WHERE request_payload->>'projectId'=%s
            AND request_payload->>'format'=%s AND request_payload->>'copiesSha256'<>%s''',
            (report['projectId'], FORMAT, identity['copiesSha256'])).fetchone()[0]
        key = 'photo-' + digest([identity, last])[:58]  # operator_review_groups has a 64-character key limit.
        if connection.execute('SELECT 1 FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                              (run_id, key)).fetchone():
            return {**summary, 'applied': True, 'idempotentReplay': True}
        connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
            VALUES (%s,%s,%s,%s)''', (run_id, key, Jsonb(identity), Jsonb({'copies': records})))
        return {**summary, 'applied': True, 'idempotentReplay': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('export', 'start', 'import'):
        command = commands.add_parser(name)
        command.add_argument('--folder', required=True, type=Path)
        if name != 'start':
            command.add_argument('--run-id', required=True)
    commands.choices['export'].add_argument('--also', action='append', default=[], help='SHA-256 of a photo a person named')
    commands.choices['export'].add_argument('--unasked', action='store_true', help='also the photos nobody was asked about')
    commands.choices['start'].add_argument('--picture', required=True)
    commands.choices['start'].add_argument('--crop', type=int, nargs=4, metavar=('X0', 'Y0', 'X1', 'Y1'))
    commands.choices['start'].add_argument('--shade', action='store_true')
    commands.choices['start'].add_argument('--grayscale', action='store_true')
    commands.choices['start'].add_argument('--out', required=True)
    commands.choices['import'].add_argument('--authorized-project', required=True)
    commands.choices['import'].add_argument('--tool', required=True, help='who made the copy, for example claude-opus-5-6/code')
    commands.choices['import'].add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'start':
        # The picture to draw on after the program's own steps; needs no database.
        body = (args.folder / Path(args.picture).name).read_bytes()
        steps = {key: getattr(args, key) for key in ('crop', 'shade', 'grayscale') if getattr(args, key)}
        result = png(starting_picture(body, MIME, checked_changes(steps)))
        with (args.folder / Path(args.out).name).open('xb') as target:
            target.write(result)
        return
    from product_mvp.config import get_settings
    from product_mvp.operator.postgres import PostgresOperatorStore
    settings = get_settings()
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    if args.command == 'export':
        report = store.read_run(args.run_id)
        with store.connect() as connection:
            work = load(connection, report['projectId'])
        packet = export_packet(report, work, settings.storage_root, args.folder, set(args.also), args.unasked)
        print(json.dumps({'photos': len(packet['photos']), 'neverAsked': len(packet['neverAsked']),
                          'unreadable': packet['unreadable'], 'folder': str(args.folder)}, ensure_ascii=False))
    else:
        print(json.dumps(import_results(store, args.run_id, args.authorized_project, args.folder,
                                        tool=args.tool, apply=args.apply), ensure_ascii=False))


if __name__ == '__main__':
    main()
