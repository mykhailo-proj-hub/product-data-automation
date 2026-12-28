"""What is known about the flaws and the retouched copies of photos, and how a FINAL pins it (ADR 0071)."""
from collections import Counter
from hashlib import sha256

from product_mvp.evidence.photo_copy import copy_body
from product_mvp.operator.agent_import_format import IMPORT_RECEIPT
from product_mvp.operator.store import OperatorStoreError

FORMAT = 'PHOTO_RETOUCH_V1'
FIELDS = ('Image', 'Images')
PINS = ('photoFlaws', 'photoOpenFlaws', 'photoCopies', 'photoOriginals')


def _plain(text):
    return ' '.join(text.split()).casefold()


def _same(flaw):
    # Another look names the same place differently, so words come first; a flaw of the whole picture needs none.
    if flaw['kind'] in ('DRAWING', 'BACKGROUND', 'SEVERAL_PRODUCTS', 'WRONG_COLOUR'):
        return flaw['kind'], ''
    return flaw['kind'], _plain(flaw['text']) or 'at ' + _plain(flaw['place'])


def fresh(flaws, known):
    """The flaws which are not among the known ones; the same words twice count twice."""
    left, result = Counter(map(_same, known)), []
    for flaw in flaws:
        if left[_same(flaw)]:
            left[_same(flaw)] -= 1
        else:
            result.append(flaw)
    return result


def flaws_of(item, target, part_number):
    """What both looks found on one photo, for the import receipt; None when they were not asked."""
    from product_mvp.operator.photo_look import FLAW_ANSWERS
    if target.get('kind') != 'ASSET' or not any(key in item for key in FLAW_ANSWERS):
        return None
    found = []
    for key in FLAW_ANSWERS:
        found += fresh(item.get(key, []), found)
    return {'partNumber': part_number, 'sha256': target['value']['sha256'], 'role': target['value'].get('role') or '',
            'flaws': found, 'bothLooked': all(key in item for key in FLAW_ANSWERS)}


def load(connection, project_id):
    """The newest answer about flaws for every place of a photo, every copy in order, and which photos were asked about."""
    places, copies, asked = {}, [], set()
    for photo_flaws, answers in connection.execute(
            '''SELECT receipt->'photoFlaws', receipt->'copies' FROM operator_review_groups
               WHERE request_payload->>'projectId'=%s AND request_payload->>'format'=ANY(%s)
               AND (receipt->'photoFlaws' IS NOT NULL OR receipt->'copies' IS NOT NULL) ORDER BY id''',
            (project_id, [IMPORT_RECEIPT, FORMAT])):
        # One picture may stand twice in a file (two rows of one number): nothing found is lost.
        entries = {}
        for entry in photo_flaws or ():
            entries.setdefault((entry['partNumber'], entry['sha256'], entry['role']), []).append(entry)
        for place, looks in entries.items():
            whole = all(entry['bothLooked'] for entry in looks)
            found = [] if whole else list(places.get(place, ()))  # One look alone clears nothing.
            for entry in looks:
                found += fresh(entry['flaws'], found)
            places[place] = found
            if whole:
                asked.add(place[:2])
        copies.extend(answers or ())
    flaws = {}
    for (part, sha, _), found in places.items():
        known = flaws.setdefault((part, sha), [])
        known += fresh(found, known)
    return {'flaws': flaws, 'copies': copies, 'asked': asked}


def flaws_on(work, part_number, sha):
    """Flaws of this item's photo; what is drawn on the picture counts for every item which shares the picture."""
    from product_mvp.operator.photo_look import PICTURE_FLAWS
    found = list(work['flaws'].get((part_number, sha), ()))
    for (other, picture), flaws in work['flaws'].items():
        if picture == sha and other != part_number:
            found += fresh([flaw for flaw in flaws if flaw['kind'] in PICTURE_FLAWS], found)
    return found


def answer_for(work, part_number, sha):
    """The last word about this photo: a copy, or that the original stays (no copySha256)."""
    return next((record for record in reversed(work['copies'])
                 if record['sha256'] == sha and part_number in record['answered']), None)


def open_flaws(work, part_number, sha):
    """The flaws no answer has dealt with yet: a later find makes an answered photo wait again."""
    answer = answer_for(work, part_number, sha)
    return fresh(flaws_on(work, part_number, sha), answer['answered'][part_number] if answer else ())


def pins_of(work, part_number, sha):
    """Everything known now about one photo, as a FINAL proposal keeps it."""
    pins, answer = {}, answer_for(work, part_number, sha)
    if flaws := flaws_on(work, part_number, sha):
        pins['photoFlaws'] = flaws
    if waiting := open_flaws(work, part_number, sha):
        pins['photoOpenFlaws'] = waiting
    if answer and answer.get('copySha256'):
        pins['photoCopies'] = {key: answer[key] for key in ('copySha256', 'changes', 'changedShare', 'note', 'recordId')}
    elif answer:
        pins['photoOriginals'] = {key: answer[key] for key in ('note', 'recordId')}
    return pins


