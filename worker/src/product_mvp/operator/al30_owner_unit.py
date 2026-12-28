"""Explicit AL30 sale-unit default from the owner decision on 5 December."""

from hashlib import sha256

from product_mvp.fields.sale_form import classify
from product_mvp.inputs.al30_scope import in_al30_scope
from product_mvp.operator.source_applicability import options


KIND = 'OWNER_DEFAULT_UOM'
REASON = 'OWNER_DEFAULT_UOM_0512'
KIT_PARTS = frozenset({'TIM-2000-1', 'TIM-2000-2', 'TIM-2000-2A1', 'PR-100', 'PR-750'})
KIT_CORRECTION_LETTER = '20261205-173949-c25139'
KIT_CORRECTION_TITLE_SHA = '39305bc7e07b2f523ef13c4d74cdedec5026dd69e621ca7b4313b187bdb9555f'
TIM_181_G_LETTER = '20261206-160543-7d0acf'
TIM_181_G_TITLE_SHA = '2de2f44cf4755b5698378aa0fa5e5ec4f9f58847c50169243a1b458a8fd2e256'
TIM_181_G_SOURCE_SHA = '5ca6b8bc3a36f159cf47d5b72326f16647de2d4f75b3ceb620249db21277b021'


def owner_unit(base, row, choice):
    legacy = {'rowId': row.get('rowId'), 'field': 'Unit of Measure', 'kind': KIND}
    corrected_title_sha = None
    if row.get('partNumber') == '2004-301' and choice == {**legacy, 'ownerAuthorization': KIT_CORRECTION_LETTER}:
        corrected_title_sha = KIT_CORRECTION_TITLE_SHA
    if ((row.get('rowId'), row.get('partNumber')) == ('runtime-row-59', 'TIM-181-G')
            and choice == {**legacy, 'ownerAuthorization': TIM_181_G_LETTER}):
        if row.get('sourceSha256') != TIM_181_G_SOURCE_SHA:
            raise ValueError('OWNER_KIT_TITLE_EVIDENCE_REQUIRED')
        corrected_title_sha = TIM_181_G_TITLE_SHA
    if (not in_al30_scope(base, row) or row.get('identityStatus') != 'EXACT'
            or row.get('status') in {'HOLD','STOPPED','REJECTED'}
            or (choice != legacy and not corrected_title_sha)):
        raise ValueError('OWNER_UNIT_OUTSIDE_AL30_SCOPE')
    proof = {'reason':REASON, 'value':'Each', 'sourceVerified':False}
    if row['partNumber'] in KIT_PARTS or corrected_title_sha:
        names = [fact for fact in options(base, row).values() if fact.get('name') == 'Name'
                 and fact.get('claimScope') == 'EXACT_VARIANT' and fact.get('sourceSha256') == row.get('sourceSha256')
                 and isinstance(fact.get('value'), str) and fact['value'] in fact.get('excerpt', '')
                 and (sha256(fact['value'].encode()).hexdigest() == corrected_title_sha if corrected_title_sha
                      else classify(fact['value'], title=True) == ('Kit','INFERRED_COMMERCIAL_FORM'))]
        if len(names) != 1:
            raise ValueError('OWNER_KIT_TITLE_EVIDENCE_REQUIRED')
        fact = names[0]
        proof.update(value='Kit', kitTitleSha256=sha256(fact['value'].encode()).hexdigest(),
                     kitTitleSourceSha256=fact['sourceSha256'], kitTitleDecisionId=fact['factDecisionId'])
        if corrected_title_sha:
            proof['ownerAuthorization'] = choice['ownerAuthorization']
    return proof['value'], proof
