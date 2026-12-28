"""Shared immutable branding guards and conservative lexical matching.

Editorial alias checks preserve technical material names without mapping them.
"""
import re
import unicodedata

FIXED_GUARDS = ('Zytel', 'Delrin', 'Ethafoam', 'Chromalox', 'DuPont')
TECHNICAL_NAMES = ('steel', 'stainless steel', 'copper', 'brass', 'bronze', 'aluminum', 'aluminium',
    'nylon', 'plastic', 'polymer', 'resin', 'foam', 'rubber', 'insulation', 'silicone', 'silicon',
    'cast iron', 'iron', 'zinc', 'titanium', 'polyethylene', 'polypropylene', 'PTFE', 'PVC',
    'ABS', 'acetal', 'polyurethane', 'polycarbonate', 'fiberglass', 'carbon fiber')


def normalized_name(value):
    """Conservative punctuation/case/Unicode overlap key, not chemistry mapping."""
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold()
                   if c.isalnum())


def technical_alias(value):
    """Material-bearing composites/phrase fragments are not branding aliases.

    Whole lexical components avoid incidental substrings such as ABS in Labs.
    Phrase components also protect partial aliases such as Stainless in Steel.
    This is a conservative editorial guard, never a material identity mapping.
    """
    words = re.findall(r'\w+', unicodedata.normalize('NFKC', value).casefold())
    technical_words = {word for name in TECHNICAL_NAMES
                       for word in re.findall(r'\w+', name.casefold())}
    return (normalized_name(value) in {normalized_name(name) for name in TECHNICAL_NAMES}
            or any(word in technical_words or word.endswith('s') and word[:-1] in technical_words
                   for word in words))
