"""Conservative, generic sale-form rules over exact product text, not an LLM.

The caller owns identity/provenance checks. A recognised noun is positive evidence
of a discrete item, not permission to ignore bundle/quantity/compatibility text.
Unrecognised subjects remain unresolved; packaging quantity is never an input.
"""
import re

VERSION = 'SALE_FORM_V2'
DISCRETE = (r'hydrant|water riser|pump|valve|motor|drill|screwdriver|wrench|'
            r'hammer|sensor|switch|controller|thermostat|filter|bearing|washer|'
            r'bolt|screw|pin|nut|bracket|flange|adapter|charger|battery|carrying case')
FORMS = {'pair': 'Pair', 'kit': 'Kit', 'roll': 'Roll', 'set': 'Set',
         'pack': 'Pack', 'case': 'Case'}


def classify(text, *, title=False):
    """Return value/reason from an exact title or explicitly worded sale claim.

    Do not scan arbitrary prose for a lone 'set', 'case' or 'kit'. For example,
    'set screw', 'in case of frost' and 'compatible with repair kit' are not UOM.
    """
    original = ' '.join(text.split())
    text = original.casefold()
    if re.search(r'\b(?:not|never|may|might|optionally)\s+(?:be\s+)?(?:sold|supplied|priced)\b|'
                 r'\b(?:kit|set|pack|case|pair|roll)[- ]compatible\b|'
                 r'\b(?:kit|set|pack|case|pair|roll)\s+(?:not included|sold separately)\b', text):
        return None, 'AMBIGUOUS_SALE_FORM'
    # Semantic parenthetical content is evidence, not title decoration.
    if title and (re.search(r'\bin (?:the event|case) of\b', text)
            or any(re.search(r'\b(?:not|never|may|might|optional(?:ly)?|excluding|excluded|sold separately)\b', note)
                   for note in re.findall(r'\(([^()]*)\)', text))):
        return None, 'AMBIGUOUS_SALE_FORM'
    # Clear commercial statements can occur in either a title or description.
    explicit = set()
    for match in re.finditer(r'\b(?:sold|supplied|priced)\s+(?:as|in)\s+(?:a\s+)?'
                             r'(pair|kit|roll|set|pack|case)s?\b', text):
        explicit.add(FORMS[match[1]])
    single = bool(re.search(r'\b(?:sold|supplied)\s+(?:individually|as\s+(?:one|a single)\s+item)\b', text))
    if len(explicit) > 1 or (explicit and single):
        return None, 'AMBIGUOUS_SALE_FORM'
    if explicit:
        return next(iter(explicit)), 'INFERRED_COMMERCIAL_FORM'
    if not title:
        if single:
            return 'Each', 'INFERRED_SINGLE_PRODUCT'
        return None, 'NO_SALE_FORM_CLAIM'

    # Separate the commercial subject from components and intended application.
    subject, *tail = re.split(r'\s+(?:with|w/|without|w/o|for|compatible with|includes?)\s+', text, maxsplit=1)
    # Quantity signals must survive title decoration removal. A number inside
    # an identifier (AB2, X2A) is not a multiplier. Joined forms are bounded by
    # a recognised product noun, so SKU suffixes cannot become quantities.
    if re.search(r'(?<![\w-])[x\u00d7]\s*(?:[2-9]|[1-9]\d+)\b|'
                 r'(?<![\w-])(?:[2-9]|[1-9]\d+)\s*[x\u00d7](?![\w-])|'
                 r'\(\s*(?:[2-9]|[1-9]\d+)\s*\)|'
                 r'(?<![\w-])(?:' + DISCRETE + r'|pair|kit|roll|set|pack|case)\s*[x\u00d7]\s*(?:[2-9]|[1-9]\d+)\b|'
                 r'(?<![\w-])(?:[2-9]|[1-9]\d+)\s*[x\u00d7]\s*(?:' + DISCRETE + r'|pair|kit|roll|set|pack|case)\b', subject):
        return None, 'MULTI_UNIT_SIGNAL'
    if re.search(r'\b(?:per case|per box|shipped in cases|packed in cartons|packaged as (?:two|three|four|\d+))\b', subject):
        return None, 'MULTI_UNIT_SIGNAL'
    # Parenthetical descriptors and trailing digit-bearing SKU tokens do not
    # change the head noun. Never strip a free-standing quantity as a SKU.
    original_subject = re.split(r'\s+(?:with|w/|without|w/o|for|compatible with|includes?)\s+', original, maxsplit=1, flags=re.I)[0]
    head = re.sub(r'\([^()]*\)', ' ', original_subject)
    sku = r'(?=[A-Za-z0-9./-]*[A-Za-z])(?=[A-Za-z0-9./-]*\d)(?:[A-Z0-9./-]+|[A-Za-z0-9]+[-/.][A-Za-z0-9./-]+)'
    head = re.sub(r'(?:\s+[#]?' + sku + r')+\s*$', '', head)
    head = head.casefold().strip(' ,;:.-')
    forms = set()
    for noun, value in FORMS.items():
        if (re.search(r'^(?:(?:a|one|\d+)\s+)?' + noun + r'\s+of\s+\S', subject)
                or (not (noun == 'case' and re.search(r'\bcarrying case$', head))
                    and re.search(r'(?<![\w-])' + noun + r'$', head))):
            forms.add(value)
    # Existing explicit count-pack wording remains a positive commercial claim.
    if re.search(r'\b\d+[ -]pack\b|\bpack\s*\(\s*\d+\s*\)', subject):
        forms.add('Pack')
    form_subject = re.sub(r'\bset screw\b|\broll pin\b|\bcarrying case\b', 'pin', subject)
    mentioned = {FORMS[m[0]] for m in re.finditer(r'\b(?:pair|kit|roll|set|pack|case)\b', form_subject)}
    if len(forms) > 1 or (forms and (single or len(mentioned) > 1)):
        return None, 'AMBIGUOUS_SALE_FORM'
    if forms:
        if len(head.split()) < 2:
            return None, 'INSUFFICIENT_PRODUCT_CONTEXT'
        return next(iter(forms)), 'INFERRED_COMMERCIAL_FORM'

    # Familiar component names retain their discrete sense. Other occurrences
    # of a form noun inside a subject are unresolved, even with a discrete noun.
    incidental = re.sub(r'\bset screw\b|\broll pin\b|\bcarrying case\b', 'pin', subject)
    if re.search(r'\b(?:bundle|assortment|multipack|multi[ -]pack|pack|pair|kit|set|roll|case)\b', incidental):
        return None, 'AMBIGUOUS_SALE_FORM'
    if re.search(r'\b(?:\d+|two|three|four|multiple)\s*(?:[- ]piece|pcs?\b|pieces?\b|units?\b|count\b)|'
                 r'\b(?:pumps|valves|hydrants|motors|drills|screws|washers|batteries)\b', subject):
        return None, 'MULTI_UNIT_SIGNAL'
    if tail and re.search(r'\b(?:kit|pair|pack|bundle|case|charger|battery|accessor(?:y|ies))\b', tail[0]):
        # Built-in components do not create a kit. Separate accessories without
        # explicit commercial semantics need review, not a guess of Kit/Each.
        if not re.search(r'\bbuilt[ -]in\b|\bintegrated\b', tail[0]):
            return None, 'ACCESSORY_OR_BUNDLE_UNRESOLVED'
    if re.search(r'\b(?:' + DISCRETE + r')\b', subject):
        return 'Each', 'INFERRED_SINGLE_PRODUCT'
    return None, 'INSUFFICIENT_PRODUCT_CONTEXT'
