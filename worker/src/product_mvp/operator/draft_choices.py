"""Prepare NEW review choices; never edit source data, approvals or exports."""
from copy import deepcopy

from product_mvp.fields.product_html import description_header
from product_mvp.fields.text.policy import normalize_name_draft, visible_text, DRAFT_TRANSFORM_VERSION


def prepare_text_choices(report, choices, *, verified_description_history=None):
    return _prepare_text_choices(report, choices, verified_description_history=verified_description_history)


def _prepare_text_choices(report, choices, *, verified_description_history=None, legacy_replay=False, legacy_header=False):
    from product_mvp.operator.source_review import source_options
    from product_mvp.operator.source_review import digest
    output = deepcopy(choices)
    generated_descriptions = set()
    for row in report.get('rows', []):
        if legacy_replay:
            # Replay the exact pre-T2 accepted set only for immutable history.
            facts, _, _, eligible = source_options(report, row)
            from product_mvp.operator.corrections import options as correction_options
            facts = {**facts, **correction_options(report, row)}
        else:
            from product_mvp.operator.corrections import final_facts
            facts = final_facts(report, row)
            eligible = source_options(report, row)[3]
        if not eligible:
            continue
        selected = {c['field']: c for c in output if c.get('rowId') == row['rowId']}
        identifiers = [row.get('partNumber')] + [f.get('value') for f in row.get('fields', []) if f.get('name') == 'Model #']

        def text_choice(name):
            c = selected.get(name)
            if not c:
                return None
            if c.get('kind') == 'SOURCE' and c.get('ref') in facts and facts[c['ref']]['name'] == name:
                ref = c['ref']
                c.update(kind='TEXT', refs=[ref], value=facts[ref]['value'])
                c.pop('ref', None)
            if c.get('kind') != 'TEXT' or not isinstance(c.get('value'), str):
                return None
            refs = c.get('refs')
            if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in facts for r in refs):
                return None
            return c

        def correction_choice(field):
            c = selected.get(field)
            if legacy_replay or not c or c.get('kind') != 'CORRECTION':
                return None
            ref = c.get('ref')
            fact = facts.get(ref) if isinstance(ref, str) else None
            if (not fact or fact.get('method') != 'OPERATOR_CORRECTION_V1'
                    or fact.get('name') != field or not isinstance(fact.get('value'), str)
                    or not fact['value'].strip()):
                return None
            return c, fact['value'], [ref]

        name = text_choice('Name')
        if name:
            value = name['value']
            old = name.get('draftTransformation', {})
            old = old if isinstance(old, dict) else {}
            if (old.get('version') == DRAFT_TRANSFORM_VERSION and old.get('output') == value
                    and isinstance(old.get('input'), str)
                    and normalize_name_draft(old['input'], old.get('protectedIdentifiers', [])) == value):
                value = old.get('input', value)
            transformed = normalize_name_draft(value, identifiers)
            name.update(value=transformed, draftTransformation={
                'version': DRAFT_TRANSFORM_VERSION, 'input': value, 'output': transformed,
                'protectedIdentifiers': identifiers, 'rules': ['WHITESPACE', 'WITH_WITHOUT']})
        name_value = name['value'] if name else None
        name_refs = name['refs'] if name else []
        corrected_name = correction_choice('Name')
        if corrected_name:
            # Human Name corrections remain byte-for-byte choices. Only their
            # accepted exact value and ref participate in the dependent header.
            name, name_value, name_refs = corrected_name
        description = text_choice('Description')
        corrected_description = None
        if name and name_value.strip():
            corrected_description = correction_choice('Description')
            if corrected_description:
                description = corrected_description[0]
        if description and name and name_value.strip():
            body = corrected_description[1] if corrected_description else description['value']
            description_refs = corrected_description[2] if corrected_description else description['refs']
            old = {} if corrected_description else description.get('draftTransformation', {})
            old = old if isinstance(old, dict) else {}
            header_before = old.get('header')
            if (old.get('version') == DRAFT_TRANSFORM_VERSION and old.get('kind') == 'DESCRIPTION_HEADER'
                    and isinstance(header_before, str) and header_before
                    and isinstance(old.get('body'), str) and old.get('output') == header_before + old['body']
                    and body.startswith(header_before) and verified_description_history is not None
                    and verified_description_history(description)):
                # The prefix belongs to a verified immutable proposal, not to
                # arbitrary submitted metadata. Keep the CURRENT edited body.
                body = body[len(header_before):]
                description['value'] = body
                description.pop('draftTransformation', None)
            header = description_header(name_value, legacy=legacy_replay or legacy_header)
            if not legacy_replay:
                prior_headers = (header, description_header(name_value, legacy=True))
                prefix = next((prefix for prefix in prior_headers if body.startswith(prefix)), '')
                body = body[len(prefix):]
            if not visible_text(body):
                continue  # No Name-only fallback from an empty/failed capture.
            value = header + body
            if corrected_description:
                description.update(kind='TEXT')
                description.pop('ref', None)
            description.update(value=value, refs=list(dict.fromkeys(description_refs + name_refs)),
                draftTransformation={'version': DRAFT_TRANSFORM_VERSION, 'kind': 'DESCRIPTION_HEADER',
                    'header': header, 'body': body, 'output': value, 'nameChoiceSha256': digest(name)})
            generated_descriptions.add(id(description))
    for choice in output:
        if choice.get('field') == 'Description' and id(choice) not in generated_descriptions:
            # An unapplied client assertion must not become a stored proof.
            # Preserve the value itself, including every source paragraph.
            choice.pop('draftTransformation', None)
    return output


def reproducible_description(report, choices, description):
    """Verify older history by replaying the server transformation, not by age.

    This also rejects pre-fix saved metadata with absent/empty/unapproved Name.
    It never edits the stored proposal or supplies a history callback recursively.
    """
    old = description.get('draftTransformation')
    if (not isinstance(old, dict) or old.get('version') != DRAFT_TRANSFORM_VERSION
            or old.get('kind') != 'DESCRIPTION_HEADER'
            or not isinstance(old.get('body'), str) or not isinstance(old.get('header'), str)
            or old.get('output') != description.get('value')
            or old['header'] + old['body'] != old['output']):
        return False
    names = [c for c in choices if c.get('rowId') == description.get('rowId') and c.get('field') == 'Name']
    if len(names) != 1:
        return False
    body_choice = deepcopy(description)
    body_choice['value'] = old['body']
    body_choice.pop('draftTransformation', None)
    expected = [names[0], description]
    return (prepare_text_choices(report, [names[0], body_choice]) == expected
            or _prepare_text_choices(report, [names[0], body_choice], legacy_header=True) == expected
            or _prepare_text_choices(report, [names[0], body_choice], legacy_replay=True) == expected)