def outdated(work, proposal, row_id, part_number, sha):
    """Something new to see after this FINAL was composed: another answer or another flaw.

    A flaw told in other words, in another order or not found again changes nothing for the person who approved it.
    """
    now = pins_of(work, part_number, sha)
    then = {key: proposal[key][row_id][sha] for key in PINS if sha in proposal.get(key, {}).get(row_id, {})}
    answer = lambda pins: (pins.get('photoCopies') or pins.get('photoOriginals') or {}).get('recordId')
    return answer(now) != answer(then) or bool(fresh(now.get('photoFlaws', ()), then.get('photoFlaws', ())))


def selected(report, choices, inherited, work):
    """Pin the flaws and copies of the chosen photos into a new FINAL proposal; empty when there are none."""
    from product_mvp.operator.al30_retained_media import KIND as RETAINED_MEDIA
    from product_mvp.operator.source_review import source_options
    pinned, unseen = {key: {} for key in (*PINS, 'photoSources')}, []
    if not work or not (work['flaws'] or work['copies']):
        return pinned
    rows = {row['rowId']: row for row in report['rows']}
    for choice in [*choices, *inherited]:
        if choice.get('kind') not in ('MEDIA', RETAINED_MEDIA) or choice.get('field') not in FIELDS:
            continue
        row = rows[choice['rowId']]
        assets = source_options(report, row)[1]
        refs = choice.get('refs')
        for ref in refs if isinstance(refs, list) else ():
            target = report['reviewTargets'].get(ref, {}) if isinstance(ref, str) else {}
            asset = assets.get(ref) or (target.get('value') if target.get('kind') == 'ASSET' else None) or {}
            pins = pins_of(work, row['partNumber'], asset.get('sha256'))
            if pins and (choice in inherited or choice['kind'] != 'MEDIA'):
                # These routes carry no flaw and approve themselves; such a photo needs a person's eyes.
                unseen.append(f"{row['partNumber']} {choice['field']}")
                continue
            if pins:  # Enough to open the original again without rebuilding the whole version.
                pinned['photoSources'][asset['sha256']] = {k: asset[k] for k in ('filename', 'mimeType', 'byteSize')}
            for key, value in pins.items():
                pinned[key].setdefault(row['rowId'], {})[asset['sha256']] = value
    if unseen:
        raise OperatorStoreError('PHOTO_WITH_FLAWS_NEEDS_AN_EXPLICIT_CHOICE: ' + ', '.join(dict.fromkeys(unseen)))
    return pinned


def naming_sha(copies, row_id, asset):
    """A copy is another picture: it gets its own name when an item beside it keeps the original.

    The original is a part of the key: two files with the same pixels stay two files of the package.
    """
    copy = (copies or {}).get(row_id, {}).get(asset['sha256'])
    return sha256((asset['sha256'] + copy['copySha256']).encode()).hexdigest() if copy else asset['sha256']


def proof_of(proposal, row_id, assets, storage_root):
    """The part of a FINAL proof about flaws and copies; absent for a photo without either."""
    result = {}
    for key in PINS:
        pinned = proposal.get(key, {}).get(row_id, {})
        own = {asset['sha256']: pinned[asset['sha256']] for asset in assets if asset['sha256'] in pinned}
        if own:
            result[key] = own
    for copy in result.get('photoCopies', {}).values():
        copy_body(storage_root, copy['copySha256'])
    return result


def shown_photo(proposal, row_id, sha):
    """The original of one item's photo and its copy, or None when this version says nothing about it."""
    pins = {key: proposal[key][row_id][sha] for key in PINS if sha in proposal.get(key, {}).get(row_id, {})}
    if not pins:
        return None
    return {'sha256': sha, **proposal['photoSources'][sha]}, pins.get('photoCopies', {}).get('copySha256')


def needs_a_person(proof):
    return bool(isinstance(proof, dict) and any(proof.get(key) for key in PINS))


def refusal(work, final, target):
    """Why an agent may not approve these photos of a FINAL now, or None."""
    from product_mvp.operator.photo_look import placed
    row = next(r for r in final['rows'] if r['rowId'] == target['rowId'])
    proof = row['fields'][target['position']].get('finalProof') or {}
    part = row['partNumber']
    for source in proof.get('sources', ()):
        if not str(source.get('mimeType', '')).startswith('image/'):
            continue
        if outdated(work, final.get('proposal', {}), row['rowId'], part, source['sha256']):
            return 'PHOTO_WORK_CHANGED_AFTER_FINAL'
        if placed(source.get('reviewReason')) and (part, source['sha256']) not in work['asked']:
            return 'PHOTO_FLAWS_REQUIRED'  # Nobody was asked: that is not the same as nothing found.
    return None
