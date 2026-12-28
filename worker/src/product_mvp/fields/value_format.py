"""Shared safe cell values and media references for finals and export."""
from __future__ import annotations
import json
import re
import unicodedata
from pathlib import PurePath

SHA = re.compile(r'^[0-9a-f]{64}$')
MEDIA_NAMES_V2 = 'media-output-name.v2'  # FINAL versions approved before 27.12.2026 keep it
MEDIA_NAMES = 'media-output-name.v3'  # photos: always .jpg, no brackets, one folder

class ExportBlocked(ValueError):
    pass


def safe_filename(name):
    if (not isinstance(name, str) or not name or len(name) > 180
            or re.search(r'[\s\\/:*?"<>|,\x00-\x1f]', name)
            or name.endswith('.') or name in {'.', '..'}
            or name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL',
                *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}):
        raise ExportBlocked('UNSAFE_FILENAME')
    return name


def cell_text(value):
    if value is None:
        return ''
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ExportBlocked('NON_SCALAR_CELL')
    text = str(value)
    # Shared semantic text validation; typed Google strings need no CSV escape.
    if any(ord(c) < 32 and c not in '\n\r' for c in text):
        raise ExportBlocked('UNSAFE_CSV_CELL')  # Retain the existing control-character code.
    if any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        raise ExportBlocked('INVALID_UNICODE_CELL')
    return text


class CsvCellBlocked(ExportBlocked):
    """Only the CSV file cannot carry this text; a typed Google string can."""
    cells = ()


def csv_cell_text(value):
    """Validate optional CSV without changing the primary semantic value."""
    text = cell_text(value)
    # Escaping with an apostrophe would change exact Part #/preserved text.
    # Dashes alone are a common 'no value' mark and can never be a formula.
    if (text.lstrip().startswith(('=', '+', '-', '@')) and not re.fullmatch(r'\s*-+\s*', text)) or len(text) > 32767:
        raise CsvCellBlocked('UNSAFE_CSV_CELL')
    return text


def media_references(values, *, placeholder_approved=False):
    refs = {}
    primary = values.get('Image', '')
    if primary:
        if primary == 'Photo_Coming_Soon.png':
            if not placeholder_approved:
                raise ExportBlocked('PLACEHOLDER_EXCEPTION_NOT_REVIEWED')
        else:
            refs[safe_filename(primary)] = 'image'
    extras = values.get('Images', '')
    if extras:
        for filename in extras.split(','):
            filename = safe_filename(filename.strip())
            if filename in refs:
                raise ExportBlocked('DUPLICATE_IMAGE')
            refs[filename] = 'image'
    docs = values.get('Datasheets', '')
    if docs:
        try:
            pairs = json.loads(docs, object_pairs_hook=lambda x: x)
            if not isinstance(pairs, list) or not pairs:
                raise ValueError()
            seen = set()
            for key, names in pairs:
                if key in seen or key not in {'SpecificationSheet', 'ManualsTutorials'} or not isinstance(names, list) or not names:
                    raise ValueError()
                seen.add(key)
                for name in names:
                    name = safe_filename(name)
                    if name in refs:
                        raise ValueError()
                    refs[name] = 'pdf'
        except (ValueError, TypeError):
            raise ExportBlocked('INVALID_DATASHEETS_JSON') from None
    return refs


def media_output_name(part_number, source_filename, field, sha256, allocated, *, index=1, mime_type=None, policy=MEDIA_NAMES_V2):
    """Allocate a basename before FinalVersion; never rename final cells.

    ``allocated`` is the naming ledger for one output scope. Each entry binds
    a field/name to source bytes; callers retain that ledger in final proofs.
    """
    if policy not in {MEDIA_NAMES_V2, MEDIA_NAMES}:
        raise ExportBlocked('INVALID_MEDIA_NAME_POLICY')
    jpg = policy == MEDIA_NAMES and field != 'Datasheets'
    if field not in {'Image', 'Images', 'Datasheets'} or not isinstance(sha256, str) or not SHA.fullmatch(sha256):
        raise ExportBlocked('INVALID_MEDIA_NAME_BINDING')
    if not isinstance(index, int) or isinstance(index, bool) or index < 1:
        raise ExportBlocked('INVALID_MEDIA_NAME_INDEX')
    if not isinstance(source_filename, str) or not source_filename:
        raise ExportBlocked('INVALID_MEDIA_NAME_BINDING')
    source_extension = PurePath(source_filename).suffix.lower()
    extensions = {'image/jpeg':'.jpg', 'image/png':'.png', 'image/webp':'.webp', 'application/pdf':'.pdf'}
    extension = extensions.get(mime_type) if mime_type is not None else ('.jpg' if source_extension == '.jpeg' else source_extension)
    allowed = {'.pdf'} if field == 'Datasheets' else {'.jpg', '.jpeg', '.png', '.webp'}
    if extension not in allowed:
        raise ExportBlocked('INVALID_MEDIA_NAME_EXTENSION')
    if jpg:
        extension = '.jpg'
    for (existing_field, _), binding in allocated.items():
        # One shared photo has one name, also as the main photo of one item and an additional one of another.
        if binding['sha256'] == sha256 and (existing_field == field or jpg and existing_field != 'Datasheets'):
            return binding['filename']
    if field == 'Datasheets':
        stem = source_filename[:-len(PurePath(source_filename).suffix)] if PurePath(source_filename).suffix else source_filename
    else:
        if not isinstance(part_number, str) or not part_number:
            raise ExportBlocked('INVALID_MEDIA_NAME_BINDING')
        stem = part_number + (f'_{index}' if field == 'Images' else '')
    stem = re.sub(r'[\s\\/:*?"<>|,\x00-\x1f]', '_', stem) or '_'
    if jpg:
        stem = re.sub(r'[()\[\]{}]', '_', stem)
    name = stem + extension
    if name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        name = '_' + name
    name = safe_filename(name)
    key = lambda value: unicodedata.normalize('NFC', value).casefold()
    for length in (0, 6):
        candidate = name if not length else safe_filename(str(PurePath(name).with_suffix('')) + '_' + sha256[:length] + extension)
        existing = [allocated[(scope, key(candidate))] for scope in (('Image', 'Images') if jpg else (field,))
                    if (scope, key(candidate)) in allocated]
        if all(binding['sha256'] == sha256 for binding in existing):
            allocated[(field, key(candidate))] = {'filename': candidate, 'sha256': sha256}
            return candidate
    raise ExportBlocked('FILENAME_COLLISION')
